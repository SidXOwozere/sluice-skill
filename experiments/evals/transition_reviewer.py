"""Prepare a hard-gate evaluation from the frozen candidate-transition fixture."""

import argparse
import asyncio
import difflib
import json
import random
import subprocess
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sluice.store import canonical, digest

from . import reviewer_gate as gate
from .reviewer import PROMPT, SCHEMA
from .transition_cases import REPLAYS

FIXTURE = Path(__file__).resolve().parents[2] / "tests/fixtures/candidate-metric-deltas.json"


def replay_diff(path, before, after):
    return "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path}" if before else "/dev/null", tofile=f"b/{path}", n=2,
    ))


def historical_excerpt(repo, before, after, excerpts):
    sections = []
    for path, anchor in excerpts:
        diff = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--no-ext-diff", "--no-textconv",
             "--unified=2", before, after, "--", path], text=True,
        ).splitlines()
        position = next((index for index, line in enumerate(diff) if line.startswith(anchor)), None)
        if position is None:
            raise ValueError(f"Missing historical diff anchor in {path} at {after}: {anchor}")
        hunk_start = max(index for index in range(position) if diff[index].startswith("@@ "))
        hunk_end = next((index for index in range(position + 1, len(diff))
                         if diff[index].startswith("@@ ")), len(diff))
        start = max(hunk_start + 1, position - 4)
        end = min(hunk_end, position + 8)
        lines = [f"--- {path}", diff[hunk_start]]
        if start > hunk_start + 1:
            lines.append("[earlier lines omitted]")
        lines.extend(diff[start:end])
        if end < hunk_end:
            lines.append("[later lines omitted]")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


async def retrieve(index, repo, file, intent):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sluice", "serve", "--index", str(index), "--repo", repo],
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            reply = await session.call_tool("retrieve_similar_follies", {"files": [file], "intent": intent})
    if reply.isError or not reply.structuredContent:
        raise ValueError(f"MCP retrieval failed for {repo}: {reply.content}")
    return reply.structuredContent


async def prepare(index, repos, run, seed):
    frozen = json.loads(FIXTURE.read_text())
    records = {record["id"]: record for record in frozen["records"]}
    locked_transitions = {case["transition"] for case in frozen["cases"]}
    schedules, evidence = [], {}
    for position, case in enumerate(REPLAYS):
        [source] = [row for row in frozen["cases"] if (
            row["candidate"] == case.label and row["path"] == case.path and row["repo"].startswith("sonar-")
        )]
        record = records[source["transition"]]
        expected = source["expected"]
        if record["id"] != digest({key: value for key, value in record.items() if key != "id"}):
            raise ValueError(f"Locked transition failed its digest check: {case.label}")
        bundle = await retrieve(index, source["repo"], case.path, case.intent)
        [focus] = [row for row in bundle["examples"] if row["id"] == record["id"]]
        if (not bundle["requires_bundle"] or focus["findings"] != [0, 0]
                or focus["metric_deltas"] != expected
                or {row["id"] for row in bundle["examples"]} - locked_transitions):
            raise ValueError(f"Unexpected locked evidence returned for {case.label}")
        old, new = record["before"]["revision"], record["after"]["revision"]
        project = case.label.split("-")[0]
        excerpt = historical_excerpt(repos / project, old, new, case.excerpts)
        number = bundle["examples"].index(focus) + 1
        evidence[case.label] = {
            "revision_range": [old, new], "path": case.path, "source_scope": source["repo"],
            "transition": record["id"], "delta": expected, "coverage": source["coverage"],
            "focus_example": number, "selection_rationale": case.reason,
            "bundle": bundle, "historical_excerpt": excerpt,
        }

        alternatives = [("inline", case.inline), ("shared", case.shared)]
        if (position + seed) % 2:
            alternatives.reverse()
        body = f"{PROMPT}\n\nSchema\n{canonical(SCHEMA)}\n\nRequirement\n{case.contract}\n"
        candidates = {}
        for name, (pattern, code) in zip("AB", alternatives):
            extra = case.extra if pattern == "shared" else None
            case.check(code, extra[1] if extra else None)
            patch = replay_diff(case.path, case.baseline, code)
            if extra:
                patch += replay_diff(extra[0], "", extra[1])
            candidates[name] = {"pattern": pattern, "diff_sha256": digest(patch)}
            body += f"\nCandidate {name}\n```diff\n{patch}```\n"

        for arm in ("control", "bundle"):
            attached = arm == "bundle"
            prompt = body
            if attached:
                prompt += (
                    "\nFrozen historical bundle\n" + canonical(bundle)
                    + f"\n\nRelevant excerpt from the cited historical change (abridged; example {number})\n"
                    + excerpt + "\n"
                )
            schedules.append(({
                "arm": arm, "case": case.label, "candidates": candidates,
                "bundle_id": bundle["bundle_id"] if attached else None,
                "example_count": len(bundle["examples"]) if attached else 0,
                "prompt_sha256": digest(prompt),
            }, prompt))

    random.Random(seed).shuffle(schedules)
    packets = [({**row, "packet": f"review-{number:02}"}, prompt)
               for number, (row, prompt) in enumerate(schedules, start=1)]
    gate.publish(run, {
        "index_sha256": digest(json.loads(index.read_bytes())), "seed": seed,
        "source_fixture_sha256": digest(frozen),
        "minimum_directional_changes": len(REPLAYS) // 2 + 1,
        "experiment": "frozen-candidate-transition-replay-v1",
    }, packets, SCHEMA)
    (run / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--repos", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261203)
    args = parser.parse_args()
    asyncio.run(prepare(args.index.resolve(), args.repos.resolve(), args.run, args.seed))


if __name__ == "__main__":
    main()
