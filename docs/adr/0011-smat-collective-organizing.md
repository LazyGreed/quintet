# 0011. SMAT-inspired collective organizing extensions for Workflow v4

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Accepted | 2026-12-23 | Workflow v4 / CWF-net | [Decision records](README.md) |

## Context

Self-Managing Agent Teams (SMAT, arXiv:2612.34628) demonstrates that on long-horizon coding tasks, collective intelligence requires both dynamic team structure (`recruit`, `retire`, `wait`, `wake`) and mutable, KV-cache-safe shared context (`post`, `search`, `edit`, `delete`). Purely coordinator-led orchestration misses gaps discovered deep inside worker streams, fixed active workers burn tokens when blocked on upstream dependencies, and append-only boards serve stale task claims that cause merge conflicts.

Workflow v4 (ADR 0010) already guarantees formal safety that SMAT lacks: polynomial CWF-net soundness (`v4-net.py`), exclusive `P_lock` ownership, Salsa early-cutoff contracts, crash-safe `flock` marking replay (`v4-ledger.py`), and federated two-phase Saga rollback. Adopting raw decentralized peer spawning without net verification would break those invariants.

## Decision

Workflow v4 extends the CWF-net kernel with five bounded, pure-stdlib (Python >= 3.8) mechanisms that combine SMAT's dynamic discovery and context curation with fail-closed formal soundness:

1. **Suspend/resume lifecycle (`P_waiting`, `T_wait`, `T_wake`):**
   - `v4-net.py` adds `P_waiting` alongside existing stream places. `T_wait` moves `P_active(s) -> P_waiting(s)`, releasing `P_permit(*)` while retaining `P_lock(s.*)` and session metadata (`wait_reason`, `wake_on`, `wait_until`).
   - `T_wake` moves `P_waiting(s) -> P_active(s)`, re-acquiring `P_permit(*)`.
   - All four polynomial soundness checks include `P_waiting` (sink reachability to `P_landed` and clean abort to `P_failed`, plus T-invariant token conservation).
   - `v4-ledger.py` records `T_wait` and `T_wake` events and reclaims orphaned `P_waiting` streams whose worker PID is dead or whose `wait_until` has expired during `replay`.
2. **Mutable, KV-cache-safe team board (`skills/verification/scripts/v4-board.py`):**
   - Pure-stdlib CLI (`init`, `post`, `search`, `edit`, `delete`, `prune-stream`, `replay`) storing an `flock`-locked append-only audit log (`board-events.jsonl`, `0o600`, SHA-256 hash chain) and a materialized live view (`board-live.json`).
   - Any active member may edit or delete stale notes in place so `search` never returns deleted or superseded claims (preserving caller KV-cache prefixes on read).
   - `prune-stream` removes open `claim` notes for a retiring/landed/halted stream while preserving `finding` and `interface` notes for downstream peers.
3. **Fail-closed worker stream proposals (`extend --propose-stream`):**
   - Workers remain non-authoritative for net mutation, but may emit `PROPOSE_STREAM` envelopes (`stream_id`, `project`, `write_paths`, optional `depends_on`, `context_mode`, `proposer_stream`).
   - `v4-net.py extend --propose-stream` validates the proposal against all four soundness checks (acyclicity, lock-order & sibling write-set disjointness, finite permit-pool starvation, sink reachability) before mutating the net. Any violation exits `1` with zero state mutation.
4. **Explicit context inheritance (`context_mode`):**
   - `T_spawn`, `T_retry`, and `v4-driver.py brief` accept `context_mode` in `{fresh, inherit_parent}` (default `fresh`) so deeply coupled subtasks can opt into session inheritance on harnesses that support it.
5. **Equal-budget collective-intelligence benchmarking (`Union@k`):**
   - `bench/compare_v2_v4.py` computes `mean_at_k`, `best_at_k`, `union_at_k`, `team_vs_union_pp`, and `cost_delta_pct` alongside `stale_claim_reads`, `wait_wake_saved_tokens`, `proposed_streams_accepted`, and `proposed_streams_rejected`.

## Consequences

- Workers can pause without burning tokens or permit slots, escalate newly discovered parallel streams safely through formal soundness gates, and query zero-stale-claim shared notes without breaking deterministic replay.
- `board-events.jsonl` adds one small file per run directory outside worker checkouts (`0o600`).
- Cross-run trajectory mining and automated model-escalation ladders remain deferred to V5.

## Alternatives considered

- **Unchecked peer `recruit` (pure SMAT):** Rejected because concurrent unverified spawns violate `P_lock` disjointness, can starve finite permit pools, and lack federated Saga rollback.
- **Append-only board in `v4-ledger.py`:** Rejected because mixing mutable knowledge notes into the Petri-net marking ledger conflates domain state with coordination notes and reintroduces stale-claim retrieval noise.

## Related

- [ADR 0001: Standard-library Python, no daemon](0001-stdlib-python-no-daemon.md)
- [ADR 0010: Workflow v4 Colored Workflow Net](0010-colored-workflow-net-orchestration.md)
- [Workflow v4](../../workflows/v4.md)
- [Peer messaging](../peer-messaging.md)
