# 0002. Role permissions come from a bubblewrap sandbox that fails closed

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Superseded | 2026-11-29 | Runtime (`quintet-rt`) | [Decision records](README.md) |

> [!IMPORTANT]
> Historical record. `5cda565` replaced this design with trusted host execution.
> See [Runtime security](../runtime-security.md) for current guards and permissions.

## Context

Felix writes, and Vera, Iris and Nora must not. Harnesses differ in how they
express tool limits, and some limits are only prompts or advisory settings. A
role boundary that depends on a model following instructions is not a boundary.

## Decision

Access is fixed per role (`felix` write, `vera`/`iris`/`nora` read-only) and is
not configurable. `quintet-rt` wraps every worker in `bwrap` with
`--unshare-all --share-net`, a read-only root, and tmpfs masks over `$HOME`,
`/root`, `/run`, `/run/user/*`, `/tmp` and the state directory. The working
directory is bound read-write only for Felix. Git metadata gets role-specific
binds. For Felix, `refs/` and `logs/` of the repository are a private
per-session copy. When the session ends only the branch that was checked out
at dispatch is written back, by compare-and-swap with `git update-ref`; any
other ref change is discarded and reported as `policy_violation` (the session
ends `failed`). Felix needs a linked worktree. The shared `objects/` stays
read-write and the own branch accepts any commit, so the ownership gates still
review the commits.

Before any dispatch, and in `doctor`, the runtime probes the sandbox: a
read-only role must fail to write, and a write role must succeed (positive
control). If `bwrap` is missing, unusable, or the platform is not Linux, the
result is BLOCKED (exit 3). There is no unsandboxed fallback and no override
flag. Harness-level tool restrictions (`--tools`, Codex `read-only`, Pi tool
lists) are added where the harness supports them, as defense in depth.

## Consequences

- The enforced guarantee is filesystem scope, the same for all four harnesses.
- macOS and hosts without user namespaces cannot use the runtime. Native-only
  routing is unaffected.
- The network is shared (`--share-net`), because the harness must reach its
  provider. Exfiltration of readable data over the network is not prevented.
- Per-harness tool restriction is `enforced` for Claude Code, Pi and Codex and
  `advisory` for Antigravity CLI. See [security](../runtime-security.md).
- Ownership of paths is not part of the sandbox. `--owned` is checked once at
  dispatch against the claims of other active write sessions (stored under
  `<git common dir>/quintet-rt/`), and an empty `--owned` is refused for a
  write role. Inside a session it is advisory.

## Alternatives considered

- **Rely on harness tool limits and role instructions alone.** Not chosen. Harnesses differ in how they express tool limits, and some limits are only prompts or advisory settings. A boundary that depends on a model following instructions is not a boundary. These limits are kept as defense in depth.
- **A configurable access level per role.** Not chosen. Access is fixed per role.
- **An unsandboxed fallback or an override flag.** Not chosen. Without a working sandbox the result is `BLOCKED`.

## Related

[Runtime security](../runtime-security.md), [Runtime architecture](../runtime-architecture.md)
