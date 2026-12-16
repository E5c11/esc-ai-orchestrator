# escape-ai — extension API

**Status:** Active, started 2026-12-16. Owner decision the same day.

## Why

escape-ai is built for coding. Some work that needs its procedures (fixed stages, real gates, resumable runs) is not
coding, or is specific to one organisation: the first case is a content audit for a private repository, where the
gates are judgment checks answered by an independent reviewer. That work should not be built into the core, and the
core should not have to change for each such use.

So: universal fixes go into the core, as before, and anything specific is an **extension**, an installed Python
package that adds work types, stages, context providers and gates through a small, versioned API. The core's own work
types are registered through the same API, so it is exercised by every run.

## Decisions (owner, 2026-12-16)

- **The unit is an installed package, not a repository.** A repository may hold several extension packages (one per
  product), each with its own name prefix, version and required API range; packages may depend on each other like any
  Python package. There is no central extensions repository or intermediate layer: every extension plugs into the core.
- **Discovery by entry points.** A package registers `register(api)` under the entry-point group `esc_ai.extensions`.
- **Only installed code is trusted.** A target repository can never load code into escape-ai; it can only declare
  which extensions it needs (`esc-execution.yaml` `extensions:`), and a run fails before dispatch when one is missing
  or the wrong version.
- **Installing is not trusting.** An extension runs only when the operator has enabled it, pinned to its exact code,
  for named repositories (gates below, built in step 3).
- **Names are prefixed** (`acme:review`); a clash between two extensions, or with the core, is an error at load.
- **The procedure contract still holds** (VISION.md): an extension's work type is built from stages and must keep
  `verify` and `report`; a write procedure has `implement`; a read-only one has none. The core checks this at load.
- **Configuration before code.** What can be declared in a repository's `.esc-ai/` (task templates, context commands,
  gate commands, a result schema) is configuration, in the core; an extension is for behaviour the core cannot express.
- **Code that judges a run lives outside the repository the agent edits.** Gate commands run from the base commit, not
  from the agent's worktree (step 7).

## Finding: procedures are descriptive today

`esc_exec.procedures.PROCEDURES` lists each work type's stages, but nothing executes from it: the CLI renders and
checks it, while `esc_orchestrator.runtime._AdapterRuntime.execute` runs the stages as hard-coded branches
(`if work_type == "refactor"`, `"document"`, read-only). An extension cannot add a stage until stages are executable.
Step 1 is that refactor, with no behaviour change.

## Steps

1. **Executable stages.** Each runtime stage gets an implementation taking one `RunContext` (contracts, repository,
   run directory, sandbox, plan, results so far); `execute` walks `procedure_for(work_type)`. The implicit steps that
   are not stages today (trust, index refresh, prerequisites, the read-only backstop) become core steps every run
   takes, around the stages. Planning-time stages (`route`, `scope_declare`, `objective_gate`, `plan_produce`) keep
   running at planning time. Done when every existing test passes unchanged and the run records are identical.
   *Done 2026-12-16 (branch `extension-api-stages`); verified by the test suite, not by comparing run records.*
2. **Registry.** `esc_exec.extensions`: work types, stages (a gate is a stage of kind `gate`; an extension's stage
   carries before/after hooks) and context providers, with the procedure-contract checks at registration; the core
   registers its own through it, and `PROCEDURES` is the core's view of the registry. Result handlers come with
   step 8. *Done 2026-12-16 (execution framework, branch `extension-registry`); the runtime does not yet run an
   extension stage's hooks (step 4).*
