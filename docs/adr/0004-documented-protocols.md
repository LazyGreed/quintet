# 0004. Drive harnesses through documented protocols, not terminal scraping

Status: accepted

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
  from documentation (one recorded Claude auth failure); the Antigravity shapes
  come from vendor documentation only and are unverified against the binary.
  See [compatibility](../runtime-compatibility.md).
- A protocol change in a harness release can break its adapter. `min_version` is
  reported by `doctor` but not enforced.
