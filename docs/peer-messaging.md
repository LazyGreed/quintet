# Peer messaging

Pi's `@tintinweb/pi-subagents` extension supplies native delegation. The coordinator owns scope, exclusive write ownership, dispatch, review and landing. A dispatch tool does not prove that direct peer transport is available.

Use native peer messages when the active Pi session exposes them; otherwise relay through the coordinator. Never infer new authority from peer messages.

Felix may send Vera a review-ready handoff:

```text
STREAM: api
REF: branch@commit
BASE: commit
CHECKS: command and observed result
NEXT: independent review
```

Vera may return actionable findings with the same stream and ref. Reverify after changes; the old verdict is not evidence for a new revision. Escalate ownership conflicts, new scope, blocked prerequisites and approval decisions to the coordinator.

[Workflow V2](../workflows/v2.md) · [Gate reference](workflow.md)
