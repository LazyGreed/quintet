# Glossary

This page defines the terms Quintet documentation uses, for readers who are new
to the project.

> [!NOTE]
> **TL;DR**
>
> - Terms are grouped as workflow, runtime and evidence.
> - A term links to the page that explains it in full.

## Workflow terms

| Term | Meaning |
| --- | --- |
| Acceptance condition | An observable result that shows a task is done, such as a command that exits 0 with expected output. Defined before work starts. |
| Coordinator | The main-session agent. It interprets the request, delegates, checks evidence and reports. The default coordinator is named Denia. |
| Worker | A subagent with a fixed role: Nora (research, read-only), Felix (implementation), Vera (independent review, read-only) or Iris (acceptance checks, read-only). Workers never delegate. |
| Harness | A coding-agent CLI that Quintet runs in: Pi, Claude Code, Antigravity CLI (`agy`) or Codex. |
| Native subagent | A worker started by the coordinator's own harness. This is the default for every role. |
| Stream | One unit of implementation work with one writer, a checkout and acceptance checks. |
| Write ownership | The path patterns one stream may change. Each path has at most one active writer. |
| Worktree | A Git working directory created with `git worktree add`. Parallel streams each use their own. |
| Workflow `v1` and `v2` | The two coordinator contracts the installer offers. See [Workflow](workflow.md). |
| DAG | Directed acyclic graph. In `v2`, streams are nodes and dependencies are edges that point from provider to dependent. No cycles are allowed. |
| Hard dependency | A stream needs another stream's verified output before it starts. |
| Read-only dependency | A stream reads another stream's paths but does not need its output to be final. |
| `REF` | The branch and commit a stream is reviewed or tested at, written `branch@sha`. |
| `BASE` | The target-branch commit a stream started from. |
| Verdict | A reviewer's result for one stream: `PASS`, `FAIL`, `NOT RUN` or `BLOCKED`. |
| Gate | A mechanical check run by the coordinator. `ready` checks a stream may start. `invalidate` checks verdicts still match current revisions before landing. `join` checks the combined result. |
| Join | The check that the landed streams work together on an integration branch. |
| Integration branch | A dedicated branch where verified streams are landed before any merge to the target branch. |
| Ledger | The SQLite file in which the coordinator records `v2` recovery attempts and their results. See [Workflow](workflow.md#v2-recovery). |
| Scope (recovery) | The stream ID, or the shared `integration` scope, to which retries are charged. |

## Runtime terms

The [runtime](../runtime/README.md) is optional. See
[Runtime architecture](runtime-architecture.md).

| Term | Meaning |
| --- | --- |
| Runtime (`quintet-rt`) | A Python program that runs a worker role on a different harness, model, effort or account than the coordinator. |
| Native route | A role that stays a native subagent. A role is native when its harness equals the coordinator's and its model, effort and account are all null. |
| Runtime route | A role started through `quintet-rt`. |
| `runtime.json` | The routing configuration, version 1. |
| Adapter | The module that speaks one harness's machine protocol and turns it into normalized events. |
| Sandbox | The `bwrap` (bubblewrap) container each runtime worker runs in. It fails closed: without it, nothing is dispatched. |
| Session | One dispatched worker run, with a state directory holding its record and events. |
| Supervisor | The detached process that runs one session. There is no daemon. |
| Lease | A `flock` lock that stops two sessions from using the same working directory or the same role and stream at once. |
| Ownership claim | A record of a write session's `--owned` patterns. It blocks an overlapping dispatch on the same repository. |
| Scratch home | A per-session home directory, mounted at `/tmp/qhome`, holding only the harness's credential files. |
| `doctor` | The `quintet-rt` command that checks the sandbox, config and adapters. It makes no model call. |
| Recursion guard | The check that makes `dispatch`, `resume`, `cancel` and `reconcile` exit 3 inside a worker. |

## Evidence terms

`observed`, `code-read`, `unverified`, `NOT RUN` and `BLOCKED` are defined in
[Evidence labels](evidence-labels.md).

## Limits

- The glossary defines terms as Quintet uses them. Harness-specific meanings are in the
  harness documentation.

## Related

- [Documentation index](README.md)
- [Evidence labels](evidence-labels.md)
