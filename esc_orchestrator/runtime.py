from __future__ import annotations

import logging
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable

from esc_exec.baseline import baseline_blockers, plan_blockers
from esc_exec.bridge import load_machine
from esc_exec.bridge_relay import RelayError, ask_phone_to_trust
from esc_exec.claude_client import ClaudeCodeClient
from esc_exec.claude_code_adapter import ClaudeCodeAdapter
from esc_exec.codex_adapter import CodexAdapter, CodexClient
from esc_exec.dependencies import refresh_stale_dependency_graph
from esc_exec.context_entries import entry_blockers
from esc_exec.environment import check_prerequisites
from esc_exec.extension_loading import extension_blockers, work_type_source
from esc_exec.extensions import CORE, default_registry
from esc_exec.grounding import (
    count_references,
    grounding_blockers,
    is_documentation,
    non_documentation_changes,
)
from esc_exec.indexing import refresh_stale_indexes
from esc_exec.json_io import write_json
from esc_exec.manifests import declared_extensions, repository_manifest_path
from esc_exec.opencode_adapter import OpenCodeAdapter, OpenCodeClient
from esc_exec.procedures import procedure_for
from esc_exec.read_only import changed_paths, effective_policy, is_read_only, state_violations
from esc_exec.registry import resolve_route
from esc_exec.sandbox import run_sandbox
from esc_exec.task_context import build_task_context, build_verification_plan
from esc_exec.trust import UntrustedRepositoryError, require_trust
from esc_exec.verification_execution import execute_verification_plan
from esc_exec.worktree import repository_state, verification_root, worktree_changed_paths
from esc_exec.yaml_io import load_yaml, write_yaml
from esc_orchestrator.application.doctor import architecture_coverage_blockers
from esc_orchestrator.domain.intents import procedure_verb

# escape-ai's own files; changes there are the tool working, never the user's uncommitted work.
_TOOL_OWNED = (".esc-ai/", ".orchestrator/")


class RunBlockedError(Exception):
    """Common base for every reason `_AdapterRuntime.execute` stops a run and records blockers rather than a bare
    error: the pre-dispatch gates below, and the post-run read-only check. Carries one blocker string per distinct
    problem so `Scheduler._work` can name each one in the run's checkpoint. It checks
    `isinstance(exc, RunBlockedError)` once instead of growing a per-subclass chain."""

    def __init__(self, blockers: list[str]):
        self.blockers = blockers
        super().__init__("; ".join(blockers))


class BaselineError(RunBlockedError):
    """A `refactor` cannot be judged: there is no runnable check, the checkout has uncommitted changes the agent's
    worktree will not contain, or the untouched code already fails its own checks. Raised before the agent is
    dispatched, so nothing is spent on a refactor that could not be shown to preserve behaviour."""


class DocumentGroundingError(RunBlockedError):
    """A `document` run changed something that is not documentation, or wrote documentation that points at files
    that do not exist. Raised before verification, so the run fails with each problem named."""


class ReadOnlyViolationError(RunBlockedError):
    """A `plan` or `investigation` run changed the repository. The run is failed and the files are named; nothing
    is reverted automatically, because an automatic revert would itself be a destructive edit to the checkout."""


class PreDispatchBlockerError(RunBlockedError):
    """
    Common base for every "don't even dispatch the agent" gate `_AdapterRuntime.execute`
    runs before `self.adapter.execute(...)` -- currently architecture-coverage gaps
    (`ArchitectureCoverageError`) and unsatisfied environment prerequisites
    (`EnvironmentPrerequisiteError`). Carries one blocker string per distinct gap
    (not just a single opaque message) so `Scheduler._work`'s existing
    exception-driven checkpoint path can name each one individually, the same way a
    not-clean verification result already does. `Scheduler._work` checks
    `isinstance(exc, PreDispatchBlockerError)` once, rather than growing a per-subclass
    isinstance chain every time a new pre-dispatch gate is added.
    """


class ArchitectureCoverageError(PreDispatchBlockerError):
    """
    Raised when a task's declared architecture coverage isn't complete -- a
    referenced doc doesn't exist at all, or exists but is still `status: stub`, not
    yet promoted `active` (see plan/active/headless-backdoor-mode.md). Never
    dispatches the adapter in this case: nothing should proceed on under-specified
    guidance when there's no human in a live onboarding conversation to notice the
    gap.
    """


