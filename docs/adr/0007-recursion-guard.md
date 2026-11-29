# 0007. Recursion guard: QUINTET_WORKER

Status: accepted

## Context

A worker that can run `quintet-rt dispatch` can spawn more workers on other
accounts and models, outside the coordinator's plan and budget.

## Decision

The runtime sets `QUINTET_WORKER=1` in every worker's environment. `quintet-rt
dispatch` and `resume` return BLOCKED (exit 3) when it is set. The composed
prompt also tells the worker not to delegate or run `quintet-rt`. `doctor`
reports `in_worker`.

## Consequences

- The guard is a check in the `quintet-rt` CLI, not a sandbox rule. A worker
  that invokes the Python modules directly, or clears the variable, is not
  stopped by it. Whether the sandbox leaves such a worker a usable launcher and
  state directory was not tested.
- Only runtime-launched workers carry the variable. Native subagents started by
  the host do not, so the guard does not cover them.
