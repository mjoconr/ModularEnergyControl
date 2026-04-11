from __future__ import annotations

import unittest

from tests.legacy_policy_model import _load_case_data, evaluate_legacy_case


class LegacyPolicyFixturesTest(unittest.TestCase):
    def test_legacy_policy_cases_match_expected_outputs(self) -> None:
        for case in _load_case_data():
            with self.subTest(case=case["name"]):
                expected = case["expected"]
                actual = evaluate_legacy_case(case)
                self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
