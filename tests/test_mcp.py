import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sluice.retrieval import EvidenceView, SEARCH_BYTES, size

from test_pipeline import PilotFixture, cli


class MCPTest(PilotFixture):
    def test_read_only_tools_scope_results_and_keep_same_bundle(self):
        self.history()
        self.collect()
        self.config.write_text(self.config.read_text() + self.config.read_text().split("repos:\n")[1]
                               .replace("id: demo", "id: private"))
        self.collect()
        index = self.root / "index.json"
        build = cli("index", "--db", self.db, "--index", index)
        self.assertEqual(build.returncode, 0, build.stderr)
        first_stat = index.stat().st_mtime_ns
        self.assertFalse(json.loads(cli("index", "--db", self.db, "--index", index).stdout)["written"])
        self.assertEqual(index.stat().st_mtime_ns, first_stat)

        async def check():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "sluice", "serve", "--index", str(index), "--repo", "demo"],
                env={"PYTHONPATH": os.environ.get("PYTHONPATH", "")},
                cwd=Path.cwd(),
            )
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools},
                                     {"retrieve_similar_follies", "local_hotspots"})
                    query = {"files": ["checkout.py"], "intent": "simplify cognitive complexity"}
                    first = await session.call_tool("retrieve_similar_follies", query)
                    self.assertFalse(first.isError, first.content)
                    self.assertEqual(len(first.structuredContent["examples"]), 1)
                    self.assertEqual(first.structuredContent["examples"][0]["repo"], "demo")
                    self.assertNotIn("private", str(first.structuredContent))
                    self.assertTrue(first.structuredContent["hotspots"])
                    again = await session.call_tool("retrieve_similar_follies", query)
                    self.assertEqual(first.structuredContent, again.structuredContent)
                    local = await session.call_tool("local_hotspots", {"files": ["checkout.py"]})
                    self.assertEqual(local.structuredContent["hotspots"][0]["path"], "checkout.py")
                    self.assertLessEqual(len(first.model_dump_json().encode())
                                         + len(local.model_dump_json().encode()), 2500)
                    invalid = await session.call_tool("local_hotspots", {"files": ["../checkout.py"]})
                    self.assertTrue(invalid.isError)
                    empty = await session.call_tool("retrieve_similar_follies",
                                                    {"files": [], "intent": "unrelated topic"})
                    self.assertEqual(empty.structuredContent["examples"], [])
                    self.assertEqual(empty.structuredContent["status"], "no_evidence")

        asyncio.run(check())

    def test_budget_can_return_three_relevant_examples_from_a_rich_corpus(self):
        index = self.root / "rich-index.json"
        pairs = []
        for number in range(6):
            pairs.append({
                "id": f"{number:064x}", "path": f"src/module{number}.py",
                "rule": "python:S3776", "negative": "a" * 40, "correction": "b" * 40,
                "delta": [7, -7], "vector": ["branching", "cognitive", "complexity", "python"],
            })
        index.write_text(json.dumps({"version": 1, "repos": {"demo": {
            "tip": "a" * 40, "pairs": pairs, "hotspots": {
                "checkout.py": {"path": "checkout.py", "source": "scanner", "score": 20}
            }
        }}}))
        result = EvidenceView(index, "demo", []).retrieve(["checkout.py"], "cognitive complexity")
        self.assertGreaterEqual(len(result["examples"]), 3)
        self.assertLessEqual(size(result), SEARCH_BYTES)

    def test_cross_repo_neighbors_rank_shared_task_and_rule_above_rule_alone(self):
        index = self.root / "neighbor-index.json"
        rows = []
        for number, path in enumerate(["orm/schema.py", "routing/host_parser.py"]):
            rows.append({"id": f"{number:064x}", "path": path, "rule": "lizard:CCN15",
                         "negative": "a" * 40, "correction": "b" * 40, "delta": [5, -5],
                         "vector": ["python", "complexity", "branching", "routing"],
                         "topic_vector": path.replace("/", ".").replace("_", ".").split("."),
                         "issue_vector": ["cyclomatic", "branching", "complexity"]})
        index.write_text(json.dumps({"version": 1, "repos": {"demo": {
            "tip": "a" * 40, "pairs": rows, "hotspots": {}
        }}}))
        view = EvidenceView(index, "fresh-project", ["demo"])
        result = view.retrieve(["src/router.ts"], "reduce branching in URL host parsing")
        self.assertEqual(result["examples"][0]["path"], "routing/host_parser.py")
        self.assertEqual(result["examples"][0]["match"], "issue_and_task")
        self.assertIsNone(view.local_hotspots(["src/router.ts"])["tip"])

    def test_clean_sonar_increase_is_returned_and_triggers_attachment(self):
        self.commit(False, "a = 1\n")
        revision = self.commit(False, "a = 2\n")
        for file in self.exports.glob("*.json"):
            data = json.loads(file.read_text())
            data.update(scanner="sonarqube")
            data["files"]["checkout.py"]["complexity"] = 13 if data["revision"] == revision else 8
            file.write_text(json.dumps(data))
        self.collect()
        index = self.root / "metric-index.json"
        self.assertEqual(cli("index", "--db", self.db, "--index", index).returncode, 0)
        view = EvidenceView(index, "demo", [])
        result = view.retrieve(["checkout.py"], "simplify branching")
        self.assertTrue(result["requires_bundle"])
        example = result["examples"][0]
        self.assertEqual(example["metric_deltas"]["complexity"], 5)
        self.assertGreater(example["metric_deltas"]["hotspot"], 0)
        self.assertEqual(example["findings"], [0, 0])
        self.assertEqual(example["evidence"], "scanner_clean_increase")
        local = view.local_hotspots(["checkout.py"])
        self.assertTrue(local["requires_bundle"])
        self.assertEqual(local["hotspots"][0]["metric_deltas"], example["metric_deltas"])
        self.assertNotEqual(local["bundle_id"], view.local_hotspots(["other.py"])["bundle_id"])

    def test_locked_changed_symbols_make_generic_path_discoverable(self):
        self.commit(True, "def resolve():\n    return 1\n")
        self.commit(False, "def infer_option_flags():\n    return 2\n")
        self.commit(False, "def infer_option_flags():\n    return 3\n")
        for file in self.exports.glob("*.json"):
            file.write_text(file.read_text().replace("python:S3776", "lizard:CCN15"))
        self.collect()
        index = self.root / "symbols.json"
        self.assertEqual(cli("index", "--db", self.db, "--index", index).returncode, 0)
        result = EvidenceView(index, "new-project", ["demo"]).retrieve(
            ["src/command.ts"], "simplify option flags branching", include_observed_repairs=True)
        self.assertEqual(result["examples"][0]["path"], "checkout.py")
        self.assertEqual(result["examples"][0]["match"], "issue_and_task")

    def test_attachment_covers_risky_paths_even_when_details_are_trimmed(self):
        path = "src/" + "folder/" * 64 + "long.py"
        index = self.root / "truncated.json"
        index.write_text(json.dumps({"version": 3, "repos": {"demo": {
            "tip": "a" * 40, "pairs": [], "hotspots": {
                path: {"path": path, "id": "b" * 64, "score": 31,
                       "source": "scanner", "revision": "a" * 40}
            }
        }}}))
        view = EvidenceView(index, "demo", [])
        local = view.local_hotspots([path])
        self.assertEqual(local["hotspots"], [])
        self.assertTrue(local["truncated"])
        self.assertTrue(local["requires_bundle"])
        self.assertFalse(view.local_hotspots(["other.py"])["requires_bundle"])

    def test_attachment_covers_a_path_with_only_a_historical_hotspot(self):
        self.commit(False, "flag = 1\n")
        (self.repo / "checkout.py").unlink()
        self.git("add", "-A")
        self.git("commit", "-qm", "Remove source")
        self.collect()
        index = self.root / "historical-risk.json"
        self.assertEqual(cli("index", "--db", self.db, "--index", index).returncode, 0)
        view = EvidenceView(index, "demo", [])
        self.assertTrue(view.retrieve(["checkout.py"], "restore checkout")["requires_bundle"])
