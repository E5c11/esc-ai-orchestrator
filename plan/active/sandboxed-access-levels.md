# Sandboxed Access Levels — Plan

**Status:** Active
**Date:** 2026-12-12
**Objective:** Keep full autonomy inside a task's scope, but stop an agent (or a gate running scripts the
agent edited) from reaching the operator's credentials, other repositories, escape-ai's own configuration
or the operator's Claude history. Contain *what a run can reach*, not *how often it asks*.

## Why this is a separate plan

`done/pre-flight-consent-and-bounded-autonomy.md` decided: one consent per task, `bypassPermissions` inside it,
a short hard-deny list, and a disposable worktree as containment. Its layer 4 recorded, deliberately, that a
worktree "changes *where edits land*, not *what environment the task sees*": the run inherits the operator's
whole environment. A security audit on 2026-12-12 showed what that means in practice. A prompt-injected agent,
or a gate executing a `package.json` script the agent rewrote, runs with:

- the operator's GitHub token (org-admin scopes on the operator's machine), cloud credentials (client Google
  Cloud projects), `~/.ssh`, `~/.config/gh`, `~/.config/gcloud`;
- write access to the main checkout, `.git/hooks` (persistent code execution through Bash, which the
  `Edit(**/.git/**)` deny does not cover) and `~/.config/esc-ai/system.yaml` hooks;
- `~/.claude/history.jsonl` and `~/.claude/projects/` (every prompt and transcript, including client data);
- the client repository's own `.claude/settings.json` hooks and `.mcp.json` servers, and the operator's
  user-level MCP connectors.

This plan keeps every decision of the consent plan and replaces only layer 4's "environment is inherited".

## Design

### Access levels

| Level | What the run can reach | Default for |
|---|---|---|
| `read-only` | the repository read-only; a private sandbox home; network | `plan` / `investigation` work types (stricter of this and the configured level always wins) |
| `sandboxed` | its worktree read-write; the rest of the repository and `.git` read-only; a per-repository sandbox home; system directories and toolchains read-only; network | every repository unless marked otherwise |
| `trusted` | the operator's full environment (today's behaviour) | only repositories the operator marks, e.g. the escape-ai repositories themselves |

The level is **machine-local** (`~/.config/esc-ai/system.yaml`, `access:`), never read from the repository,
so a repository cannot declare itself trusted. Recorded in every `run.json` under `bindings.access_level`.

### Enforcement: bubblewrap, not the agent's own permission system

`bwrap` (unprivileged user namespaces) wraps **every process escape-ai starts for a run**: the agent CLI,
`worktree_setup` commands and every verification gate. One mechanism for all three adapters, independent of
any provider's permission model. Mounts are at the same absolute paths as on the host, so a worktree's `.git`
pointer and absolute paths in build files keep working.

- `/usr`, `/etc` read-only (`/bin`, `/lib`… as symlinks), `/run/systemd/resolve` for DNS, fresh `/proc`,
  `/dev`, `/tmp`.
- `$HOME` is a per-repository sandbox home (`~/.local/share/esc-ai/sandbox/<repository-id>/home`), so package
  caches persist between runs of the same repository but never cross between clients.
- Toolchains (Claude Code, Node, the JDK, …) are bound read-only from where their binaries actually resolve.
- Claude Code's login is the one host credential inside: `~/.claude/.credentials.json` bound read-write
  (token refresh) into the sandbox home. Nothing else from `~/.claude`.
- The environment is cleared and rebuilt from an allow-list (`PATH` restricted to visible directories,
  `HOME`, locale, `TERM`, `TZ`, `JAVA_HOME` when visible) plus the operator's explicit per-repository
  `env_passthrough`.
- `--die-with-parent`, `--new-session`, all namespaces unshared except network.

### Claude Code flags (all levels)

`--setting-sources user --strict-mcp-config --mcp-config '{"mcpServers":{}}'`: the repository's own
`.claude/settings.json` hooks and `.mcp.json` servers never load, and no MCP connector is reachable. Inside the
sandbox "user" is the empty sandbox home. `--restricted` (refuses `bypassPermissions`) and `--bare` (needs an
API key, never reads the subscription login) were checked against Claude Code 2.1.346 and do not fit.

### Explicit operator escape hatches (machine-local, visible)

Until scoped credentials exist, a repository whose gates genuinely need a credential or service gets it by
name in `system.yaml`: `env_passthrough: [VAR]` and `read_paths: [/abs/path]`. Visible, per repository, never
from the repository itself.

### Git inside the sandbox

A linked worktree's `git add` writes into the main repository's shared object store, so `.git/objects` (content-
addressed data, nothing executable) is writable again. Everything else of `.git` stays read-only: `hooks/`,
`config` (`core.hooksPath`, `core.fsmonitor`) and `info/` would give code execution on the operator's next git
command, and `refs/` would let the agent move `main`. The agent can stage, diff and inspect; it cannot commit.
escape-ai commits the task's worktree itself, outside the sandbox (`finalize_worktree`), and no prompt asks the
agent to commit.

### Toolchains

Binaries the agent and gates need (`claude`, `node`, `npm`, `java`, `git`, …) are resolved on the host `PATH` and
their installation made visible read-only. `JAVA_HOME`, `ANDROID_HOME` and `ANDROID_SDK_ROOT` are toolchain homes:
made visible and passed through. Anything else goes in the registry's `sandbox.toolchains`.

