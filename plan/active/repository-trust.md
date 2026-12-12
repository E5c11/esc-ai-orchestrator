# Repository Trust — Plan

**Status:** Active
**Date:** 2026-12-12
**Objective:** escape-ai runs only the commands the operator approved for a repository, exactly as approved. A
repository changing what it makes escape-ai execute needs approval again, and the change is shown.

Step 2 of the security roadmap; step 1 is `sandboxed-access-levels.md` (what a run can *reach*). This step governs
*what runs at all*.

## The gap

A repository's own manifests decide what escape-ai executes on the operator's machine: `worktree_setup` (before
the agent starts), `worktree_inherit` (files copied from the checkout into the worktree), `final_checks` and every
component's verification gates. Before this step, whatever they said ran, unseen. The sandbox limits what those
commands reach, but they still run with the network and the Claude login. A client's commit, a merged pull
request or an accepted agent change could alter them, and the next task would just run the new version.

Found while building this: `copy_inherited_files` built its source as `repository / relative` with no
confinement, so `worktree_inherit: ["/home/<user>/.ssh/id_ed25519"]` (or `../../.config/gh/hosts.yml`, or a
symlink) would have been copied **on the host, before the sandbox exists**, into the worktree the agent reads.
Fixed: paths must resolve inside the repository (runtime refusal and manifest validation).

## Design

### The command surface (`esc_exec.trust.command_surface`)

Everything a repository makes escape-ai run, read from the live checkout (an agent's worktree edits cannot change
it until merged), deterministic, fingerprinted with SHA-256:

- `worktree_setup`, `worktree_inherit`, `final_checks`, every gate check of every component;
- what an approved command's behaviour depends on, so it cannot change behind the same command text:
  - the `scripts` of the `package.json` an npm/pnpm/yarn/bun command runs (`npm test` is whatever
    `scripts.test` says; `npm ci` runs the install lifecycle scripts);
  - the Gradle wrapper's `distributionUrl`/`distributionSha256Sum` and the hashes of `gradlew` and the
    wrapper jar (a changed URL is a different Gradle);
  - the hash of a repository script a command runs directly (`scripts/check.sh`, `python tools/x.py`).

Not covered, by design: the code those commands run (build scripts, tests, sources) and third-party packages'
install scripts. Pinning them would demand re-approval on every commit; containing them is the sandbox's job
(step 1), and a dependency gate is a later step.

### Approval (`esc-exec trust`)

- `esc-exec trust` — the state of every registered repository (trusted / changed / never approved).
- `esc-exec trust <repository>` — the first review shows the surface grouped by what each part does, each
  distinct command once; a later review shows only the diff (`+` added, `-` removed, `~` old -> new). Approving
  requires an interactive terminal and typing the repository id back: a script or an agent cannot pipe "y".
- `esc-exec trust <repository> --revoke`.
- Approval refuses if the repository changed between showing and approving: what is approved is what was seen.

Approvals are machine-local, `<registry dir>/trust/<repository>.json` (the full approved surface, so a change can
be shown as a diff), never in the repository. `~/.config` is not visible inside a sandbox (step 1), so a sandboxed
agent cannot approve its own change. An agent running at `trusted` could; that level is for the operator's own
repositories.

### Enforcement

- Orchestrator (`_AdapterRuntime.execute`): for every non-read-only run, before the baseline, the agent and the
  gates. A refusal is a `RepositoryTrustError` (a pre-dispatch blocker): the run's checkpoint carries the surface
  or diff and the approving command, and the `on_run_complete` hook fires as for any failed run.
- Claude Code adapter: before `worktree_inherit` and `worktree_setup` (covers direct adapter use and read-only
  runs that use a worktree). The approved fingerprint is recorded in `run.json` as `bindings.command_trust`.
- `escape-ai task doctor` reports an unapproved or changed repository as a blocker.

## Verified (2026-12-12)

- Unit tests: surface coverage and determinism; a changed `scripts.test` behind an unchanged `npm run test`
  changes the fingerprint and diffs to one `~` line; approve / change / revoke; approval refuses a surface that
  changed after it was shown; repository ids cannot escape the trust directory; the CLI refuses without a
  terminal and accepts only the repository id typed back.
- Adapter: an unapproved `worktree_setup` never runs and the agent never starts; a changed one is refused with
  the diff; `worktree_inherit` refuses absolute, `..` and symlinked paths that leave the repository.
- Orchestrator: an unapproved repository runs no agent and no gate; a gate changed after approval is blocked
  with the change shown.
- On the operator's real repositories: ampm-backend reviews as 27 distinct Gradle commands plus the pinned
  wrapper; a Node repository shows the npm script behind each command; ampm-kmp shows the Firebase configuration files
  it copies into every worktree and pins its launch-check script.

## Next (step 3)

A changed surface currently blocks the run until `esc-exec trust` is run at the machine. Step 3 queues it as a
boundary action instead: the run is parked, the operator gets a push notification with the diff and approves or
rejects from the phone; other work keeps running.
