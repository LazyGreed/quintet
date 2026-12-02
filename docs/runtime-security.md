# Runtime security

This page explains what the optional runtime (`quintet-rt`) enforces, what it does
not, and what risk remains, for operators who decide whether to run workers on
other harnesses. `quintet-rt` (in `runtime/`) runs a worker role on a harness other
than the coordinator's. Native-only installs do not use it.

> [!NOTE]
> **TL;DR**
>
> - `bwrap` and the supervisor enforce the boundary, not the prompt. If the sandbox
>   cannot be built or its probe fails, dispatch exits 3 (`BLOCKED`). There is no
>   unsandboxed fallback.
> - The network is not enforced, and a worker can read its own harness credentials
>   (residual risks 1 and 2).
> - Statements come from reading the runtime code and from offline unit tests. No
>   live harness session ran on the final code. See
>   [Status and evidence](status.md) and [Evidence labels](evidence-labels.md).

Architecture is in [Runtime architecture](runtime-architecture.md). Open issues are
in [Runtime limitations](runtime-limitations.md).

**Contents**

- [Threat model](#threat-model)
- [What is enforced](#what-is-enforced)
  - [Scratch credential home](#scratch-credential-home)
- [Advisory or harness-dependent restrictions](#advisory-or-harness-dependent-restrictions)
- [Residual risks](#residual-risks)
- [Limits](#limits)
- [Related](#related)

## Threat model

**Assets:** files outside the worker's working directory, credentials of the
operator's other harnesses and accounts, other sessions' journals, and the state of
other git branches.

**Adversary:** a worker model that misbehaves. Causes include prompt injection from
repository content, a mistaken tool call, or a model that ignores its role. The
runtime assumes the harness binary itself is not malicious and that the operator
owns `runtime.json`.

**Goals:**

1. A read-only role (Vera, Iris, Nora) cannot modify anything.
2. A write role (Felix) modifies only its stream worktree and the git data needed
   to commit, and moves no git ref except its own branch.
3. A worker sees only the credential files of its own harness.
4. A worker cannot start further runtime workers.

**Not goals:** network egress control, protection from a malicious harness binary,
a defense against a local attacker who already runs as the operator's user, and
resource limits (CPU, memory, disk) other than the 64 MiB `raw.jsonl` cap.

## What is enforced

Enforcement comes from `bwrap` (bubblewrap) and from the supervisor, not from
instructions in the prompt. The sources are `policy.py`, `supervisor.py`,
`config.py`, `cli.py` and `adapters/` in `runtime/quintet_rt/` (`code-read`).

| Surface | Mechanism | Where in the code |
| --- | --- | --- |
| Filesystem, read roles | `--ro-bind / /`, working directory bound read-only. The doctor probe tries to write and must fail. | `policy.sandbox_argv` |
| Filesystem, Felix | Working directory bound read-write, everything else read-only, `/tmp` a private tmpfs. A positive-control probe must succeed. | `policy.sandbox_argv` |
| Home and sockets | tmpfs over `$HOME`, the passwd-database home, `/root`, `/run/user/*` and all of `/run` (docker, dbus and ssh-agent sockets). The resolver files under `/run` are re-exposed read-only. | `masked_dirs`, `resolver_paths` |
| Other sessions | tmpfs over the whole state directory, so no worker sees another session's journal or scratch credentials. | `sandbox_argv(state_root=...)` |
| Namespaces | `--unshare-all` then `--share-net` (every namespace `bwrap` supports is unshared except the network), plus `--die-with-parent`. | `sandbox_argv` |
| Git metadata | Every role gets the common git directory read-only. Felix also gets `objects/` and its own `worktrees/<id>/` read-write. `hooks/`, `config`, `info/`, `packed-refs`, `config.worktree` and the worktree pointer files (`.git`, `commondir`, `gitdir`) are forced read-only. Felix needs a linked worktree. | `git_binds`, `require_linked_worktree` |
| Git refs | `refs/` and `logs/` are a private per-session copy. After the worker is killed, the supervisor writes back only `refs/heads/<own branch>` with `git update-ref` (compare-and-swap on the dispatch-time value, and the new value must be an existing commit). Any other ref change is discarded and reported as `policy_violation`, and the session ends `failed`. A failed or skipped own-branch write-back or `HEAD` restore also ends it `failed`, reported as `unknown`. `HEAD` is read with `O_NOFOLLOW` and restored through `HEAD.qrt.tmp` plus `os.replace` if re-aimed. | `PrivateGit`, `git_binds` |
| Ownership | A write role needs a non-empty `--owned`. Overlap with another active write session on the same repository is `BLOCKED`. Claims live in `<git common dir>/quintet-rt/`, read-only in the sandbox. | `supervisor.start_session`, `_owned_conflict` |
| Environment | Only `PATH`, `LANG`, `LC_ALL`, `TERM`, proxy variables (upper and lower case) and the adapter's API-key variables pass through. `HOME` and the harness config-dir variable point at the scratch home. | `policy.clean_env`, `ENV_ALLOW` |
| Credentials in | A fresh `0700` scratch home per session, seeded only with the harness's allowlisted files (next section). | `seed_scratch` |
| Account isolation | Project `.quintet/runtime.json` may only use an `account` path identical to one in the global config's bindings or global `accounts` allow-list (otherwise `ConfigError`). Inside the sandbox, every configured/allowed `account` directory outside the masked home (including the session's own) is hidden behind a `tmpfs`; credentials reach the worker only via `/tmp/qhome`. | `config.load`, `sandbox_argv` |
| Credentials out | Change-only write-back with guards (next section). | `writeback` |
| Working directory containing credentials | Refused with `BLOCKED` if the working directory is, or contains, `$HOME`, `/root` or `/run/user/*`. | `check_cwd` |
| Config tampering | A write role's working directory must not contain a config path (global or project `runtime.json`), existing or not. | `config.guard_cwd` |
| Recursion | `dispatch`, `resume`, `cancel` and `reconcile` exit 3 when `QUINTET_WORKER` or `QUINTET_SESSION_DIR` is set to any non-empty value (including `0`). Both are set in every worker. | [ADR 0007](adr/0007-recursion-guard.md), `policy.guard_marker` |
| Redaction | Credential strings found in the scratch-home files (at least 8 characters) and the passed-through API-key values are replaced in `events.jsonl` and `raw.jsonl`. `harness.stderr` and `supervisor.log` are not redacted. | `events.Redactor`, `policy.credential_values` |

> [!IMPORTANT]
> **Fail closed.** If `bwrap` is missing, the platform is not Linux, the probe finds a
> read role able to write, or the positive control fails, then `dispatch` exits 3
> (`BLOCKED`) and `doctor` exits 3. There is no unsandboxed fallback and no override
> flag ([ADR 0002](adr/0002-bwrap-sandbox-fail-closed.md)).

### Scratch credential home

Each session gets `sessions/<id>/home`, mounted as `/tmp/qhome`. Seeded files:

| Harness | File copied | Source |
| --- | --- | --- |
| `claude` | `.credentials.json` | `~/.claude`, or the binding's `account` directory |
| `pi` | `auth.json` (not `models.json` or `settings.json`) | `~/.pi/agent`, or `account` |
| `codex` | `auth.json` | `~/.codex`, or `account` |
| `agy` | None. `GEMINI_API_KEY` comes from the environment only. | Not applicable |

Write-back (the harness may refresh a token) applies to the seeded files only and
copies a file back when its content changed. A file is refused unless it is a
regular file with one link, at most 1 MiB, opened with `O_NOFOLLOW`, and valid JSON
for `*.json`. Under a per-account `flock`, compare-and-swap verifies the
destination has not changed since seeding; if another session updated or removed
it meanwhile, write-back refuses with a `refresh conflict` (`policy_violation`
error event) and keeps the newer destination. The destination is written by atomic
rename, and a symlink or special file at the destination is refused. A refusal is
recorded as a `policy_violation` error event. It does not by itself fail the
session. See [ADR 0003](adr/0003-scratch-credential-home.md).

## Advisory or harness-dependent restrictions

The sandbox is the authoritative boundary. Harness-side restrictions add a layer for
tool selection but are not trusted for filesystem safety.

| Harness | Restriction | How | Notes |
| --- | --- | --- | --- |
| `claude` | Enforced by the harness. Not observed in a live turn. | `--tools` allowlist (read: Read, Grep, Glob. Write adds Edit, Write, Bash), `Agent` denied, `dontAsk`, no permission prompts, `--strict-mcp-config`, `--disable-slash-commands`, user settings only. | `MIN_VERSION` is checked by `doctor` only. The flags were checked against `claude --help` and observed only with a planted project hook and MCP server. No live model turn ran, and the `deny_permission` response shape is `unverified`. |
| `pi` | Enforced by the harness. Not observed in a live turn. | `--tools` read, grep, find, ls (write adds edit, write, bash), plus lockdown flags. | Flags checked against `pi --help` 1.7.0 only. No live model session ran, and all `pi` fixtures are synthetic. |
| `codex` | Enforced by the harness. The handshake was observed against the real binary with no model call. | `thread/start` requests `readOnly` or `workspace-write` with `networkAccess: false`. The adapter checks the echoed sandbox type, `networkAccess` and `approvalPolicy`, and fails with a `policy_violation` error if they differ. Approval requests are always denied. | The check also compares `approvalsReviewer`, `writableRoots` (the worktree plus the scratch home only, none for read-only) and the reported working directory. A response that omits `networkAccess`, `writableRoots` or `cwd` is accepted ([limitation 12](runtime-limitations.md#p2)). |
| `agy` | Advisory. | `--mode plan` (read) and `--mode accept-edits` (write). `--dangerously-skip-permissions` is never used. Settings deny rules. | No enforced `agy`-side restriction. The `agy` `stream-json` protocol is `unverified` against the binary. |

The prompt header states the role, access and the no-delegation rule. That is
advisory text for every harness. `--owned PATH` entries are enforced only as a
dispatch-time overlap check between concurrent write sessions. Inside a session they
are advisory: they appear in the prompt header, but the sandbox binds the whole
working directory read-write for Felix.

For `codex`, `network: false` is the harness's own policy inside a sandbox where
`bwrap` still shares the network. It was not observed in a live turn.

## Residual risks

1. **The network is shared.** `--share-net` is required because harnesses call
   provider APIs. A worker can reach any host the operator can, and can send data to
   it. Proxy variables pass through. No egress filtering exists.
2. **Scratch credentials are readable by the worker.** The harness reads its own
   token from `/tmp/qhome`, so a read-only role's `Read` tool can read it too, and a
   prompt-injected worker can send it over the shared network. The scope is limited
   to that harness's seeded files, in a per-session home.
3. **Felix can still damage its own branch and the shared object store.** Refs of
   other branches are protected (private copy, audited, discarded). The own-branch
   write-back accepts any existing commit, so a worker can reset, amend or rebase its
   own branch. `objects/` is shared read-write. Planted, deleted or corrupted
   objects, `objects/info/alternates` and disk filling are not detected. Only refs
   and `HEAD` are audited. The ownership and verification gates still apply to the
   resulting commits.
4. **The recursion guard is a CLI check.** `dispatch`, `resume`, `cancel` and
   `reconcile` refuse to run when `QUINTET_WORKER` or `QUINTET_SESSION_DIR` is set.
   It does not stop a worker from running a harness binary directly. It does not
   exist in native subagents spawned by a native coordinator. A worker with network
   access could also call a provider directly.
5. **Project config is trusted only for roles that cannot write it.** A write role
   whose working directory contains the project `runtime.json` (or the global config)
   is refused (`guard_cwd`), so Felix in the project root cannot be steered by a
   config it can edit. Read roles may run in that directory because it is mounted
   read-only.
6. **Project config `account` is allow-listed globally.** A project
   `.quintet/runtime.json` can select an `account` directory only if the identical
   absolute path appears in the global config's bindings or global `accounts`
   allow-list (and control characters are rejected). An untrusted clone that ships
   `.quintet/runtime.json` still selects harness, model, and effort for read-only
   roles, so review it before running `dispatch`.
7. **`agy` tool restriction is advisory.** Under the sandbox `agy` can use only
   `GEMINI_API_KEY`. The keyring login is deliberately unreachable
   ([ADR 0005](adr/0005-agy-api-key-only.md)).
8. **Harness version is enforced by `doctor` only.** `MIN_VERSION` (`claude` 2.1.259,
   `codex` 0.172.0, `agy` 1.5.20) makes `doctor` report the adapter as not usable and
   `dispatch_ready` false. `dispatch` does not run the probe, so an older binary is
   refused there only if the adapter fails the run spec or the harness fails closed.
9. **Unredacted logs.** `harness.stderr` and `supervisor.log` in the session
   directory are written without redaction. They are outside the worker's reach (the
   state directory is hidden in the sandbox) but readable by the operator and by
   anything that copies the state directory.
10. **The supervisor survives the CLI.** A session keeps running (and spending
    tokens) until it finishes, times out (default 3600 s) or is cancelled. `dispatch`
    returns immediately.

## Limits

- **Not supported:** macOS and any non-Linux platform. `doctor` and `dispatch`
  report `BLOCKED` (exit 3). `bwrap` is Linux-only, and no `sandbox-exec` path
  exists.
- **Linux without usable unprivileged user namespaces** is expected to fail the probe
  and report `BLOCKED`. This is inferred from the probe design and was not tried
  (`code-read`).
- No live harness session has run on the final code, and the live `agy` checks are
  `BLOCKED`. See [Status and evidence](status.md#not-run-or-blocked).
- For a tighter posture, keep `account` unset, review `.quintet/runtime.json` in each
  clone, and run the runtime inside a network namespace or container that filters
  egress. The last step is outside the runtime and was not tested.

## Related

- [Runtime architecture](runtime-architecture.md)
- [Runtime limitations](runtime-limitations.md)
- [Status and evidence](status.md)
- [Evidence labels](evidence-labels.md)
- [Architecture decision records](adr/README.md)