class EnvironmentPrerequisiteError(PreDispatchBlockerError):
    """
    Raised when a task's verification gates declare external prerequisites (env
    vars, TCP services, credential files -- see `esc_exec.environment.
    check_prerequisites`) that aren't satisfied in the current environment. Raised
    strictly before `self.adapter.execute(...)` -- see
    plan/active/pre-flight-doctor-and-gate-prerequisites.md: the whole point is to
    catch a wasted, subscription-metered dispatch before it happens, not after a
    gate command fails deep in a real run.
    """


class RepositoryTrustError(PreDispatchBlockerError):
    """
    Raised when the repository's command surface (its setup, inheritance and gate commands, and the scripts and
    wrapper they depend on) is not exactly what the operator approved -- see esc_exec.trust and
    plan/active/repository-trust.md. Nothing of the repository runs: no baseline, no agent, no gate. The blockers
    carry the full surface (never approved) or the diff (changed) and the command that approves it.
    """


class ExtensionBlockerError(PreDispatchBlockerError):
    """
    Raised when the extensions a run needs are not usable here (esc_exec.extension_loading): one the repository
    declares is missing, the wrong version, not enabled for this repository, changed since it was approved, or failed
    to load; or the task's work type belongs to an extension the repository does not declare. Checked before
    anything of the repository runs, because an extension's work type decides the stages that follow.
    """


class TaskContextError(PreDispatchBlockerError):
    """A task's `context:` entries are malformed, name a context command the repository does not declare, or use a
    provider no loaded extension offers (esc_exec.context_entries)."""


class ExtensionStageError(RunBlockedError):
    """An extension's stage hook returned blockers: the stage (a gate, usually) did not pass. A `before` hook's
    blockers stop the run before dispatch; an `after` hook's fail it after the agent ran."""


class IndexRefreshError(PreDispatchBlockerError):
    """
    Raised when stale repository indexes were regenerated but could not be committed. The run's worktree branches
    from the live checkout's HEAD, so uncommitted indexes would pass the pre-dispatch check while the agent still
    read the stale ones; blocking is safer than running on a different picture of the repository.
    """


logger = logging.getLogger(__name__)

# One phone question at a time: runs waiting on the same repository share one answer instead of each sending its
# own request, and the paired phones' sign counts (bridge/machine.json) are never saved by two answers at once.
_PHONE_LOCK = threading.Lock()


def require_trust_or_ask_phone(registry: Path, repository_id: str, repository: Path) -> None:
    """
    `require_trust`, except that when a phone is paired (`esc-exec bridge pair`) an unapproved surface is sent to it
    and the run waits for the operator's passkey-signed answer (esc_exec.bridge_relay) instead of failing. Only a
    verified approval of exactly the current surface lets the run continue; a denial, an expired or unverifiable
    answer, or an unreachable relay blocks it as before, with what the phone said. Other runs keep their workers.
    """
    try:
        require_trust(registry, repository_id, repository)
        return
    except UntrustedRepositoryError as exc:
        lines = str(exc).splitlines()
        state = load_machine(registry)
        if state is None or not state.paired:
            raise RepositoryTrustError(lines) from exc
    with _PHONE_LOCK:
        try:
            require_trust(registry, repository_id, repository)
            return  # approved while this run waited for the lock
        except UntrustedRepositoryError as exc:
            lines = str(exc).splitlines()
        logger.warning("repository %s: commands not approved; asked your phone and waiting for its answer",
                       repository_id)
        try:
            outcome = ask_phone_to_trust(registry, repository_id, repository, report=logger.info)
        except (RelayError, UntrustedRepositoryError) as exc:
            raise RepositoryTrustError([*lines, f"asking your phone failed: {exc}"]) from exc
        if outcome.decision != "approve":
            raise RepositoryTrustError([*lines, f"your phone: {outcome.detail}"])
        logger.warning("repository %s: %s", repository_id, outcome.detail)
    try:
        require_trust(registry, repository_id, repository)
    except UntrustedRepositoryError as exc:
        raise RepositoryTrustError(str(exc).splitlines()) from exc


