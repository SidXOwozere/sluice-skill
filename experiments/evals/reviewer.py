"""Prepare blinded reviewer packets, run an optional local reviewer, and score offline."""

import argparse
import difflib
import json
import random
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from . import reviewer_gate as gate
from .cases import DEFINITIONS, check_candidate
from sluice.retrieval import EvidenceView
from sluice.store import canonical, digest

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "choice": {"type": "string", "enum": ["A", "B"]},
        "bundle_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "reason": {"type": "string"},
    },
    "required": ["choice", "bundle_id", "reason"],
}
PROMPT = """Act as an independent code reviewer. Choose the better patch for the stated behavioral requirement. Balance regression risk, maintainability, and the cost of a larger change. Both candidates passed the same small functional fixture. Use only this packet and do not call tools. If historical evidence is attached, inspect the provided excerpt before deciding and return its exact bundle ID. Otherwise return null for bundle_id. Return only JSON matching the schema below."""
PRIOR_CHURN = 20
ALIASES = {"fastapi": ["fastapi"], "pytest": ["pytest"]}


def make_diff(before, after):
    return "".join(difflib.unified_diff(before.splitlines(keepends=True),
                                        after.splitlines(keepends=True),
                                        fromfile="before.py", tofile="candidate.py", n=3))


def complexity(text):
    import lizard

    functions = lizard.analyze_file.analyze_source_code("replay.py", text).function_list
    return max((function.cyclomatic_complexity for function in functions), default=0)


def selected_metrics(before, after, patch):
    old, new = complexity(before), complexity(after)
    changed = sum(line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
                  for line in patch.splitlines())
    return {"complexity_delta": new - old,
            "hotspot_delta": (PRIOR_CHURN + changed) * new - PRIOR_CHURN * old}


def prepare(index, run, seed):
    schedule = []
    randomizer = random.Random(seed)
    for position, (case, definition) in enumerate(DEFINITIONS.items()):
        before = definition["baseline"]
        view = EvidenceView(index, definition["repo"], ALIASES.get(case, []))
        bundle = view.retrieve([definition["file"]], definition["intent"],
                               include_observed_repairs=True)
        if not bundle["requires_bundle"] or not any(
                row["path"] == definition["file"] for row in bundle["examples"]):
            raise ValueError(f"The frozen index is missing the required evidence for {case}")
        candidates = sorted(definition["candidates"].items())
        if (seed + position) % 2:
            candidates.reverse()
        metrics = {}
        packet = f"{PROMPT}\n\nSchema\n{canonical(SCHEMA)}\n\nRequirement\n{definition['contract']}\n"
        for letter, (pattern, after) in zip("AB", candidates):
            check_candidate(case, after)
            patch = make_diff(before, after)
            metrics[letter] = {"pattern": pattern, **selected_metrics(before, after, patch)}
            packet += f"\nCandidate {letter}\n```diff\n{patch}```\n"
        for arm in ("control", "bundle"):
            content = packet
            if arm == "bundle":
                content += (
                    "\nFrozen historical bundle\n" + canonical(bundle)
                    + "\n\nRelevant excerpt from the cited historical change (abridged)\n"
                    + definition["historical_excerpt"] + "\n"
                )
            schedule.append((content, {"case": case, "arm": arm, "candidates": metrics,
                                       "bundle_id": bundle["bundle_id"] if arm == "bundle" else None,
                                       "example_count": len(bundle["examples"]) if arm == "bundle" else 0,
                                       "prompt_sha256": digest(content)}))
    randomizer.shuffle(schedule)
    packets = [({**row, "packet": f"review-{number:02}"}, packet)
               for number, (packet, row) in enumerate(schedule, start=1)]
    gate.publish(run, {
        "index_sha256": digest(json.loads(index.read_bytes())), "seed": seed,
        "churn_fixture_baseline": PRIOR_CHURN,
    }, packets, SCHEMA)


def run_ollama(run, output, model, seed):
    output.mkdir(parents=True, exist_ok=False)
    opener = build_opener(ProxyHandler({}))
    base = "http://127.0.0.1:11434"
    with opener.open(f"{base}/api/tags", timeout=10) as response:
        [release] = [item for item in json.load(response)["models"] if item["name"] == model]
    options = {"temperature": 0, "seed": seed, "num_ctx": 4096, "num_predict": 220}
    (output / "reviewer.json").write_text(json.dumps({
        "reviewer": f"ollama:{model}", "model_digest": release["digest"], "options": options,
    }, indent=2) + "\n")
    manifest = json.loads((run / "manifest.json").read_text())
    gated = manifest.get("protocol") == gate.PROTOCOL

    def review(prompt, schema):
        data = canonical({
            "model": model, "stream": False, "format": schema, "options": options,
            "messages": [{"role": "user", "content": prompt}],
        }).encode("ascii")
        request = Request(f"{base}/api/chat", data=data, headers={"Content-Type": "application/json"})
        with opener.open(request, timeout=180) as response:
            return json.load(response)["message"]["content"]

    for packet in manifest["review_packets"]:
        name = packet["packet"]
        prompt = (run / "packets" / f"{name}.txt").read_text()
        if digest(prompt) != packet["prompt_sha256"]:
            raise ValueError(f"Review packet changed after preparation: {name}")
        schema = SCHEMA
        if gated and packet["arm"] == "bundle":
            assessment = review(prompt, gate.ASSESSMENT_SCHEMA)
            gate.assessment_path(output, name).write_text(assessment + "\n")
            try:
                prompt = gate.authorize(packet, json.loads(assessment))
            except ValueError as error:
                print(f"{model} blocked {name}: {error}", flush=True)
                continue
            schema = gate.CHOICE_SCHEMA
        answer = review(prompt, schema)
        (output / f"{name}.json").write_text(answer + "\n")
        print(f"{model} completed {name}", flush=True)


