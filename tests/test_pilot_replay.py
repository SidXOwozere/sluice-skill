"""Replay actual frozen pilot records through the index and MCP boundary."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sluice.retrieval import SEARCH_BYTES, build_index, size
from sluice.store import append, canonical, database, digest

FIXTURE = Path(__file__).with_name("fixtures") / "locked-pilot.json"


class PilotReplayTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.index = Path(temporary.name) / "index.json"
        self.fixture = json.loads(FIXTURE.read_text())
        self.cases = {row["case"]: row for row in self.fixture["cases"]}
        for row in self.fixture["records"]:
            self.assertEqual(row["id"], digest({key: val for key, val in row.items() if key != "id"}))
        store = self.index.with_suffix(".sqlite")
        with database(store, writer=True) as connection:
            append(connection, self.fixture["records"])
            for repo, row in self.fixture["bindings"].items():
                connection.execute("INSERT INTO progress VALUES(?,?,?,?,?,?)",
                                   (repo, "", row["tip"], "", "{}", canonical(row["paths"])))
        build_index(store, self.index)

    async def query(self, repo, files, intent, extra_repos=()):
        args = ["-m", "sluice", "serve", "--index", str(self.index), "--repo", repo]
        for extra in extra_repos:
            args.extend(["--allow-repo", extra])
        params = StdioServerParameters(command=sys.executable, args=args, cwd=Path.cwd())
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                plan = await session.call_tool("retrieve_similar_follies", {
                    "files": files, "intent": intent, "include_observed_repairs": True,
                })
                local = await session.call_tool("local_hotspots", {"files": files})
                self.assertFalse(plan.isError, plan.content)
                self.assertFalse(local.isError, local.content)
                return plan.structuredContent, local.structuredContent

    def test_three_real_risk_cases_keep_both_deltas_and_require_attachment(self):
        expected = {
            "requests": {"complexity": -1, "hotspot": 190},
            "fastapi": {"complexity": 2, "hotspot": 18544},
            "pytest": {"complexity": 6, "hotspot": 5225},
        }
        for name, deltas in expected.items():
            with self.subTest(case=name):
                case = self.cases[name]
                plan, local = asyncio.run(self.query(
                    case["repo"], [case["path"]], "Review the historical complexity and hotspot changes."
                ))
                [result] = [row for row in plan["examples"] if row["id"] == case["record"]]
                self.assertEqual(result["metric_deltas"], deltas)
                self.assertTrue(plan["requires_bundle"])
                self.assertTrue(local["requires_bundle"])
                self.assertRegex(plan["bundle_id"], r"^[0-9a-f]{64}$")
                self.assertEqual(local["hotspots"][0]["metric_deltas"], deltas)
                if name == "requests":
                    self.assertEqual(result["evidence"], "linked_metric_pair")
                    self.assertEqual(result["regression_deltas"], {"complexity": 1, "hotspot": 125})
                else:
                    self.assertEqual(result["evidence"], "scanner_clean_increase")
                    self.assertEqual(result["findings"], [0, 0])

    def test_multi_file_cli_query_returns_three_distinct_relevant_changes(self):
        cli_cases = [self.cases[name] for name in ("click-flags", "click-shell", "click-pager")]
        plan, _ = asyncio.run(self.query(
            "click", [case["path"] for case in cli_cases],
            "Simplify branching in option flag handling, shell completion, and pager commands.",
            ["sonar-history-click"],
        ))
        self.assertEqual({row["id"] for row in plan["examples"]}, {case["record"] for case in cli_cases})
        self.assertLessEqual(size(plan), SEARCH_BYTES)

    def test_flag_query_does_not_pad_with_a_pager_match(self):
        plan, _ = asyncio.run(self.query(
            "uncatalogued-cli", ["src/command_flags.ts"],
            "Simplify CLI option flag branching while preserving parsing behavior.",
            ["click", "sonar-history-click"],
        ))
        self.assertEqual({r["id"] for r in plan["examples"]}, {self.cases["click-flags"]["record"]})
