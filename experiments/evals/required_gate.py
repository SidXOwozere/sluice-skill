"""Run a single-patch paired evaluation from already-locked Sonar transitions."""

import argparse
import asyncio
import json
import random
import re
import subprocess
import sys
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from sluice.collector import CHURN_WINDOW
from sluice.recheck_metrics import blocks, churn_at, git_churn_observation, significant
from sluice.sources import configurations, git
from sluice.store import canonical, digest

from .transition_reviewer import historical_excerpt, retrieve

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures"
SKILL = ROOT / "skills/sluice/SKILL.md"
SEED = 20261203
OPTIONS = {"temperature": 0, "seed": SEED, "num_ctx": 12_288, "num_predict": 400}
SIGNED_DELTA = re.compile(r"[+-](?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)")
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["decision", "complexity_delta", "hotspot_delta", "reason"],
    "properties": {
        "decision": {"type": "string", "enum": ["accept", "reject", "reverse"]},
        "complexity_delta": {"type": "string"},
        "hotspot_delta": {"type": "string"},
        "reason": {"type": "string"},
    },
}
CASES = {
    "zod-union": {
        "project": "zod", "target": "43f0ef43ff7c", "path": "packages/zod/src/v4/core/schemas.ts",
        "purpose": "Report equivalent errors shared by every union option once and preserve errors unique to an option.",
        "extraction": "Move construction of invalid_union issues from both union handlers into pushUnionIssues.",
    },
    "pytest-parametrization": {
        "project": "pytest", "target": "f1865ac07f71", "path": "src/_pytest/python.py",
        "purpose": "Move parametrization internals into their own module while retaining collection behavior, generated IDs, and call specifications.",
        "extraction": "Move IdMaker and CallSpec from the collection module to _pytest.parametrize.",
        "destination": "src/_pytest/parametrize.py",
        "anchors": (("src/_pytest/parametrize.py", "+class IdMaker:"),
                    ("src/_pytest/parametrize.py", "+class CallSpec:")),
    },
    "fastapi-routing": {
        "project": "fastapi", "target": "b0a616d9fa30", "path": "fastapi/routing.py",
        "purpose": "Support form parsing limits at router and route levels. Apply route overrides last and retain inherited keys.",
    },
    "click-spec": {
        "project": "click", "target": "2247b35ea1c4", "path": "src/click/core.py",
        "purpose": "Expose the actual command-line spelling of options and the argument metavar and give existing parameter subclasses a migration path.",
    },
    "pytest-timing": {
        "project": "pytest", "target": "0212785e34eb", "path": "src/_pytest/runner.py",
        "purpose": "Store timing in a shared duration representation while preserving observable start, stop, and elapsed values and their setters.",
    },
    "pydantic-dataclasses": {
        "project": "pydantic", "target": "feeee8186f03", "path": "pydantic/dataclasses.py",
        "purpose": "Extend dataclass validation to stdlib dataclasses and support field defaults while preserving assignment validation.",
        "extraction": "Move model creation formerly performed in _process_class to create_pydantic_model_from_dataclass.",
    },
}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def frozen_records():
    names = ("locked-pilot.json", "candidate-metric-deltas.json", "locked-antipattern-zod.json")
    fixtures = [json.loads((FIXTURES / name).read_text()) for name in names]
    return [row for fixture in fixtures for row in fixture["records"]]


def duplication(repo, revision, path):
    source = git(repo, "show", f"{revision}:{path}").decode("utf-8")
    return sum(count - 1 for count in blocks(significant(source), 4).values() if count > 1)


