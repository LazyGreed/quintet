# 0004. Drive harnesses through documented protocols, not terminal scraping

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Accepted | 2026-11-29 | Runtime (`quintet-rt`) | [Decision records](README.md) |

## Context

Four harnesses need one event model. Parsing a terminal UI breaks on cosmetic
changes and cannot separate a refusal from a crash, and it forces prompts
through argv or pty keystrokes.

## Decision

Each adapter uses the machine interface its harness documents and writes the
prompt over the protocol (stdin), never on argv:

| Harness | Interface |
| --- | --- |
| Claude Code | `claude -p --input-format stream-json --output-format stream-json` |
| Pi | `pi --mode rpc`, JSONL |
| Codex | `codex app-server --listen stdio://`, JSON-RPC |
| Antigravity CLI | `agy --input-format stream-json --output-format stream-json` |

The adapter turns protocol messages into the six normalized event types
(`session.started`, `text`, `tool`, `usage`, `error`, `session.finished`).
Provider output is also kept in `raw.jsonl`.

## Consequences

- Cancel, usage, error class and native session id come from structured fields.
- The runtime depends on each protocol. The adapters' own notes record the
  evidence: Codex was checked against the installed binary's schemas and a
  handshake with no model call; Claude Code and Pi fixtures are mostly synthetic
  from documentation (one recorded Claude auth failure); the Antigravity flags
  were checked against `agy --help` (1.5.20), but its event shapes come from
  vendor documentation only and are unverified against the binary.
  See [compatibility](../runtime-compatibility.md).
- A protocol change in a harness release can break its adapter. Each adapter
  declares a `MIN_VERSION` (claude 2.1.259, codex 0.172.0, agy 1.5.20), checked
  in `probe()`. `doctor` reports an older or unparseable version as not usable
  and `dispatch_ready` false; `dispatch` does not probe and does not refuse an
  older binary.

## Alternatives considered

- **Parse the terminal UI.** Not chosen. It breaks on cosmetic changes and cannot separate a refusal from a crash.
- **Send prompts through argv or pty keystrokes.** Not chosen. The prompt goes over the documented protocol (stdin).

## Related

[Runtime architecture](../runtime-architecture.md), [Runtime compatibility](../runtime-compatibility.md)
