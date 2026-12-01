# 0008. Low-ceremony adaptive Workflow v2

## Status

Accepted, 2026-12-01.

## Context

Original Workflow v2 incurred high coordination ceremony and static prompt size:

- Rendered coordinator rules (`AGENTS.md` + `workflows/v2.md` + `PERSONALITY.md`)
  reached ~23.8 KiB, leaving ~150 B under Antigravity's 24,000-byte limit and
  squeezing optional runtime additions (`v3`).
- Single-stream and independent parallel tasks paid full DAG `plan`/`ready`/per-stream
  `check-ownership.sh`/eager `check-recovery.py init` overhead.
- `workflows/v2.md` contradicted `check-graph.sh`'s `check_read_diff` by requiring
  speculative readers to re-verify even when `READS` paths were disjoint, and forced
  every `Felix -> Vera -> Felix` review exchange through the coordinator even on
  harnesses with native peer transport.

## Decision

1. **Deduplicated coordinator contract.** Rare opt-in sections and duplicated gate
   details in `AGENTS.md` and `workflows/v2.md` are condensed while preserving all
   role rules, approval boundaries, and installer contract markers.
2. **Adaptive v2 execution paths.**
   - *Single-stream fast path:* 1 Felix on an isolated branch/worktree skips `plan`,
     `check-graph.sh`, integration branch, and recovery DB creation while keeping
     clean worktrees, `REF=branch@sha`, `BASE`, `check-ownership.sh`, and Vera review.
   - *Independent parallel path (`>=2` disjoint streams with no dependency edges):*
     uses `v2-gate.py` (`preflight`, `verify-stream`, `record-verdict`). Run
     `preflight` once and require a whole-plan `check-graph.sh ready` pass before
     dispatch. Run one whole-plan `check-graph.sh invalidate` before landing,
     then combined checks and `check-graph.sh join` on the integration branch.
     Skip per-stream DAG gates and combined trials.
   - *Promoted DAG path:* uses the full `plan` and `check-graph.sh` (`ready`,
     `invalidate`, `join`) when `depends` or `read_depends` edges exist.
     `invalidate` preserves speculative reader `PASS` verdicts when `check_read_diff`
     shows `READS` is disjoint.

   Each plan assigns each path to one writer. Resolve overlapping writes by
   reassigning shared paths to one stream or serializing the work across plans.
3. **Consolidated gate helper (`skills/verification/scripts/v2-gate.py`).** Combines
   worktree preflight, stream ownership/readonly verification, and atomic
   `evidence` updates. Preflight accepts SHA-only bases and screens for write
   overlap. `ready` applies the graph checker's ownership rules and checks the
   pinned target branch. `record-verdict` takes observed `ref` from
   `--ref` or the existing stream record and parses verdict fields from Vera's
   bound verdict text.
4. **Lazy recovery ledger (`check-recovery.py`).** SQLite creation is deferred until
   the first `baseline` (atomic `CREATE TABLE` under `BEGIN IMMEDIATE`). `status`
   on an absent ledger returns `initialized: false` without creating a file. `init`
   remains supported.
5. **Scoped native peer handoffs.** When native peer transport is exposed (`/swarm`,
   Claude Code agent teams), Felix and Vera may exchange review handoffs and defect
   findings directly; coordinator relay remains the fallback, and the coordinator
   retains ownership, replan, and landing authority.

## Consequences

- Antigravity's rendered rule bundle shrinks well below 21,000 B, giving `v3` >3 KiB
  headroom under the 24,000 B limit; landing `v2` prompt trimming before `v3`
  prevents rule-size test failures.
- Clean happy-path tasks avoid SQLite creation and redundant gate invocations without
  weakening ownership, revision provenance, stagnation (`2`), or crash-resume parity.

## Alternatives considered

- **Drop `REF`/`BASE` provenance for single-stream v2.** Rejected: `S5` demonstrates
  that unpinned post-review mutations cause stale landings.
- **Auto-fill Vera verdict bindings from current `HEAD`.** Rejected: self-certifying
  from `HEAD` hides stale reviews. `v2-gate.py record-verdict` takes verdict
  bindings from Vera's text and keeps the observed `ref` separate.

## Related

- [Workflow](../workflow.md)
- [Peer messaging](../peer-messaging.md)