### Disk: shared read-only caches, one home per client

A private copy of every cache per repository would cost gigabytes each (13.6 GB of caches on the first machine).
Two measures, keeping the boundary that matters (one client's build scripts never plant what another's runs):

- **Shared read-only caches.** The operator's own caches are visible to every sandbox and writable by none:
  Gradle dependencies through Gradle's own `GRADLE_RO_DEP_CACHE`; each fully unpacked Gradle wrapper distribution;
  each provisioned Kotlin/Native compiler. Where a tool insists on writing beside what it reads (the wrapper's and
  Kotlin/Native's lock files, Kotlin/Native's per-target `klib/cache`), that one file or folder is private to the
  sandbox's group and the host's existing content is laid back over it read-only. Misses download into the group
  home. `sandbox.shared_caches: false` turns this off.
- **One sandbox home per client.** Repositories of one `ecosystem` share a home; a repository in none gets its
  own; a repository in several gets its own unless `sandbox.repositories.<id>.home_group` names one (no guessing
  which client it belongs to). Homes live under `sandbox.root`, else `$XDG_DATA_HOME/esc-ai/sandbox`, else
  `~/.local/share/esc-ai/sandbox`.
- **`esc-exec sandbox usage`** (size, last use, repositories, orphaned homes) and **`esc-exec sandbox prune
  GROUP… | --orphaned [--yes]`** (dry run unless `--yes`; refuses symlinks and names outside the root).

Measured 2026-12-12: ampm-backend compiles **offline** in a fresh sandbox, adding 52 KB of dependencies to its
client home; the remaining ~445 MB is Gradle's per-version working cache (not shareable read-only). A real
Kotlin/Native compile with the shared 2.1.20 compiler builds and runs; the host compiler's lock file is untouched.

Not shared, by design or for now: npm (no read-only cache mode) and Maven's local repository (Maven must write to
it), which live in the client home; `~/.konan/dependencies` (LLVM, sysroots: ~900 MB, downloaded once per client
home). bubblewrap ≥ 0.10 overlays would let every tool share its cache with a private write layer: use them when
the installed bwrap supports them.

Residual: a shared read-only cache lets a sandbox *read* what the operator has cached, including another client's
private artifacts (binaries, never credentials). `shared_caches: false` where that matters. Gradle expects its
read-only cache not to change while in use: a host build running at the same time can, rarely, fail a sandboxed
resolution; rerun.

### Pre-dispatch

`check_prerequisites` and `escape-ai task doctor` judge env prerequisites against the sandbox's environment: a
variable set on the host but not passed in blocks before dispatch, and the blocker names `env_passthrough`.
bubblewrap missing, or an unknown access level, is a doctor blocker too.

## Verified (2026-12-12)

- Real-bwrap tests: `~/.ssh` and `~/.claude/history.jsonl` invisible, the Claude login visible, a planted
  `GITHUB_TOKEN` absent, the worktree writable with `git add` working, the live checkout, `.git/hooks`,
  `.git/config` and branch refs not writable, `read-only` writes nothing, the sandbox home persists per repository.
- An orchestrator test runs a real gate sandboxed (no planted secret, no hook written), and fails when the same
  repository is marked `trusted` (so the test is not vacuous).
- One real Claude Code call (Haiku) through `ClaudeCodeClient` inside the sandbox: logged in, `mcp_servers: []`,
  only built-in plugins, `permissionMode: bypassPermissions`.
- Gradle 9.6 with JDK 21 and the Android SDK runs inside a sandbox for an Android repository.
- Shared caches: real-bwrap tests prove they are readable but never writable, and that lock files and new
  Kotlin/Native caches land in the group's private folder, not the host's.

## Non-goals (this step)

- Network egress filtering. The agent needs the model API; bwrap can only cut the network entirely.
  Restricting egress to the model API and package registries needs a proxy: a later step. With no
  credentials inside, what a hijacked run can exfiltrate is the repository content its model already sees.
- Codex and OpenCode under `sandboxed`. Codex runs its own sandbox and OpenCode is a long-running server
  escape-ai does not start; both **refuse** to run at a level other than `trusted` until wrapped (fail
  closed), rather than silently running unsandboxed.
- Repository trust (`esc-exec trust`), the boundary-action queue, scoped credentials, audit trail, budgets:
  later steps of the same roadmap.

## Tasks

All five done on branch `sandboxed-access-levels` in esc-ai-execution-framework and esc-ai-orchestrator.

1. `esc_exec.sandbox` (pure): levels, level resolution, bwrap argv, environment allow-list, toolchain mounts.
2. Registry: `access:` and `sandbox:` sections, validation, a read API.
3. Claude Code client and adapter: wrap the CLI, add the setting/MCP flags, sandbox `worktree_setup`, record
   the level; Codex/OpenCode refuse non-trusted levels.
4. Verification execution: run every gate through the same sandbox. Orchestrator: build it for the run and
   pass it to gates and the refactor baseline.
5. Tests: pure argv/env tests, plus a real-bwrap test (skipped without `bwrap`) proving the sandbox hides
   `~/.ssh`, drops a planted `GITHUB_TOKEN`, keeps the worktree writable, and refuses writes to the main
   checkout and `.git/hooks`.
