"""Exercise the enforced exit status against actual Git objects and trailers."""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sluice.patch_gate import measure_row
from sluice.sources import git_environment

BASE = """\
def format_result(value):
    return value
"""
RISK = """\
def format_result(value):
    if value == 0:
        return "zero"
    if value == 1:
        return "one"
    if value == 2:
        return "two"
    if value == 3:
        return "three"
    return value
"""
BLOCK = """\
    prep = prepare(item)
    validated = validate(prep)
    result = transform(validated)
    publish(result)
"""
SOURCE = "src/case.py"
JAVASCRIPT_BASE = """\
function formatResult(value) {
    return value;
}
"""
JAVASCRIPT_RISK = JAVASCRIPT_BASE.replace("    return value;", """\
    if (value === 0) { return 0; }
    if (value === 1) { return 1; }
    if (value === 2) { return 2; }
    if (value === 3) { return 3; }
    return value;""")
JAVA_BASE = """\
class FormatResult {
    static int formatResult(int value) {
        return value;
    }
}
"""
JAVA_RISK = JAVA_BASE.replace("        return value;", """\
        if (value == 0) { return 0; }
        if (value == 1) { return 1; }
        if (value == 2) { return 2; }
        if (value == 3) { return 3; }
        return value;""")
GO_BASE = """\
package format

func formatResult(value int) int {
    return value
}
"""
GO_RISK = GO_BASE.replace("    return value", """\
    if value == 0 { return 0 }
    if value == 1 { return 1 }
    if value == 2 { return 2 }
    if value == 3 { return 3 }
    return value""")


