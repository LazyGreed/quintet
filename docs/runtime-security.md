# Runtime security

Scope: `quintet-rt` (`runtime/`), the optional runtime that runs a worker role on
a harness other than the coordinator's. Native-only installs do not use it.
Statements come from reading the hardened code in `runtime/quintet_rt/`
(`policy.py`, `supervisor.py`, `config.py`, `cli.py`, `adapters/`) and from the
runtime unit tests (254 tests, OK, 18.5 s, fake adapter and offline fixtures; no live
harness; run by the coordinator on the clean integration trial worktree combining
s1 `4149f06`, s2a `a84a049`, s2b `e8ff4c6`, s3 `0d78437`, s4 `0cd8d00`
(HEAD `23f0f6d`); not run by the reviewer). Where something was observed by running it, or is unverified, that is
said. Architecture is in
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
2. A write role (Felix) modifies only its stream worktree and the git data needed
   to commit, and moves no git ref except its own branch.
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
| Git metadata | every role gets the common git dir read-only; Felix also gets `objects/` and its own `worktrees/<id>/` read-write. `hooks/`, `config`, `info/`, `packed-refs`, `config.worktree` and the worktree pointer files (`.git`, `commondir`, `gitdir`) are forced read-only. Felix needs a linked worktree | `git_binds`, `require_linked_worktree` |
| Git refs | `refs/` and `logs/` are a private per-session copy. After the worker is killed the supervisor writes back only `refs/heads/<own branch>` with `git update-ref` (compare-and-swap on the dispatch-time value, new value must be an existing commit). Any other ref change is discarded and reported as `policy_violation`; the session ends `failed` (so does a failed or skipped own-branch write-back or `HEAD` restore, reported as `unknown`). `HEAD` is read with `O_NOFOLLOW` and restored through `HEAD.qrt.tmp` + `os.replace` if re-aimed | `PrivateGit`, `git_binds` |
| Ownership | a write role needs a non-empty `--owned`; overlap with another active write session on the same repository is BLOCKED. Claims live in `<git common dir>/quintet-rt/`, read-only in the sandbox | `supervisor.start_session`, `_owned_conflict` |
| Environment | only `PATH`, `LANG`, `LC_ALL`, `TERM`, proxy variables (upper and lower case) and the adapter's API-key variables pass through; `HOME` and the harness config-dir variable point at the scratch home | `policy.clean_env`, `ENV_ALLOW` |
| Credentials in | a fresh `0700` scratch home per session, seeded only with the harness's allowlisted files (see below) | `seed_scratch` |
| Credentials out | change-only writeback with guards (see below) | `writeback` |
| Cwd containing credentials | refused with BLOCKED if the cwd is, or contains, `$HOME`, `/root`, `/run/user/*` | `check_cwd` |
| Config tampering | a write role's cwd must not contain a config path (global or project `runtime.json`), existing or not | `config.guard_cwd` |
| Recursion | `dispatch`, `resume`, `cancel` and `reconcile` exit 3 when `QUINTET_WORKER` or `QUINTET_SESSION_DIR` is set to any non-empty value (including `0`); both are set in every worker | [ADR 0007](adr/0007-recursion-guard.md), `policy.guard_marker` |
| Redaction | credential strings found in the scratch-home files (at least 8 characters) and the passed-through API-key values are replaced in `events.jsonl` and `raw.jsonl`. `harness.stderr` and `supervisor.log` are not redacted | `events.Redactor`, `policy.credential_values` |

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
special file at the destination is refused. A refusal is recorded as a `policy_violation`
error event; it does not by itself fail the session. See
[ADR 0003](adr/0003-scratch-credential-home.md).

## Advisory or harness-dependent

The sandbox is the authoritative boundary. Harness-side restrictions add a layer
for tool selection but are not trusted for filesystem safety.

| Harness | Tool restriction | How | Notes |
|---|---|---|---|
| claude | enforced by the harness; not observed in a live turn | `--tools` allowlist (read: Read, Grep, Glob; write adds Edit, Write, Bash), `Agent` denied, `dontAsk`, no permission prompts, `--strict-mcp-config`, `--disable-slash-commands`, user settings only | `MIN_VERSION` is checked by `doctor` only (see compatibility). The flags were checked against `claude --help` and observed only with a planted project hook and MCP server; no live model turn was run, and the `deny_permission` response shape is unverified |
| pi | enforced by the harness; not observed in a live turn | `--tools` read, grep, find, ls (write adds edit, write, bash), lockdown flags | flags checked against `pi --help` 1.7.0 only; no live model session was run and all pi fixtures are synthetic |
| codex | enforced by the harness; handshake observed against the real binary, no model call | `thread/start` requests `readOnly` or `workspace-write` with `networkAccess: false`; the adapter checks the echoed sandbox type, `networkAccess` and `approvalPolicy` and fails with a `policy_violation` error if they differ; approval requests are always denied | the check also compares `approvalsReviewer`, `writableRoots` (the worktree plus the scratch home only; none for read-only) and the reported cwd, but a response that omits `networkAccess`, `writableRoots` or `cwd` is accepted ([limitations, item 12](runtime-limitations.md)) |
| agy | advisory | `--mode plan` (read) and `--mode accept-edits` (write); `--dangerously-skip-permissions` is never used; settings deny rules | no enforced agy-side restriction; the agy stream-json protocol is UNVERIFIED against the binary |

The prompt header states role, access and the no-delegation rule. That is
advisory text for every harness. `--owned PATH` entries are enforced only as a
dispatch-time overlap check between concurrent write sessions (above). Inside a
session they are advisory: they appear in the prompt header, but the sandbox
binds the whole cwd read-write for Felix.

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
3. **Felix can still damage its own branch and the shared object store.** Refs of
   other branches are protected (private copy, audited, discarded), but the
   own-branch write-back accepts any existing commit, so a worker can reset,
   amend or rebase its own branch. `objects/` is shared read-write: planted,
   deleted or corrupted objects, `objects/info/alternates` and disk filling are
   not detected. Only refs and `HEAD` are audited. The ownership and
   verification gates still apply to the resulting commits.
4. **The recursion guard is a CLI check.** `dispatch`, `resume`, `cancel` and
   `reconcile` refuse to run when `QUINTET_WORKER` or `QUINTET_SESSION_DIR` is
   set. It does not stop a worker from running a harness binary directly, nor
   does it exist in native subagents spawned by a native coordinator. A worker
   with network access could also call a provider directly.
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
8. **Harness version is enforced by `doctor` only.** `MIN_VERSION` (claude
   2.1.259, codex 0.172.0, agy 1.5.20) makes `doctor` report the adapter as not
   usable and `dispatch_ready` false. `dispatch` does not run the probe, so an
   older binary is refused there only if the adapter fails the run spec or the
   harness fails closed.
9. **Unredacted logs.** `harness.stderr` and `supervisor.log` in the session
   directory are written without redaction. They are outside the worker's reach
   (the state directory is hidden in the sandbox) but readable by the operator
   and by anything that copies the state directory.
10. **Supervisor survives the CLI.** A session keeps running (and spending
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
