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
return BLOCKED (exit 3) when one is set. The composed prompt also tells the
worker not to delegate or run `quintet-rt`. `doctor` reports `in_worker`.

## Consequences

- The guard is a check in the `quintet-rt` CLI, not a sandbox rule. A worker
  that invokes the Python modules directly, or clears both variables, is not
  stopped by it. Whether the sandbox leaves such a worker a usable launcher and
  state directory was not tested.
- Only runtime-launched workers carry the variable. Native subagents started by
  the host do not, so the guard does not cover them.

## Alternatives considered

- **No guard.** Not chosen. A worker that can run `quintet-rt dispatch` can spawn more workers on other accounts and models, outside the coordinator's plan and budget.
- **A sandbox rule instead of a CLI check.** The guard is a check in the `quintet-rt` CLI, not a sandbox rule (see Consequences).

## Related

[Runtime security](../runtime-security.md), [Runtime guide](../../runtime/README.md)
