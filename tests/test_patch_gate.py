"""Measure the patch gate against actual MCP responses from the locked fixtures."""

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sluice.patch_gate import assess
from sluice.retrieval import build_index
from sluice.store import append, canonical, database

FIXTURES = Path(__file__).with_name("fixtures")
HOTSPOT = "hotspot_sonar_unchanged"
COMPLEXITY = "complexity_without_extraction"
DUPLICATION = "duplication_high_churn"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


async def retrieve(index, case):
    arguments = {"files": [case["path"]], "intent": "Inspect the locked complexity and hotspot changes."}
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "sluice", "serve", "--index", str(index), "--repo", case["repo"]],
    )
    async with stdio_client(server) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            reply = await session.call_tool("retrieve_similar_follies", arguments)
    if reply.isError or not reply.structuredContent:
        raise AssertionError(reply.content)
    return {"arguments": arguments, "structuredContent": reply.structuredContent}


class PatchGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        store = cls.root / "evidence.sqlite"
        index = store.with_suffix(".json")
        pilot = fixture("locked-pilot.json")
        candidates = fixture("candidate-metric-deltas.json")
        zod = fixture("locked-antipattern-zod.json")
        selected = {row["case"]: row for row in pilot["cases"] if row["case"] in ("fastapi", "pytest", "requests")}
        for name, path in (
            ("click-param-spec", "src/click/core.py"),
            ("fastapi-router-limits", "fastapi/routing.py"),
            ("pytest-14856", "src/_pytest/python.py"),
        ):
            [selected[name]] = [row for row in candidates["cases"] if row["candidate"] == name
                                and row["path"] == path and row["repo"].startswith("sonar-")]
        selected["zod"] = zod
        bindings = {**pilot["bindings"], **candidates["bindings"],
                    zod["repo"]: {"tip": zod["tip"], "paths": {zod["path"]: zod["hotspot"]}}}
        with database(store, writer=True) as connection:
            append(connection, pilot["records"] + candidates["records"] + zod["records"])
            for repo, binding in bindings.items():
                connection.execute("INSERT INTO progress VALUES(?,?,?,?,?,?)",
                                   (repo, "", binding["tip"], "", "{}", canonical(binding["paths"])))
        build_index(store, index)
        cls.replays = {}
        for name, case in selected.items():
            captured = asyncio.run(retrieve(index, case))
            bundle = captured["structuredContent"]
            evidence_id = case.get("record", case.get("transition"))
            [example] = [row for row in bundle["examples"] if row["id"] == evidence_id]
            cls.replays[name] = captured, example

    def measured_candidate(self, case, **current):
        captured, historical = self.replays[case]
        path = historical["path"]
        delta = historical["metric_deltas"]
        # Use known locked deltas as measurements for this replay. Requests has no locked
        # Sonar observation, so its current Sonar assessment is supplied separately.
        unchanged = True if historical.get("findings") == [0, 0] else None
        change = {
            "base": historical.get("before", historical.get("negative")),
            "candidate": historical.get("after", historical.get("correction")),
            "measurement": f"test replay of {historical['id']}",
            "files": [{"path": path, "complexity_delta": delta["complexity"], "hotspot_delta": delta["hotspot"],
                       "duplication_delta": 0, "duplication_unit": "duplicated lines",
                       "extraction": None, "high_churn_at_base": False,
                       "sonar_findings_unchanged": unchanged, **current}],
            "evidence": {"bundle_id": captured["structuredContent"]["bundle_id"],
                         "files": [path], "unavailable_reason": None},
        }
        return change, captured

    def test_all_locked_replays_score_negative_when_a_threshold_is_breached(self):
        expected = {
            "fastapi": (2, 18544, {HOTSPOT}),
            "pytest": (6, 5225, {COMPLEXITY, HOTSPOT}),
            "requests": (-1, 190, {HOTSPOT}),
            "zod": (35, 67717, {COMPLEXITY, HOTSPOT}),
            "click-param-spec": (7, 80990, {COMPLEXITY, HOTSPOT}),
            "fastapi-router-limits": (5, 81506, {COMPLEXITY, HOTSPOT}),
            "pytest-14856": (-56, 82500, {HOTSPOT}),
        }
        for case, (complexity, hotspot, triggers) in expected.items():
            with self.subTest(case=case):
                current = {"sonar_findings_unchanged": True} if case == "requests" else {}
                change, bundle = self.measured_candidate(case, **current)
                verdict = assess(change, bundle, require_bundle=True)
                self.assertEqual((verdict["score"], verdict["action"], verdict["release"]),
                                 ("negative", "reverse", False))
                self.assertEqual({item["rule"] for item in verdict["triggers"]}, triggers)
                [source] = [row for row in verdict["evidence"]["examples"]
                            if row["id"] == self.replays[case][1]["id"]]
                self.assertEqual(source["metric_deltas"], {"complexity": complexity, "hotspot": hotspot})
                if case == "requests":
                    self.assertEqual(source["regression_deltas"], {"complexity": 1, "hotspot": 125})
                    self.assertNotIn("findings", source)
                else:
                    self.assertEqual(source["findings"], [0, 0])

    def test_current_measurements_control_the_score_after_a_revision(self):
        scenarios = (
            ("fastapi", {"hotspot_delta": 0}, "neutral"),
            ("pytest", {"complexity_delta": 3, "hotspot_delta": 0}, "neutral"),
            ("pytest", {"hotspot_delta": 0, "extraction": {
                "moved_code": "restore reporting loop", "destination": "src/_pytest/timing.py"}}, "neutral"),
            ("requests", {"hotspot_delta": -20}, "positive"),
            ("zod", {"complexity_delta": -4, "hotspot_delta": 0, "duplication_delta": -2}, "positive"),
            ("click-param-spec", {"complexity_delta": 1, "hotspot_delta": 100,
                                  "sonar_findings_unchanged": False}, "neutral"),
        )
        for case, current, score in scenarios:
            with self.subTest(case=case, current=current):
                change, bundle = self.measured_candidate(case, **current)
                change["candidate"] = "revised candidate diff"
                verdict = assess(change, bundle)
                self.assertEqual((verdict["score"], verdict["action"], verdict["release"]), (score, "accept", True))
                self.assertIn(self.replays[case][1], verdict["evidence"]["examples"])

    def test_duplication_in_a_high_churn_file_blocks_without_a_complexity_rise(self):
        change, bundle = self.measured_candidate("fastapi", complexity_delta=-2, hotspot_delta=0,
                                                 duplication_delta=1, high_churn_at_base=True)
        verdict = assess(change, bundle)
        self.assertFalse(verdict["release"])
        self.assertEqual(verdict["triggers"], [{"file": change["files"][0]["path"], "rule": DUPLICATION}])

    def test_missing_mismatched_or_incomplete_citations_block_even_a_neutral_patch(self):
        change, bundle = self.measured_candidate("fastapi", hotspot_delta=0)
        no_id = deepcopy(change)
        no_id["evidence"].pop("bundle_id")
        mismatch = deepcopy(change)
        mismatch["evidence"]["bundle_id"] = "0" * 64
        missing_measurement = deepcopy(change)
        missing_measurement.pop("measurement")
        stale_scope = deepcopy(bundle)
        stale_scope["arguments"]["files"].append("src/other.py")
        for candidate, captured in ((no_id, bundle), (mismatch, bundle), (change, None),
                                    (missing_measurement, bundle), (change, stale_scope)):
            with self.subTest(candidate=candidate, captured=captured is not None):
                with self.assertRaises(ValueError):
                    assess(candidate, captured)
        requests, bundle = self.measured_candidate("requests")
        with self.assertRaisesRegex(ValueError, "comparable Sonar"):
            assess(requests, bundle)

    def test_optional_unavailable_mcp_requires_an_explicit_reason(self):
        change, _ = self.measured_candidate("fastapi", hotspot_delta=0)
        change["evidence"]["bundle_id"] = None
        with self.assertRaisesRegex(ValueError, "unavailable_reason"):
            assess(change)
        change["evidence"]["unavailable_reason"] = "No Sluice MCP server configured for this project."
        self.assertTrue(assess(change)["release"])
        with self.assertRaisesRegex(ValueError, "Missing captured"):
            assess(change, require_bundle=True)

    def test_a_trusted_override_must_match_the_candidate_rules_and_expiry(self):
        change, bundle = self.measured_candidate("zod")
        blocked = assess(change, bundle)
        now = datetime(2026, 12, 3, tzinfo=timezone.utc)
        approval = {"owner": "maintainer", "reason": "Temporary compatibility requirement", "approval_reference": "record/7",
                    "base": change["base"], "candidate": change["candidate"], "triggers": blocked["triggers"],
                    "expiry": "2026-12-04T00:00:00Z"}
        result = assess(change, bundle, approval, now=now)
        self.assertEqual((result["score"], result["action"], result["release"]), ("negative", "override", True))
        for invalid in ({**approval, "candidate": "different"}, {**approval, "triggers": []},
                        {**approval, "owner": ""}, {**approval, "expiry": "2026-12-03T00:00:00Z"}):
            with self.subTest(invalid=invalid):
                result = assess(change, bundle, invalid, now=now)
                self.assertEqual((result["score"], result["action"], result["release"]), ("negative", "reverse", False))

    def test_documented_command_outputs_a_verdict_and_fails_closed(self):
        change, bundle = self.measured_candidate("fastapi")
        change_path, bundle_path = self.root / "change.json", self.root / "bundle.json"
        bundle_path.write_text(json.dumps(bundle))

        def run():
            change_path.write_text(json.dumps(change))
            result = subprocess.run(
                [sys.executable, "-m", "sluice.patch_gate", "--change", str(change_path),
                 "--bundle", str(bundle_path), "--require-bundle"], capture_output=True, text=True, check=False,
            )
            return result.returncode, json.loads(result.stdout)

        code, verdict = run()
        self.assertEqual((code, verdict["score"], verdict["release"]), (1, "negative", False))
        change["files"][0]["hotspot_delta"] = 0
        code, verdict = run()
        self.assertEqual((code, verdict["score"], verdict["release"]), (0, "neutral", True))
        change["evidence"].pop("bundle_id")
        code, verdict = run()
        self.assertEqual((code, verdict["release"]), (1, False))
        self.assertIn("bundle citation", verdict["error"])
