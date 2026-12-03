import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def cli(*args, text=True):
    return subprocess.run(
        [sys.executable, "-m", "sluice", *map(str, args)],
        capture_output=True, text=text, timeout=15,
    )


class PilotFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.exports = self.root / "exports"
        self.exports.mkdir()
        self.config = self.root / "repos.yaml"
        self.config.write_text(
            "repos:\n  - id: demo\n    path: repo\n    ref: main\n"
            "    snapshots: exports\n    languages: {'.py': python}\n"
        )
        self.db = self.root / "evidence.db"

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, issue, code, *, snapshot=True, profile="profile-v1"):
        (self.repo / "checkout.py").write_text(code)
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture change")
        revision = self.git("rev-parse", "HEAD")
        if snapshot:
            (self.exports / f"{revision}.json").write_text(json.dumps({
                "schema": 1, "revision": revision, "analysis": revision,
                "scanner": "fixture", "profile": profile, "complete": True,
                "files": {"checkout.py": {"complexity": 9 if issue else 2,
                                         "issues": {"python:S3776": 1} if issue else {},
                                         "excluded_issues": []}},
            }))
        return revision

    def history(self):
        self.commit(False, "def checkout():\n    return 1\n")
        regression = self.commit(True, "def checkout():\n    if True:\n        return 2\n")
        repair = self.commit(False, "def checkout():\n    return 3\n")
        followup = self.commit(False, "def checkout():\n    return 4\n")
        return regression, repair, followup

    def collect(self, db=None):
        result = cli("collect", "--config", self.config, "--db", db or self.db)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def export(self, db=None):
        result = cli("export", "--db", db or self.db)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout


