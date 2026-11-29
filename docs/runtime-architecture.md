# Runtime architecture

This describes `quintet-rt` (`runtime/`), the optional runtime that lets a
Quintet worker role run on a different harness than the coordinator. Operator
commands are in [runtime/README.md](../runtime/README.md). Decisions are in
[docs/adr](adr/). Statements below come from reading the code; where behavior
was observed or is unverified it is marked.

## Components

```
quintet-rt (CLI, short-lived)
  config.py      runtime.json v1: validation, global + project merge, route rule, cwd guard
  policy.py      bwrap argv, sandbox probe, env allowlist, scratch home, credential writeback
  state.py       state dir, session store, flock leases, pid + start-time identity tokens
  events.py      normalized event schema and validation
  supervisor.py  one detached process per session: runs the sandboxed harness, journals events
  adapters/      one module per harness: argv, protocol driver, event mapping, capabilities
  cli.py         commands, prompt composition, exit codes
```

There is no daemon. `dispatch` validates, takes leases, writes the session
record, and starts a supervisor (`python -I -B -c ...` in its own session) that
outlives the CLI process. Later commands only read files.

### Configuration

`runtime.json` version 1 binds `main` and optionally `felix`, `vera`, `iris`,
`nora` to `{harness, model, effort, account}`. The project file
(`<project>/.quintet/runtime.json`) overrides the global file
(`$XDG_CONFIG_HOME/quintet/runtime.json`) per role, replacing a binding whole.
Roles that no file lists default to `main`'s harness with null overrides. A role
routes through the runtime unless its harness equals `main`'s and model,
effort and account are all null ([ADR 0006](adr/0006-routing-rule-and-compatibility.md)).
Access is fixed by role: Felix is `write`, the others `read`.

### Policy and sandbox

Every worker runs under `bwrap --unshare-all --share-net` with a read-only
root, `/dev`, `/proc`, and tmpfs over `/tmp`, `/run`, `$HOME`, the passwd home,
`/root`, `/run/user/*` and the state directory. The cwd is re-bound (read-write
for Felix only), the scratch home appears at `/tmp/qhome`, and the harness's
install tree is re-exposed read-only. Git metadata gets role-specific binds:
all roles can read it; Felix can write `objects/`, `refs/`, `logs/` and his own
`worktrees/<id>/`, while `hooks/`, `config`, `info/`, `packed-refs`,
`config.worktree` and the worktree pointer files stay read-only. Other branches'
refs remain writable because `objects/` and `refs/` are shared; the verification
gates, not the sandbox, check that.

The sandbox is verified before use: a read-only role must fail to write a probe
file and a write role must succeed. A failed probe, missing `bwrap` or a
non-Linux platform raises BLOCKED (exit 3). See
[runtime-security.md](runtime-security.md).

The worker's environment is an allowlist (`PATH`, `LANG`, `LC_ALL`, `TERM`,
proxy variables, the adapter's API-key variable) plus `HOME=/tmp/qhome`, the
harness config-dir variable, and `QUINTET_WORKER=1`.

### Supervisor and state directory

State root: `$QUINTET_STATE_DIR`, else
`${XDG_STATE_HOME:-~/.local/state}/quintet/<sha256(realpath(project))[:16]>`,
mode 0700 and owned by the current user.

```
<state>/leases/<name>.lock          flock leases, held by the supervisor
<state>/sessions/<id>/session.json  record: role, harness, cwd, status, supervisor {pid, token}, child_pid ...
                      prompt.txt    the composed prompt (0600)
                      events.jsonl  normalized events (the API)
                      raw.jsonl     provider output, capped at 64 MiB, then a marker line
                      harness.stderr, supervisor.log
                      cancel        written by `cancel`
                      home/         scratch credential home (bound at /tmp/qhome)
```

Writes to `session.json` are atomic. A Felix session takes two exclusive
leases, one on the cwd and one on role plus `--stream`. A second dispatch that
hits a held lease exits 3. Because the supervisor inherits the lease file
descriptors, a dead supervisor releases them.

### Events

`events.jsonl` holds one JSON object per line. The writer adds a monotonic
`seq` and a UTC `ts`.

| `type` | Fields besides `seq`, `ts` |
| --- | --- |
| `session.started` | `harness`, `native_session_id` |
| `text` | `text` |
| `tool` | `name`, `status` |
| `usage` | `input`, `output`, `cache` (integers), `cost_usd` (number or null) |
| `error` | `class`, `message`, `retry_at` |
| `session.finished` | `status`, `result_text`, `native_session_id` |

`error.class` is one of `auth`, `rate_limit`, `quota`, `unavailable`,
`unsupported`, `sandbox`, `timeout`, `crash`, `policy`, `other`.
`session.finished.status` is one of `completed`, `failed`, `cancelled`,
`timeout`, `crashed`. The validator rejects other values and any
`native_session_id` that does not match `[A-Za-z0-9][A-Za-z0-9._:-]{0,127}`.
`result_text` is the harness's final message, or the concatenated text events
(capped at 1 MiB) when the harness gives none.

### Adapter interface

An adapter (`adapters/<harness>.py`, class `Adapter`) provides:
`capabilities()`, `probe()`, `argv_env(spec)` (what to run inside the sandbox;
the prompt is never on argv), `drive(proc, spec, emit, cancel_event)` (speak the
protocol and emit normalized events), `cancel(proc)` (in-band stop),
`credential_spec()` (which files to seed, which env variable names the config
directory and API key), `harness_effort_map()`, `readonly_paths()` and
`tool_restriction(access)`. The core never parses harness output.

