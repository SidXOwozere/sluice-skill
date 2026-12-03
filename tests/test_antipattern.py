"""Targeted tests for the prefilter's thresholds and comparison guards."""

import unittest
from collections import Counter

from sluice.antipattern import Blob, Function, classify


def function(name, complexity, nesting=0, body=(), calls=()):
    return Function(name, complexity, nesting, tuple(body), Counter(calls))


def blob(*functions, lines=()):
    return Blob(max((entry.complexity for entry in functions), default=0),
                tuple(lines), {entry.name: entry for entry in functions})


class AntipatternTest(unittest.TestCase):
    def rules(self, old, new, before=None, after=None, sonar=(None, None)):
        return {item["rule"] for item in classify(old, new, before or {}, after or {}, *sonar)}

    def test_detects_complexity_growth_but_exempts_an_observed_extraction(self):
        path = "core.py"
        body = ("result = prepare(value)", "return emit(result)")
        old = {path: blob(function("run", 1, body=body))}
        new = {path: blob(function("run", 4, body=("return emit(result)",)))}
        self.assertEqual(self.rules(old, new), {"complexity-without-extraction", "existing-function-grew"})
        new[path] = blob(function("run", 4, body=("return shared(value)",), calls=("shared",)))
        new["helpers.py"] = blob(function("shared", 1, body=body))
        self.assertEqual(self.rules(old, new), set())

    def test_hotspot_is_provisional_without_comparable_sonar(self):
        path = "core.js"
        content = {path: blob(function("run", 10))}
        old, new = {path: 0}, {path: 600}
        [triage] = classify(content, content, old, new)
        self.assertEqual(triage["status"], "lizard-shortlist-only")

        def capture(issues, profile="p"):
            return {"scanner": "sonarqube", "profile": profile,
                    "files": {path: {"complexity": 10, "issues": issues}}}

        [confirmed] = classify(content, content, old, new, capture({}), capture({}))
        self.assertEqual(confirmed["status"], "cached-sonar")
        self.assertEqual(classify(content, content, old, new, capture({}), capture({"rule": 1})), [])
        self.assertEqual(classify(content, content, old, {path: 500}, capture({}), capture({})), [])
        [incomparable] = classify(content, content, old, new, capture({}), capture({}, "different"))
        self.assertEqual(incomparable["status"], "lizard-shortlist-only")

    def test_repeated_block_requires_a_new_occurrence_in_a_high_churn_file(self):
        path = "core.py"
        block = ("ready = prepare(item)", "result = compute(ready)", "store(result)", "return result")
        old, new = {path: blob(lines=block)}, {path: blob(lines=block + block)}
        expected = {"new-repeated-block-in-churn-quartile"}
        self.assertEqual(self.rules(old, new, {path: 10, "other.py": 5}), expected)
        self.assertEqual(self.rules(old, new, {path: 5, "other.py": 10}), set())
        self.assertEqual(self.rules(new, new, {path: 10}), set())

    def test_detects_nesting_growth_and_confirmed_helper_inlining(self):
        path = "core.ts"
        body = ("const result = prepare(value);", "return emit(result);")
        old = {path: blob(function("use", 2, calls=("shared",)),
                          function("also", 1, calls=("shared",)),
                          function("shared", 2, body=body))}
        new = {path: blob(function("use", 3, body=body), function("also", 1))}
        self.assertEqual(self.rules(old, new), {"existing-function-grew", "shared-helper-inlined"})
        old = {path: blob(function("use", 3, nesting=2))}
        new = {path: blob(function("use", 3, nesting=3))}
        self.assertEqual(self.rules(old, new), {"existing-function-grew"})


if __name__ == "__main__":
    unittest.main()
