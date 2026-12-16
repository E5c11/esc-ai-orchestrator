"""plan/active/extension-api.md step 4: a repository declares the extensions it needs, and a run of an extension's
work type loads it (only if enabled for that repository, at its approved code) and runs its stages, end to end
through the real runtime and scheduler. The extension is a real distribution written to a temporary directory on
sys.path, found through importlib.metadata exactly as an installed package is."""
import sys
import unittest
from unittest import mock
from importlib import metadata
from pathlib import Path

import tests.sandbox_isolation  # noqa: F401 -- keeps sandbox homes out of the real home
from esc_exec import extension_loading
from esc_exec.extension_loading import code_fingerprint, enable, installed
from esc_exec.extensions import default_registry
from esc_exec.yaml_io import load_yaml, write_yaml
from esc_orchestrator.application.doctor import doctor_check
from tests.test_document_workflow import _WriteFiles
import tests.test_orchestrator as test_orchestrator
import tests.test_read_only_workflows as read_only_workflows
from tests.test_read_only_workflows import _Case

SOURCE = '''
ESC_AI_API = "1.0"
CALLS = []
BLOCK = {blockers!r}

def _before(context):
    CALLS.append(("before", context.work_type, context.run_dir is None))

def _after(context):
    CALLS.append(("after", context.work_type, (context.changed_root / "content" / "Main.kt").read_text()))
    return BLOCK

def _rules(request):
    return {{"paper": request.params.get("paper")}}

def register(api):
    api.context_provider("rules", provide=_rules)
    review = api.stage("review", "gate", before=_before, after=_after)
    api.work_type("audit", ["route", "implement", "verify", review, "report"])
'''


