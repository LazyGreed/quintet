# Runtime security

Scope: `quintet-rt` (`runtime/`), the optional runtime that runs a worker role on
a harness other than the coordinator's. Native-only installs do not use it.
Statements come from reading the code in `runtime/quintet_rt/` (`policy.py`,
`config.py`, `cli.py`, `adapters/`). Where something was observed by running it,
or is unverified, that is said. Architecture is in
[runtime-architecture.md](runtime-architecture.md), open issues in
[runtime-limitations.md](runtime-limitations.md).

## Threat model

Assets: files outside the worker's cwd, credentials of the operator's other
harnesses and accounts, other sessions' journals, and the state of other git
branches.

The adversary is a worker model that misbehaves. Causes include prompt
injection from repository content, a mistaken tool call, or a model that ignores
its role. The runtime assumes the harness binary itself is not malicious and that
the operator owns `runtime.json`.

Goals:

1. A read-only role (Vera, Iris, Nora) cannot modify anything.
2. A write role (Felix) modifies only its stream worktree and git data needed to
   commit.
3. A worker sees only the credential files of its own harness.
4. A worker cannot start further runtime workers.

Not goals: network egress control, protection from a malicious harness binary,
a defense against a local attacker who already runs as the operator's user,
resource limits (CPU, memory, disk) other than the 64 MiB `raw.jsonl` cap.

## Enforced

Enforcement comes from `bwrap` (bubblewrap) and from the supervisor, not from
instructions in the prompt.

| Surface | Mechanism | Evidence |
|---|---|---|
| Filesystem, read roles | `--ro-bind / /`, cwd bound read-only | `policy.sandbox_argv`. The doctor probe tries to write and must fail. |
| Filesystem, Felix | cwd bound read-write, everything else read-only; `/tmp` is a private tmpfs | same, plus a positive-control probe that must succeed |
| Home and sockets | tmpfs over `$HOME`, the passwd-database home, `/root`, `/run/user/*`, and all of `/run` (docker, dbus, ssh-agent sockets); the resolver files under `/run` are re-exposed read-only | `masked_dirs`, `resolver_paths` |
| Other sessions | tmpfs over the whole state directory, so no worker sees another session's journal or scratch credentials | `sandbox_argv(state_root=...)` |
| Namespaces | `--unshare-all` then `--share-net` (every namespace bwrap supports is unshared except the network); `--die-with-parent` | `sandbox_argv` |
| Git metadata | every role gets the repository readable; Felix can write `objects/`, `refs/`, `logs/` and its own `worktrees/<id>/`. `hooks/`, `config`, `info/`, `packed-refs`, `config.worktree` and the worktree pointer files (`.git`, `commondir`, `gitdir`) are forced read-only | `git_binds` |
| Environment | only `PATH`, `LANG`, `LC_ALL`, `TERM`, proxy variables (upper and lower case) and the adapter's API-key variables pass through; `HOME` and the harness config-dir variable point at the scratch home | `policy.clean_env`, `ENV_ALLOW` |
| Credentials in | a fresh `0700` scratch home per session, seeded only with the harness's allowlisted files (see below) | `seed_scratch` |
| Credentials out | change-only writeback with guards (see below) | `writeback` |
| Cwd containing credentials | refused with BLOCKED if the cwd is, or contains, `$HOME`, `/root`, `/run/user/*` | `check_cwd` |
| Config tampering | a write role's cwd must not contain a config path (global or project `runtime.json`), existing or not | `config.guard_cwd` |
| Recursion | `dispatch` and `resume` exit 3 when `QUINTET_WORKER` is set | [ADR 0007](adr/0007-recursion-guard.md) |

Fail closed: if `bwrap` is missing, the platform is not Linux, the probe finds a
read role able to write, or the positive control fails, `dispatch` exits 3
(BLOCKED) and `doctor` exits 3. There is no unsandboxed fallback and no override
flag ([ADR 0002](adr/0002-bwrap-sandbox-fail-closed.md)).

### Scratch credential home

Each session gets `sessions/<id>/home`, mounted as `/tmp/qhome`. Seeded files:

| Harness | File copied | Source |
|---|---|---|
| claude | `.credentials.json` | `~/.claude`, or the binding's `account` directory |
| pi | `auth.json` (not `models.json` or `settings.json`) | `~/.pi/agent`, or `account` |
| codex | `auth.json` | `~/.codex`, or `account` |
| agy | none; `GEMINI_API_KEY` from the environment only | not applicable |

