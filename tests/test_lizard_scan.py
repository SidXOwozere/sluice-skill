import importlib.util
import json
import subprocess
import sys
import unittest

from test_pipeline import PilotFixture
from test_recheck import GO_RISK, JAVA_RISK

HAS_LIZARD = importlib.util.find_spec("lizard") is not None


@unittest.skipUnless(HAS_LIZARD, "Install the optional Lizard sweep analyzer")
class LizardScanTest(PilotFixture):
    def test_sweep_measures_java_go_and_custom_suffixes_with_scoped_paths(self):
        paths = {"src/FormatResult.java": JAVA_RISK, "src/format.go": GO_RISK, "src/custom.gosrc": GO_RISK,
                 "src/ignored.go": GO_RISK, "outside/Other.java": JAVA_RISK}
        for path, text in paths.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Mixed language fixture")
        revision = self.git("rev-parse", "HEAD")
        self.config.write_text(
            "repos:\n  - id: demo\n    path: repo\n    ref: main\n    snapshots: exports\n"
            "    languages: {'.java': java, '.go': go, '.gosrc': go}\n"
            "    include: [src/]\n    exclude: ['src/ignored.*']\n",
            encoding="utf-8",
        )

        def sweep():
            result = subprocess.run([sys.executable, "-m", "sluice.lizard_scan", "--config", str(self.config)],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        first = sweep()
        capture = self.exports / f"{revision}.json"
        original = capture.read_bytes()
        files = json.loads(original)["files"]
        self.assertEqual(set(files), {"src/FormatResult.java", "src/format.go", "src/custom.gosrc"})
        for path, row in files.items():
            with self.subTest(path=path):
                self.assertEqual(row["complexity"], 5)
                self.assertEqual(row["metrics"]["functions"], 1)
        self.assertEqual(first["new_blobs"], 3)
        second = sweep()
        self.assertEqual((second["written"], second["new_blobs"]), (0, 0))
        self.assertEqual(capture.read_bytes(), original)
        self.collect()
        self.assertEqual(self.collect()["inserted"], 0)

    def test_snapshot_measures_git_objects_and_replays_unchanged(self):
        from sluice.lizard_scan import scan_repository
        from sluice.sources import configurations

        code = ["def check(value):"]
        code += [f"    if value == {i}:\n        return {i}" for i in range(18)]
        code.append("    return None")
        revision = self.commit(False, "\n".join(code) + "\n", snapshot=False)
        (self.repo / "checkout.py").write_text("def worktree_only():\n    return True\n")
        repo = next(configurations(self.config))
        first = scan_repository(repo)
        second = scan_repository(repo)
        frozen = json.loads((self.exports / f"{revision}.json").read_text())
        self.assertEqual(frozen["files"]["checkout.py"]["complexity"], 19)
        self.assertEqual(frozen["files"]["checkout.py"]["issues"]["lizard:CCN15"], 1)
        self.assertEqual(first["new_blobs"], 1)
        self.assertEqual(second["written"], 0)
        self.assertEqual(second["new_blobs"], 0)