class ExtensionRunTests(_Case):
    counter = 0

    def setUp(self):
        super().setUp()
        ExtensionRunTests.counter += 1
        self.name = f"acme{ExtensionRunTests.counter}"
        self.module = f"escrun_{ExtensionRunTests.counter}"
        self.site = self.root / "site"
        self.site.mkdir()
        sys.path.insert(0, str(self.site))
        self.saved = extension_loading._snapshot(default_registry())
        self.real_installed = extension_loading.installed
        extension_loading.installed = lambda distributions=None: installed(metadata.distributions(path=[str(self.site)]))

    def tearDown(self):
        extension_loading.installed = self.real_installed
        extension_loading._restore(default_registry(), self.saved)
        sys.path.remove(str(self.site))
        sys.modules.pop(self.module, None)
        super().tearDown()

    def install(self, blockers=None):
        (self.site / self.module).mkdir()
        (self.site / self.module / "__init__.py").write_text(SOURCE.format(blockers=blockers or []))
        info = self.site / f"pkg_{self.module}-0.1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: pkg-{self.module}\nVersion: 0.1.0\n")
        (info / "entry_points.txt").write_text(f"[esc_ai.extensions]\n{self.name} = {self.module}:register\n")

    def enable(self, repositories=("repo",)):
        item = next(item for item in extension_loading.installed() if item.name == self.name)
        enable(self.registry, item, code_fingerprint(item), list(repositories))

    def declare(self, *declared):
        manifest = self.repo / ".esc-ai" / "esc-execution.yaml"
        data = load_yaml(manifest)
        data["extensions"] = list(declared)
        write_yaml(manifest, data)

    def audit(self, context=None):
        self.init_git()
        files = {"content/Main.kt": "fun main() { audited() }\n"}
        if context is None:
            return self.run_task(f"{self.name}:audit", _WriteFiles(self.repo, files), allow_all_policy=True)
        real = test_orchestrator.contracts

        def with_context():
            built = real()
            built["task"]["context"] = context
            return built
        with mock.patch.object(read_only_workflows, "contracts", with_context):
            return self.run_task(f"{self.name}:audit", _WriteFiles(self.repo, files), allow_all_policy=True)

    def blockers(self, run_id):
        return self.store.output_yaml(run_id, "checkpoint.yaml")["progress"]["blockers"]

    def test_an_enabled_declared_extension_runs_its_stage_around_dispatch(self):
        self.install()
        self.enable()
        self.declare(self.name)
        run_id, run = self.audit()
        self.assertEqual("succeeded", run["status"], run.get("error"))
        calls = sys.modules[self.module].CALLS
        work_type = f"{self.name}:audit"
        # The after hook reads the agent's change from the tree it changed (here its worktree).
        self.assertEqual(calls, [("before", work_type, True), ("after", work_type, "fun main() { audited() }\n")])
        self.assertTrue((Path(run["output_path"]) / "verification-plan.json").is_file())  # the core's verify ran

    def test_an_after_hooks_blockers_fail_the_run(self):
        self.install(blockers=["answer 3 has no evidence"])
        self.enable()
        self.declare(self.name)
        run_id, run = self.audit()
        self.assertEqual("failed", run["status"])
        self.assertEqual([f"{self.name}:review: answer 3 has no evidence"], self.blockers(run_id))

    def test_installed_but_not_enabled_blocks_before_anything_runs_and_is_never_imported(self):
        self.install()
        self.declare(self.name)
        run_id, run = self.audit()
        self.assertEqual("failed", run["status"])
        self.assertIn("is not enabled", self.blockers(run_id)[0])
        self.assertNotIn(self.module, sys.modules)

    def test_enabled_for_another_repository_only_blocks(self):
        self.install()
        self.enable(["elsewhere"])
        self.declare(self.name)
        run_id, run = self.audit()
        self.assertEqual("failed", run["status"])
        self.assertIn("not enabled for `repo`", self.blockers(run_id)[0])

    def test_a_task_cannot_use_an_extension_its_repository_does_not_declare(self):
        self.install()
        self.enable()
        run_id, run = self.audit()
        self.assertEqual("failed", run["status"])
        self.assertIn("does not declare", self.blockers(run_id)[0])

    def test_changed_code_blocks_until_enabled_again(self):
        self.install()
        self.enable()
        self.declare(self.name)
        (self.site / self.module / "extra.py").write_text("X = 1\n")
        run_id, run = self.audit()
        self.assertEqual("failed", run["status"])
        self.assertIn("changed since you approved it", self.blockers(run_id)[0])

    def test_declaring_an_extension_does_not_stop_other_work_on_a_machine_without_it(self):
        self.declare(self.name)  # not installed, not enabled here
        self.init_git()
        files = {"content/Main.kt": "fun main() { fixed() }\n"}
        run_id, run = self.run_task("feature", _WriteFiles(self.repo, files), allow_all_policy=True)
        self.assertEqual("succeeded", run["status"], run.get("error"))

    def test_task_context_entries_are_checked_before_dispatch(self):
        self.install()
        self.enable()
        self.declare(self.name)
        run_id, run = self.audit(context=[{"id": "rules", "kind": "command", "command": "undeclared"}])
        self.assertEqual("failed", run["status"])
        self.assertIn("not one of the repository's context_commands", self.blockers(run_id)[0])
        self.assertEqual(sys.modules[self.module].CALLS, [])  # stopped before any stage

    def test_an_extensions_context_provider_is_accepted(self):
        self.install()
        self.enable()
        self.declare(self.name)
        run_id, run = self.audit(context=[{"id": "rules", "kind": f"{self.name}:rules", "params": {"paper": "p1"}}])
        self.assertEqual("succeeded", run["status"], run.get("error"))

    def test_doctor_reports_the_same_blockers(self):
        self.install()
        self.declare(self.name)
        task = self.root / "task.yaml"
        write_yaml(task, {"schema_version": 1, "task": {
            "id": "t-1", "title": "t", "repository": "repo", "objective": "o", "status": "ready",
            "work_type": f"{self.name}:audit", "completion_conditions": ["c"], "scope": {"components": ["content"]}}})
        blockers = doctor_check(self.repo, task, self.registry)
        self.assertEqual(len(blockers), 1)
        self.assertIn("is not enabled", blockers[0])


if __name__ == "__main__":
    unittest.main()