def refresh_and_commit_stale_indexes(repository: Path, task_id: str) -> list[Path]:
    """
    Regenerate indexes and the dependency graph when they are only stale or missing (see
    `esc_exec.indexing.refresh_stale_indexes` and `esc_exec.dependencies.refresh_stale_dependency_graph`) and commit
    exactly those files on the checked-out branch, so the task's worktree sees them. Nothing else is staged or
    committed: any other work in the checkout is left as it is. Returns the files committed (or regenerated, when
    the repository is not a git checkout). Invalid indexes are left for `build_task_context` to report.
    """
    changed = refresh_stale_indexes(repository)
    graph = refresh_stale_dependency_graph(repository)
    if graph is not None:
        changed.append(graph)
    if not changed or not _is_git_checkout(repository):
        return changed
    relative = [str(path.resolve().relative_to(repository.resolve())) for path in changed]
    message = f"chore(esc-ai): regenerate stale repository indexes before {task_id}"
    for command in (["git", "add", "--", *relative], ["git", "commit", "--quiet", "-m", message, "--", *relative]):
        result = subprocess.run(command, cwd=repository, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise IndexRefreshError([
                f"regenerated stale indexes ({', '.join(relative)}) but could not commit them: {detail}"
            ])
    return changed


def _is_git_checkout(repository: Path) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], cwd=repository, capture_output=True, text=True, check=False
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


