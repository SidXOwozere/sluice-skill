"""Replay the newly nominated scanner deltas through the real MCP planning tool."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sluice.retrieval import build_index
from sluice.store import append, canonical, database, digest

FIXTURE = Path(__file__).with_name("fixtures") / "candidate-metric-deltas.json"


class CandidateMetricReplayTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.index = root / "index.json"
        fixture = json.loads(FIXTURE.read_text())
        self.cases = fixture["cases"]
        self.records = {row["id"]: row for row in fixture["records"]}
        self.assertTrue(self.cases)
        for row in fixture["records"]:
            self.assertEqual(row["id"], digest({key: value for key, value in row.items() if key != "id"}))
        store = root / "evidence.sqlite"
        with database(store, writer=True) as connection:
            append(connection, fixture["records"])
            for repo, scope in fixture["bindings"].items():
                connection.execute("INSERT INTO progress VALUES(?,?,?,?,?,?)",
                                   (repo, "", scope["tip"], "", "{}", canonical(scope["paths"])))
        build_index(store, self.index)

    async def check_bundle(self, repo, cases):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sluice", "serve", "--index", str(self.index), "--repo", repo],
            cwd=Path.cwd(),
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                for case in cases:
                    with self.subTest(candidate=case["candidate"], scope=repo, path=case["path"]):
                        transition = self.records[case["transition"]]
                        self.assertEqual(transition["after"]["revision"], case["revision"])
                        self.assertEqual(transition["metric_deltas"], case["expected"])
                        self.assertTrue(any(case["expected"].values()))
                        response = await session.call_tool("retrieve_similar_follies", {
                            "files": [case["path"]], "intent": "Check historical complexity and hotspot deltas.",
                        })
                        self.assertFalse(response.isError, response.content)
                        bundle = response.structuredContent
                        self.assertTrue(bundle["requires_bundle"])
                        self.assertRegex(bundle["bundle_id"], r"^[0-9a-f]{64}$")
                        [hotspot] = [row for row in bundle["hotspots"] if row["path"] == case["path"]]
                        self.assertEqual(hotspot["metric_revision"], case["revision"])
                        self.assertEqual(hotspot["metric_deltas"], case["expected"])
                        if case["verify_clean_rise"]:
                            [example] = [row for row in bundle["examples"]
                                         if row["id"] == case["transition"]]
                            self.assertEqual(example["findings"], [0, 0])
                            self.assertEqual(example["metric_deltas"], case["expected"])

    def test_retained_scanner_deltas_are_in_planning_bundles(self):
        by_repo = {}
        for case in self.cases:
            by_repo.setdefault(case["repo"], []).append(case)
        for repo, cases in by_repo.items():
            asyncio.run(self.check_bundle(repo, cases))
