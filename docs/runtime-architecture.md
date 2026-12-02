# Runtime architecture

This page explains how the optional runtime `quintet-rt` (in `runtime/`) lets a
Quintet worker role run on a different harness than the coordinator, for
contributors and operators who need to know how a session is built and ended.

> [!NOTE]
> **TL;DR**
>
> - There is no daemon. The `quintet-rt` CLI is short-lived. Each session has one
>   detached supervisor process that runs the sandboxed harness and journals events.
> - Every worker runs under `bwrap`. Felix gets his own linked worktree and a private
>   copy of the git refs.
> - The statements here come from reading the code (`code-read`). Anything observed or
>   `unverified` is marked. See [Evidence labels](evidence-labels.md) and
>   [Status and evidence](status.md).

Operator commands are in the [runtime guide](../runtime/README.md). Decisions are in
the [decision records](adr/README.md). Open issues are in
[Runtime limitations](runtime-limitations.md).

**Contents**

- [Components](#components)
  - [Configuration](#configuration)
  - [Policy and sandbox](#policy-and-sandbox)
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
  config.py      runtime.json v1: validation, global + project merge, route rule, cwd guard
  policy.py      bwrap argv, sandbox probe, env allowlist, scratch home, credential writeback
  state.py       state dir, session store, flock leases, pid + start-time identity tokens
  events.py      normalized event schema and validation
  supervisor.py  one detached process per session: runs the sandboxed harness, journals events
  notify.py      Unix socket wakeups for wait and event followers
  dag.py         task stages, native handoffs, stale evidence, and integration
  worktrees.py   linked worktree provisioning and trial assembly
  gates.py       V2 graph, ownership, and read-only gate subprocesses
  recovery.py    SQLite task and attempt bindings, plus the V2 recovery ledger
  adapters/      one module per harness: argv, protocol driver, event mapping, capabilities
  cli.py         commands, prompt composition, exit codes
```

`dispatch` validates, takes leases, writes the session record, and starts a
supervisor (`python -I -B -c ...` in its own session) that outlives the CLI process.
`wait` and `events --follow` use a Unix socket to wake on journal updates or
supervisor exit. Session metadata and the event journal remain on disk. Older
sessions without a reachable socket use a timed state recheck.

Task commands advance stages under a per-task lock and reconcile session results
against their recorded checkouts. The DAG runs V2 gates for prerequisites,
independent stream evidence and integration. Native handoffs require an operator
to launch the worker and attach its evidence. A submitted verdict supplies the
observer's report. The runtime verifies its bindings and the checkout snapshot,
while the observer runs the acceptance checks. Linked worktrees and task records
remain available for recovery after interruption.

### Configuration

`runtime.json` version 1 binds `main` and optionally `felix`, `vera`, `iris` and
`nora` to `{harness, model, effort, account}`.

- The project file (`<project>/.quintet/runtime.json`) overrides the global file
  (`$XDG_CONFIG_HOME/quintet/runtime.json`) per role, replacing a binding whole.
  A project config cannot declare `accounts`, and may select an `account` path
  only when the identical path appears in the global config's bindings or global
  `accounts` allow-list.
- Roles that no file lists default to `main`'s harness with null overrides.
- A role routes through the runtime unless its harness equals `main`'s and its model,
  effort and account are all null ([ADR 0006](adr/0006-routing-rule-and-compatibility.md)).
- Access is fixed by role: Felix is `write`, the others are `read`.

### Policy and sandbox

Every worker runs under `bwrap --unshare-all --share-net`.

- The root, `/dev` and `/proc` are read-only. `/tmp`, `/run`, `$HOME`, the passwd
  home, `/root`, `/run/user/*`, the state directory, and any configured or
  allow-listed `account` directories outside the masked home (including the
  session's own) are tmpfs.
- The working directory is re-bound (read-write for Felix only). The scratch home
  appears at `/tmp/qhome`. The harness's install tree is re-exposed read-only.
- Git metadata gets role-specific binds. All roles get the common git directory
  read-only. Felix additionally gets `objects/` and his own `worktrees/<id>/`
  read-write. `hooks/`, `config`, `info/`, `packed-refs`, `config.worktree` and the
  worktree pointer files (`commondir`, `gitdir`, the working directory's `.git`)
  stay read-only.

Felix needs a linked worktree (`git worktree add`). The working directory must hold a
`.git` file, not a directory, and the worktree's `HEAD` must be a regular file. The
main checkout, a subdirectory and a non-repository are `BLOCKED`.

The sandbox is verified before use. A read-only role must fail to write a probe file,
and a write role must succeed. A failed probe, a missing `bwrap` or a non-Linux
platform raises `BLOCKED` (exit 3). See [Runtime security](runtime-security.md).

The worker's environment is an allowlist (`PATH`, `LANG`, `LC_ALL`, `TERM`, proxy
variables and the adapter's API-key variable) plus `HOME=/tmp/qhome`, the harness
config-dir variable, and the two recursion-guard markers `QUINTET_WORKER=1` and
`QUINTET_SESSION_DIR` ([ADR 0007](adr/0007-recursion-guard.md)). The network
namespace is shared with the host. Nothing restricts network use.

### Git refs

`refs/` and `logs/` are not shared with Felix. Each session gets a private copy (lock
files skipped) bound over the real directories, so `git commit` works inside the
sandbox but nothing reaches the repository through them. After the worker has been
killed, the supervisor (`policy.PrivateGit`) compares the private refs with the copy
it started from.

- Only `refs/heads/<branch>` of the branch checked out at dispatch is written back,
  by `git update-ref` with the dispatch-time value as the old value
  (compare-and-swap). The new value must be a 40 or 64 hex-digit id of a commit in
  the object store. If the branch moved on the host meanwhile, the write is skipped
  and an `unknown` error says so. The commits stay in the object store.
- Any other created, modified or deleted ref is discarded and reported as a
  `policy_violation` error. The session then ends `failed` even if the harness
  reported success. The same holds when the own-branch write-back is skipped or
  fails, or the `HEAD` restore fails. Those are reported as `unknown` errors but also
  end the session `failed`.
- `HEAD` is read with `lstat` and `O_NOFOLLOW`. If the worker replaced it with a link
  or directory, or re-aimed a symbolic `HEAD`, the supervisor writes the dispatch-time
  content to `HEAD.qrt.tmp`, `os.replace`s it over `HEAD`, and reports a
  `policy_violation`. A detached `HEAD` that moved because of commits is normal and is
  not reported.
- The reflog copy is discarded and never audited. The real reflog gets only the
  supervisor's `update-ref` entry.

Not enforced: the own-branch write-back accepts any existing commit, so a worker can
reset, amend or rebase its own branch (the old tip stays in the reflog and object
store). The shared `objects/` stays read-write, so planted, deleted or corrupted
objects and `objects/info/alternates` are not detected. See
[Runtime limitations](runtime-limitations.md#p1).

### Supervisor and state directory

The state root is `$QUINTET_STATE_DIR`, else
`${XDG_STATE_HOME:-~/.local/state}/quintet/<sha256(realpath(project))[:16]>`. It has
mode 0700 and is owned by the current user.

```text
<state>/leases/<name>.lock          flock leases, held by the supervisor
<state>/sessions/<id>/session.json  record: role, harness, cwd, status, supervisor {pid, token}, child_pid ...
                      prompt.txt    the composed prompt (0600)
                      events.jsonl  normalized events (the API)
                      raw.jsonl     provider output, capped at 64 MiB, then a marker line
                      harness.stderr, supervisor.log
                      cancel        written by `cancel`
                      home/         scratch credential home (bound at /tmp/qhome)
```

Writes to `session.json` are atomic. A Felix session takes exclusive leases on
the working directory (both per state directory and per repository under
`<git common dir>/quintet-rt/leases/`, keyed by canonical git common dir plus
worktree realpath, so different `QUINTET_STATE_DIR` values cannot bypass it) and
on role plus `--stream`. A second dispatch that hits a held lease exits 3. The
supervisor inherits the lease file descriptors, so a dead supervisor releases
them.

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
  A claim whose session record is missing or unreadable, or whose session has no
  supervisor yet, counts as active for 30 s (`ACTIVE_GRACE`), so the check fails
  closed.
- Claims of finished or dead sessions are pruned at the next dispatch.
- The sandbox mounts the common directory read-only, so a worker cannot edit claims.

> [!WARNING]
> `--owned` is a coordination check. The sandbox confines writes to the worktree, not
> to the owned patterns, and the prompt only tells the worker to stay inside them.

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
| `argv_env(spec)` | What to run inside the sandbox. The prompt is never on argv. |
| `drive(proc, spec, emit, cancel_event)` | Speak the protocol and emit normalized events |
| `cancel(proc)` | In-band stop |
| `credential_spec()` | Which files to seed, and which env variable names the config directory and API key |
| `harness_effort_map()`, `readonly_paths()`, `tool_restriction(access)` | Effort mapping, read-only paths and tool restriction for the role |

| Harness | Transport | Prompt delivery | In-band cancel |
| --- | --- | --- | --- |
| Claude Code | `claude -p --input-format stream-json --output-format stream-json --verbose` | `stream-json` user message on stdin | `control_request` `interrupt`. Stdin is closed after the result. |
| Pi | `pi --mode rpc`, JSONL | RPC `prompt` command on stdin | RPC `abort`. Ends on `agent_settled`. |
| Codex | `codex app-server --listen stdio://`, JSON-RPC | `turn/start` after `initialize` and `thread/start` | `turn/interrupt` |
| Antigravity CLI | `agy --input-format stream-json --output-format stream-json` | One `user` event line on stdin | SIGINT to the harness process group |

- **Codex:** the adapter always answers approval and elicitation requests with a
  denial, uses `approvalPolicy "never"`, and fails closed unless the `thread/start`
  result echoes the requested sandbox (`workspace-write` for Felix, `read-only`
  otherwise).
- **Antigravity:** the `stream-json` message shapes were taken from vendor
  documentation and were not checked against the binary (`unverified`).

### Capability matrix

From each adapter's `capabilities()` and `tool_restriction()` at the time of writing.

| | Claude Code | Pi | Codex | Antigravity CLI |
| --- | --- | --- | --- | --- |
| resume | no | no | no | no |
| steer | no | Adapter only, no caller in the core | no | no |
| interrupt (in-band cancel) | yes | yes | yes | yes (SIGINT) |
| usage events | yes | yes | yes | yes |
| structured errors | yes | yes | yes | yes |
| harness tool restriction | Enforced (`--tools` allowlist, `Agent` denied) | Enforced (`--tools` list, extensions, MCP, skills off) | Enforced (sandbox mode, approvals denied, features disabled) | Advisory (`--mode plan`, settings rules) |
| `MIN_VERSION` | 2.1.259 | none | 0.172.0 | 1.5.20 |
| credential files seeded | `.credentials.json` | `auth.json` | `auth.json` | None (`GEMINI_API_KEY` only) |

- `MIN_VERSION` is checked by `doctor` only. Each adapter's `probe()` reports
  `usable: false` with class `unsupported` for an older binary, and `doctor` then sets
  `dispatch_ready` false. `dispatch` does not call `probe()`. It validates the run
  spec and fails closed on adapter errors, so an old harness binary is not refused at
  dispatch by version alone.
- Resume is `no` for the real adapters (`RESUME_PERSISTED = False` in Codex and
  Antigravity), because each session gets a new scratch home and a harness's own
  session store from an earlier session is gone. Only the scripted fake adapter
  advertises resume.
- "Enforced" in the tool row means the harness itself refuses. The filesystem
  boundary is the sandbox for all four ([ADR 0002](adr/0002-bwrap-sandbox-fail-closed.md)).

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
     operator-owned path lies inside the working directory, the sandbox probe passes,
     the working directory contains no credential directory, and the adapter accepts
     the run spec.
   - Take leases, check `--owned` overlap and record the claim under the dispatch
     guard.
   - Write `session.json` (`starting`) and `prompt.txt`.
   - Start the supervisor and record its pid and start-time token.
   - Return the session id.
2. **Supervisor.** Set status `running`, seed the scratch home, build the sandboxed
   argv and start the harness. Run `adapter.drive` in a thread, journaling events to
   `events.jsonl` and provider lines to `raw.jsonl`. Watch for cancel and timeout. For
   Felix, create the private refs copy first.
3. **Finish.**
   - Kill stragglers in the process group.
   - Audit the private refs and write back the own branch.
   - Write back changed credential files ([ADR 0003](adr/0003-scratch-credential-home.md)).
   - Append `session.finished` and set the terminal status.
   - A git-ref violation makes the session `failed`. So does a failed or skipped
     own-branch write-back or `HEAD` restore. These are emitted as class `unknown` but
     still mark the session violated.
   - The terminal status follows a fixed precedence, strongest first: policy
     violation (`failed`), then `timeout`, then `cancelled`, then the adapter's own
     verdict (`failed` or `completed`), then `crashed`. A harness that reports
     `completed` after a timeout or cancel was already recorded (it finished during
     the escalation grace) does not win: the session ends `timeout` or `cancelled`.
   - A refused credential write-back is only recorded as a `policy_violation` error
     event and leaves the status unchanged.
   - The terminal event is always written, even after an adapter exception.

## Cancel, timeout, crash and reconcile

- **Cancel.** `cancel` writes `<session>/cancel` and sends SIGTERM to a live
  supervisor. The supervisor asks the adapter for its in-band cancel on a helper
  thread it never waits for (a harness that stopped reading stdin can block that
  write), and escalates against the harness process group from the moment of the
  request: SIGTERM after `GRACE`, SIGKILL after `2*GRACE`, and it abandons the
  adapter thread after `3*GRACE`. `GRACE` defaults to 5 s
  (`QUINTET_RT_GRACE`). The status is `cancelled`, even when the harness completes
  during the grace period.
- **Timeout.** `--timeout` (default 3600 s, positive and finite, so `0` is rejected)
  starts the same sequence with status `timeout`.
- **Crash.** If the supervisor dies, nothing writes a terminal state. Its pid and
  `/proc` start-time token no longer match. `status`, `wait`, `result` and `reconcile`
  check this and write `crashed` with an `error` of class `crash`. If the journal
  already ends with `session.finished`, the recorded status is used instead. A session
  whose supervisor has not been recorded within 30 s of creation is not judged yet.
- **Reconcile.** `reconcile` applies that check to every session in the state
  directory and lists the sessions it changed. `dispatch`, `resume`, `cancel` and
  `reconcile` are refused inside a worker. `wait`, `status`, `events` and `result` are
  not.

## Error classes

| Class | Typical cause |
| --- | --- |
| `auth` | Harness not logged in, or API key rejected |
| `rate_limit`, `quota` | Provider limits. `retry_at` is set when the adapter can derive it. |
| `unavailable` | Harness missing, cannot start, or provider outage |
| `unsupported` | Unknown model, unsupported effort, or a request the harness rejects as invalid |
| `sandbox` | The harness reported a sandbox error (the Codex adapter maps `sandboxError` to it) |
| `timeout`, `crash` | Runtime-detected, see above |
| `policy_violation` | The worker or supervisor broke a policy: a ref other than the own branch changed, `HEAD` was re-aimed, a credential write-back was refused, a `Blocked` refusal inside the supervisor, or an adapter reported that the harness waited for a permission the runtime cannot grant or did not apply the requested policy (Antigravity `WAITING`, the Codex `thread/start` check). A git-ref violation (own-branch rule) ends the session `failed`, whatever else was recorded. A refused credential write-back is only recorded and leaves the status unchanged. Not every `policy_violation` error changes the status. |
| `unknown` | Anything else. This includes a skipped or failed own-branch write-back or `HEAD` restore (these still end the session `failed`) and an adapter exception. Adapters infer the class from provider text, so a reworded message can land here. |

`BLOCKED` (exit 3) is separate from these. It is a refusal before a session exists,
reported on stdout as `{"status":"blocked","reason":...}`.

## Limits

- No live harness session has run on the final code, so adapter behavior against real
  harnesses is `NOT RUN` or `unverified`. See
  [Status and evidence](status.md#not-run-or-blocked).
- Resume, steering and the network boundary are not supported or not enforced. See
  [Runtime limitations](runtime-limitations.md).

## Related

- [Runtime guide](../runtime/README.md)
- [Runtime security](runtime-security.md)
- [Runtime compatibility](runtime-compatibility.md)
- [Architecture decision records](adr/README.md)
- [Glossary](glossary.md)