| Harness | Transport | Prompt delivery | In-band cancel |
| --- | --- | --- | --- |
| Claude Code | `claude -p --input-format stream-json --output-format stream-json --verbose` | stream-json user message on stdin | `control_request` `interrupt`; stdin closed after the result |
| Pi | `pi --mode rpc`, JSONL | RPC `prompt` command on stdin | RPC `abort`; ends on `agent_settled` |
| Codex | `codex app-server --listen stdio://`, JSON-RPC | `turn/start` after `initialize`, `thread/start` | `turn/interrupt` |
| Antigravity CLI | `agy --input-format stream-json --output-format stream-json` | one `user` event line on stdin | SIGINT to the harness process group |

Codex: the adapter always answers approval and elicitation requests with a
denial, uses `approvalPolicy "never"`, and fails closed unless the
`thread/start` result echoes the requested sandbox (`workspace-write` for
Felix, `read-only` otherwise). Antigravity: the stream-json message shapes
were taken from vendor documentation and were not checked against the binary
(unverified).

### Capability matrix

From each adapter's `capabilities()` and `tool_restriction()` at the time of
writing.

| | Claude Code | Pi | Codex | Antigravity CLI |
| --- | --- | --- | --- | --- |
| resume | no | no | no | no |
| steer | no | adapter only, no caller in the core | no | no |
| interrupt (in-band cancel) | yes | yes | yes | yes (SIGINT) |
| usage events | yes | yes | yes | yes |
| structured errors | yes | yes | yes | yes |
| harness tool restriction | enforced (`--tools` allowlist, `Agent` denied) | enforced (`--tools` list, extensions, MCP, skills off) | enforced (sandbox mode, approvals denied, features disabled) | advisory (`--mode plan`, settings rules) |
| `min_version` reported | 2.1.259 | none | 0.172.0 | none |
| credential files seeded | `.credentials.json` | `auth.json` | `auth.json` | none (`GEMINI_API_KEY` only) |

`min_version` is reported by `doctor` but nothing enforces it. Resume is `no`
everywhere because each session gets a new scratch home, so a harness's own
session store from an earlier session is gone.
"Enforced" in the tool row means the harness itself refuses; the filesystem
boundary is the sandbox for all four ([ADR 0002](adr/0002-bwrap-sandbox-fail-closed.md)).

## Lifecycle

1. `dispatch`: reject if `QUINTET_WORKER` is set; load config; refuse a native
   route; refuse a write-role cwd that contains a config path; compose the
   prompt (role profile from `agents/<role>.md`, a header with role, access,
   stream and owned paths, then the brief); check the adapter exists, effort is
   supported, `account` exists, no operator-owned path lies inside the cwd, the
   sandbox probe passes, and the cwd contains no credential directory; take
   leases; write `session.json` (`starting`) and `prompt.txt`; start the
   supervisor; record its pid and start-time token. Returns the session id.
2. Supervisor: status `running`; seed the scratch home; build the sandboxed
   argv; start the harness; run `adapter.drive` in a thread, journaling events
   to `events.jsonl` and provider lines to `raw.jsonl`; watch for cancel and
   timeout.
3. Finish: kill stragglers in the process group, write back changed credential
   files ([ADR 0003](adr/0003-scratch-credential-home.md)), append
   `session.finished`, set the terminal status. The terminal event is always
   written, even after an adapter exception.

## Cancel, timeout, crash, reconcile

- **Cancel.** `cancel` writes `<session>/cancel` and sends SIGTERM to a live
  supervisor. The supervisor calls the adapter's in-band cancel, then escalates
  against the harness process group: SIGTERM after `GRACE`, SIGKILL after
  `2*GRACE`, and abandons the adapter thread after `3*GRACE`. `GRACE` defaults
  to 5 s (`QUINTET_RT_GRACE`). The status is `cancelled`.
- **Timeout.** `--timeout` (default 3600 s, `0` for none) starts the same
  sequence with status `timeout`.
- **Crash.** If the supervisor dies, nothing writes a terminal state. Its pid
  and `/proc` start-time token no longer match. `status`, `wait`, `result` and
  `reconcile` check this and write `crashed` with an `error` of class `crash`.
  If the journal already ends with `session.finished` the recorded status is
  used instead. A session whose supervisor has not been recorded within 30 s of
  creation is not judged yet.
- **Reconcile.** `reconcile` applies that check to every session in the state
  directory and lists the sessions it changed.

## Error classes

| Class | Typical cause |
| --- | --- |
| `auth` | Harness not logged in, or API key rejected |
| `rate_limit`, `quota` | Provider limits; `retry_at` set when the adapter can derive it |
| `unavailable` | Harness missing, cannot start, provider outage |
| `unsupported` | Unknown model, unsupported effort, or a request the harness rejects as invalid |
| `sandbox` | The harness reported a sandbox error (the Codex adapter maps `sandboxError` to it) |
| `timeout`, `crash` | Runtime-detected, see above |
| `policy` | Runtime refusal at run time (for example a refused credential writeback, an unanswerable approval request) |
| `other` | Anything else; adapters infer class from provider text, so a reworded message can land here |

BLOCKED (exit 3) is separate from these: it is a refusal before a session
exists, reported on stdout as `{"status":"blocked","reason":...}`.