@unittest.skipUnless(importlib.util.find_spec("lizard"), "Lizard sweep extra is required")
class RecheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.source = SOURCE
        self.file = self.repo / self.source
        self.file.parent.mkdir()
        self.root = root
        self.env = {**git_environment(), "LC_ALL": "C"}
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.stage(BASE)
        self.git("commit", "-qm", "Baseline")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args, env=None):
        return subprocess.check_output(["git", "-C", str(self.repo), *args],
                                       text=True, env=self.env if env is None else env).strip()

    def stage(self, contents, env=None):
        self.file.write_text(contents, encoding="utf-8")
        self.git("add", "--", self.source, env=env)

    def set_language_baseline(self, path, text):
        self.source = path
        self.file = self.repo / path
        self.stage(text)
        self.git("commit", "-qm", "Language fixture baseline")
        self.base = self.git("rev-parse", "HEAD")

    def scans(self, revision, *, old_issues=None, new_issues=None):
        result = []
        for label, rev, issues in (("base", self.base, old_issues), ("candidate", revision, new_issues)):
            path = self.root / f"{label}.json"
            scan = {"schema": 1, "revision": rev, "scanner": "sonarqube", "profile": "same-rules",
                    "analysis": f"scanner-{label}", "complete": True,
                    "files": {self.source: {"complexity": 1, "issues": issues or {}, "excluded_issues": []}}}
            path.write_text(json.dumps(scan), encoding="utf-8")
            result.extend([f"--sonar-{label}", str(path)])
        return result

    def gate(self, *args, env=None, operator_cli=False, config=None):
        command = ["sluice", "recheck"] if operator_cli else ["sluice.recheck"]
        scope = ["--config", str(config), "--repo-id", "fixture"] if config else ["--repo", str(self.repo)]
        result = subprocess.run(
            [sys.executable, "-m", *command, *scope, *args],
            env=self.env if env is None else env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.stderr, "")
        return result.returncode, json.loads(result.stdout)

    def test_operator_recheck_blocks_and_releases_with_an_approved_commit_trailer(self):
        self.assert_operator_override(RISK)

    def test_javascript_recheck_blocks_and_requires_approved_override(self):
        self.set_language_baseline("src/format.js", JAVASCRIPT_BASE)
        self.assert_operator_override(JAVASCRIPT_RISK)

    def test_typescript_recheck_blocks_and_requires_approved_override(self):
        self.set_language_baseline("src/format.ts", JAVASCRIPT_BASE.replace("(value)", "(value: number): number", 1))
        self.assert_operator_override(JAVASCRIPT_RISK.replace("(value)", "(value: number): number", 1))

    def test_java_recheck_blocks_and_requires_approved_override(self):
        self.set_language_baseline("src/FormatResult.java", JAVA_BASE)
        self.assert_operator_override(JAVA_RISK)

    def test_go_recheck_blocks_and_requires_approved_override(self):
        self.set_language_baseline("src/format.go", GO_BASE)
        self.assert_operator_override(GO_RISK)

    def test_recheck_uses_configured_custom_suffix_and_file_scope(self):
        self.set_language_baseline("src/format.gosrc", GO_BASE)
        self.stage(GO_RISK)
        for filename in ("outside.gosrc", "src/ignored.gosrc"):
            (self.repo / filename).write_text(GO_RISK, encoding="utf-8")
            self.git("add", "--", filename)
        config = self.root / "repos.yaml"
        config.write_text(
            "repos:\n  - id: fixture\n    path: repo\n    ref: HEAD\n    snapshots: captures\n"
            "    languages: {'.gosrc': go}\n    include: [src/]\n    exclude: ['src/ignored.*']\n",
            encoding="utf-8",
        )
        code, blocked = self.gate(*self.scans(self.git("write-tree")), config=config, operator_cli=True)
        self.assertEqual((code, blocked["score"], blocked["release"]), (1, "negative", False))
        [row] = blocked["files"]
        self.assertEqual(row["path"], self.source)
        self.assertEqual(row["complexity_delta"], 4)

    def assert_operator_override(self, source):
        self.stage(source)
        self.git("commit", "-qm", "Increase formatter complexity")
        initial = self.git("rev-parse", "HEAD")
        code, blocked = self.gate("--commit", initial, *self.scans(initial), operator_cli=True)
        self.assertEqual((code, blocked["score"], blocked["release"]), (1, "negative", False))
        [row] = blocked["files"]
        self.assertEqual(row["path"], self.source)
        self.assertEqual(row["complexity_delta"], 4)
        self.assertGreater(row["hotspot_delta"], 0)
        self.assertEqual(blocked["triggers"], measure_row(row))
        self.assertIn("Sluice-Override trailer", blocked["error"])

        approval = self.root / "release-approval.json"
        approval.write_text(json.dumps({
            "owner": "Fixture owner", "reason": "Compatibility window", "expiry": "2099-01-01T00:00:00Z",
            "approval_reference": "release/approval", "base": self.base,
            "candidate": blocked["candidate"], "triggers": blocked["triggers"],
        }), encoding="utf-8")
        self.git("commit", "--amend", "-qm", "Increase formatter complexity", "-m", "Sluice-Override: release/approval")
        approved_commit = self.git("rev-parse", "HEAD")
        code, allowed = self.gate("--commit", approved_commit, *self.scans(approved_commit),
                                  "--approval", str(approval), operator_cli=True)
        self.assertEqual((code, allowed["score"], allowed["action"], allowed["release"]),
                         (0, "negative", "override", True))
        self.assertEqual(allowed["candidate"], blocked["candidate"])
        self.assertEqual(allowed["triggers"], blocked["triggers"])

    def test_negative_staged_change_uses_index_and_matches_skill_thresholds(self):
        self.stage(RISK)
        tree = self.git("write-tree")
        scans = self.scans(tree)
        self.file.write_text(BASE, encoding="utf-8")
        code, verdict = self.gate(*scans)
        self.assertEqual((code, verdict["score"], verdict["release"]), (1, "negative", False))
        [row] = verdict["files"]
        self.assertEqual(row["complexity_delta"], 4)
        self.assertGreater(row["hotspot_delta"], 0)
        self.assertEqual(row["duplication_delta"], 0)
        self.assertEqual(row["sonar_finding_counts"], [0, 0])
        self.assertEqual(verdict["candidate"], tree)
        self.assertEqual(verdict["triggers"], measure_row(row))
        self.assertEqual({t["rule"] for t in verdict["triggers"]},
                         {"complexity_without_extraction", "hotspot_sonar_unchanged"})
        self.assertIn("requires one Sluice-Override trailer", verdict["error"])
        self.assertEqual(self.gate(*scans), (code, verdict))

    def test_override_requires_trailer_and_independent_current_approval(self):
        self.stage(RISK)
        tree = self.git("write-tree")
        scans = self.scans(tree)
        _, negative = self.gate(*scans)
        record = {"owner": "Fixture owner", "reason": "Compatibility window", "expiry": "2099-01-01T00:00:00Z",
                  "approval_reference": "approval/7", "base": self.base, "candidate": tree,
                  "triggers": negative["triggers"]}
        trusted = self.root / "approval.json"
        message = self.root / "message.txt"
        message.write_text("Update formatter\n\nSluice-Override: approval/7\n", encoding="utf-8")
        trusted.write_text(json.dumps(record), encoding="utf-8")
        params = [*scans, "--message-file", str(message), "--approval", str(trusted)]
        no_owner_code, no_owner = self.gate(*scans, "--message-file", str(message))
        self.assertEqual(no_owner_code, 1)
        self.assertIn("trusted owner", no_owner["error"])
        code, verdict = self.gate(*params)
        self.assertEqual((code, verdict["score"], verdict["action"], verdict["release"]),
                         (0, "negative", "override", True))
        for changed in (
            {**record, "expiry": "2000-01-01T00:00:00Z"},
            {**record, "candidate": "different tree"},
            {**record, "triggers": []},
            {**record, "approval_reference": "different approval"},
        ):
            with self.subTest(approval=changed):
                trusted.write_text(json.dumps(changed), encoding="utf-8")
                code, verdict = self.gate(*params)
                self.assertEqual((code, verdict["action"], verdict["release"]), (1, "reverse", False))
        trusted.write_text(json.dumps(record), encoding="utf-8")
        message.write_text("Update formatter\n\nSluice-Override: approval/7\nTrailing prose.\n\nEnd.\n",
                           encoding="utf-8")
        self.assertEqual(self.gate(*params)[0], 1)
        message.write_text("Update formatter\n\nSluice-Override: approval/7\nSluice-Override: approval/7\n",
                           encoding="utf-8")
        self.assertEqual(self.gate(*params)[0], 1)

        self.git("commit", "-m", "Update formatter", "-m", "Sluice-Override: approval/7")
        candidate = self.git("rev-parse", "HEAD")
        code, verdict = self.gate(*self.scans(candidate), "--commit", candidate, "--approval", str(trusted))
        self.assertEqual((code, verdict["action"], verdict["revision"]), (0, "override", candidate))
        self.assertEqual(verdict["candidate"], tree)

    def test_rising_hotspot_requires_current_comparable_sonar(self):
        self.stage(RISK)
        code, verdict = self.gate()
        self.assertEqual((code, verdict["release"]), (1, False))
        self.assertIn("Sonar findings", verdict["error"])
        code, verdict = self.gate(*self.scans(self.base))
        self.assertEqual((code, verdict["release"]), (1, False))
        self.assertIn("snapshot", verdict["error"])

    def test_verified_extraction_exempts_complexity_rise(self):
        original = ("def format_result(value):\n    normalized = normalize(value)\n"
                    "    formatted = render(normalized)\n    return formatted\n")
        self.stage(original)
        self.git("commit", "-qm", "Baseline with reusable formatting")
        self.base = self.git("rev-parse", "HEAD")
        candidate = RISK.replace("    return value\n", "    return shared_format(value)\n")
        candidate += "\n\n" + original.replace("def format_result", "def shared_format")
        self.stage(candidate)
        code, verdict = self.gate(*self.scans(self.git("write-tree"), new_issues={"found": 1}))
        self.assertEqual((code, verdict["score"], verdict["release"]), (0, "neutral", True))
        [row] = verdict["files"]
        self.assertEqual(row["complexity_delta"], 4)
        self.assertEqual(row["extraction"], {"moved_code": "format_result -> shared_format", "destination": SOURCE})

    def test_new_duplication_in_top_quartile_triggers_with_changed_sonar_findings(self):
        self.stage("def run(item):\n" + BLOCK + "    return result\n")
        self.git("commit", "-qm", "Add normalized processing")
        self.base = self.git("rev-parse", "HEAD")
        self.stage("def run(item):\n" + BLOCK + BLOCK + "    return result\n")
        code, verdict = self.gate(*self.scans(self.git("write-tree"), old_issues={"one": 1}, new_issues={"two": 1}))
        self.assertEqual((code, verdict["score"]), (1, "negative"))
        self.assertEqual(verdict["triggers"], [{"file": SOURCE, "rule": "duplication_high_churn"}])
        [row] = verdict["files"]
        self.assertTrue(row["high_churn_at_base"])
        self.assertGreater(row["duplication_delta"], 0)
        self.assertEqual(row["sonar_finding_counts"], [1, 1])
        self.assertFalse(row["sonar_findings_unchanged"])

    def test_active_alternate_index_is_measured_and_deletions_reduce_risk(self):
        alternate = {**self.env, "GIT_INDEX_FILE": str(self.root / "alternate-index")}
        self.git("read-tree", "HEAD", env=alternate)
        self.stage(RISK, env=alternate)
        tree = self.git("write-tree", env=alternate)
        code, verdict = self.gate(*self.scans(tree), env=alternate)
        self.assertEqual((code, verdict["candidate"], verdict["score"]), (1, tree, "negative"))
        self.assertEqual(self.gate()[1]["files"], [])
        self.git("rm", "--cached", "--", SOURCE)
        code, verdict = self.gate()
        self.assertEqual((code, verdict["score"], verdict["action"]), (0, "positive", "accept"))
        self.assertTrue(self.file.is_file())
