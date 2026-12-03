import importlib.util
import json
import unittest

from test_pipeline import PilotFixture

HAS_LIZARD = importlib.util.find_spec("lizard") is not None


@unittest.skipUnless(HAS_LIZARD, "Install the optional Lizard sweep analyzer")
class LizardScanTest(PilotFixture):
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
