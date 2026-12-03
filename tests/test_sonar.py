import tempfile
import unittest
from pathlib import Path

from sluice.sonar import capture, connect, write_capture


class SonarCaptureTest(unittest.TestCase):
    revision = "a" * 40
    fingerprint = "c" * 64

    def upstream(self, *, racing=False, drift=False, incomplete=False):
        calls = 0
        measures = 0
        revision = self.revision

        def fetch(endpoint, parameters):
            nonlocal calls, measures
            if endpoint == "api/server/version":
                return "2026.1.0"
            if endpoint == "api/project_analyses/search":
                calls += 1
                self.assertEqual(parameters["project"], "example")
                self.assertEqual(parameters["branch"], "main")
                return {"analyses": [{"key": "new" if racing and calls > 1 else "analysis-1",
                                     "revision": revision}]}
            if endpoint == "api/measures/component_tree":
                measures += 1
                value = "10" if drift and measures > 1 else "9"
                row = {"key": "example:app.py", "path": "app.py",
                       "measures": [{"metric": "complexity", "value": value}]}
                rows = [row] if parameters["p"] == 1 else []
                return {"paging": {"total": 2 if incomplete else 1}, "components": rows}
            self.assertEqual(endpoint, "api/issues/search")
            return {
                "paging": {"total": 2},
                "issues": [
                    {"key": "a", "component": "example:app.py", "rule": "python:S3776",
                     "type": "CODE_SMELL", "issueStatus": "OPEN"},
                    {"key": "b", "component": "example:app.py", "rule": "python:S107",
                     "type": "CODE_SMELL", "issueStatus": "FALSE_POSITIVE"},
                ],
            }

        return fetch

    def test_capture_is_revision_bound_and_write_once(self):
        data = capture(self.upstream(), "example", "main", self.revision, self.fingerprint)
        self.assertEqual(data["files"]["app.py"], {"complexity": 9, "issues": {"python:S3776": 1},
                                                  "excluded_issues": ["python:S107"]})
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / f"{self.revision}.json"
            self.assertTrue(write_capture(target, data))
            self.assertFalse(write_capture(target, data))
            with self.assertRaisesRegex(ValueError, "overwrite"):
                write_capture(target, {**data, "analysis": "different"})

    def test_plain_http_requires_explicit_numeric_loopback(self):
        self.assertTrue(callable(connect("http://127.0.0.1:19090", "test-token",
                                         allow_loopback_http=True)))
        for url in ("http://127.0.0.1:19090", "http://localhost:19090",
                    "http://127.0.0.1@example.org:19090"):
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                connect(url, "test-token")
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            connect("http://example.org:19090", "test-token", allow_loopback_http=True)

    def test_concurrent_analyses_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            capture(self.upstream(racing=True), "example", "main", self.revision, self.fingerprint)

    def test_mid_export_metric_drift_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            capture(self.upstream(drift=True), "example", "main", self.revision, self.fingerprint)

    def test_partial_pages_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            capture(self.upstream(incomplete=True), "example", "main", self.revision, self.fingerprint)