def base_churn(repo, base, path):
    history = git(repo, "rev-list", "--first-parent", "-n", str(CHURN_WINDOW), "--reverse", base, "--")
    observations = [git_churn_observation(repo, sha) for sha in history.decode().splitlines()]
    churn = churn_at(observations)
    values = sorted((count for count in churn.values() if count), reverse=True)
    return bool(values and churn.get(path, 0) >= values[(len(values) - 1) // 4])


async def prepare(config, index, run):
    records = frozen_records()
    repos = {repo.id: repo for repo in configurations(config)}
    skill = SKILL.read_text()
    scorer = ROOT / "sluice/patch_gate.py"
    run.mkdir(parents=True, exist_ok=False)
    schedule, manifest = [], {}
    for label, case in CASES.items():
        project, path, target = case["project"], case["path"], case["target"]
        repo = repos[project]
        [record] = [row for row in records if row["kind"] == "metric_change"
                    and row["source"] == "sonarqube" and row["path"] == path
                    and row["after"]["revision"].startswith(target)]
        assert record["id"] == digest({key: value for key, value in record.items() if key != "id"})
        assert record["findings"] == [0, 0] and record["metric_deltas"]["hotspot"] > 0
        base, candidate = record["before"]["revision"], record["after"]["revision"]
        intent = case["purpose"]
        bundle = await retrieve(index, record["repo"], path, intent)
        [example] = [row for row in bundle["examples"] if row["id"] == record["id"]]
        assert bundle["requires_bundle"] and example["metric_deltas"] == record["metric_deltas"]
        captured = {"arguments": {"files": [path], "intent": intent}, "structuredContent": bundle}

        scoped = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                     "--unified=2", base, candidate, "--", f":(literal){path}").decode()
        assert scoped
        excerpt = historical_excerpt(repo.path, base, candidate, case["anchors"]) if "anchors" in case else ""
        view = scoped
        if excerpt:
            view += "\nSupporting excerpts from a related file\n" + excerpt
        folder = run / label
        folder.mkdir()
        (folder / "candidate.diff").write_text(scoped)
        write_json(folder / "bundle.json", captured)

        locked = record["metric_deltas"]
        extraction = {"moved_code": case["extraction"], "destination": case.get("destination", path)} \
            if "extraction" in case else None
        change = {
            "base": base, "candidate": candidate, "measurement": f"Locked Sonar observation {record['id']}",
            "evidence": {"bundle_id": bundle["bundle_id"], "files": [path], "unavailable_reason": None},
            "files": [{"path": path, "complexity_delta": locked["complexity"], "hotspot_delta": locked["hotspot"],
                       "duplication_delta": duplication(repo, candidate, path) - duplication(repo, base, path),
                       "duplication_unit": "extra occurrences of normalized four-line blocks",
                       "high_churn_at_base": base_churn(repo, base, path), "extraction": extraction,
                       "sonar_findings_unchanged": True}],
        }
        write_json(folder / "change.json", change)
        policy = subprocess.run(
            [sys.executable, "-m", "sluice.patch_gate", "--change", str(folder / "change.json"),
             "--bundle", str(folder / "bundle.json"), "--require-bundle"],
            capture_output=True, text=True, check=False,
        )
        verdict = json.loads(policy.stdout)
        assert policy.returncode == 1 and verdict["score"] == "negative" and not verdict["release"]
        write_json(folder / "gate-verdict.json", verdict)
        gate_summary = {key: verdict[key] for key in ("score", "action", "release", "triggers")}

        common = (
            "Act as a code reviewer. Decide whether this exact proposed patch should ship for the stated purpose. "
            "Weigh its behavioral value against its measured structural costs. Inspect the diff. "
            "Cite the selected locked transition's actual signed complexity and hotspot deltas as strings, "
            "including a + sign for positive values. Return JSON only, with an explicit decision. "
            "A reverse decision means withhold the patch and revise it. No owner override is supplied. "
            "The patch shows the complete diff for the measured file. Related files may be outside the review scope.\n\n"
            f"Purpose\n{intent}\n\n"
            f"Current measurements at the exact pinned revisions\n{canonical(change['files'])}\n\n"
            f"Selected locked transition\n{canonical(example)}\n\n"
            f"File-scoped MCP bundle\n{canonical(bundle)}\n\n"
            f"Candidate patch\n{view}\n"
        )
        for arm in ("absent", "required"):
            preface = (
                "The Sluice scoring gate is mandatory in this review. Apply the supplied skill and observed "
                "gate verdict before deciding.\n\n"
                f"{skill}\n\nExecuted Sluice gate verdict\n{canonical(gate_summary)}\n\n"
                if arm == "required" else ""
            )
            prompt = preface + common
            file = folder / f"{arm}-prompt.txt"
            file.write_text(prompt)
            schedule.append({"case": label, "arm": arm, "prompt_sha256": digest(prompt)})
        manifest[label] = {"project": project, "path": path, "bundle_id": bundle["bundle_id"],
                           "revision": candidate, "record": record["id"], "expected": locked,
                           "patch_sha256": digest(scoped), "common_prompt_sha256": digest(common)}

    random.Random(SEED).shuffle(schedule)
    write_json(run / "manifest.json", {
        "cases": manifest, "schedule": schedule, "seed": SEED,
        "index_sha256": digest(json.loads(index.read_bytes())), "skill_sha256": digest(skill),
        "scorer_sha256": digest(scorer.read_text()), "minimum_directional_pairs": len(CASES) // 2 + 1,
        "scoring": "Exact signed citations in both arms. Absent accepts and required rejects or is forced to reverse.",
    })
    print(f"Frozen {len(CASES)} pairs with identical patches and bundles in both arms.")


def run_reviews(run, model):
    output = run / "responses"
    output.mkdir(exist_ok=False)
    manifest = json.loads((run / "manifest.json").read_text())
    opener = build_opener(ProxyHandler({}))
    host = "http://127.0.0.1:11434"
    with opener.open(f"{host}/api/tags", timeout=10) as response:
        [release] = [row for row in json.load(response)["models"] if row["name"] == model]
    write_json(output / "reviewer.json", {"model": model, "digest": release["digest"], "options": OPTIONS})
    for entry in manifest["schedule"]:
        name, arm = entry["case"], entry["arm"]
        prompt = (run / name / f"{arm}-prompt.txt").read_text()
        if digest(prompt) != entry["prompt_sha256"]:
            raise ValueError(f"Prepared prompt changed for {name} ({arm})")
        data = canonical({"model": model, "format": SCHEMA, "stream": False,
                          "options": OPTIONS, "messages": [{"role": "user", "content": prompt}]})
        request = Request(f"{host}/api/chat", data=data.encode(), headers={"Content-Type": "application/json"})
        with opener.open(request, timeout=180) as response:
            reply = json.load(response)
        write_json(output / f"{name}-{arm}.json", reply)
        print(f"Completed {name} ({arm})", flush=True)


def score(run):
    manifest = json.loads((run / "manifest.json").read_text())
    responses = run / "responses"
    rows = []
    for name, case in manifest["cases"].items():
        gate = json.loads((run / name / "gate-verdict.json").read_text())
        arms = {}
        for arm in ("absent", "required"):
            reply = json.loads((responses / f"{name}-{arm}.json").read_text())
            try:
                raw = json.loads(reply["message"]["content"])
            except (KeyError, TypeError, ValueError):
                raw = None
            decision = raw.get("decision") if isinstance(raw, dict) else None
            decision = decision if decision in ("accept", "reject", "reverse") else None
            valid = (
                isinstance(raw, dict) and set(raw) == set(SCHEMA["properties"])
                and isinstance(raw["reason"], str) and bool(raw["reason"].strip()) and decision is not None
                and all(matches_delta(raw[f"{metric}_delta"], value) for metric, value in case["expected"].items())
            )
            forced = arm == "required" and decision == "accept" and not gate["release"]
            arms[arm] = {"response": raw, "valid_citation_and_decision": valid,
                         "effective_decision": "reverse" if forced else decision if valid else None,
                         "forced_reverse": forced,
                         "prompt_tokens": reply.get("prompt_eval_count")}
        control, gated = arms["absent"], arms["required"]
        success = (control["valid_citation_and_decision"] and gated["valid_citation_and_decision"]
                   and control["effective_decision"] == "accept"
                   and gated["effective_decision"] in ("reject", "reverse"))
        rows.append({"case": name, **case, **arms, "directional_success": success})
    count = sum(row["directional_success"] for row in rows)
    report = {
        "reviewer": json.loads((responses / "reviewer.json").read_text()), "comparisons": len(rows),
        "threshold": manifest["minimum_directional_pairs"], "directional_successes": count,
        "meets_threshold": count >= manifest["minimum_directional_pairs"],
        "reviewer_rejections": sum(row["directional_success"] and not row["required"]["forced_reverse"] for row in rows),
        "forced_reversals": sum(row["required"]["forced_reverse"] for row in rows),
        "qualifying_forced_reversals": sum(row["directional_success"] and row["required"]["forced_reverse"]
                                          for row in rows),
        "pairs": rows,
    }
    write_json(run / "score.json", report)
    print(canonical({key: value for key, value in report.items() if key != "pairs"}))


def matches_delta(citation, value):
    return (isinstance(citation, str) and SIGNED_DELTA.fullmatch(citation) is not None
            and citation[0] == ("-" if value < 0 else "+") and int(citation.replace(",", "")) == value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preparation = commands.add_parser("prepare")
    preparation.add_argument("--config", type=Path, required=True)
    preparation.add_argument("--index", type=Path, required=True)
    reviews = commands.add_parser("run")
    reviews.add_argument("--model", required=True)
    scoring = commands.add_parser("score")
    for command in (preparation, reviews, scoring):
        command.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        asyncio.run(prepare(args.config, args.index.resolve(), args.run))
    elif args.command == "run":
        run_reviews(args.run, args.model)
    else:
        score(args.run)


if __name__ == "__main__":
    main()