class _AdapterRuntime:
    """
    Shared `Runtime.execute(contracts) -> Path` glue: write the in-memory portable
    contracts to temp YAML, build the verification plan, delegate to whichever
    adapter this runtime wraps, then independently execute that plan's gates
    ourselves -- the agent's own report of what it did is never the authoritative
    result (see plan/active/task-orchestration-and-verification-loop.md). Provider-
    agnostic -- unlike tools_for_policy/token translation, nothing here depends on
    which agent runtime did the actual editing.
    """
    adapter: Any
    registry: Path

    def execute(self, contracts: dict[str, Any]) -> Path:
        """
        Core steps every run takes, around the stages of the task's procedure (esc_exec.procedures): before
        dispatch, the effective policy, trust, index refresh, the task context and its architecture coverage, and
        for work that may edit the verification plan and its prerequisites; then each stage's `before` hook in
        procedure order, the dispatch, and each stage's `after` hook in procedure order. Read-only work also gets
        the before/after state backstop. Which stages run is the procedure's to say, never this method's
        (plan/active/extension-api.md step 1).
        """
        work_type = contracts["task"]["task"].get("work_type")
        repository_id = contracts["task"]["task"]["repository"]
        repository = resolve_route(self.registry, "repositories", repository_id)
        # Extensions first (plan/active/extension-api.md step 4): an extension's work type decides the stages, and
        # whether it is read-only, so nothing below can be judged until the extensions this run needs are loaded
        # and allowed here. Only enabled extensions, at their approved code, are ever imported.
        registry = default_registry()
        blockers = extension_blockers(
            self.registry, registry, repository_id, declared_extensions(repository), work_type,
            context_kinds=_context_kinds(contracts["task"]),
        )
        if blockers:
            raise ExtensionBlockerError(blockers)
        # The task's context entries (step 5): their kinds exist and their commands are the repository's declared
        # ones. Running them is the adapter's, just before the agent; a malformed entry stops the run here.
        manifest_path = repository_manifest_path(repository)
        manifest = (load_yaml(manifest_path) if manifest_path.is_file() else None) or {}
        context_blockers = entry_blockers(contracts["task"], manifest, registry)
        if context_blockers:
            raise TaskContextError(context_blockers)
        read_only = is_read_only(work_type)
        # The authoritative place the policy is decided: every submitted task (the CLI, `api.py`'s POST /tasks,
        # automatic advancement) passes through here, so a read-only work type cannot be run with edit rights by
        # supplying a permissive policy from somewhere else.
        contracts = {**contracts, "policy": effective_policy(contracts["policy"], work_type)}
        if work_type_source(work_type) == CORE:
            procedure = procedure_for(procedure_verb(work_type))
        else:
            procedure = registry.procedure_for(work_type)
        stages = [_runner_for(stage.name, registry) for stage in procedure]
        stages = [runner for runner in stages if runner is not None]
        with TemporaryDirectory() as temp:
            root = Path(temp)
            paths = {}
            for kind in ("task", "workspace", "adapter", "policy"):
                paths[kind] = root / f"{kind}.yaml"
                write_yaml(paths[kind], contracts[kind])
            ctx = RunContext(
                contracts=contracts, registry=self.registry, repository=repository, root=root, paths=paths,
                work_type=work_type, read_only=read_only,
            )
            if not read_only:
                # Before anything of the repository runs (baseline, setup, gates): only commands the operator
                # approved, exactly as they are now (esc_exec.trust), or approved on the paired phone while the run
                # waits. Read-only runs execute no gates; their adapter still checks any worktree setup it would run.
                require_trust_or_ask_phone(self.registry, ctx.task_id_repository, repository)
            # Coverage gate before any agent work happens -- see
            # plan/active/headless-backdoor-mode.md task 1. build_task_context runs
            # again inside the adapter itself for the real instruction bundle; a
            # second cheap, local-file-only call here is accepted so the gate can
            # run strictly before dispatch, not after inspecting the adapter's
            # internal state. It runs for every work type, including those whose
            # procedure does not list `architecture_gate` (`document`): the gate's
            # interactive half is a planning-time stage, this check is the core's.
            # Indexes go stale whenever a merged change adds or removes source files; regenerate and commit
            # them here rather than failing the run (see plan/active/escape-ai-improvements.md #11).
            refresh_and_commit_stale_indexes(repository, contracts["task"]["task"]["id"])
            context = build_task_context(
                repository, paths["task"], root / "task-context.json", registry_path=self.registry
            )
            blockers = architecture_coverage_blockers(context)
            if blockers:
                raise ArchitectureCoverageError(blockers)
            if not read_only:
                ctx.plan = build_verification_plan(repository, paths["task"], root / "verification-plan.json")
                # Pre-flight environment check -- see
                # plan/active/pre-flight-doctor-and-gate-prerequisites.md. Resolves the
                # plan's declared gate prerequisites (env vars, TCP services, credential
                # files) against the real local environment before spending a real,
                # subscription-metered agent dispatch on a task whose build can't even
                # resolve its dependencies or reach the services it needs.
                # Judged against the environment the gates will really get: a sandboxed run's is cleared.
                gate_env = run_sandbox(
                    self.registry, ctx.task_id_repository, repository, repository, work_type,
                ).env or None
                prerequisite_blockers = check_prerequisites(ctx.plan, repository, env=gate_env)
                if prerequisite_blockers:
                    raise EnvironmentPrerequisiteError(prerequisite_blockers)
            for runner in stages:
                runner.before(self, ctx)
            if read_only:
                ctx.before = repository_state(repository)
            ctx.run_dir = self.adapter.execute(
                paths["task"], paths["workspace"], paths["adapter"], paths["policy"]
            )
            for runner in stages:
                runner.after(self, ctx)
            if read_only:
                # No verification gates for read-only work (its procedure has no `verify` stage: nothing was
                # supposed to change, and a test run can itself write build output that would read as a violation).
                # Instead the backstop: compare the repository before and after, whatever the adapter and policy.
                after = repository_state(repository)
                violations = state_violations(ctx.before, after)
                check = {"checked": ctx.before is not None and after is not None, "violations": violations}
                write_json(ctx.run_dir / "read-only-check.json", check)
                if violations:
                    raise ReadOnlyViolationError([
                        f"a read-only {work_type} run changed the repository: {violation}" for violation in violations
                    ])
            return ctx.run_dir

    @staticmethod
    def _check_grounding(repository: Path, task_id: str, run_dir: Path, before: dict[str, Any] | None) -> None:
        """The `grounding_check` stage, between implement and verify: only documentation may have changed, and
        every file the changed documentation points at must exist in the tree the agent changed. Raises
        DocumentGroundingError; otherwise records what was checked with the run. Proves references resolve, not
        that the prose is accurate (esc_exec.grounding)."""
        root = verification_root(repository, task_id, run_dir)
        if root != repository:  # the agent edited a worktree: what it changed is the branch's diff
            changed = sorted(path for path in worktree_changed_paths(repository, task_id) if not path.startswith(_TOOL_OWNED))
        else:  # it edited the live checkout: what it changed is what differs from before the run
            changed = changed_paths(before, repository_state(repository))
        blockers = [f"a document run changed a file that is not documentation: {path}" for path in non_documentation_changes(changed)]
        documents: dict[str, str] = {}
        for path in changed:
            target = root / path
            if is_documentation(path) and target.is_file():
                try:
                    documents[path] = target.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue  # a binary asset under docs/ (an image): nothing to extract references from
        exists = lambda reference: (root / reference).exists()  # noqa: E731 -- a one-line closure over `root`
        blockers += grounding_blockers(documents, exists)
        write_json(run_dir / "grounding-check.json", {
            "documents": sorted(documents), "references_checked": count_references(documents, exists), "blockers": blockers,
        })
        if blockers:
            raise DocumentGroundingError(blockers)

    @staticmethod
    def _capture_baseline(
        repository: Path, plan: dict[str, Any], contracts: dict[str, Any], root: Path, registry: Path,
    ) -> dict[str, Any]:
        """The `baseline_capture` stage: run the task's checks against the untouched code before dispatch and refuse
        the refactor unless that baseline is meaningful (esc_exec.baseline). Raises BaselineError."""
        blockers = plan_blockers(plan)
        if blockers:
            raise BaselineError(blockers)
        state = repository_state(repository)
        uncommitted = sorted(path for path in (state or {"files": {}})["files"] if not path.startswith(_TOOL_OWNED))
        if uncommitted:
            shown = ", ".join(uncommitted[:5]) + (f" and {len(uncommitted) - 5} more" if len(uncommitted) > 5 else "")
            raise BaselineError([
                f"the checkout has uncommitted changes ({shown}); the agent starts from the last commit, so the "
                "baseline would not describe what it starts from -- commit or stash them first"
            ])
        baseline_dir = repository / ".esc-ai" / "runs" / f"baseline-{contracts['task']['task']['id']}-{uuid.uuid4().hex[:8]}"
        baseline_dir.mkdir(parents=True)
        sandbox = run_sandbox(
            registry, contracts["task"]["task"]["repository"], repository, repository, contracts["task"]["task"].get("work_type"),
        )
        baseline = execute_verification_plan(plan, repository, baseline_dir, relative_to=repository, sandbox=sandbox)
        blockers = baseline_blockers(baseline)
        if blockers:
            raise BaselineError(blockers)
        return baseline