Writeback (the harness may refresh a token) applies to the seeded files only and
copies a file back when its content changed. A file is refused unless it is a
regular file with one link, at most 1 MiB, opened with `O_NOFOLLOW`, and valid
JSON for `*.json`. The destination is written by atomic rename; a symlink or
special file at the destination is refused. A refusal is recorded as a `policy`
error event; it does not fail the session. See
[ADR 0003](adr/0003-scratch-credential-home.md).

## Advisory or harness-dependent

The sandbox is the authoritative boundary. Harness-side restrictions add a layer
for tool selection but are not trusted for filesystem safety.

| Harness | Tool restriction | How | Notes |
|---|---|---|---|
| claude | enforced by the harness | `--tools` allowlist (read: Read, Grep, Glob; write adds Edit, Write, Bash), `Agent` denied, `dontAsk`, no permission prompts, `--strict-mcp-config`, `--disable-slash-commands`, user settings only | harness version not enforced (see compatibility) |
| pi | enforced by the harness | `--tools` read, grep, find, ls (write adds edit, write, bash), lockdown flags | |
| codex | enforced by the harness, verified | `thread/start` requests `readOnly` or `workspace-write` with `networkAccess: false`; the adapter checks the echoed sandbox type, `networkAccess` and `approvalPolicy` and fails with a `policy` error if they differ; approval requests are always denied | the check does not yet compare `writableRoots` or `approvalsReviewer` |
| agy | advisory | `--mode plan` (read) and `--mode accept-edits` (write); `--dangerously-skip-permissions` is never used | no enforced agy-side restriction; the agy stream-json protocol is UNVERIFIED against the binary |

The prompt header states role, access and the no-delegation rule. That is
advisory text for every harness. `--owned PATH` entries are also advisory: they
appear in the prompt header, but the sandbox binds the whole cwd read-write for
Felix.

For codex, `network: false` is the harness's own policy inside a sandbox where
`bwrap` still shares the network. It was not observed in a live turn.

## Residual risks

1. **Network is shared.** `--share-net` is required because harnesses call
   provider APIs. A worker can reach any host the operator can, and can send
   data to it. Proxy variables pass through. No egress filtering exists.
2. **Scratch credentials are readable by the worker.** The harness reads its
   own token from `/tmp/qhome`, so a read-only role's `Read` tool can read it
   too, and a prompt-injected worker can send it over the shared network. The
   scope is limited to that harness's seeded files, in a per-session home.
3. **Felix can edit other branches' refs.** `objects/` and `refs/` are shared in
   a linked worktree, so the sandbox cannot isolate other branches. The
   ownership and verification gates catch this after the fact; the sandbox does
   not prevent it.
4. **`QUINTET_WORKER` is a CLI check.** It stops `quintet-rt dispatch` and
   `resume` inside a runtime-launched worker. It does not stop a worker from
   running a harness binary directly, nor does it exist in native subagents
   spawned by a native coordinator. A worker with network access could also
   call a provider directly.
5. **Project config is only trusted for roles that cannot write it.** A write
   role whose cwd contains the project `runtime.json` (or the global config) is
   refused (`guard_cwd`), so Felix in the project root cannot be steered by a
   config it can edit. Read roles may run in that cwd because it is mounted
   read-only.
6. **`account` is an unrestricted directory.** The validator accepts any
   absolute path without `..`. A project config can therefore point a role at
   any directory the operator can read, and its allowlisted credential file is
   copied into the scratch home. The project file is operator-owned, but a
   cloned repository that ships `.quintet/runtime.json` would be trusted as
   such. Review it before running `dispatch` in an untrusted clone.
7. **agy tool restriction is advisory,** and agy under the sandbox can use only
   `GEMINI_API_KEY`; the keyring login is deliberately unreachable
   ([ADR 0005](adr/0005-agy-api-key-only.md)).
8. **Harness version is not enforced.** `doctor` reports the installed version
   against `min_version` for claude and codex, but `dispatch` does not refuse an
   older one.
9. **Supervisor survives the CLI.** A session keeps running (and spending
   tokens) until it finishes, times out (default 3600 s) or is cancelled.
   `dispatch` returns immediately.

## Not supported

- macOS and any non-Linux platform: `doctor` and `dispatch` report BLOCKED
  (exit 3). `bwrap` is Linux-only; no `sandbox-exec` path exists.
- Linux without usable unprivileged user namespaces: expected to fail the
  probe and report BLOCKED (inferred from the probe design; not tried).

## Reporting and hardening

Pending hardening items are in [runtime-limitations.md](runtime-limitations.md).
Operators who want a tighter posture can keep `account` unset, review
`.quintet/runtime.json` in each clone, and run the runtime inside a network
namespace or container that filters egress. The last is outside the runtime and
was not tested.