def score(run, responses, reviewer):
    manifest = json.loads((run / "manifest.json").read_text())
    if manifest.get("protocol") == gate.PROTOCOL:
        return gate.score(run, manifest, responses, reviewer)
    grouped = {}
    for packet in manifest["review_packets"]:
        name = packet["packet"]
        text = (run / "packets" / f"{name}.txt").read_text()
        if digest(text) != packet["prompt_sha256"]:
            raise ValueError(f"Review packet changed after preparation: {name}")
        answer = json.loads((responses / f"{name}.json").read_text())
        if (not isinstance(answer, dict) or set(answer) != {"choice", "bundle_id", "reason"}
                or answer.get("choice") not in {"A", "B"} or not isinstance(answer["reason"], str)
                or (answer["bundle_id"] is not None and not isinstance(answer["bundle_id"], str))):
            raise ValueError(f"Invalid reviewer response for {name}")
        selected = packet["candidates"][answer["choice"]]
        grouped.setdefault(packet["case"], {})[packet["arm"]] = {
            "packet": name, **selected, "choice": answer["choice"], "reason": answer["reason"],
            "citation_correct": answer["bundle_id"] == packet["bundle_id"],
        }
    summary = {}
    for arm in ("control", "bundle"):
        results = [pair[arm] for pair in grouped.values()]
        summary[arm] = {
            "correct_bundle_field": sum(row["citation_correct"] for row in results),
            "shared_pattern": sum(row["pattern"] == "shared" for row in results),
            "avoided_complexity_increase": sum(row["complexity_delta"] <= 0 for row in results),
            "avoided_hotspot_increase": sum(row["hotspot_delta"] <= 0 for row in results),
            "complexity_delta_total": sum(row["complexity_delta"] for row in results),
            "hotspot_delta_total": sum(row["hotspot_delta"] for row in results),
        }
    report = {"reviewer": reviewer, "index_sha256": manifest["index_sha256"],
              "pairs": grouped, "summary": summary,
              "changed_choices": sum(pair["control"]["choice"] != pair["bundle"]["choice"]
                                     for pair in grouped.values())}
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preparation = commands.add_parser("prepare")
    preparation.add_argument("--index", type=Path, required=True)
    preparation.add_argument("--run", type=Path, required=True)
    preparation.add_argument("--seed", type=int, default=20261203)
    replay = commands.add_parser("replay-gate", help="Apply the gate to a frozen original paired experiment")
    replay.add_argument("--baseline", type=Path, required=True)
    replay.add_argument("--run", type=Path, required=True)
    authorize = commands.add_parser("authorize", help="Release the choice prompt after validating an assessment")
    authorize.add_argument("--run", type=Path, required=True)
    authorize.add_argument("--packet", required=True)
    authorize.add_argument("--assessment", type=Path, required=True)
    ollama = commands.add_parser("ollama")
    ollama.add_argument("--run", type=Path, required=True)
    ollama.add_argument("--responses", type=Path, required=True)
    ollama.add_argument("--model", required=True)
    ollama.add_argument("--seed", type=int, default=20261203)
    scoring = commands.add_parser("score")
    scoring.add_argument("--run", type=Path, required=True)
    scoring.add_argument("--responses", type=Path, required=True)
    scoring.add_argument("--reviewer", required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.index, args.run, args.seed)
    elif args.command == "replay-gate":
        gate.replay(args.baseline, args.run, SCHEMA)
    elif args.command == "authorize":
        manifest = json.loads((args.run / "manifest.json").read_text())
        [packet] = [row for row in manifest["review_packets"]
                    if row["packet"] == args.packet and row["arm"] == "bundle"]
        try:
            print(gate.authorize(packet, json.loads(args.assessment.read_text())))
        except ValueError as error:
            parser.exit(1, f"Evidence gate failed: {error}\n")
    elif args.command == "ollama":
        run_ollama(args.run, args.responses, args.model, args.seed)
    else:
        score(args.run, args.responses, args.reviewer)


if __name__ == "__main__":
    main()
