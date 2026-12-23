# Peer messaging

This page explains how workers can send each other focused handoffs, for coordinators
and operators who need to know which harnesses support it.

> [!NOTE]
> **TL;DR**
>
> - Workers can message each other only when the active harness exposes a native peer
>   transport. Otherwise the coordinator relays through native completion and steering.
> - A peer message is coordination, not authority. Only the coordinator assigns or
>   reassigns ownership and acts on approval boundaries.
> - The installer does not start a swarm or agent team.

The coordinator assigns work and enforces approval boundaries in both workflows. In `v1`
it sequences named handoffs and runs the combined check. In `v2` it also determines when
evidence is stale, assigns re-verification, and owns the revision-bound join. See
[Workflow](workflow.md).

## Transports

| Harness | Transport | Routing |
| --- | --- | --- |
| Antigravity CLI `/swarm` | Peer tools in an active swarm | Use when exposed |
| Antigravity subagents | Coordinator tools | Coordinator relay |
| Claude Code agent teams | `SendMessage` in an active team | Use when exposed |
| Claude Code subagents | Version-dependent | Relay if tools are absent |
| Codex subagents | Coordinator tools | Coordinator relay |
| Pi | Coordinator steering or exposed peer tools | Check active tools |
| Oh My Pi | `agent://` where supported | Check the active route |

- In Pi with `@tintinweb/pi-subagents`, the `Agent` tool confirms dispatch capability.
  Check for peer transport separately.
- Oh My Pi is a compatibility reference without a dedicated installer target.

## Send a handoff

Use direct messages for API contracts, blockers, dependency changes and review findings.
Include the stream, path or ref, verified fact and next action.

When native peer transport is available in `v2`, Felix may send a review-ready handoff
with `STREAM`, `REF`, `BASE` and `CHECKS` directly to the assigned Vera. Vera may send
actionable `FINDINGS` back to Felix with the `STREAM` and `REF`.

```text
STREAM: api
TO: felix-ui
PATH/REF: server/validation.ts
FACT: Errors use the `code` field
ACTION: Update mapping within assigned paths
```

> [!IMPORTANT]
> Rules:
>
> - Notify the coordinator when a message changes ownership, scope, acceptance, risk or a
>   decision.
> - Workers need the coordinator to reassign ownership or act on approval boundaries.
> - Only the assigned Vera issues the independent verdict for the stream.
> - If direct transport is unavailable, relay through native completion and steering.

## Limits

- Peer transport availability depends on the harness version and on whether a swarm or
  team is active. This page lists what the harness documentation describes. Quintet has
  not run a peer-messaging trial.
- For a peer-messaging trial, compare serial execution, coordinator relay and direct
  handoffs on accepted work, integration defects, tokens and user interventions.

## Related

- [Workflow](workflow.md)
- [Read-only verification](read-only-verification.md)
- [Claude Code agent teams](https://code.claude.com/docs/en/agent-teams)
- [Claude Code subagents](https://code.claude.com/docs/en/sub-agents)
- [Pi subagents](https://github.com/tintinweb/pi-subagents)

## Worker stream proposals (`PROPOSE_STREAM` / `NEED_PEER`)

- In `v2`, workers signal unowned parallel gaps with `NEED_PEER: <subtask> | <paths> | <fresh|inherit>`.
- In `v4` (ADR 0011), workers emit `PROPOSE_STREAM` payloads (`stream_id`, `project`, `write_paths`, optional `depends_on`, `context_mode`, `proposer_stream`). Proposals are coordination requests, not authority: `v4-driver.py extend --propose-stream` validates them fail-closed through `v4-net.py` before mutating the net.
