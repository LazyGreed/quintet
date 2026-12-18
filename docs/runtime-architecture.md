# Runtime architecture

This page explains how the optional runtime `quintet-rt` (in `runtime/`) lets a
Quintet worker role run on a different harness than the coordinator, for
contributors and operators who need to know how a session is built and ended.

> [!NOTE]
> **TL;DR**
>
> - There is no daemon. The `quintet-rt` CLI is short-lived. Each session has one
>   detached supervisor process that starts a trusted host worker and journals events.
> - Felix uses a linked worktree and commits directly to the shared Git repository.
> - The statements here come from reading the code (`code-read`). Anything observed or
>   `unverified` is marked. See [Evidence labels](evidence-labels.md) and
>   [Status and evidence](status.md).

Operator commands are in the [runtime guide](../runtime/README.md). Decisions are in
the [decision records](adr/README.md). Open issues are in
[Runtime limitations](runtime-limitations.md).

**Contents**

- [Components](#components)
  - [Configuration](#configuration)
  - [Host execution and guards](#host-execution-and-guards)
  - [Git refs](#git-refs)
  - [Supervisor and state directory](#supervisor-and-state-directory)
  - [Ownership claims](#ownership-claims)
  - [Events](#events)
- [Adapters](#adapters)
  - [Capability matrix](#capability-matrix)
- [Session lifecycle](#session-lifecycle)
- [Cancel, timeout, crash and reconcile](#cancel-timeout-crash-and-reconcile)
- [Error classes](#error-classes)
- [Limits](#limits)
- [Related](#related)

## Components

```text
quintet-rt (CLI, short-lived)
  config.py      runtime.json v1: validation, global + project merge, route rule, cwd guard, limits
  policy.py      cwd and linked-worktree guards, host environment, redaction inputs
  state.py       state dir, session store, flock leases, pid + start-time identity tokens
  quota.py       host-wide flock + SQLite WAL GlobalResourcePool (0 = unlimited)
  events.py      normalized event schema and validation
  supervisor.py  detached per-session process entrypoint; coordinates supervisor_* helpers:
    supervisor_process.py   launch validation, process lookup, owned-child teardown
    supervisor_leases.py    repository ownership claims and inherited write leases
    supervisor_output.py    harness output capture, redaction, terminal journal publication
    supervisor_cancel.py    cancellation requests and harness shutdown deadlines
    supervisor_recovery.py  recovery of abandoned sessions after harness/lease exit
  notify.py      Unix socket wakeups for wait, wait-multi, and event followers
  dag.py         task orchestration facade; coordinates dag_* helpers:
    dag_spec.py             task spec validation and dependency ordering
    dag_state.py            task locking, shared checkout checks, status projections
    dag_submit.py           task submission and initial checkout provisioning
    dag_schedule.py         ready-stage scheduling and resumable worker dispatch
    dag_handoff.py          worker handoffs and prompts for native and runtime stages
    dag_completion.py       worker results, native attachments, dependent evidence invalidation
    dag_integration.py      integration assembly, verification, interrupted Git operations
    dag_reconcile.py        replay of durable task intents and terminated-session collection
  worktrees.py   Git worktree bindings and trial assembly using the shared placement helper
  gates.py       V2 graph, ownership, and read-only gate subprocesses
  recovery.py    SQLite task and attempt bindings, plus the V2 recovery ledger
  adapters/      one module per harness: argv, protocol driver, event mapping, capabilities
  cli.py         commands, prompt composition, exit codes
```

`dispatch` validates, takes leases, writes the session record, and starts a
supervisor (`python -I -B -c ...` in its own session) that outlives the CLI process.
`wait`, `wait-multi`, and `events --follow` use Unix sockets to wake on journal updates or
supervisor exit (`wait-multi` multiplexes across multiple project stores in one
`DefaultSelector` loop; `status-multi` reconciles and summarizes multiple project stores).
Session metadata and the event journal remain on disk. Older
sessions without a reachable socket use a timed state recheck.

Task commands advance stages under a per-task lock and reconcile session results
against their recorded checkouts. The DAG runs V2 gates for prerequisites,
independent stream evidence and integration. Native handoffs require an operator
to launch the worker and attach its evidence. A submitted verdict supplies the
observer's report. The runtime verifies its bindings and the checkout snapshot,
while the observer runs the acceptance checks. Linked worktrees and task records
remain available for recovery after interruption.

For native coordinator installs (`--workflow v1|v2|v4`, default `v2`), opt-in
[Workflow v4](../workflows/v4.md) ([ADR 0010](adr/0010-colored-workflow-net-orchestration.md))
adds a pure-stdlib Colored Workflow Net execution kernel alongside `quota.py`:
`skills/verification/scripts/v4-net.py` compiles V2 manifests and runs
polynomial pre-flight soundness checks, `skills/verification/scripts/v4-ledger.py`
persists the append-only `flock` JSONL marking journal and crash replay, and
`skills/verification/scripts/v4-driver.py` executes transitions with 2-stage
`T_verify`, early-cutoff contract invalidation, `0 = unlimited` permit semantics,
the `brief` compiler, Vera `JOIN` preflight, and two-phase federated Saga landing
(bridging directly to V2/Git scripts via `--exec`/`--worktree`). Cross-project
session waiting and re-attachment are wired separately through `cli.py`
(`quintet-rt wait-multi`) to `notify.wait_multi_sessions` (`notify.py`).

### Configuration

`runtime.json` version 1 binds `main` and optionally `felix`, `vera`, `iris` and
`nora` to `{harness, model, effort, account, permissions}`.

- The project file (`<project>/.quintet/runtime.json`) overrides the global file
  (`$XDG_CONFIG_HOME/quintet/runtime.json`) per role, replacing a binding whole.
  A project config cannot declare `accounts`, and may select an `account` path
  only when the identical path appears in the global config's bindings or global
  `accounts` allow-list.
- Roles that no file lists default to `main`'s harness with null overrides.
- A role stays native when its harness matches `main`, its model, effort and account
  are all null, and its permissions are `role`. Explicit bypass routes the role.
- Felix is the write role. Other roles receive read-only instructions. The harness
  applies its controls according to the permission binding.
- Optional `"limits"` block declares 9 non-negative integer knobs (`max_workers`,
  `max_per_project`, `max_per_account`, `cpu_cap_pct`, `max_memory_mb`,
  `cooldown_sec`, `timeout_sec`, `max_output_bytes`, `max_stderr_bytes`). Every
  knob defaults to `0` (`0` = unlimited/disabled; negative values are rejected;
  project keys merge over global keys via `config.limits`). Host-wide admission
  uses `quota.py` (`GlobalResourcePool`, flock + SQLite WAL at
  `~/.local/state/quintet/global/quota.sqlite3`) with `acquire`, `release`,
  `reclaim_stale`, and `status`. `quota.py` admission and `config.limits`
  enforcement are wired across `cli.py` (dispatch/timeout defaults), `supervisor.py`
  (slot acquisition, release, and stale reclamation), and `supervisor_output.py`
  (output and stderr byte caps); zero-valued limits bypass enforcement while
  retaining active-slot observability.

### Host execution and guards

The supervisor starts the harness in a local process group with the parent environment,
adapter additions, an optional host account directory and the recursion markers
`QUINTET_WORKER=1` and `QUINTET_SESSION_DIR`. Filesystem and network access follow
host and harness policy. See [Runtime security](runtime-security.md).

Felix needs the root of a linked worktree and a regular `HEAD` in its Git directory.
The runtime refuses the filesystem root and working directories that contain a home
or the bound account. The working directory must be separate from runtime state, and
Felix's working directory cannot contain a runtime config path.

### Git refs

Worker commits update shared Git metadata directly. The supervisor does not restore
refs after a session because doing so could race legitimate writers. Worktree leases
and ownership claims coordinate dispatches. V2 gates and independent review verify
paths and commits. V3 prepares worktrees and runs those gates against the revisions
bound to its task.

### Supervisor and state directory

The state root is `$QUINTET_STATE_DIR`, else
`${XDG_STATE_HOME:-~/.local/state}/quintet/<sha256(realpath(project))[:16]>`.
Git invocations use the primary checkout as `project`, including from a linked
checkout or subdirectory. The state directory has mode 0700 and is owned by the
current user. V3 persists the target repository, explicit root selection, and
checkout bindings, so recovery keeps existing external checkouts and uses `.wt`
for new allocations when there is no recorded override.

```text
<state>/leases/<name>.lock          flock leases, held by the supervisor
<state>/sessions/<id>/session.json  record: role, harness, cwd, status, supervisor {pid, token}, child_pid ...
                      prompt.txt    the composed prompt (0600)
                      events.jsonl  normalized events (the API)
                      raw.jsonl     provider output, capped at 64 MiB, then a marker line
                      harness.stderr, supervisor.log
                      cancel        written by `cancel`
```

Writes to `session.json` are atomic. A Felix session takes exclusive leases on
the working directory (both per state directory and per repository under
`<git common dir>/quintet-rt/leases/`, keyed by canonical git common dir plus
worktree realpath, so different `QUINTET_STATE_DIR` values cannot bypass it) and
on role plus `--stream`. A second dispatch that hits a held lease exits 3. The
supervisor and harness inherit the lease file descriptors, so an orphaned harness
can keep a lease held after the supervisor exits.

### Ownership claims

Write roles must pass a non-empty `--owned` (each entry a non-empty path pattern, and
`**` claims the whole worktree), or dispatch is `BLOCKED`. The claim is recorded per
repository, not per state directory.

```text
<git common dir>/quintet-rt/dispatch.guard       flock around check + claim + session creation
<git common dir>/quintet-rt/leases/wt-<hash>.lock  worktree flock lease, independent of state dir
<git common dir>/quintet-rt/claims/<sid>.json    {sid, store, owned, t}
```

- Under the guard, `--owned` is compared with the claims of other active write
  sessions on the same repository by a conservative glob-aware overlap test
  (`policy.owned_overlap`). An overlap is `BLOCKED`.
- A claim counts as active while its session is non-terminal with a live supervisor.
  A missing session record or a session without a recorded supervisor can receive
  a 30 s startup grace period (`ACTIVE_GRACE`). Unreadable or invalid claim or
  session records block reclamation even after that period.
- Dispatch retains stale overlapping claims until orphan cleanup and the prior
  worktree lease check succeed.

`--owned` coordinates dispatches. The prompt declares scope and the ownership gates
check changes afterward.

### Events

`events.jsonl` holds one JSON object per line. The writer adds a monotonic `seq` and a
UTC `ts`.

| `type` | Fields besides `seq`, `ts` |
| --- | --- |
| `session.started` | `harness`, `native_session_id` |
| `text` | `text` |
| `tool` | `name`, `status` |
| `usage` | `input`, `output`, `cache` (integers), `cost_usd` (number or null) |
| `error` | `class`, `message`, `retry_at` |
| `session.finished` | `status`, `result_text`, `native_session_id` |

- `error.class` is one of `auth`, `rate_limit`, `quota`, `unavailable`,
  `unsupported`, `sandbox`, `timeout`, `crash`, `policy_violation` and `unknown`. The
  legacy names `policy` and `other` are still accepted on input and stored as
  `policy_violation` and `unknown` (`events.LEGACY_CLASSES`).
- `session.finished.status` is one of `completed`, `failed`, `cancelled`, `timeout`
  and `crashed`.
- The validator rejects other values and any `native_session_id` that does not match
  `[A-Za-z0-9][A-Za-z0-9._:-]{0,127}`.
- `result_text` is the harness's final message, or the concatenated text events
  (capped at 1 MiB) when the harness gives none.

## Adapters

An adapter (`adapters/<harness>.py`, class `Adapter`) provides these methods. The
core never parses harness output.

| Method | Purpose |
| --- | --- |
| `capabilities()` | What the harness supports |
| `probe()` | Binary, version and auth check |
| `argv_env(spec)` | Host command and adapter environment additions. The prompt is sent over stdin. |
| `drive(proc, spec, emit, cancel_event)` | Speak the protocol and emit normalized events |
| `cancel(proc)` | In-band stop |
| `credential_spec()` | Configuration directory variable and credential sources for redaction |
| `harness_effort_map()`, `tool_restriction(access)` | Effort mapping and harness tool controls for the role |

| Harness | Transport | Prompt delivery | In-band cancel |
| --- | --- | --- | --- |
| Claude Code | `claude -p --input-format stream-json --output-format stream-json --verbose` | `stream-json` user message on stdin | `control_request` `interrupt`. Stdin is closed after the result. |
| Pi | `pi --mode rpc`, JSONL | RPC `prompt` command on stdin | RPC `abort`. Ends on `agent_settled`. |
| Codex | `codex app-server --listen stdio://`, JSON-RPC | `turn/start` after `initialize` and `thread/start` | `turn/interrupt` |
| Antigravity CLI | `agy --input-format stream-json --output-format stream-json` | One `user` event line on stdin | SIGINT to the harness process group |

- **Codex:** the adapter always answers approval and elicitation requests with a
  denial and uses `approvalPolicy "never"`. It checks the policy, sandbox type and
  required `cwd` in the `thread/start` or `thread/resume` reply. Role mode requests
  `workspace-write` for Felix and `read-only` for other roles, with network access
  requested in `turn/start`. Bypass requests `danger-full-access`.
- **Antigravity:** the `stream-json` message shapes were taken from vendor
  documentation and were not checked against the binary (`unverified`).

### Capability matrix

From each adapter's `capabilities()` and `tool_restriction()` at the time of writing.

| | Claude Code | Pi | Codex | Antigravity CLI |
| --- | --- | --- | --- | --- |
| Native continuation (offline) | `--resume ID` | `--session ID` | `thread/resume` | `--conversation ID` |
| steer | no | Adapter only, no caller in the core | no | no |
| interrupt (in-band cancel) | yes | yes | yes | yes (SIGINT) |
| usage events | yes | yes | yes | yes |
| structured errors | yes | yes | yes | yes |
| harness tool restriction | Enforced (`--tools` allowlist, `Agent` denied) | Enforced (`--tools` list, extensions, MCP, skills off) | Enforced (sandbox mode, approvals denied, features disabled) | Advisory (`--mode plan`, settings rules) |
| `MIN_VERSION` | 2.1.259 | none | 0.172.0 | 1.5.20 |
| Host account override | `CLAUDE_CONFIG_DIR` | `PI_CODING_AGENT_DIR` | `CODEX_HOME` | No verified CLI support |

- `doctor` reports binary and version readiness. Dispatch probes the routed adapter
  and validates its launch arguments. See [Harness versions](runtime-compatibility.md#harness-versions).
- The tool row describes the default `role` mode. See [Host accounts and permissions](runtime-security.md#host-accounts-and-permissions)
  for opt-in bypass and the limits of the available evidence.
- Direct `resume` continues a harness session. V3 `task resume` reconciles persisted
  task and checkout state. See [Direct session continuation](../runtime/README.md#direct-session-continuation).

## Session lifecycle

1. **`dispatch`.**
   - Reject if a recursion-guard marker is set.
   - Require a positive, finite `--timeout`.
   - Load config. Refuse a native route. Refuse a write-role working directory that
     contains a config path.
   - Compose the prompt: the role profile from `agents/<role>.md`, a header with
     role, access, stream and owned paths, then the brief.
   - For a write role, require a non-empty `--owned` and a linked worktree.
   - Check that the adapter exists, the effort is supported, `account` exists, no
     guarded operator path overlaps the working directory, and the adapter accepts
     the run spec.
   - Take leases, check `--owned` overlap and record the claim under the dispatch
     guard.
   - Write `session.json` (`starting`) and `prompt.txt`.
   - Start the supervisor and record its pid and start-time token.
   - Return the session id.
2. **Supervisor.** Build adapter arguments and the host environment, set status
   `running` and start the harness. Run `adapter.drive` in a thread and journal
   normalized events and raw output. Watch for cancellation and timeout.
3. **Finish.** Keep the child process identity pinned through process group shutdown,
   then record the terminal event and set the final status. A recorded timeout or
   cancellation takes precedence over a late adapter verdict.

## Cancel, timeout, crash and reconcile

- **Cancel.** `cancel` writes `<session>/cancel` and sends SIGTERM to a live
  supervisor. The supervisor asks the adapter for its in-band cancel on a helper
  thread it never waits for (a harness that stopped reading stdin can block that
  write), and escalates against the harness process group from the moment of the
  request: SIGTERM after `GRACE`, SIGKILL after `2*GRACE`, and it abandons the
  adapter thread after `3*GRACE`. `GRACE` defaults to 5 s
  (`QUINTET_RT_GRACE`). The status is `cancelled`, even when the harness completes
  during the grace period.
- **Timeout.** Launch commands (`dispatch`, `resume`, `task`) require a positive,
  finite `--timeout` (default 3600 s) and start the same sequence with status
  `timeout`. `wait` and `wait-multi` accept `--timeout 0` (or omitted) for an
  unlimited wait and reject negative or non-finite values.
- **Crash.** `status`, `status-multi`, `wait`, `wait-multi`, `result` and `reconcile` detect supervisor loss using
  its PID and start-time token (from `/proc` or `ps`). Automatic termination of an
  orphaned harness group requires a live leader that matches its recorded process
  identity and Linux process-group pidfd support exposed through Python. The runtime
  detects that support at run time and skips numeric process-group signals during
  orphan recovery. If automatic cleanup cannot stop the orphan, identify and stop
  the surviving processes before retrying. Once no live orphan remains, the runtime
  can reconcile the session, for example by restoring the status from an existing
  `session.finished` event or recording `crashed` with an `error` of class `crash`.
- **Reconcile.** `status` checks only the requested sessions when given IDs.
  `reconcile` checks every session in the state directory and reports the sessions
  it changed and any recovery blockers by session. The [recursion guard](runtime-security.md#workflow-guards)
  covers this command and explicit runtime mutations such as `task step`.

## Error classes

| Class | Typical cause |
| --- | --- |
| `auth` | Harness not logged in, or API key rejected |
| `rate_limit`, `quota` | Provider limits. `retry_at` is set when the adapter can derive it. |
| `unavailable` | Harness missing, cannot start, or provider outage |
| `unsupported` | Unknown model, unsupported effort, or a request the harness rejects as invalid |
| `sandbox` | The harness reported a sandbox error (the Codex adapter maps `sandboxError` to it) |
| `timeout`, `crash` | Runtime-detected, see above |
| `policy_violation` | A guard refusal in the supervisor, an Antigravity permission wait or an unexpected Codex policy echo |
| `unknown` | An unclassified error, such as an adapter exception or provider text the adapter does not recognize |

`BLOCKED` (exit 3) is separate from these. It is a refusal before a session exists,
reported on stdout as `{"status":"blocked","reason":...}`.

## Limits

- Live trusted-host sessions and direct continuation are `NOT RUN`. See
  [Status and evidence](status.md#not-run-or-blocked).
- Pi implements RPC steering in the adapter. The runtime CLI does not expose it.

## Related

- [Runtime guide](../runtime/README.md)
- [Runtime security](runtime-security.md)
- [Runtime compatibility](runtime-compatibility.md)
- [Architecture decision records](adr/README.md) ([ADR 0009](adr/0009-multi-project-federation.md), [ADR 0010](adr/0010-colored-workflow-net-orchestration.md))
- [Workflow v4 instructions](../workflows/v4.md)
- [Glossary](glossary.md)
