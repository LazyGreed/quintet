# Evidence labels

This page defines the words Quintet documentation uses to say how well a claim is
supported. Read it before relying on a claim in the runtime pages.

> [!NOTE]
> **TL;DR**
>
> - Five labels are used: `observed`, `code-read`, `unverified`, `NOT RUN` and `BLOCKED`.
> - `NOT RUN` and `BLOCKED` are never a pass.
> - Dates, host details and revision ids for each observation are in
>   [Status and evidence](status.md).

## Labels

| Label | Meaning | Counts as a pass? |
| --- | --- | --- |
| `observed` | Someone ran the command or test and saw the stated result. The host, date and revision are recorded in [Status and evidence](status.md). | Yes, for that host, date and revision only. |
| `code-read` | The claim comes from reading the source or tests in this repository. Nothing was run to confirm it. This includes findings from an independent code review that were not re-run. | No. |
| `unverified` | Neither observed nor established by reading this repository's code. The claim rests on vendor documentation, an adapter docstring or synthetic fixtures. | No. |
| `NOT RUN` | A check exists or was planned, but it was not run. A reason is given. The result is neither pass nor fail. | No. |
| `BLOCKED` | The check or action could not proceed because of an external or policy condition, such as a missing harness binary, a conflicting ownership claim or an exhausted API key. In the runtime, a refusal of this kind exits with code 3. | No. |

> [!WARNING]
> A fake or scripted test double can pass without any live harness. Such a pass is
> labelled `PASS (fake: no live evidence)` in script output and is not `observed`
> evidence about a real harness.

## How the labels are used

- A page that has gaps starts with a one-line summary and a link to
  [Status and evidence](status.md), which holds the per-item detail once.
- A tag such as `(code-read)` at the end of a limitation says how that item was
  established.
- Workstream verdicts use `PASS`, `FAIL`, `NOT RUN` and `BLOCKED`. They describe
  one reviewed change, not the whole project. See [Workflow](workflow.md).

## Priorities

[Runtime limitations](runtime-limitations.md) ranks open issues by operator
impact. This is a judgment, not a measurement.

| Priority | Meaning |
| --- | --- |
| P0 | Breaks a stated safety guarantee in normal use. |
| P1 | Weakens a boundary or blocks a documented use. |
| P2 | Wrong or surprising behavior with a workaround. |
| P3 | Polish, or a concern that was not reproduced. |

## Limits

- A label states how a claim was checked. It does not say the claim is complete or
  correct beyond that check.
- A fake-adapter or fixture result is not live evidence.

## Related

- [Status and evidence](status.md)
- [Runtime limitations](runtime-limitations.md)
- [Glossary](glossary.md)