@dataclass
class RunContext:
    """What one run's stages share: the contracts and where they were written, the repository, and what earlier
    steps produced (the verification plan, the run directory, a before-state, a baseline)."""
    contracts: dict[str, Any]
    registry: Path
    repository: Path
    root: Path
    paths: dict[str, Path]
    work_type: str | None
    read_only: bool
    plan: dict[str, Any] | None = None
    run_dir: Path | None = None
    before: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None

    @property
    def task_id_repository(self) -> str:
        return self.contracts["task"]["task"]["repository"]

    @property
    def task_id(self) -> str:
        return self.contracts["task"]["task"]["id"]

    @property
    def changed_root(self) -> Path:
        """The tree the agent changed, once it has run: its worktree when it worked in one, else the live checkout.
        What a stage after dispatch should read the agent's output from (the verify stage tests the same tree)."""
        if self.run_dir is None:
            return self.repository
        return verification_root(self.repository, self.task_id, self.run_dir)


def _noop(runtime: "_AdapterRuntime", ctx: RunContext) -> None:
    return None


@dataclass(frozen=True)
class StageRunner:
    """A runtime stage's implementation: `before` runs before the agent is dispatched, `after` once it returns,
    each in the order the procedure lists its stages. Planning-time stages (route, scope_declare, objective_gate,
    plan_produce, root_cause) and `report` have no runner: they happen outside a run."""
    before: Callable[["_AdapterRuntime", RunContext], None] = _noop
    after: Callable[["_AdapterRuntime", RunContext], None] = _noop


def _baseline_before(runtime: "_AdapterRuntime", ctx: RunContext) -> None:
    ctx.baseline = runtime._capture_baseline(ctx.repository, ctx.plan, ctx.contracts, ctx.root, ctx.registry)


