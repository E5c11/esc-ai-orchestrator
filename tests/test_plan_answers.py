import unittest

from esc_orchestrator.application.planning import normalize_plan_answers
from esc_orchestrator.domain.errors import InvalidInputError

ONE = {"repositories": ["repo"]}
TWO = {"repositories": ["api", "web"]}


class NormalizePlanAnswersTests(unittest.TestCase):
    def test_the_structured_shape_passes_through(self):
        answers = {"components": {"repo": ["a", "b"]}, "completion_conditions": ["done"], "scope_boundary": "x",
                   "rollout_needs": "", "root_cause": {"statement": "s"}}
        self.assertEqual(answers, normalize_plan_answers(ONE, answers))

    def test_text_as_the_questions_ask_becomes_lists(self):
        self.assertEqual(
            {"components": {"repo": ["a", "b"]}, "completion_conditions": ["one", "two"], "rollout_needs": ""},
            normalize_plan_answers(ONE, {"components": " a, b ,", "completion_conditions": "one, two",
                                         "rollout_needs": None}),
        )

    def test_a_single_repository_plan_takes_a_bare_components_list(self):
        self.assertEqual({"components": {"repo": ["a"]}}, normalize_plan_answers(ONE, {"components": ["a"]}))

    def test_a_multi_repository_plan_takes_text_per_repository_but_not_a_bare_list(self):
        self.assertEqual(
            {"components": {"api": ["a"], "web": ["b", "c"]}, "depends_on": {"web": ["api"]}},
            normalize_plan_answers(TWO, {"components": {"api": "a", "web": ["b", "c"]}, "depends_on": {"web": "api"}}),
        )
        with self.assertRaisesRegex(InvalidInputError, "must name the repository"):
            normalize_plan_answers(TWO, {"components": "a, b"})

    def test_wrong_types_and_unknown_repositories_are_refused_by_field(self):
        cases = [
            ({"completion_conditions": 3}, "`completion_conditions` must be"),
            ({"completion_conditions": ["ok", 2]}, "`completion_conditions` must be"),
            ({"components": {"repo": {"x": 1}}}, "`components.repo` must be"),
            ({"components": {"other": "a"}}, "names other, which this plan does not include"),
            ({"scope_boundary": ["x"]}, "`scope_boundary` must be text"),
        ]
        for answers, message in cases:
            with self.subTest(answers=answers), self.assertRaisesRegex(InvalidInputError, message):
                normalize_plan_answers(ONE, answers)
        with self.assertRaisesRegex(InvalidInputError, "must be a JSON object"):
            normalize_plan_answers(ONE, ["components"])


if __name__ == "__main__":
    unittest.main()
