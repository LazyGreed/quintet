# quintet-rt

`quintet-rt` runs a Quintet worker role (Felix, Vera, Iris, Nora) on a harness
other than the coordinator's, inside a bubblewrap sandbox, and records what it
did as normalized events. It is Python 3 standard library only and has no
daemon: each session gets one detached supervisor process, and every command is
a short process that reads the state directory.

Roles that stay on the coordinator's harness with no model, effort or account
override do not use it. They remain native subagents. Design and limits:
[architecture](../docs/runtime-architecture.md),
[security](../docs/runtime-security.md),
[compatibility](../docs/runtime-compatibility.md),
[limitations](../docs/runtime-limitations.md).

## Requirements

- Linux with `bwrap` (bubblewrap) that can create user namespaces. Without it
  `dispatch` and `doctor` exit 3 (BLOCKED); there is no unsandboxed mode. macOS
  and other platforms are unsupported.
- `python3` (3.8 or later by the code's syntax; see
  [compatibility](../docs/runtime-compatibility.md)).
- The harness executables you route to, on `PATH`: `pi`, `claude`, `codex`,
  `agy`. Each must already be logged in on the host (`agy` needs
  `GEMINI_API_KEY`). Minimum versions: claude 2.1.259, codex 0.172.0, agy
  1.5.20. `doctor` checks them; `dispatch` does not.
- For Felix, a linked git worktree (`git worktree add`). A main checkout is
  refused.

## Install

`install.sh` installs the runtime when a role routes through it (or with
`--with-runtime`), writes `runtime.json`, and runs `quintet-rt doctor`:

```sh
./install.sh --harness claude --scope global --coordinator claude --felix pi --vera codex
~/.local/share/quintet/runtime/quintet-rt doctor
```