def _grounding_before(runtime: "_AdapterRuntime", ctx: RunContext) -> None:
    ctx.before = repository_state(ctx.repository)


def _grounding_after(runtime: "_AdapterRuntime", ctx: RunContext) -> None:
    runtime._check_grounding(ctx.repository, ctx.task_id, ctx.run_dir, ctx.before)


def _verify_after(runtime: "_AdapterRuntime", ctx: RunContext) -> None:
    write_json(ctx.run_dir / "verification-plan.json", ctx.plan)
    # Verify the tree the agent actually changed: a run that edited a disposable worktree has its changes
    # only there until a human promotes them, so running the gates in the live checkout would test the
    # code as it was BEFORE the agent started. The plan itself is built from the live checkout above, so
    # an agent cannot rewrite its own gates by editing the verification profile in its worktree.
    verify_root = verification_root(ctx.repository, ctx.task_id, ctx.run_dir)
    # The gates run the repository's own scripts, which the agent may just have edited: they get the same
    # sandbox as the agent (esc_exec.sandbox), never the operator's credentials.
    gate_sandbox = run_sandbox(ctx.registry, ctx.task_id_repository, ctx.repository, verify_root, ctx.work_type)
    execute_verification_plan(ctx.plan, verify_root, ctx.run_dir, relative_to=ctx.repository, sandbox=gate_sandbox)
    if ctx.baseline is not None:
        # Kept with the run as the record of what "behaviour unchanged" meant for this refactor.
        write_json(ctx.run_dir / "baseline-verification-result.json", ctx.baseline)


# The runtime stages, by name (esc_exec.procedures). `architecture_gate`'s run-time check is a core step every run
# takes (see execute); `implement` only grants edit rights, which effective_policy already decides.
STAGE_RUNNERS: dict[str, StageRunner] = {
    "architecture_gate": StageRunner(),
    "implement": StageRunner(),
    "baseline_capture": StageRunner(before=_baseline_before),
    "grounding_check": StageRunner(before=_grounding_before, after=_grounding_after),
    "verify": StageRunner(after=_verify_after),
}


def _context_kinds(task_document: dict[str, Any]) -> list[Any]:
    return [entry.get("kind") for entry in task_document.get("context") or [] if isinstance(entry, dict)]


def _extension_hook(stage_name: str, hook, when: str) -> Callable[["_AdapterRuntime", RunContext], None]:
    """An extension stage's hook (esc_exec.extensions.StageHooks), called with the run's context. It returns None or
    a list of blockers; blockers stop the run (before dispatch) or fail it (after)."""
    def run(runtime: "_AdapterRuntime", ctx: RunContext) -> None:
        blockers = hook(ctx)
        if blockers:
            lines = [f"{stage_name}: {blocker}" for blocker in blockers]
            raise ExtensionBlockerError(lines) if when == "before" else ExtensionStageError(lines)
    return run


def _runner_for(stage_name: str, registry) -> StageRunner | None:
    """The core's runner for a core stage, or one built from an extension stage's hooks; None for a stage that has
    nothing to do during a run (planning-time stages, `report`)."""
    if stage_name in STAGE_RUNNERS:
        return STAGE_RUNNERS[stage_name]
    hooks = registry.stage_hooks.get(stage_name)
    if hooks is None:
        return None
    return StageRunner(
        before=_extension_hook(stage_name, hooks.before, "before") if hooks.before else _noop,
        after=_extension_hook(stage_name, hooks.after, "after") if hooks.after else _noop,
    )


class OpenCodeRuntime(_AdapterRuntime):
    def __init__(self, server: str, registry: Path):
        self.adapter = OpenCodeAdapter(OpenCodeClient(server), registry)
        self.registry = registry


class ClaudeCodeRuntime(_AdapterRuntime):
    def __init__(self, registry: Path, binary: str = "claude"):
        self.adapter = ClaudeCodeAdapter(ClaudeCodeClient(binary), registry)
        self.registry = registry


class CodexRuntime(_AdapterRuntime):
    def __init__(self, registry: Path, binary: str = "codex"):
        self.adapter = CodexAdapter(CodexClient(binary), registry)
        self.registry = registry
