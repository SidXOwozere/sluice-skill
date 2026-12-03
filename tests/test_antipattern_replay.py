"""Keep the durable Zod zero-finding complexity rise visible in planning evidence."""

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

FIXTURE = Path(__file__).with_name("fixtures") / "locked-antipattern-zod.json"


class AntipatternReplayTest(unittest.TestCase):
    def test_zod_union_changes_keep_deltas_with_zero_sonar_findings(self):
        fixture = json.loads(FIXTURE.read_text())
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary) / "evidence.sqlite"
            index = store.with_suffix(".json")
            for record in fixture["records"]:
                self.assertEqual(record["id"], digest({k: v for k, v in record.items() if k != "id"}))
            with database(store, writer=True) as connection:
                append(connection, fixture["records"])
                connection.execute(
                    "INSERT INTO progress VALUES(?,?,?,?,?,?)",
                    (fixture["repo"], "", fixture["tip"], "", "{}", canonical({fixture["path"]: fixture["hotspot"]})),
                )
            build_index(store, index)
            bundle = asyncio.run(self.query(index, fixture["repo"], fixture["path"]))
        [example] = [row for row in bundle["examples"] if row["id"] == fixture["transition"]]
        self.assertEqual(example["findings"], [0, 0])
        self.assertEqual(example["metric_deltas"], {"complexity": 35, "hotspot": 67717})
        self.assertEqual(example["after"], fixture["tip"])
        self.assertTrue(bundle["requires_bundle"])
        self.assertRegex(bundle["bundle_id"], r"^[0-9a-f]{64}$")

    async def query(self, index, repo, path):
        args = ["-m", "sluice", "serve", "--index", str(index), "--repo", repo]
        server = StdioServerParameters(command=sys.executable, args=args, cwd=Path.cwd())
        async with stdio_client(server) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                result = await session.call_tool("retrieve_similar_follies", {
                    "files": [path], "intent": "Review the complexity of handling shared union validation issues.",
                })
                self.assertFalse(result.isError, result.content)
                return result.structuredContent
