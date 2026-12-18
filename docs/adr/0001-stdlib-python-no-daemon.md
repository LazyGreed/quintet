# 0001. Standard-library Python, no daemon

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Accepted | 2026-11-29 | Runtime (`quintet-rt`) | [Decision records](README.md) |

## Context

The runtime starts workers on other harnesses and must keep working after the
coordinator's own session ends or is restarted. The installer targets machines
that already have `python3` and a shell, and Quintet has no build step.

## Decision

`quintet-rt` is plain Python using only the standard library. It has no
long-running service. Each dispatched session gets one detached supervisor
process (`python -I -B -c ...`, started with `start_new_session`). Every
`quintet-rt` command is a short-lived process that reads and writes files in the
state directory. The tests assert that runtime modules import only the standard
library or `quintet_rt`, and parse them with Python 3.8 grammar.

## Consequences

- No long-running daemon, listening port, or service manager to install, secure,
  or restart.
- All state is files, so a crashed session is diagnosed by reading
  `session.json` and `events.jsonl`. A vanished supervisor is detected by a
  pid plus process start-time token and recorded as `crashed` by `reconcile`.
- *Amendment (2026-12):* `wait` and `events --follow` no longer rely on a 0.1 s
  polling loop as their primary mechanism. Each supervisor now binds a private
  per-session `AF_UNIX` stream socket (`notify.py`) and wakes connected waiters
  via `selectors` on journal updates or supervisor exit, keeping a 0.05 s timed
  fallback only when a session lacks a reachable socket. All durable state still
  lives in files and there is still no shared daemon.
- Cross-session exclusion uses `flock` leases that the supervisor inherits, so a
  dead supervisor frees them. This needs a local filesystem with `flock`.
- Python 3.8 syntax is checked statically. The code has not been run on a 3.8
  interpreter (see [testing](../runtime-testing-and-benchmarks.md)).

## Alternatives considered

- **A long-running service.** Not chosen. It would need a port, socket or service manager to install, secure and restart.
- **A foreground process tied to the coordinator's session.** Not chosen. The runtime must keep working after the coordinator's own session ends or is restarted.
- **Third-party Python packages or a build step.** Not chosen. The installer targets machines that already have `python3` and a shell, and Quintet has no build step.

## Related

[Runtime architecture](../runtime-architecture.md), [Runtime testing and benchmarks](../runtime-testing-and-benchmarks.md)