3. **Discovery, versioning and gates.** Entry-point loading, `API_VERSION` and each extension's required range,
   prefixes, clash errors; `esc-exec extensions` (beside `esc-exec trust`) shows each extension, its package and
   whether it is enabled.
   The gates (owner, 2026-12-16):
   1. **Enabled by name.** Only extensions the operator has enabled (`escape-ai extensions enable <name>`) are
      imported; anything else installed under `esc_ai.extensions`, such as a package pulled in as a dependency, is
      listed as installed, not enabled, and never imported.
   2. **Pinned to its code.** Enabling records the package version and a hash of its installed files; a change
      (upgrade or tampering) disables it until approved again, through the same approval as repository trust
      (`repository-trust.md`), paired phone included.
   3. **Per repository.** An extension is enabled for named repositories; a task in any other repository cannot reach
      its work types or stages, whatever the repository's configuration or the task asks for. A repository may declare
      what it needs (step 4) but never installs or enables anything.
   4. **Core rules at load.** The procedure contract, the operator's policy as a ceiling on the agent's permissions,
      and gate commands from the base commit (step 7) are checked when the extension loads; one that fails them is
      not loaded.

   *Done 2026-12-16 (execution framework, branch `extension-registry`, `esc_exec.extension_loading`), except:*
   - *Phone approval of an extension: enabling is terminal-only for now. The phone needs a new request kind in the
     bridge and the phone app; until then an extension can only be enabled at the machine.*
   - *Gate 4's policy ceiling holds by construction (the API has no way to grant permissions); gate commands from
     the base commit are step 7.*
   - *Loading in runs, the per-repository check at dispatch and running hooks: done in step 4.*

   **Known limit.** An enabled extension's own Python runs in-process with escape-ai's rights: the gates decide whether
   it runs, not what it can do once running (calls it makes through the API, such as commands and sub-sessions, go
   through the sandbox as usual). Acceptable while extensions come from the operator. Future step, not planned yet:
   run extension code in a separate process inside the sandbox, with declared access.
4. **Repositories declare what they need.** `esc-execution.yaml` `extensions: [name>=x]`; the doctor and dispatch
   check it. *Done 2026-12-16 (execution framework `extension-registry`, orchestrator `extension-api-stages`):*
   - *a run loads every enabled extension at its approved code before anything else, and is blocked before
     dispatch when a declared extension is missing, the wrong version, not enabled for the repository, changed, or
     fails to load; `task doctor` reports the same. An extension is checked only by a run that uses it (its work
     type or a context kind), so declaring one never stops a repository's other work on a machine without it;*
   - *a task's `work_type` may be an extension's (`acme:audit`), only if its repository declares that extension;
     its procedure comes from the registry and its stages' hooks run before and after dispatch in procedure order.
     A hook returns blockers to stop (before) or fail (after) the run. A read-only extension work type gets the
     core's read-only enforcement;*
   - *not yet: planning (`escape-ai` verbs, the AI planner) only produces core work types, so an extension's task is
     written by hand or, after step 6, from a template.*
5. **Context providers.** A task's `context:` entries (core: a command whose JSON output goes into the agent's
   context; extensions may add kinds). Replaces long prose objectives that tell the agent which documents to read.
   *Done 2026-12-16 (execution framework `extension-registry`, orchestrator `extension-api-stages`):*
   - *core kind `command` names a command the repository declares (`esc-execution.yaml` `context_commands`), which
     makes it part of the approved command surface (added only when declared, so existing approvals stand); the task
     adds arguments. It runs in the live checkout, inside the run's sandbox, and must print JSON;*
   - *an extension kind (`acme:rules`) calls the provider with the entry's `params` and the task;*
   - *entries are checked before dispatch (and by `task doctor`), provided by every adapter just before the agent,
     recorded under `<run>/context/`, and put in the prompt in full; over 300k characters is an error, never a
     silent cut;*
   - *not yet: a context command runs from the live checkout, not the base commit (step 7), and its arguments come
     from the task, so an approved command that interprets its arguments as code (a bare `node`) is the operator's
     choice to approve.*
6. **Task templates** (`content-audit-dogfooding-gaps.md` #9): `template:` plus `params:`, shared includes, resolved at
   dispatch.
7. **Gates from the base commit.** A gate's command and the files it runs are taken from the run's base revision, so an
   agent cannot pass by editing a checker in its worktree.
8. **Structured result and usage per run** (gaps #10, #12): the task declares a result schema; tokens and wall-clock per
   run are recorded.
9. **Independent sub-session** (gap #4): a fresh session that sees only the inputs it is given and writes an output
   checked against a declared schema, recorded with its transcript and usage, covered by limit handling. A core
   primitive; how many runs, and how disagreements are settled, is up to the stage that uses it.
10. **Sample extension and conformance tests.** A public example package under `examples/`, and a test kit every
    extension's CI can run.

Steps 1–5 are the API; 6–9 are universal fixes the first extension needs; 10 proves it is generic. The remaining gaps
in `content-audit-dogfooding-gaps.md` (limits and resume, refused commands, state outside the repository, base on the
remote branch, the queue, several machines, provider qualification) stay in that plan.

## First extension

A private repository with one package to start, a content-audit work type whose stages are an independent judgment
review (step 9) and a gate over its answers. It is built against this API and holds nothing the core needs.
