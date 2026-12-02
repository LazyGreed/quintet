# quintet-rt

`quintet-rt` runs a Quintet worker role (Felix, Vera, Iris or Nora) on a harness other
than the coordinator's, inside a bubblewrap sandbox, and records what it did as
normalized events. This page is the operator guide: how to install it, configure
routing and run sessions.

> [!NOTE]
> **TL;DR**
>
> - It is optional. Roles that stay on the coordinator's harness with no model, effort
>   or account override remain native subagents and do not use it.
> - It needs Linux and `bwrap`. If the sandbox cannot be built, `dispatch` and `doctor`
>   exit 3 (`BLOCKED`). There is no unsandboxed mode.
> - No live session has run on the final code, live `agy` is `BLOCKED`, resume is
>   unsupported on real adapters, and the network is not enforced. See
>   [Status and evidence](../docs/status.md) and
>   [Runtime limitations](../docs/runtime-limitations.md).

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
  - [V3 task orchestration](#v3-task-orchestration)
  - [Leases and ownership claims](#leases-and-ownership-claims)
- [Session states and errors](#session-states-and-errors)
- [Environment](#environment)
- [Limits](#limits)
- [Related](#related)

## Requirements

- Linux with `bwrap` (bubblewrap) that can create user namespaces. macOS and other
  platforms are unsupported.
- `python3` (3.8 or later by the code's syntax; see
  [Runtime compatibility](../docs/runtime-compatibility.md)).
- The harness executables you route to, on `PATH`: `pi`, `claude`, `codex` and `agy`.
  Each must already be logged in on the host (`agy` needs `GEMINI_API_KEY`).
  Minimum versions are `claude` 2.1.259, `codex` 0.172.0 and `agy` 1.5.20. `doctor`
  checks them. `dispatch` does not.
- For Felix, a linked git worktree (`git worktree add`). A main checkout is refused.

## Install

`install.sh` installs the runtime when a role routes through it (or with
`--with-runtime`), writes `runtime.json`, and runs `quintet-rt doctor`.

```sh
./install.sh --harness claude --scope global --coordinator claude --felix pi --vera codex
~/.local/share/quintet/runtime/quintet-rt doctor
```

- The launcher is `${XDG_DATA_HOME:-~/.local/share}/quintet/runtime/quintet-rt` for
  both scopes. The role profiles it reads are in `.../quintet/agents/`.
- A project install writes only `PROJECT/.quintet/runtime.json` inside the project, so
  a write-role worker cannot change code the coordinator runs.
- A native-only choice needs no runtime paths and writes nothing.
- In a source checkout the launcher is `runtime/quintet-rt` and the profiles come from
  `agents/`.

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
| `account` | An absolute directory without `..` or control characters. The harness's credential files are copied from here instead of the default directory (`~/.claude`, `~/.pi/agent`, `~/.codex`). In a project `.quintet/runtime.json`, `account` is accepted only if the identical absolute path appears in the global config's bindings or global `accounts` allow-list. It must exist at dispatch. `agy` copies no credential files. All configured/allowed `account` dirs are masked (`tmpfs`) inside the sandbox so workers see only `/tmp/qhome`. |

Unknown keys anywhere are rejected, and the config is read-only to workers.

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
> project or a parent. Use a separate worktree outside the project, or the global file.
> Read-only roles are not affected.

### Routing: native or runtime

A role is native when its harness equals `main`'s harness and its model, effort and
account are all null. Otherwise it routes through the runtime.

- `quintet-rt plan <role>` prints the decision.
- `quintet-rt dispatch` on a native role exits 2.
- Roles are fixed: Felix has write access to his working directory, and Vera, Iris and
  Nora are read-only. Access is not configurable.
- Four harnesses for each of five bindings (`main` plus four roles) is 4^5 = 1024
  combinations. All of them validate and route (the core tests enumerate them).

## Commands

Global options go before the command: `--project DIR` (default: the current directory;
it selects the project config and state directory) and `--quintet-root DIR` (the
directory holding `agents/<role>.md`).

| Command | What it does |
| --- | --- |
| `doctor [--json] [--strict]` | Checks the sandbox (write-denial probe plus positive control), loads the config, probes each adapter (runs the harness binary with its own `--version`, checks for credentials), and prints the per-role matrix and `dispatch_ready`. `--strict` exits 3 whenever `dispatch_ready` is false. No model call. |
| `plan ROLE [--cwd DIR] [--json]` | Prints route, access, harness argv, env variable names and the `bwrap` argv for a role, without starting anything. A native role prints a note. |
| `dispatch ROLE --cwd DIR --brief FILE [--stream ID] [--owned PATH ...] [--timeout SEC]` | Starts a session and returns at once with its id. `--brief -` reads stdin. `--owned` may repeat and takes path patterns. Felix needs at least one non-empty pattern (`**` claims the whole worktree). The paths go into the prompt and into an ownership claim that blocks an overlapping dispatch (see below). `--timeout` defaults to 3600 and must be positive and finite. |
| `wait ID... [--any \| --all] [--timeout SEC]` | Blocks on local state until the sessions finish. The default is all. |
| `status [ID...]` | Session summaries (all sessions in this project's state directory if no id). Reconciles first. |
| `events ID [--after SEQ] [--follow]` | Prints normalized events as JSON lines. `--follow` waits until the session finishes. |
| `result ID` | Final status, `result_text`, native session id, error and usage events of a finished session. |
| `cancel ID` | Requests cancellation. Prints `requested` or `already_finished`. |
| `resume ID --brief FILE [--timeout SEC]` | Continues a finished session. Currently `BLOCKED` for every real adapter, because none supports resume. Only the test fake does. |
| `reconcile` | Marks sessions whose supervisor has disappeared as `crashed` and lists them. |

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
| 2 | Usage or config error: a bad flag, an invalid or missing config, a native role, an unfinished session for `result`, an unreadable brief, or a `--timeout` that is not positive and finite. |
| 3 | `BLOCKED`, a policy or capability refusal. Causes: no sandbox, the recursion guard (`dispatch`, `resume`, `cancel`, `reconcile`), a duplicate lease, an overlapping `--owned` claim, an empty `--owned` for a write role, an unsupported effort, an adapter error, a missing adapter executable, or no resume support. `doctor` returns 3 only when the sandbox is unavailable; `doctor --strict` returns 3 whenever `dispatch_ready` is false. Default `doctor` leaves other problems as `dispatch_ready: false` with exit 0 (`install.sh` expects this). There is no override. |
| 124 | `wait` timed out with sessions still running. |

### Typical flow

```sh
quintet-rt doctor                       # sandbox ok, adapters installed, config sources
quintet-rt plan felix --cwd ../wt-parser    # what would run
id=$(quintet-rt dispatch felix --cwd ../wt-parser --stream parser --owned 'src/**' \
       --brief brief.md | python3 -c 'import sys,json;print(json.load(sys.stdin)["session"])')
quintet-rt wait "$id" --timeout 1800    # 0 completed, 1 failed, 124 still running
quintet-rt result "$id"
```

Session ids look like `20261129T101530-a1b2c3`.

### V3 task orchestration

Submit a single stream from a brief, or submit a JSON spec for a graph of streams.
`submit` pins the local target branch and creates linked worktrees. A spec has a
`streams` array with `id`, `write` and `brief` for each stream. Use `depends` for
hard dependencies and `read_depends` with `read` patterns for read-only dependencies.
Use `vera_brief` and the task-level `combined_brief` to specify acceptance checks.

```sh
quintet-rt task submit --base main --brief brief.md --owned 'src/**'
quintet-rt task run "$tid" --timeout 1800
quintet-rt task status "$tid"
```

Set `tid` from the `task_id` returned by submit. `run` advances runtime stages until
it needs a native handoff, reaches a terminal state, or times out. `step --wait`
advances one round and waits for a session to finish. For a native stage, use the
worktree and brief in `native_ready`. After Felix commits, attach the result with
`task attach "$tid" STREAM --stage felix`. Attach native Vera's structured `STREAM`
verdict with `task attach "$tid" STREAM --stage vera --verdict-file verdict.txt`.
`task handoff "$tid" STREAM --stage vera` prints the bindings and review instructions.
A dependent Vera reviews a separate clean worktree that combines the stream tip
with its verified prerequisites. A merge conflict blocks creation of that trial.

`--no-verify` applies to the single-stream fast path. DAG streams require independent
Vera verdicts. After all streams pass, `task land "$tid"` prepares the integration
checkout. For a DAG, obtain the combined instructions with
`task handoff "$tid" --stage combined`, run the specified checks in the prepared
checkout, then record the `JOIN` verdict with
`task land "$tid" --combined-verdict-file combined.txt`. Use
`task land "$tid" --combined-verify` to run a routed Vera for that check. A successful
landing prepares the integration branch for separate target-merge approval.

Use `task resume "$tid"` to reconcile session and checkout state, or add `--run`
to continue advancing available stages. Review preserved worktrees and recovery
state before retrying a blocked stream.

### Leases and ownership claims

- Write sessions take two exclusive leases (the working directory, and role plus
  stream). A second dispatch for the same ones exits 3 while the first session is alive.
- They also record an ownership claim under `<git common dir>/quintet-rt/claims/`,
  serialized by `dispatch.guard` in the same directory. A dispatch whose `--owned`
  patterns overlap (glob-aware) the claim of another active write session on the same
  repository exits 3, even when the sessions use different state directories.
- A session without a supervisor, or a claim without a session record, counts as active
  for 30 s. Claims of finished or dead sessions are pruned.
- `--owned` is checked only at dispatch. Inside a session it is a prompt instruction,
  and the ownership gates check the result.

For Felix the sandbox gives git a private copy of `refs/` and `logs/`. `git commit`
works, but only the branch checked out at dispatch is written back to the real
repository, by compare-and-swap with `git update-ref`. A change to any other ref is
dropped, and the session ends `failed` with `policy_violation`. See
[Runtime security](../docs/runtime-security.md).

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
| `QUINTET_WORKER`, `QUINTET_SESSION_DIR` | Recursion-guard markers set inside every sandboxed worker. Any non-empty value counts, including `0`. `dispatch`, `resume`, `cancel` and `reconcile` exit 3 when either is set. |
| `GEMINI_API_KEY` | Passed to `agy` workers. It is the only way `agy` authenticates in the sandbox. |
| `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` (and lowercase) | Passed through. |
| `QUINTET_RT_TESTING=1` with `QUINTET_RT_FAKE_ADAPTER=1` | Tests only. Every harness becomes a scripted fake that calls no model. `doctor` prints a warning. |

Workers receive an allowlisted environment only (`PATH`, locale, `TERM`, the proxy
variables, and for `agy` the API key), plus `HOME` and the harness config-dir variable
pointing at a scratch home.

## Limits

- The network is not enforced, and a worker can read its own harness credentials from
  the scratch home. See [Runtime limitations](../docs/runtime-limitations.md).
- `doctor` reports `dispatch_ready` true when a harness binary is absent. The gap shows
  only in the `binary` field.
- Evidence labels are defined in [Evidence labels](../docs/evidence-labels.md).

## Related

- [Runtime architecture](../docs/runtime-architecture.md)
- [Runtime security](../docs/runtime-security.md)
- [Runtime compatibility](../docs/runtime-compatibility.md)
- [Runtime testing and benchmarks](../docs/runtime-testing-and-benchmarks.md)
- [Runtime limitations](../docs/runtime-limitations.md)
- [Decision records](../docs/adr/README.md)
