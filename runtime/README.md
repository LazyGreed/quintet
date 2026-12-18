# quintet-rt

`quintet-rt` launches routed workers as trusted processes under the operator's
account and records normalized events. It also provides optional, experimental V3 task orchestration
for the V2 workflow gates.

> [!CAUTION]
> Workers inherit the host environment and share access to host files and the network
> subject to OS and harness controls. Workflow guards coordinate worktree ownership
> and review. See [Runtime security](../docs/runtime-security.md).

It is Python 3 standard library only and has no daemon. Each session gets one detached
supervisor process, and every command is a short process that reads the state directory.

**Contents**

- [Requirements](#requirements)
- [Install](#install)
- [Configuration: runtime.json (version 1)](#configuration-runtimejson-version-1)
  - [Routing: native or runtime](#routing-native-or-runtime)
- [Commands](#commands)
  - [Exit codes](#exit-codes)
  - [Typical flow](#typical-flow)
  - [Direct session continuation](#direct-session-continuation)
  - [V3 task orchestration](#v3-task-orchestration)
  - [Leases and ownership claims](#leases-and-ownership-claims)
- [Session states and errors](#session-states-and-errors)
- [Environment](#environment)
- [Limits](#limits)
- [Related](#related)

## Requirements

- A Unix-like host with Git and Python 3.8 or newer. Prior observations are from
  Linux. Native Python 3.8 and macOS checks are `NOT RUN`.
  See [Runtime compatibility](../docs/runtime-compatibility.md).
- The routed executables on `PATH` (`pi`, `claude`, `codex` or `agy`) with usable
  host authentication. `agy` can inherit `GEMINI_API_KEY` or use its host login
  environment, whose behavior in a runtime-launched turn remains unverified.
  Minimum versions are `claude` 2.1.259, `codex` 0.172.0 and `agy` 1.5.20. Both
  `doctor` and `dispatch` probe the applicable minimum versions.
- For Felix, a linked Git checkout. Use the [shared placement helper](../docs/workflow.md#checkout-placement) or `task submit` to prepare it under `.wt`.

## Install

`install.sh` installs the runtime when a role routes through it (or with
`--with-runtime`), writes `runtime.json`, and runs `quintet-rt doctor`. You can
install before provisioning routed workers. The installer reports their readiness
and succeeds when only readiness checks fail. `quintet-rt doctor --strict` exits
3 if a configured runtime worker's adapter or binary is missing or unsupported.

```sh
./install.sh --harness claude --scope global --coordinator claude --felix pi --vera codex
~/.local/share/quintet/runtime/quintet-rt doctor
```

- The launcher is `${XDG_DATA_HOME:-~/.local/share}/quintet/runtime/quintet-rt` for
  both scopes. The role profiles it reads are in `.../quintet/agents/`.
- New project runtime installs write `.quintet/runtime.json` inside the project and
  put runtime code under the user data directory. Older project-local copies can remain.
- A native-only install without `--with-runtime` writes no runtime files.
- In a source checkout the launcher is `runtime/quintet-rt` and the profiles come from
  `agents/`.
- Runtime installs bundle `check-graph.sh`, `check-ownership.sh`, `check-readonly.sh`,
  `check-recovery.py`, and `worktree-placement.py` under `skills/verification/scripts/` alongside the runtime.
  Existing V3 tasks use the helpers shipped with the running `quintet-rt` after an
  upgrade. Their saved `quintet_root` still locates role profiles.

Installer flags and rollback are in
[Runtime compatibility](../docs/runtime-compatibility.md#installer).

## Configuration: runtime.json (version 1)

```json
{
  "version": 1,
  "main":  {"harness": "claude"},
  "agents": {
    "felix": {"harness": "pi", "model": "provider/model-id", "effort": "high"},
    "vera":  {"harness": "agy"},
    "iris":  {"harness": "codex", "account": "/home/me/.codex-work"}
  }
}
```

| Field | Meaning |
| --- | --- |
| `version` | Must be the integer `1`. |
| `main` | The coordinator's harness binding. Required in the global or project file. |
| `agents` | Optional bindings for `felix`, `vera`, `iris` and `nora`. Other keys are errors. |
| `accounts` | Global config only: optional array of absolute directory paths (without `..` or control characters) that project configs are permitted to select via `account`. Rejected in project configs. |
| `harness` | `pi`, `claude`, `codex` or `agy`. Required in every binding. |
| `model` | Passed to the harness as its model. A string that does not start with `-` and has no whitespace. `null` or absent keeps the harness default. |
| `effort` | `low`, `medium`, `high`, `xhigh`, `max` or `null`. A harness that cannot map it is `BLOCKED` at dispatch. |
| `account` | An existing absolute host directory without `..` or control characters. It sets `CLAUDE_CONFIG_DIR`, `PI_CODING_AGENT_DIR` or `CODEX_HOME`. Antigravity uses host authentication because its CLI has no verified account-directory override. A project may use only an identical path in a global binding or in `accounts`. An unset binding keeps the inherited host configuration. |
| `permissions` | `role` (default) or `bypass`. Set `"permissions": "bypass"` in a routed binding only when you want that harness's permission bypass. Controls vary by [adapter](../docs/runtime-security.md#host-accounts-and-permissions). |
| `limits` | Optional object of 9 non-negative integer caps where `0` means unlimited/disabled (all default to `0`; negative values rejected; project keys merge over global keys): `max_workers`, `max_per_project`, `max_per_account`, `cpu_cap_pct`, `max_memory_mb`, `cooldown_sec`, `timeout_sec`, `max_output_bytes`, `max_stderr_bytes`. Host-wide slot admission uses `quota.py` (`GlobalResourcePool`, flock + SQLite WAL at `~/.local/state/quintet/global/quota.sqlite3`). |

Unknown keys are rejected. Treat the config as operator-owned.

| Scope | Path |
| --- | --- |
| Global | `${XDG_CONFIG_HOME:-~/.config}/quintet/runtime.json` |
| Project | `<project>/.quintet/runtime.json` |

- Both files are loaded when present, and the project file has precedence.
- `main` comes from the highest-precedence file that has one.
- Each role's binding is replaced whole by the highest-precedence file that lists it.
  A project `felix` does not inherit the global `felix.model`.
- A role listed in neither file takes `main`'s harness with null model, effort and
  account.
- If neither file exists, everything is native.

> [!IMPORTANT]
> A write role (Felix) cannot be dispatched with a working directory that contains
> either config path, because configs are operator-owned. `quintet-rt` refuses. A
> project `runtime.json` therefore cannot serve Felix when his working directory is the
> project or a parent. Give Felix a separate linked checkout under the project's `.wt`.

### Routing: native or runtime

A role is native when its harness equals `main`'s harness, its model, effort and
account are all null, and it uses `role` permissions. Other bindings route through
the runtime.

- `quintet-rt plan <role>` prints the decision.
- `quintet-rt dispatch` on a native role exits 2.
- Role labels are fixed. Felix implements changes, and Vera, Iris and Nora receive
  read-only role instructions. The binding's permissions affect the harness controls.
- Four harnesses for each of five bindings (`main` plus four roles) is 4^5 = 1024
  combinations. All of them validate and route (the core tests enumerate them).

## Commands

Global options go before the command. `--project DIR` selects the project config and
state directory. It defaults to the current directory and resolves a Git subdirectory
or linked checkout to the primary checkout. An explicit non-Git directory can hold
project config. `--quintet-root DIR` selects the directory holding `agents/<role>.md`.

| Command | What it does |
| --- | --- |
| `doctor [--json] [--strict]` | Loads config and probes adapters for binary, version and passive auth hints. Prints the role matrix and `dispatch_ready` without calling a model. `--strict` exits 3 when readiness is false. |
| `plan ROLE [--cwd DIR] [--json]` | Prints route and access, plus adapter arguments, permission mode and relevant environment variable names for a routed role. |
| `dispatch ROLE --cwd DIR --brief FILE [--stream ID] [--owned PATH ...] [--timeout SEC]` | Starts a session and returns at once with its id. `--brief -` reads stdin. `--owned` may repeat and takes path patterns. Felix needs at least one non-empty pattern (`**` claims the whole worktree). The paths go into the prompt and into an ownership claim that blocks an overlapping dispatch (see below). `--timeout` defaults to 3600 and must be positive and finite. |
| `wait ID... [--any \| --all] [--timeout SEC]` | Blocks on local state until the sessions finish. The default is all. `--timeout 0` (or omitted) waits without a timeout. |
| `wait-multi --project-session PROJECT:SID ... [--any \| --all] [--timeout SEC]` | Blocks across multiple project stores via one Unix-socket selector loop until sessions finish. `--timeout 0` (or omitted) waits without a timeout. |
| `status [ID...]` | Reconciles and summarizes the requested sessions, or all sessions in this project's state directory if no IDs are supplied. |
| `status-multi --project PROJECT ...` | Reconciles and summarizes all sessions across the listed project directories. |
| `events ID [--after SEQ] [--follow]` | Prints normalized events as JSON lines. `--follow` waits until the session finishes. |
| `result ID` | Final status, `result_text`, native session id, error and usage events of a finished session. |
| `cancel ID` | Requests cancellation. Prints `requested` or `already_finished`. |
| `resume ID --brief FILE [--timeout SEC]` | Starts a new runtime record continuing the finished session's stored native ID with the same harness and working directory. See [Direct session continuation](#direct-session-continuation). |
| `reconcile` | Checks sessions whose supervisor has disappeared, attempts orphan cleanup and reports updates and recovery blockers by session. |

The brief is read from a file (or stdin), never passed on argv. The worker prompt is
the role profile plus a header (role, access, stream, owned paths and a no-delegation
rule) plus the brief.

Output is one JSON object per command on stdout. `doctor` prints text unless `--json`,
and `events` prints one JSON object per line. Errors are
`{"status":"error","error":...}` (exit 2) or `{"status":"blocked","reason":...}`
(exit 3).

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success. For `dispatch` this means the session started, not that it passed. |
| 1 | `wait` saw a finished session that is not `completed`, or `result` was called on one. |
| 2 | Usage or config error: a bad flag, an invalid or missing config, a native role, an unfinished session for `result`, an unreadable brief, or an invalid `--timeout` (non-positive for launch commands; negative or non-finite for `wait`/`wait-multi`, where `0` means unlimited). |
| 3 | `BLOCKED`, a policy or capability refusal, such as a recursion marker, conflicting lease or ownership claim, missing binary, unsupported effort or absent native ID for resume. `doctor --strict` returns 3 when `dispatch_ready` is false. Default `doctor` reports readiness with exit 0. |
| 124 | `wait` timed out with sessions still running. |

### Typical flow

```sh
quintet-rt doctor --strict              # config and adapter readiness
quintet-rt plan felix --cwd .wt/parser-fix/parser
id=$(quintet-rt dispatch felix --cwd .wt/parser-fix/parser --stream parser --owned 'src/**' \
       --brief brief.md | python3 -c 'import sys,json;print(json.load(sys.stdin)["session"])')
quintet-rt wait "$id" --timeout 1800    # 0 completed, 1 failed, 124 still running
quintet-rt result "$id"
```

Session IDs look like `20261129T101530-a1b2c3`.

### Direct session continuation

The adapters pass a native ID using Claude Code `--resume ID`, Pi `--session ID`,
Codex app-server `thread/resume`, or Antigravity `--conversation ID`. Pi opens the
saved session by native ID and checks that the harness opened it before sending the
brief. Continuation requires a terminal session with a valid native ID and the same
harness and account binding. Keep the same host account and effective harness config
directory so the harness can find the session. The runtime checks the config directory
when the previous record contains it. Evidence is limited to source and offline
fixtures. Live continuation is `NOT RUN`.

`task resume` reconciles V3 task, session and checkout state. It advances stages with
`--run` and can dispatch a fresh session during recovery.

### V3 task orchestration

Submit a single stream from a brief, or submit a JSON spec for a graph of streams.
`submit` pins the local target branch and creates linked worktrees. A spec has a
`streams` array with `id`, `write` and `brief` for each stream. Use `depends` for
hard dependencies and `read_depends` with `read` patterns for read-only dependencies.
Use `vera_brief` and the task-level `combined_brief` to specify acceptance checks.

The target repository defaults to the resolved project. Use `--repo` or spec `repo`
for an explicit target while retaining the selected project's config and state.
New worktrees use `.wt/<task-id>/<stream-id>`, `.wt/<task-id>/_integration`, and
`.wt/<task-id>/.review/<stream-id>-<attempt>` under the target's primary checkout.
Branches default to `wt/<task-id>/<stream-id>` and `integration/<task-id>`, with
Git-incompatible components encoded. A new V3 task reserves its task ID within the
repository, including across different state directories.

Set `--worktree-root DIR` or spec `worktree_root` to authorize an external directory
for new worktrees. Spec `streams[].worktree` authorizes binding to an existing linked
stream checkout in the target repository. Relative explicit paths resolve from the
invocation directory. Use paths without symlink components or `..`. Runtime state
must stay outside worktree roots and linked checkouts.

```sh
quintet-rt task submit --base main --brief brief.md --owned 'src/**'
quintet-rt task step "$tid" --wait --timeout 1800
quintet-rt task run "$tid" --timeout 1800
quintet-rt task status "$tid"
quintet-rt task retry "$tid" STREAM --evidence 'cause and fix' --brief repair.md
quintet-rt task strategy "$tid" STREAM --evidence 'new approach'
quintet-rt task replan "$tid" STREAM --evidence 'scope split'
```

Set `tid` from the `task_id` returned by submit. `run` advances runtime stages until
it needs a native handoff, reaches a terminal state, or times out. `task step "$tid"`
advances one scheduling round; add `--wait` (with optional `--timeout`) to wait for
an active session to finish. Pass `--no-auto-retry` to `task step` or `task run` to
disable automatic retry after an ownership failure so the coordinator can inspect or
recover manually. For a native stage, use the
prepared `CHECKOUT` and brief in `native_ready`, including when the host offers
automatic worktree isolation. After Felix commits, attach the result with
`task attach "$tid" STREAM --stage felix`. Attach native Vera's structured `STREAM`
verdict with `task attach "$tid" STREAM --stage vera --verdict-file verdict.txt`.
`task handoff "$tid" STREAM --stage vera` prints the bindings and review instructions.
A dependent Vera reviews a separate clean worktree that combines the stream tip
with its verified prerequisites. A merge conflict blocks creation of that trial.

When a stream or integration fails or blocks, record the recovery action with
`task retry "$tid" STREAM --evidence TEXT [--brief FILE]` (where `--brief -` reads
an updated Felix brief from stdin, and `STREAM` can be `integration` for a combined
recheck), `task strategy "$tid" STREAM --evidence TEXT`, or
`task replan "$tid" STREAM --evidence TEXT`.

`--no-verify` applies to the single-stream fast path. DAG streams require independent
Vera verdicts. After all streams pass, `task land "$tid"` prepares the integration
checkout. For a DAG, obtain the combined instructions with
`task handoff "$tid" --stage combined`, run the specified checks in the prepared
checkout, then record the `JOIN` verdict with
`task land "$tid" --combined-verdict-file combined.txt`. Use
`task land "$tid" --combined-verify` to run a routed Vera for that check. A successful
landing prepares the integration branch for separate target-merge approval.

Use `task resume "$tid"` to reconcile session and checkout state, or add `--run`
to continue advancing available stages. Saved tasks retain their bound paths,
including external stream, integration, and prepared review worktrees. For tasks
created before `.wt` became the default, future allocations migrate from the old
automatic sibling or temporary root to `.wt`. The runtime recognizes those old
locations from the saved repo path and the old temporary directory name. Other
saved roots and recorded explicit overrides remain in use. If an older invocation
selected state by a noncanonical subdirectory or linked checkout, set
`QUINTET_STATE_DIR` to that existing state folder to recover its records. If Git
cannot resolve the primary checkout from a linked checkout, pass its path with
`--project`.

After successful fast-path landing, `--cleanup` can remove a runtime-created stream
checkout if it still matches the integrated ref and contains no changed, untracked
or ignored files. Cleanup holds the checkout's writer lease through removal. If a
writer holds the lease, the checkout stays intact and cleanup can be retried. The
branch and task ledger stay available. Review worktrees and recovery state before
retrying a blocked stream.

### Leases and ownership claims

- Write sessions take two exclusive leases (the working directory, and role plus
  stream). A second dispatch for the same ones exits 3 while the first session is alive.
- They also record an ownership claim under `<git common dir>/quintet-rt/claims/`,
  serialized by `dispatch.guard` in the same directory. A dispatch whose `--owned`
  patterns overlap (glob-aware) the claim of another active write session on the same
  repository exits 3, even when the sessions use different state directories.
- A missing session record or a session without a recorded supervisor can receive
  a 30 s startup grace period. Unreadable or invalid claim or session records block
  reclamation even after that period.
- Dispatch retains stale overlapping claims until orphan cleanup and the prior
  worktree lease check succeed. If automatic cleanup is blocked while an orphan is
  still alive, identify and stop the surviving processes before retrying. See
  [Crash and reconcile](../docs/runtime-architecture.md#cancel-timeout-crash-and-reconcile).
- `--owned` is checked only at dispatch. Inside a session it is a prompt instruction,
  and the ownership gates check the result.

Git uses the real worktree and shared repository metadata. Ownership checks inspect
commits and diffs afterward. See [Runtime security](../docs/runtime-security.md).

## Session states and errors

Statuses are `starting` and `running`, then one of `completed`, `failed`, `cancelled`,
`timeout` or `crashed`.

Error event classes are `auth`, `rate_limit`, `quota`, `unavailable`, `unsupported`,
`sandbox`, `timeout`, `crash`, `policy_violation` and `unknown`. The earlier spellings
`policy` and `other` are still accepted on input and stored as `policy_violation` and
`unknown`. Every `error` event has a `retry_at` field, null unless the adapter could
derive a reset time. Details are in [Runtime architecture](../docs/runtime-architecture.md).

## Environment

| Variable | Effect |
| --- | --- |
| `XDG_CONFIG_HOME` | Global config location. |
| `XDG_STATE_HOME`, `QUINTET_STATE_DIR` | State root. The default is `$XDG_STATE_HOME/quintet/<16 hex chars of the project path hash>` (`~/.local/state` if unset). `QUINTET_STATE_DIR` names the directory itself. |
| `QUINTET_RT_GRACE` | Seconds between cancel stages (default 5). |
| `QUINTET_WORKER`, `QUINTET_SESSION_DIR` | Recursion markers set on runtime-launched workers. Any non-empty value, including `0`, blocks guarded session commands and task mutations. |
| `GEMINI_API_KEY` | Inherited by `agy`. If present, the adapter selects the `gemini` provider. |
| `QUINTET_RT_TESTING=1` with `QUINTET_RT_FAKE_ADAPTER=1` | Tests only. Every harness becomes a scripted fake that calls no model. `doctor` prints a warning. |

Workers inherit the parent environment. A binding can set the harness config
variable, and adapters can add their own environment values.

## Limits

`doctor` checks prerequisites and config. Provider access, live adapter behavior and
macOS operation remain unverified. See [Runtime limitations](../docs/runtime-limitations.md)
and [Status and evidence](../docs/status.md).

## Related

- [Runtime architecture](../docs/runtime-architecture.md)
- [Runtime security](../docs/runtime-security.md)
- [Runtime compatibility](../docs/runtime-compatibility.md)
- [Runtime testing and benchmarks](../docs/runtime-testing-and-benchmarks.md)
- [Runtime limitations](../docs/runtime-limitations.md)
- [Decision records](../docs/adr/README.md) ([ADR 0009](../docs/adr/0009-multi-project-federation.md))
