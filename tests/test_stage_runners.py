"""plan/active/extension-api.md step 1: the procedure decides which runtime stages run, in its order."""
import unittest
from unittest import mock

import tests.sandbox_isolation  # noqa: F401 -- keeps sandbox homes out of the real home
from esc_exec.procedures import PROCEDURES
from esc_orchestrator import runtime as rt
from esc_orchestrator.domain.intents import INTENT_WORK_TYPES, procedure_verb
import tests.test_document_workflow as documents


class ProcedureVerbTests(unittest.TestCase):
    def test_every_task_work_type_maps_to_its_procedure(self):
        for verb, work_type in INTENT_WORK_TYPES.items():
            if work_type:
                self.assertEqual(procedure_verb(work_type), verb)

    def test_a_task_without_a_work_type_runs_the_full_change_procedure(self):
        self.assertEqual(procedure_verb(None), "feature")

    def test_an_unknown_work_type_is_refused(self):
        with self.assertRaises(ValueError):
            procedure_verb("knitting")

    def test_every_stage_with_a_runner_is_a_stage_some_procedure_lists(self):
        listed = {stage.name for stages in PROCEDURES.values() for stage in stages}
        self.assertLessEqual(set(rt.STAGE_RUNNERS), listed)


class StageOrderTests(documents._Case):
    document = documents.DocumentTests.document

    def setUp(self):
        super().setUp()
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs" / "guide.md").write_text("# Guide\n")
        self.init_git()

    def test_runners_follow_the_procedure_before_and_after_dispatch(self):
        calls = []
        recorded = {
            name: rt.StageRunner(
                before=lambda runtime, ctx, name=name, inner=runner: (calls.append(("before", name)), inner.before(runtime, ctx)),
                after=lambda runtime, ctx, name=name, inner=runner: (calls.append(("after", name)), inner.after(runtime, ctx)),
            )
            for name, runner in rt.STAGE_RUNNERS.items()
        }
        with mock.patch.dict(rt.STAGE_RUNNERS, recorded):
            self.document(documents._WriteFiles(self.repo, {"docs/guide.md": "# Guide\n\nSee `docs/guide.md`.\n"}))
        names = [stage.name for stage in PROCEDURES["document"] if stage.name in rt.STAGE_RUNNERS]
        self.assertEqual(calls, [("before", n) for n in names] + [("after", n) for n in names])
        self.assertEqual(names, ["implement", "grounding_check", "verify"])


if __name__ == "__main__":
    unittest.main()
