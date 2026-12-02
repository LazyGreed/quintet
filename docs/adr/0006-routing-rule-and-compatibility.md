# 0006. A role uses the runtime only when it differs from the coordinator

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Accepted | 2026-11-29 | Runtime (`quintet-rt`) | [Decision records](README.md) |

## Context

Most users run Quintet on a single harness with native subagents. The runtime
must not change that path, and it must be obvious which roles go where.

## Decision

`runtime.json` binds `main` (the coordinator's harness) and optionally each of
`felix`, `vera`, `iris`, `nora` to `{harness, model, effort, account, permissions}`.
A role routes `native` when its harness matches `main`, its model, effort and
account are null, and it uses `role` permissions. Otherwise it routes `runtime`.
Roles without a binding default to the native route.

With no `runtime.json`, `quintet-rt` reports everything native and the
installer writes no runtime files. The installer copies the runtime and writes a
config only when at least one role routes through the runtime, or with
`--with-runtime`. A project config overrides a global one per role (whole
binding replaced). `quintet-rt dispatch` on a native role exits 2 and says to
use the host's native subagent.

Four harnesses and five bindings (`main` plus four roles) give 4^5 = 1024
combinations. Every one validates and routes.

## Consequences

- A native-only install adds no runtime directory, no `runtime.json` and no
  instruction section. `tests/install-e2e.sh` asserts this for the all-native
  case in global and project scope.
- Adding a model or effort override to a role on the main harness also moves
  it to the runtime. See [Host accounts and permissions](../runtime-security.md#host-accounts-and-permissions)
  for current binding behavior.
- The coordinator's instruction file gets a short `## Runtime` section only
  when routing is active. It counts toward the Antigravity rules budget (24,000
  bytes). The routed install had a 10-byte margin in the superseded 2026-11-30
  sample; see [compatibility](../runtime-compatibility.md) for the current sample.

## Alternatives considered

- **Route every role through the runtime.** Not chosen. Most users run Quintet on a single harness with native subagents, and the runtime must not change that path.

## Related

[Runtime guide](../../runtime/README.md), [Runtime compatibility](../runtime-compatibility.md)
