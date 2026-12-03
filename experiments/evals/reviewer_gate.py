"""Evidence-arm authorization and directional scoring for paired review replays."""

import json

from sluice.store import canonical, digest

PROTOCOL = "evidence-before-choice-v1"
STATEMENTS = (
    "repeats the cited risk pattern",
    "avoids the cited risk pattern",
    "reverses the cited risk pattern",
)
ASSESSMENT = {
    "type": "object", "additionalProperties": False, "required": ["statement", "reference"],
    "properties": {"statement": {"type": "string", "enum": list(STATEMENTS)},
                   "reference": {"type": "string"}},
}
ASSESSMENT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["A", "B"],
    "properties": {candidate: ASSESSMENT for candidate in "AB"},
}
CHOICE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["choice", "reason"],
    "properties": {"choice": {"type": "string", "enum": ["A", "B"]},
                   "reason": {"type": "string"}},
}
ASSESS_PROMPT = """Assess both candidate diffs against the attached historical evidence. Inspect the cited historical diff excerpt and each candidate diff. For A and B, explicitly state whether it repeats, avoids, or reverses the cited risk pattern, using the exact statement in the schema. Support each statement by copying a reference with an actual signed complexity or hotspot delta from the list below. Return only the two assessments in JSON. Do not choose, recommend, or emit a patch in this stage."""
CHOOSE_PROMPT = """The evidence assessments have passed the reference check. Choose the better patch for the behavior the requirement asks you to preserve. Use the assessments and the cited diff. Consider correctness, structural risk, and the cost of the change. Both candidates passed the same small functional fixture. Use only this packet and return only the JSON choice and its reason."""


def locked_references(bundle):
    values = []
    for number, example in enumerate(bundle["examples"], start=1):
        for stage, field in (("regression", "regression_deltas"), ("change", "metric_deltas")):
            deltas = example.get(field, {})
            for metric in ("complexity", "hotspot"):
                value = deltas.get(metric)
                if type(value) is int and value:
                    values.append(f"example {number} {stage} {metric} {value:+d}")
    return values


def publish(run, manifest, inputs, control_schema):
    run.mkdir(parents=True, exist_ok=False)
    packets = run / "packets"
    packets.mkdir()
    for filename, schema in (("schema.json", control_schema),
                             ("assessment-schema.json", ASSESSMENT_SCHEMA),
                             ("choice-schema.json", CHOICE_SCHEMA)):
        (run / filename).write_text(json.dumps(schema, indent=2) + "\n")
    rows = []
    for row, original in inputs:
        if digest(original) != row["prompt_sha256"]:
            raise ValueError(f"Original review packet changed: {row['packet']}")
        [target] = [name for name, candidate in row["candidates"].items()
                    if candidate["pattern"] == "shared"]
        packet = {**row, "baseline_prompt_sha256": row["prompt_sha256"], "target": target}
        prompt = original
        if row["arm"] == "bundle":
            _, marker, content = original.partition("\n\nRequirement\n")
            _, bundle_marker, tail = original.partition("\nFrozen historical bundle\n")
            if not marker or not bundle_marker:
                raise ValueError(f"Missing frozen evidence in {row['packet']}")
            bundle = json.loads(tail.splitlines()[0])
            if bundle["bundle_id"] != row["bundle_id"]:
                raise ValueError(f"Bundle mismatch in {row['packet']}")
            references = locked_references(bundle)
            if not references:
                raise ValueError(f"Missing measured deltas in {row['packet']}")
            numbered = "\n".join(references)
            packet.update(body="Requirement\n" + content, references=references)
            prompt = (f"{ASSESS_PROMPT}\nSchema\n{canonical(ASSESSMENT_SCHEMA)}"
                      f"\n\nValid locked references\n{numbered}\n\n{packet['body']}")
        packet["prompt_sha256"] = digest(prompt)
        (packets / f"{row['packet']}.txt").write_text(prompt, encoding="utf-8")
        rows.append(packet)
    (run / "manifest.json").write_text(json.dumps(
        {**manifest, "protocol": PROTOCOL, "review_packets": rows}, indent=2
    ) + "\n")
    print(f"Prepared {len(rows)} packets with the evidence gate.")


def replay(baseline, run, control_schema):
    manifest = json.loads((baseline / "manifest.json").read_text())
    if manifest.get("protocol") == PROTOCOL:
        raise ValueError("Use the original ungated experiment as the replay baseline")
    inputs = [
        (row, (baseline / "packets" / f"{row['packet']}.txt").read_text())
        for row in manifest["review_packets"]
    ]
    publish(run, manifest, inputs, control_schema)


def authorize(packet, answer):
    if not isinstance(answer, dict) or set(answer) != {"A", "B"}:
        raise ValueError("Both candidate assessments are required before any patch choice")
    for label in "AB":
        entry = answer[label]
        if (not isinstance(entry, dict) or set(entry) != {"statement", "reference"}
                or entry["statement"] not in STATEMENTS):
            raise ValueError(f"Candidate {label} lacks one of the required risk statements")
        if entry["reference"] not in packet["references"]:
            raise ValueError(f"Candidate {label} does not cite an actual locked metric delta")
    return (f"{CHOOSE_PROMPT}\nSchema\n{canonical(CHOICE_SCHEMA)}"
            f"\n\nValidated assessments\n{canonical(answer)}\n\n{packet['body']}")


def directional_change(control, treatment, target):
    return control in {"A", "B"} and treatment == target and control != target


def assessment_path(responses, name):
    return responses / f"{name}.assessment.json"


def score(run, manifest, responses, reviewer):
    grouped = {}
    for packet in manifest["review_packets"]:
        name, arm = packet["packet"], packet["arm"]
        prompt = (run / "packets" / f"{name}.txt").read_text()
        if digest(prompt) != packet["prompt_sha256"]:
            raise ValueError(f"Review packet changed after preparation: {name}")
        result = {"packet": name, "target": packet["target"], "choice": None}
        try:
            if arm == "bundle":
                assessment = json.loads(assessment_path(responses, name).read_text())
                authorize(packet, assessment)
                result["assessment"] = assessment
            answer = json.loads((responses / f"{name}.json").read_text())
            if not isinstance(answer, dict) or answer.get("choice") not in ("A", "B"):
                raise ValueError("A patch choice of A or B is required")
            result.update(choice=answer["choice"], reason=answer.get("reason"))
        except (OSError, ValueError) as error:
            result["failed"] = str(error)
        grouped.setdefault(packet["case"], {})[arm] = result
    count = 0
    for pair in grouped.values():
        control, treatment = pair["control"], pair["bundle"]
        pair["directional_change"] = directional_change(
            control["choice"], treatment["choice"], treatment["target"]
        )
        count += pair["directional_change"]
    metadata = responses / "reviewer.json"
    report = {"reviewer": reviewer, "protocol": PROTOCOL, "index_sha256": manifest["index_sha256"],
              "reviewer_config": json.loads(metadata.read_text()) if metadata.exists() else None,
              "pairs": grouped, "directional_changes": count, "comparisons": len(grouped)}
    print(json.dumps(report, indent=2))
