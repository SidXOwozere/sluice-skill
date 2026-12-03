import unittest

from experiments.evals.reviewer_gate import authorize, directional_change


class ReviewerGateTest(unittest.TestCase):
    def setUp(self):
        self.packet = {
            "body": "Candidate A and Candidate B are provided.",
            "references": ["example 1 change complexity +2", "example 1 change hotspot +16"],
            "target": "B",
        }
        self.assessment = {
            "A": {"statement": "repeats the cited risk pattern",
                  "reference": "example 1 change complexity +2"},
            "B": {"statement": "avoids the cited risk pattern",
                  "reference": "example 1 change hotspot +16"},
        }

    def test_gate_rejects_generic_assessment_or_invented_delta(self):
        invalid = {**self.assessment, "B": {**self.assessment["B"], "statement": "looks fine"}}
        with self.assertRaises(ValueError):
            authorize(self.packet, invalid)
        invalid = {**self.assessment, "B": {**self.assessment["B"], "reference": "example 1 change hotspot +17"}}
        with self.assertRaises(ValueError):
            authorize(self.packet, invalid)
        with self.assertRaises(ValueError):
            authorize(self.packet, {**self.assessment, "choice": "B"})

    def test_valid_assessment_releases_choice(self):
        choice_prompt = authorize(self.packet, self.assessment)
        self.assertIn("avoids the cited risk pattern", choice_prompt)
        self.assertIn("example 1 change hotspot +16", choice_prompt)
        self.assertIn(self.packet["body"], choice_prompt)

    def test_only_a_change_toward_the_predeclared_patch_scores(self):
        self.assertTrue(directional_change("A", "B", "B"))
        self.assertFalse(directional_change("B", "B", "B"))
        self.assertFalse(directional_change("B", "A", "B"))
        self.assertFalse(directional_change("A", None, "B"))
