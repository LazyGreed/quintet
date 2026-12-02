# Runtime security

`quintet-rt` launches trusted workers as local processes under the operator's
user account. It inherits the host environment, including `HOME`, and provides
no runtime-wide filesystem or network isolation. Workers can reach host files,
environment variables, credentials and services subject to the OS and their
harness controls. Use a trusted repository, harness and account.

## Host accounts and permissions

An `account` binding sets a harness configuration directory. The harness reads
and updates its host files directly. A project binding may select only an
identical absolute path declared in the global config's bindings or `accounts`
list. This is a config validation rule. The worker process retains its host
access. Project config can also set a routed binding's model, effort and
permissions, so review `.quintet/runtime.json` before running it. See the
[runtime guide](../runtime/README.md#configuration-runtimejson-version-1).

| Harness | Default `permissions: "role"` | Opt-in `permissions: "bypass"` |
| --- | --- | --- |
| Claude Code | Built-in tool allowlists, `Agent` denied, `dontAsk`, and user settings only | Adds `--dangerously-skip-permissions`. Tool allowlists still apply to the request. |
| Pi | Role tool list with extensions, MCP and skills disabled | Unsupported. Pi has no adapter bypass flag. |
| Codex | Requests `read-only` or `workspace-write`. It requests network access at turn start, checks the thread policy and denies approval requests. | Requests `danger-full-access`. The adapter still checks policy and denies approval requests. |
| Antigravity CLI | Advisory `plan` or `accept-edits` mode and settings deny rules | Adds `--dangerously-skip-permissions`. |

These are adapter requests and protocol checks. Live enforcement and bypass behavior on
trusted-host workers are `NOT RUN`. See [Runtime compatibility](runtime-compatibility.md#protocol-evidence-per-harness).

## Workflow guards

| Guard | What it checks |
| --- | --- |
| Linked worktree and working directory | Felix needs the root of a linked Git worktree. The runtime refuses broad working directories such as filesystem root or a directory containing a home directory. It protects against accidental selection of working directories containing operator paths, such as a bound account or, for Felix, `runtime.json`. |
| Leases and `--owned` claims | The runtime refuses overlapping active write sessions in the same repository. The prompt states ownership, and the V2 gates check actual diffs and revised commits afterward. |
| Recursion | Non-empty `QUINTET_WORKER` or `QUINTET_SESSION_DIR` blocks `dispatch`, `resume`, `cancel`, `reconcile` and task mutations with exit 3. A worker may still invoke local programs when its tools allow. Native subagents need their own host controls. |
| Evidence | Read-only snapshots detect changes between observations. Independent review and integration gates verify the declared paths and revisions. |

Working directory and ownership guards coordinate trusted work. The Git common
directory and refs remain shared. Worker commits update the real repository
immediately, and the runtime performs no post-session ref rollback. See
[Runtime architecture](runtime-architecture.md#git-refs).

## Logs and background sessions

The runtime redacts known credential literals from `events.jsonl`, `raw.jsonl`,
`harness.stderr` and supervisor output after the redactor starts. It gathers
strings from selected harness credential files and known API-key variables.
The inherited environment and arbitrary host files can contain other secrets, so
treat logs and briefs as sensitive. The supervisor can keep running after the
dispatch CLI exits. Use `wait`, `status` or `cancel` to manage a session.

## Related

- [Runtime limitations](runtime-limitations.md)
- [Read-only verification](read-only-verification.md)
- [Status and evidence](status.md)
- [Decision records](adr/README.md)
