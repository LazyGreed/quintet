# 0007. Recursion guard: QUINTET_WORKER and QUINTET_SESSION_DIR

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Accepted | 2026-11-29 | Runtime (`quintet-rt`) | [Decision records](README.md) |

## Context

A worker that can run `quintet-rt dispatch` can spawn more workers on other
accounts and models, outside the coordinator's plan and budget.

## Decision

The runtime sets two markers in every worker's environment: `QUINTET_WORKER=1`
and `QUINTET_SESSION_DIR=<session id>`. A non-empty value of either counts as
set, including `0`. `quintet-rt dispatch`, `resume`, `cancel` and `reconcile`
return `BLOCKED` (exit 3) when one is set. V3 also applies the guard to task
mutations. The prompt instructs the worker to avoid delegation, and `doctor`
reports `in_worker`.

## Consequences

- The guard checks the environment at the `quintet-rt` CLI entry points.
  Host process access and direct harness launches fall outside its scope.
- Only runtime-launched workers carry the variable. Native subagents started by
  the host do not, so the guard does not cover them.

## Alternatives considered

- **No guard.** Not chosen. A worker that can run `quintet-rt dispatch` can spawn more workers on other accounts and models, outside the coordinator's plan and budget.
- **OS enforcement.** The decision covers guarded CLI entry points for trusted workers.

## Related

[Runtime security](../runtime-security.md), [Runtime guide](../../runtime/README.md)
