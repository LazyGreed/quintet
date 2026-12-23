# Decision records

This page explains Quintet's architecture decision records (ADRs), for readers who want
to know why the heterogeneous runtime and Workflow v2 are built the way they are.

> [!NOTE]
> **TL;DR**
>
> - Each record is one page: a Status, Date, Area and Index table, then Context,
>   Decision, Consequences and Alternatives considered.
> - Records 0002, 0003 and 0005 describe superseded runtime behavior. See
>   [Runtime security](../runtime-security.md) for trusted host execution.
>   Record 0008 covers adaptive Workflow V2.
> - Dates are the day the record was first committed to the repository.

## Index

| Record | Decision | Status |
| --- | --- | --- |
| [0001](0001-stdlib-python-no-daemon.md) | Standard-library Python, no daemon | Accepted, 2026-11-29 |
| [0002](0002-bwrap-sandbox-fail-closed.md) | Historical bubblewrap worker isolation | Superseded, recorded 2026-11-29 |
| [0003](0003-scratch-credential-home.md) | Historical per-session credential home | Superseded, recorded 2026-11-29 |
| [0004](0004-documented-protocols.md) | Drive harnesses through documented protocols, not terminal scraping | Accepted, 2026-11-29 |
| [0005](0005-agy-api-key-only.md) | Historical API-key-only Antigravity login | Superseded, recorded 2026-11-29 |
| [0006](0006-routing-rule-and-compatibility.md) | A role uses the runtime only when it differs from the coordinator | Accepted, 2026-11-29 |
| [0007](0007-recursion-guard.md) | Recursion guard: `QUINTET_WORKER` and `QUINTET_SESSION_DIR` | Accepted, 2026-11-29 |
| [0008](0008-v2-low-ceremony.md) | Low-ceremony adaptive Workflow v2 | Accepted, 2026-12-01 |
| [0009](0009-multi-project-federation.md) | Multi-project Workflow v2 (disconnected and connected repos) | Accepted, 2026-12-18 |
| [0010](0010-colored-workflow-net-orchestration.md) | Workflow v4 Colored Workflow Net (CWF-net) execution kernel | Accepted, 2026-12-18 |
| [0011](0011-smat-collective-organizing.md) | SMAT-inspired collective organizing extensions for Workflow v4 | Accepted, 2026-12-23 |

## Statuses

| Status | Meaning |
| --- | --- |
| Proposed | Written and under discussion. Not yet in effect. |
| Accepted | In effect. The code and documentation follow it. |
| Superseded | Replaced by a later decision. The record links to current behavior. |

## Template

Copy this into `NNNN-short-title.md` with the next number. Keep it to one page. Write
alternatives only from reasons that appear in the context. Do not add internal stream
names or commit hashes unless the decision depends on a specific revision.

```markdown
# NNNN. Title

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Proposed \| Accepted \| Superseded by NNNN | YYYY-MM-DD | Area | [Decision records](README.md) |

## Context

The forces and constraints that make a decision necessary.

## Decision

What the project does, stated with precise must, can and does not.

## Consequences

What follows, including costs, residual risks and what is not covered.

## Alternatives considered

Each option and why it was not chosen.

## Related

Links to the pages that describe the behavior.
```

## Limits

- The records describe decisions as of their date. The current behavior and its gaps are
  in [Runtime limitations](../runtime-limitations.md) and
  [Status and evidence](../status.md).
- Records 0001-0007 predate this template's Alternatives section. Their alternatives are
  drawn only from the reasons already in each record's context and consequences.

## Related

- [Runtime architecture](../runtime-architecture.md)
- [Runtime security](../runtime-security.md)
- [Documentation index](../README.md)