class PipelineTest(PilotFixture):
    def test_unchanged_cli_collect_export_verify_is_byte_identical(self):
        self.history()
        first = self.collect()
        self.assertGreater(first["inserted"], 0)
        export = cli("export", "--db", self.db, text=False)
        self.assertEqual(export.returncode, 0, export.stderr)
        first_export = self.root / "first.jsonl"
        first_export.write_bytes(export.stdout)
        initial = cli("verify", "--export", first_export)
        self.assertEqual(initial.returncode, 0, initial.stderr)
        manifest = json.loads(initial.stdout)
        self.assertEqual(manifest["records"], first["inserted"])

        replay = self.collect()
        self.assertEqual((replay["inserted"], replay["new_git_commits"]), (0, 0))
        repeated = cli("export", "--db", self.db, text=False)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(repeated.stdout, export.stdout)
        second_export = self.root / "second.jsonl"
        second_export.write_bytes(repeated.stdout)
        checked = cli("verify", "--export", second_export, "--sha256", manifest["sha256"])
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(json.loads(checked.stdout), manifest)

    def test_non_fast_forward_ref_is_rejected_without_changing_records(self):
        base = self.commit(False, "flag = 0\n")
        self.commit(True, "flag = 1\n")
        self.collect()
        before = self.export()
        self.git("switch", "-q", "-c", "diverged", base)
        self.commit(False, "flag = 2\n")
        self.config.write_text(self.config.read_text().replace("ref: main", "ref: diverged"))
        self.assert_rejected_collection_preserves_records(before)

    def test_incompatible_followup_policy_is_rejected_without_changing_records(self):
        self.history()
        self.collect()
        before = self.export()
        self.config.write_text(self.config.read_text() + "    followup: 2\n")
        self.assert_rejected_collection_preserves_records(before)

    def assert_rejected_collection_preserves_records(self, before):
        rejected = cli("collect", "--config", self.config, "--db", self.db)
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        report = json.loads(rejected.stdout)
        self.assertEqual((report["inserted"], report["new_git_commits"]), (0, 0))
        [failure] = report["failures"]
        self.assertEqual(failure["repo"], "demo")
        self.assertIn("Changed repository identity, policy or first-parent history", failure["error"])
        self.assertEqual(self.export(), before)

    def test_first_pass_has_traceable_pair_hotspot_and_coverage_gap(self):
        regression, repair, followup = self.history()
        gap = self.commit(False, "def checkout():\n    return 5\n", snapshot=False)
        report = self.collect()
        records = [json.loads(line) for line in self.export().splitlines()]
        [pair] = [record for record in records if record["kind"] == "pair"]
        self.assertEqual([pair["negative"]["revision"], pair["correction"]["revision"],
                          pair["followup"]["revision"]], [regression, repair, followup])
        self.assertEqual(pair["negative"]["complexity_delta"], 7)
        self.assertTrue(any(record["kind"] == "hotspot" and record["revision"] == gap
                            and record["source"] == "git" for record in records))
        self.assertIn(gap, report["repos"][0]["recent_coverage_gaps"])

    def test_incremental_and_cold_exports_match(self):
        self.history()
        self.collect()
        self.assertEqual(self.collect()["inserted"], 0)
        self.commit(False, "def checkout():\n    return 5\n")
        self.collect()
        fresh = self.root / "fresh.db"
        self.collect(fresh)
        self.assertEqual(self.export(), self.export(fresh))

    def test_writer_rejects_mutation(self):
        self.history()
        self.collect()
        with sqlite3.connect(self.db) as connection:
            with self.assertRaisesRegex(sqlite3.DatabaseError, "immutable"):
                connection.execute("UPDATE records SET payload = '{}'")
            with self.assertRaisesRegex(sqlite3.DatabaseError, "immutable"):
                connection.execute("DELETE FROM records")
            with self.assertRaisesRegex(sqlite3.DatabaseError, "immutable"):
                connection.execute("INSERT OR REPLACE INTO records SELECT * FROM records LIMIT 1")

    def test_profile_changes_prevent_a_false_pair(self):
        self.commit(False, "flag = 0\n")
        self.commit(True, "flag = 1\n")
        self.commit(False, "flag = 2\n", profile="new")
        self.commit(False, "flag = 3\n", profile="new")
        self.collect()
        self.assertFalse(any(json.loads(line)["kind"] == "pair"
                             for line in self.export().splitlines()))

    def test_reintroduced_signal_does_not_qualify_as_durable(self):
        self.commit(False, "flag = 0\n")
        self.commit(True, "flag = 1\n")
        self.commit(False, "flag = 2\n")
        self.commit(True, "flag = 3\n")
        self.collect()
        self.assertFalse(any(json.loads(line)["kind"] == "pair"
                             for line in self.export().splitlines()))

    def test_retry_after_database_error_and_late_capture_match_cold_replay(self):
        self.history()
        self.collect()
        previous = self.export()
        revision = self.commit(False, "flag = 9\n")
        capture = self.exports / f"{revision}.json"
        contents = capture.read_bytes()
        capture.unlink()
        with sqlite3.connect(self.db) as connection:
            connection.execute("CREATE TRIGGER fail_progress BEFORE UPDATE ON progress "
                               "BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END")
        self.assertNotEqual(cli("collect", "--db", self.db, "--config", self.config).returncode, 0)
        self.assertEqual(self.export(), previous)
        with sqlite3.connect(self.db) as connection:
            connection.execute("DROP TRIGGER fail_progress")
        self.assertEqual(self.collect()["new_git_commits"], 1)
        capture.write_bytes(contents)
        self.assertEqual(self.collect()["new_git_commits"], 0)
        fresh = self.root / "fresh.db"
        self.collect(fresh)
        self.assertEqual(self.export(), self.export(fresh))

    def test_suppression_marker_does_not_qualify_as_a_correction(self):
        self.commit(False, "flag = 0\n")
        self.commit(True, "flag = 1\n")
        self.commit(False, "flag = 2  # NOSONAR\n")
        self.commit(False, "flag = 3  # NOSONAR\n")
        self.collect()
        self.assertFalse(any(json.loads(line)["kind"] == "pair"
                             for line in self.export().splitlines()))

    def test_a_change_that_moves_the_same_finding_does_not_close_the_episode(self):
        self.commit(False, "flag = 0\n")
        self.commit(True, "flag = 1\n")
        (self.repo / "billing.py").write_text("flag = 1\n")
        repair = self.commit(False, "flag = 2\n")
        followup = self.commit(False, "flag = 3\n")
        for revision in (repair, followup):
            capture = self.exports / f"{revision}.json"
            data = json.loads(capture.read_bytes())
            data["files"]["billing.py"] = {"complexity": 9, "issues": {"python:S3776": 1},
                                           "excluded_issues": []}
            capture.write_text(json.dumps(data))
        self.collect()
        self.assertFalse(any(json.loads(line)["kind"] == "pair"
                             for line in self.export().splitlines()))

    def test_replacing_frozen_scanner_data_preserves_published_records(self):
        _, correction, _ = self.history()
        self.collect()
        before = self.export()
        capture = self.exports / f"{correction}.json"
        capture.write_text(capture.read_text().replace("profile-v1", "updated-profile"))
        result = cli("collect", "--config", self.config, "--db", self.db)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Frozen capture changed", result.stderr)
        self.assertEqual(self.export(), before)

    def test_shallow_clone_requires_an_explicit_start_with_a_visible_parent(self):
        self.history()
        clone = self.root / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth=3", self.repo.as_uri(), str(clone)],
                       check=True)
        available = subprocess.check_output(
            ["git", "-C", str(clone), "rev-list", "--first-parent", "HEAD"], text=True
        ).splitlines()
        config = self.config.read_text().replace("path: repo", "path: shallow")
        self.config.write_text(config)
        rejected = cli("collect", "--config", self.config, "--db", self.db)
        self.assertIn("shallow", rejected.stderr.lower())
        self.config.write_text(config + f"    start: {available[-1]}\n")
        rejected = cli("collect", "--config", self.config, "--db", self.db)
        self.assertIn("parent", rejected.stderr.lower())
        self.config.write_text(config + f"    start: {available[-2]}\n")
        self.assertEqual(self.collect()["repos"][0]["considered_commits"], 2)

    def test_git_hotspots_respect_the_configured_source_scope(self):
        self.history()
        (self.repo / "fixtures").mkdir()
        (self.repo / "fixtures" / "fake.py").write_text("some = 1\n")
        (self.repo / "ignored.py").write_text("some = 2\n")
        self.commit(False, "other = 3\n")
        self.config.write_text(self.config.read_text() +
                               "    include: ['checkout.py', 'fixtures/']\n"
                               "    exclude: ['fixtures/*.py']\n")
        self.collect()
        paths = {json.loads(line)["path"] for line in self.export().splitlines()}
        self.assertEqual(paths, {"checkout.py"})

    def test_durable_decrease_without_observed_introduction_is_opt_in_evidence(self):
        self.commit(True, "value = 1\n")
        repair = self.commit(False, "value = 2\n")
        self.commit(False, "value = 3\n")
        self.collect()
        records = [json.loads(line) for line in self.export().splitlines()]
        self.assertFalse(any(record["kind"] == "pair" for record in records))
        [observation] = [record for record in records if record["kind"] == "repair"]
        self.assertEqual(observation["correction"]["revision"], repair)
        self.assertEqual(observation["finding_counts"], [1, 0, 0])
        index = self.root / "index.json"
        self.assertEqual(cli("index", "--db", self.db, "--index", index).returncode, 0)
        from sluice.retrieval import EvidenceView
        view = EvidenceView(index, "demo", [])
        self.assertEqual(view.retrieve(["checkout.py"], "complexity")["examples"], [])
        result = view.retrieve(["checkout.py"], "complexity", include_observed_repairs=True)
        self.assertEqual(result["examples"][0]["evidence"], "observed_reduction")

    def test_linked_metric_pair_requires_a_durable_return_and_a_shared_line_edit(self):
        steps = [
            (3, "def check(value):\n    return value\n"),
            (5, "def check(value):\n    if value and value.active:\n        return value\n"),
            (3, "def check(value):\n    if is_active(value):\n        return value\n"),
            (3, "def check(value):\n    if is_active(value):\n        return value\n\n"),
        ]
        revisions = []
        for complexity, code in steps:
            revision = self.commit(False, code)
            revisions.append(revision)
            capture = self.exports / f"{revision}.json"
            data = json.loads(capture.read_text())
            data["files"]["checkout.py"]["complexity"] = complexity
            capture.write_text(json.dumps(data))
        self.collect()
        [pair] = [row for row in map(json.loads, self.export().splitlines())
                  if row["kind"] == "metric_pair"]
        self.assertEqual(pair["negative"]["revision"], revisions[1])
        self.assertEqual(pair["correction"]["revision"], revisions[2])
        self.assertEqual(pair["followup"]["revision"], revisions[3])
        self.assertEqual(pair["negative_deltas"]["complexity"], 2)
        self.assertEqual(pair["correction_deltas"]["complexity"], -2)

    def test_manifest_verifies_and_detects_an_altered_export(self):
        self.history()
        self.collect()
        export = self.root / "records.jsonl"
        export.write_text(self.export())
        manifest = cli("verify", "--export", export)
        self.assertEqual(manifest.returncode, 0, manifest.stderr)
        digest = json.loads(manifest.stdout)["sha256"]
        self.assertEqual(cli("verify", "--export", export, "--sha256", digest).returncode, 0)
        export.write_text(export.read_text().replace('"checkout.py"', '"changed.py"', 1))
        self.assertNotEqual(cli("verify", "--export", export, "--sha256", digest).returncode, 0)


if __name__ == "__main__":
    unittest.main()
