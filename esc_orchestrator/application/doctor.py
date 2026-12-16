"""Pre-dispatch checks shared by `task doctor` and the runtime (moved out of `runtime.py`, which is infrastructure)."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from esc_exec.baseline import plan_blockers
from esc_exec.bridge import load_machine
from esc_exec.context_entries import entry_blockers
from esc_exec.environment import check_prerequisites
from esc_exec.extension_loading import extension_blockers
from esc_exec.extensions import default_registry
from esc_exec.manifests import declared_extensions, repository_manifest_path
from esc_exec.read_only import is_read_only
from esc_exec.sandbox import SandboxError, run_sandbox
from esc_exec.task_context import build_task_context, build_verification_plan
from esc_exec.trust import trust_status
from esc_exec.yaml_io import load_yaml


def architecture_coverage_blockers(context: dict[str, Any]) -> list[str]:
    blockers = []
    for component in context["routing"]["components"]:
        architecture = component.get("architecture") or {}
        for doc_id in architecture.get("missing", []):
            blockers.append(f"{component['id']}: architecture doc {doc_id} does not exist")
        for doc_id in architecture.get("stubs", []):
            blockers.append(f"{component['id']}: architecture doc {doc_id} is still a stub, not yet active")
    return blockers


def doctor_check(repository: Path, task_path: Path, registry: Path) -> list[str]:
    """
    Runs every pre-dispatch gate `_AdapterRuntime.execute` runs before an agent is
    ever dispatched -- architecture coverage, then environment prerequisites -- and
    returns the combined blocker list instead of raising, so both `_AdapterRuntime.
    execute` (which wants to raise) and the standalone `task doctor` CLI command
    (which wants to print) can share one implementation. An empty list means both
    gates are clean; it says nothing about whether the verification gate *commands*
    themselves would actually pass once dispatched.
    """
    with TemporaryDirectory() as temp:
        root = Path(temp)
        task_document = load_yaml(task_path)
        task = task_document["task"]
        work_type = task.get("work_type")
        # Extensions first, as in the run: they decide the work type's stages and whether it is read-only.
        blockers = extension_blockers(
            registry, default_registry(), task["repository"], declared_extensions(repository), work_type,
            context_kinds=[entry.get("kind") for entry in task_document.get("context") or [] if isinstance(entry, dict)],
        )
        if blockers:
            return blockers
        manifest_path = repository_manifest_path(repository)
        manifest = (load_yaml(manifest_path) if manifest_path.is_file() else None) or {}
        blockers = entry_blockers(task_document, manifest, default_registry())
        if blockers:
            return blockers
        context = build_task_context(repository, task_path, root / "task-context.json", registry_path=registry)
        blockers = architecture_coverage_blockers(context)
        # The sandbox the run would get (esc_exec.sandbox): bubblewrap missing or an unknown access level blocks
        # here, before dispatch, and prerequisites are judged against the environment the gates would really see.
        try:
            gate_env = run_sandbox(registry, task["repository"], repository, repository, work_type).env or None
        except SandboxError as exc:
            return [*blockers, str(exc)]
        if not is_read_only(work_type):
            state, lines, _ = trust_status(registry, task["repository"], repository)
            if state != "trusted":
                heading = "never approved to run commands" if state == "untrusted" else "commands changed since approval"
                machine = load_machine(registry)
                phone = (
                    "; or start the run and approve on your paired phone"
                    if machine is not None and machine.paired else ""
                )
                blockers.append(
                    f"repository {task['repository']}: {heading} ({len(lines)} line(s)); "
                    f"review and approve with: esc-exec trust {task['repository']}{phone}"
                )
        if is_read_only(work_type):
            return blockers  # no verification gates run for read-only work, so no prerequisites to check
        plan = build_verification_plan(repository, task_path, root / "verification-plan.json")
        if work_type == "refactor":
            blockers += plan_blockers(plan)  # the static half of baseline_capture; running it is the run's job
        blockers += check_prerequisites(plan, repository, env=gate_env)
        return blockers