The launcher is `${XDG_DATA_HOME:-~/.local/share}/quintet/runtime/quintet-rt`
for both scopes. Role profiles it reads are in `.../quintet/agents/`. A project
install writes only `PROJECT/.quintet/runtime.json` inside the project, so a
write-role worker cannot change code the coordinator runs. A native-only choice
needs no runtime paths and writes nothing. In a source checkout the launcher is
`runtime/quintet-rt` and profiles come from `agents/`. Installer flags and
rollback: [compatibility](../docs/runtime-compatibility.md#installer).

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
| `agents` | Optional bindings for `felix`, `vera`, `iris`, `nora`. Other keys are errors. |
| `harness` | `pi`, `claude`, `codex` or `agy`. Required in every binding. |
| `model` | Passed to the harness as its model. String, not starting with `-`, no whitespace. `null` or absent keeps the harness default. |
| `effort` | `low`, `medium`, `high`, `xhigh`, `max` or `null`. A harness that cannot map it is BLOCKED at dispatch. |
| `account` | Absolute directory without `..`. The harness's credential files are copied from here instead of the default directory (`~/.claude`, `~/.pi/agent`, `~/.codex`). Must exist at dispatch. `agy` copies no credential files. |

Unknown keys anywhere are rejected, and the config is read-only to workers.

Where it is read:

| Scope | Path |
| --- | --- |
| Global | `${XDG_CONFIG_HOME:-~/.config}/quintet/runtime.json` |
| Project | `<project>/.quintet/runtime.json` |

Both are loaded when present; the project file has precedence. `main` comes
from the highest-precedence file that has one. Each role's binding is replaced
whole by the highest-precedence file that lists it (a project `felix` does not
inherit the global `felix.model`). A role listed in neither file takes
`main`'s harness with null model, effort and account. If neither file exists,
everything is native.

A write role (Felix) cannot be dispatched with a cwd that contains either
config path: `quintet-rt` refuses, because configs are operator-owned. A
project `runtime.json` therefore cannot serve Felix when his cwd is the project
or a parent. Use a separate worktree outside the project, or the global file.
Read-only roles are not affected.

### Routing: native or runtime

A role is native when its harness equals `main`'s harness and its model, effort
and account are all null. Otherwise it routes through the runtime.
`quintet-rt plan <role>` prints the decision, and `quintet-rt dispatch` on a
native role exits 2.

Roles are fixed: Felix has write access to his cwd, and Vera, Iris and Nora are
read-only. Access is not configurable. Four harnesses for each of five bindings
(`main` plus four roles) is 4^5 = 1024 combinations. All of them validate and
route (the core tests enumerate them).

## Commands

Global options go before the command: `--project DIR` (default: current
directory; selects the project config and state directory) and
`--quintet-root DIR` (directory holding `agents/<role>.md`).

| Command | What it does |
| --- | --- |
| `doctor [--json]` | Checks the sandbox (write-denial probe plus positive control), loads the config, probes each adapter (runs the harness binary with its own `--version`, checks for credentials), prints the per-role matrix and `dispatch_ready`. No model call. |
| `plan ROLE [--cwd DIR] [--json]` | Prints route, access, harness argv, env variable names and the bwrap argv for a role, without starting anything. A native role prints a note. |
| `dispatch ROLE --cwd DIR --brief FILE [--stream ID] [--owned PATH ...] [--timeout SEC]` | Starts a session and returns at once with its id. `--brief -` reads stdin. `--owned` may repeat and takes path patterns; Felix needs at least one non-empty pattern (`**` claims the whole worktree). The paths go into the prompt and into an ownership claim that blocks an overlapping dispatch (see below). `--timeout` defaults to 3600 and must be positive and finite. |
| `wait ID... [--any \| --all] [--timeout SEC]` | Blocks on local state until the sessions finish. Default is all. |
| `status [ID...]` | Session summaries (all sessions in this project's state dir if no id). Reconciles first. |
| `events ID [--after SEQ] [--follow]` | Prints normalized events as JSON lines. `--follow` waits until the session finishes. |
| `result ID` | Final status, `result_text`, native session id, error and usage events of a finished session. |
| `cancel ID` | Requests cancellation. Prints `requested` or `already_finished`. |
| `resume ID --brief FILE [--timeout SEC]` | Continues a finished session. Currently BLOCKED for every real adapter (none supports resume); only the test fake does. |
| `reconcile` | Marks sessions whose supervisor has disappeared as `crashed` and lists them. |

The brief is read from a file (or stdin), never passed on argv. The worker
prompt is the role profile plus a header (role, access, stream, owned paths, a
no-delegation rule) plus the brief.

Output is one JSON object per command on stdout (`doctor` prints text unless
`--json`; `events` prints one JSON object per line). Errors are
`{"status":"error","error":...}` (exit 2) or `{"status":"blocked","reason":...}`
(exit 3).

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success. For `dispatch` this means the session started, not that it passed. |
| 1 | `wait` saw a finished session that is not `completed`, or `result` was called on one. |
| 2 | Usage or config error (bad flag, invalid or missing config, native role, unfinished session for `result`, unreadable brief, a `--timeout` that is not positive and finite). |
| 3 | BLOCKED: policy or capability refusal. No sandbox, recursion guard (`dispatch`, `resume`, `cancel`, `reconcile`), duplicate lease, overlapping `--owned` claim, empty `--owned` for a write role, unsupported effort, adapter error, no resume support. `doctor` returns 3 only when the sandbox is unavailable; other problems set `dispatch_ready` to false and still exit 0. There is no override. |
| 124 | `wait` timed out with sessions still running. |

### Typical flow

```sh
quintet-rt doctor                       # sandbox ok, adapters installed, config sources
quintet-rt plan felix --cwd ../wt-s1    # what would run
id=$(quintet-rt dispatch felix --cwd ../wt-s1 --stream s1 --owned 'src/**' \
       --brief brief.md | python3 -c 'import sys,json;print(json.load(sys.stdin)["session"])')
quintet-rt wait "$id" --timeout 1800    # 0 completed, 1 failed, 124 still running
quintet-rt result "$id"
```

Session ids look like `20261129T101530-a1b2c3`. Write sessions take two
exclusive leases (the cwd, and role plus stream); a second dispatch for the same
ones exits 3 while the first session is alive. They also record an ownership
claim under `<git common dir>/quintet-rt/claims/`, serialized by
`dispatch.guard` in the same directory. A dispatch whose `--owned` patterns
overlap (glob-aware) the claim of another active write session on the same
repository exits 3, even when the sessions use different state directories. A
session without a supervisor, or a claim without a session record, counts as
active for 30 s; claims of finished or dead sessions are pruned. `--owned` is checked only at dispatch; inside a session it is a prompt
instruction, and the ownership gates check the result.

For Felix the sandbox gives git a private copy of `refs/` and `logs/`.
`git commit` works, but only the branch checked out at dispatch is written
back to the real repository, by compare-and-swap with `git update-ref`. A
change to any other ref is dropped and the session ends `failed` with
`policy_violation`. See [security](../docs/runtime-security.md).

## Session states and errors

Statuses: `starting`, `running`, then one of `completed`, `failed`, `cancelled`,
`timeout`, `crashed`. Error event classes: `auth`, `rate_limit`, `quota`,
`unavailable`, `unsupported`, `sandbox`, `timeout`, `crash`, `policy_violation`,
`unknown`. The earlier spellings `policy` and `other` are still accepted on
input and stored as `policy_violation` and `unknown`.
Every `error` event has a `retry_at` field, null unless the adapter could derive a reset time.
Details: [architecture](../docs/runtime-architecture.md).

## Environment

| Variable | Effect |
| --- | --- |
| `XDG_CONFIG_HOME` | Global config location. |
| `XDG_STATE_HOME`, `QUINTET_STATE_DIR` | State root. The default is `$XDG_STATE_HOME/quintet/<16 hex chars of the project path hash>` (`~/.local/state` if unset); `QUINTET_STATE_DIR` names the directory itself. |
| `QUINTET_RT_GRACE` | Seconds between cancel stages (default 5). |
| `QUINTET_WORKER`, `QUINTET_SESSION_DIR` | Recursion-guard markers set inside every sandboxed worker. Any non-empty value counts, including `0`. `dispatch`, `resume`, `cancel` and `reconcile` exit 3 when either is set. |
| `GEMINI_API_KEY` | Passed to `agy` workers; the only way `agy` authenticates in the sandbox. |
| `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` (and lowercase) | Passed through. |
| `QUINTET_RT_TESTING=1` with `QUINTET_RT_FAKE_ADAPTER=1` | Tests only: every harness becomes a scripted fake that calls no model. `doctor` prints a warning. |

Workers receive an allowlisted environment only (`PATH`, locale, `TERM`, the
proxy variables, and for `agy` the API key), plus `HOME` and the harness
config-dir variable pointing at a scratch home.
