# ADR 0010: Colored Workflow Net (CWF-net) Execution Kernel for Workflow v4

| Status | Date | Area | Index |
| :--- | :--- | :--- | :--- |
| Accepted (Experimental) | 2026-12-18 | Workflow v4 Orchestration (`personal`) | [Decision records](README.md) |

- **Target Branch**: `personal` (Workflow v4 additive on `personal`; `v2` default preserved; `main` untouched)
- **Extends**: [ADR 0009: Multi-Project Federation](0009-multi-project-federation.md)

## 1. Context

Quintet V2 (`personal` @ `9591d4d`) orchestrates single- and multi-repo streams across five separate mechanisms:

| Mechanism | Current File | Role |
| :--- | :--- | :--- |
| Static DAG checker | `skills/verification/scripts/check-graph.sh` | Acyclicity, per-project write-set disjointness, transitive digest staleness |
| Contract digests | `skills/verification/scripts/v2-contract.py` | Deterministic `sha256` manifest over `contract_exports` globs |
| Resource quota pool | `runtime/quintet_rt/quota.py` | `flock` + SQLite WAL permit pool (`0 = unlimited`) |
| Recovery / Saga ledger | `skills/verification/scripts/check-recovery.py` | Retry attempts, stagnation halt, Saga compensation planning |
| Gate & federated landing | `skills/verification/scripts/v2-gate.py` | `verify-stream`, multi-repo `preflight`, two-phase `join-federated` |

### Structural Limits of Static DAG + Sidecars

1. **Out-of-band cycles**: Software delivery is cyclic (`implement -> verify -> diagnose -> patch -> verify`, `contract change -> downstream re-verify`). Static DAGs forbid back-edges, forcing loops into `check-recovery.py` where the graph cannot reason about oscillation or termination.
2. **Disjoint concurrency & lock semantics**: File write-sets, repo worktrees, `quota.py` permits, and two-phase Saga barriers are enforced outside the graph. Deadlock-freedom and liveness cannot be verified before spawning workers.
3. **Static topology**: Runtime discovery of new file overlaps or contract dependencies requires manual graph edits rather than first-class token/edge updates.
4. **Fragmented crash state**: Marking state is split across SQLite (`quota.py`), recovery JSON (`check-recovery.py`), verdict files (`v2-gate.py`), and contract manifests (`v2-contract.py`).

## 2. Decision

Adopt a **Colored Workflow Net (CWF-net)** with **Salsa-style early-cutoff contract tokens** as the formal execution kernel for **Workflow v4** (`workflows/v4.md`, selectable via `--workflow v4`), compiled automatically from the existing V2 JSON stream manifest.

### Why CWF-net Over Alternatives

| Automaton | Native Cycles | Resource / Lock Semantics | Dynamic Invalidation | Pre-Flight Verification | Verdict |
| :--- | :---: | :---: | :---: | :--- | :--- |
| Static DAG (current) | No | External | Static transitive | Acyclicity only | Insufficient |
| Hierarchical Statechart | Yes | Weak (guards only; no multi-instance contention) | External | Reachability | Good per-stream, weak cross-stream |
| Dynamic Dataflow (Salsa) | Fixed-point only | None | Native early-cutoff | Runtime cycle check | Great invalidation, no Saga/locks |
| Durable Actors / π-calculus | Yes | Code-level | Arbitrary | Undecidable | Over-heavy; loses static guarantees |
| **Colored Workflow Net (CWF-net) + Early-Cutoff Tokens** | **Yes** | **Native (typed tokens)** | **Native (digest guard)** | **Polynomial structural soundness** | **Selected** |

Key design invariant: **Zero authoring tax.** Users and agents continue authoring the compact V2 JSON manifest (`AGENTS.md` + `workflows/v4.md` remains `<= 24,000` B for Antigravity). A pure-stdlib compiler (`skills/verification/scripts/v4-net.py`), marking ledger (`skills/verification/scripts/v4-ledger.py`), and transition driver (`skills/verification/scripts/v4-driver.py`) compile and execute the manifest, `workspaces.json`, and `quota.py` limits as a CWF-net.

## 3. Formal Model

Define the net $N = (P, T, A, \Sigma, C, G, E, M_0)$:

- **Color sets ($\Sigma$)**:
  - `StreamToken(id, project, repo, worktree, attempt, last_error_hash, digest_map)`
  - `ContractToken(producer, consumer, manifest_path, sha256, verified_sha256)`
  - `LockToken(project, canonical_path)`
  - `PermitToken(pool_key)` (`global`, `project:<id>`, `account:<id>`)
  - `SagaToken(tx_id, project, base_sha, landed_sha, status)`
- **Places ($P$)** — partitioned into 4 bounded contexts:
  1. **Lifecycle places (per stream $s$)**: `P_pending(s)`, `P_active(s)`, `P_verifying(s)`, `P_recovering(s)`, `P_ready_to_land(s)`, `P_landed(s)`, `P_compensated(s)`, `P_failed(s)`.
  2. **Contract places (per edge $u \to v$)**: `P_contract(u, v)` holding `ContractToken` with `sha256` and `verified_sha256`.
  3. **Resource & lock places**: `P_lock(project, path)` (capacity 1), `P_permit(pool_key)` (capacity $k$ if limit $k > 0$, or $\infty$-capacity read-arc if $k = 0$).
  4. **Federation barrier places**: `P_saga_prepare`, `P_saga_commit`, `P_saga_compensate`.
- **Transitions ($T$)** & **Guards ($G$)**:
  - `T_spawn(s)`: consumes `P_pending(s)`, acquires `P_lock(s.*)` + `P_permit(*)`, checks all incoming `P_contract(*, s)` have non-empty `sha256` -> emits `P_active(s)`.
  - `T_verify(s)`: consumes `P_active(s)` -> runs `v2-gate.py verify-stream` + `v2-contract.py` -> emits `P_verifying(s)` with computed `new_sha256`.
  - `T_accept(s)` (guard: `verdict == PASS`): emits `P_ready_to_land(s)`, releases `P_permit(*)`, updates outgoing `P_contract(s, *)`.
  - `T_early_cutoff(u, v)` (guard: `new_sha256 == verified_sha256`): suppresses downstream invalidation; `P_ready_to_land(v)` stays valid (zero wasted re-runs).
  - `T_invalidate(u, v)` (guard: `new_sha256 != verified_sha256`): moves downstream `v` from `P_ready_to_land(v)` back to `P_pending(v)` with updated `ContractToken`.
  - `T_recover(s)` (guard: `verdict == FAIL && (limit == 0 || attempt < limit) && (stagnation == 0 || repeat_count < stagnation)`): increments `attempt`, transitions `P_verifying(s) -> P_recovering(s) -> P_active(s)`.
  - `T_halt(s)` (guard: `verdict == FAIL && ((limit > 0 && attempt >= limit) || (stagnation > 0 && repeat_count >= stagnation))`): releases `P_permit(*)` + `P_lock(s.*)`, emits `P_failed(s)`.
  - `T_preflight_all`: AND-join across all `P_ready_to_land(s)` -> verifies every repo worktree & contract digest -> emits `P_saga_commit` (or returns to `P_ready_to_land` on conflict, zero repos mutated).
  - `T_land(s)` (topological order): lands stream $s$ into repo base, emits `SagaToken(landed_sha)` + `P_landed(s)`, releases `P_lock(s.*)`.
  - `T_compensate`: on any mid-landing failure, consumes all `SagaToken(landed_sha)` in reverse topological order, executes `git reset --hard <base_sha>` / revert, emits `P_compensated(s)`.

### Net Topology

```mermaid
flowchart LR
  subgraph Resources["Resource & Lock Places"]
    L[("P_lock(proj,path)\ncap=1")]
    Q[("P_permit(pool)\ncap=k or ∞ (0=unlimited)")]
  end

  subgraph Stream["Per-Stream Workflow Net"]
    P0(("P_pending")) -->|T_spawn| P1(("P_active"))
    P1 -->|T_verify| P2(("P_verifying"))
    P2 -->|"T_recover\n(limit==0 || att<limit)"| P3(("P_recovering"))
    P3 -->|T_retry| P1
    P2 -->|"T_halt\n(limit/stagnation)"| PF(("P_failed"))
    P2 -->|"T_accept\n(PASS)"| P4(("P_ready_to_land"))
  end

  L -.->|acquire| P1
  Q -.->|acquire| P1
  P4 -.->|release permits| Q

  subgraph Contracts["Early-Cutoff Contract Channel"]
    C[("P_contract(u,v)\nsha256 vs verified")]
    P4 -->|emit digest| C
    C -->|"T_early_cutoff\n(sha == verified)"| KEEP["Keep v valid"]
    C -->|"T_invalidate\n(sha != verified)"| P0
  end

  subgraph Saga["Federated Two-Phase Landing"]
    P4 -->|AND-join| PFALL["T_preflight_all"]
    PFALL -->|all clean| LAND["T_land(topo order)"]
    LAND -->|all ok| PL(("P_landed"))
    LAND -->|mid-land fail| COMP["T_compensate\n(reverse topo)"]
    COMP --> PC(("P_compensated"))
  end
```

### Stream & Federated Saga State Diagram

```mermaid
stateDiagram-v2
  [*] --> P_pending : compile manifest (v4-net check PASS)

  P_pending --> P_active : T_spawn [locks + permits (k>0 or 0=unlimited) + upstream contracts]
  P_active --> P_verifying : T_verify [worker exit -> v2-gate + v2-contract]

  state P_verifying {
    [*] --> EvalGate
    EvalGate --> DigestDiff : PASS
    EvalGate --> RetryCheck : FAIL
  }

  P_verifying --> P_ready_to_land : T_accept [verdict=PASS, release permits, emit sha256]
  P_verifying --> P_recovering : T_recover [FAIL & (limit==0 || att<limit) & (stag==0 || rep<stag)]
  P_verifying --> P_failed : T_halt [FAIL & cap/stagnation hit, release locks + permits]

  P_recovering --> P_active : T_retry [att += 1, inject error context]

  P_ready_to_land --> P_ready_to_land : T_early_cutoff [upstream new_sha == verified_sha]
  P_ready_to_land --> P_pending : T_invalidate [upstream new_sha != verified_sha]
  P_ready_to_land --> P_saga_prepare : T_preflight_all [AND-join all streams ready]

  state FederatedSaga {
    P_saga_prepare --> P_saga_commit : all repos clean & digests match
    P_saga_prepare --> P_ready_to_land : preflight conflict (0 repos mutated)
    P_saga_commit --> P_landed : T_land [topological order, release locks]
    P_saga_commit --> P_saga_compensate : mid-land failure
    P_saga_compensate --> P_compensated : T_compensate [reverse topo reset/revert, release locks]
  }

  P_landed --> [*]
  P_compensated --> [*]
  P_failed --> [*]
```

## 4. Unlimited-by-Zero (`0 = unlimited`) Formal Semantics

Per ADR 0009, every numeric limit (`max_workers`, `max_per_project`, `max_per_account`, `cpu_cap_pct`, `max_memory_mb`, `cooldown_sec`, `timeout_sec`, `attempt_limit`, `stagnation_limit`) treats `0` as unlimited/disabled and rejects negative ints or booleans.

- **Bounded place ($k > 0$)**: `P_permit(pool)` initialized with $k$ tokens; `T_spawn` consumes 1 token, `T_accept`/`T_halt` returns 1 token.
- **Unlimited place ($k = 0$)**: `P_permit(pool)` compiled as an **$\infty$-capacity bypass** (no token consumption/return); omitted from structural capacity constraints so unbounded concurrency causes zero state-space blowup in pre-flight verification.
- **Cycle guard ($limit = 0$)**: `T_recover` guard simplifies to `verdict == FAIL && (stagnation == 0 || repeat_count < stagnation)`; termination becomes external/operator-controlled rather than cap-enforced.

## 5. Pre-Flight Soundness & Deadlock-Freedom (Polynomial, Pure Stdlib)

Full reachability graphs scale $O(k^n)$ and are unnecessary. Pre-flight (`skills/verification/scripts/v4-net.py check`) runs four polynomial structural checks ($< 50\text{ ms}$ on 100-stream graphs, zero third-party deps):

1. **Dependency core acyclicity** ($O(V + E)$): Projection onto `P_contract` edges must be acyclic (rejects cross-repo circular dependencies; exit `2`).
2. **Lock-order deadlock-freedom** ($O(V \cdot L)$): All `P_lock(project, path)` acquisitions for any `T_spawn(s)` occur atomically in canonical `(project, sorted_path)` order (eliminates circular-wait by Coffman condition 4). Static overlap check between concurrent sibling streams (no directed dependency path) fails closed unless serialized by a dependency edge.
3. **Permit-pool starvation check** ($O(V)$): For every finite pool ($k > 0$), verify every transition's permit demand $\le k$ (prevents permanent unfireable transitions).
4. **Sink reachability (weak soundness)** ($O(V + E)$): Every stream $s$ has a structural path from `P_pending(s)` to `P_landed(s)` (happy path) and from any active/verifying/landing state to `P_failed(s)` or `P_compensated(s)` (clean abort path), with zero leaked `P_lock` or `P_permit` tokens on terminal markings (T-invariant conservation: $\sum \text{acquired} = \sum \text{released}$).

## 6. Event-Sourced Marking Ledger & Crash Recovery

Replace fragmented state files with a single append-only **marking journal** (`<state_dir>/net-events.jsonl`, `0o600`, atomic line append with `flock`) + materialized snapshot (`<state_dir>/net-marking.json`):

```json
{"seq":14,"ts":"2026-12-18T08:00:00Z","tx":"T_verify","stream":"api","project":"backend","consumed":["P_active:api"],"produced":["P_ready_to_land:api","P_contract:api->web:sha256=9f3a..."],"verdict":"PASS"}
```

- **Replay**: On orchestrator crash or context compaction, `skills/verification/scripts/v4-ledger.py` replay (coordinated by `skills/verification/scripts/v4-driver.py`) reconstructs exact marking $M$, re-attaches live worker sockets via `notify.py wait-multi`, and reconciles orphaned `P_permit` / `P_lock` tokens against live PIDs.
- **Dynamic edge extension**: If a worker reads an undeclared contract or writes a newly discovered path, `skills/verification/scripts/v4-driver.py` appends an `EDGE_ADD` / `LOCK_ADD` event to `skills/verification/scripts/v4-ledger.py` and re-runs the 4 polynomial soundness checks via `skills/verification/scripts/v4-net.py` before firing the next transition.

## 7. Bounded Contexts & Implementation Roadmap

All changes stay strictly on `personal`, pure Python stdlib + Bash, backward-compatible with existing CLI flags:

| Wave | Subagent Scope | Exact Files | Acceptance Criteria |
| :--- | :--- | :--- | :--- |
| **W1-A** | CWF-net compiler & polynomial soundness verifier | `skills/verification/scripts/v4-net.py` (`+x`), `tests/test_v4_net.py` | Compiles V2 manifest + `workspaces.json` + `quota.py` limits into CWF-net; passes 4 polynomial checks in `< 50 ms`; rejects circular deps, deadlocking locks, demand `> k`; handles `0 = unlimited` as $\infty$-capacity; `100%` unit pass |
| **W1-B** | Append-only marking ledger & crash replay | `skills/verification/scripts/v4-ledger.py` (`+x`), `tests/test_v4_ledger.py` | Atomic `flock` JSONL append (`0o600`), snapshot materialization, deterministic replay after mid-flight crash, orphan lock/permit reclamation |
| **W1-C** | Transition driver, V4 workflow & installer E2E | `skills/verification/scripts/v4-driver.py` (`+x`), `workflows/v4.md`, `install.sh` (`--workflow v4`), `tests/test_v4_workflow_e2e.py`, `tests/test_v4_real_git_e2e.py`, `tests/install-e2e/v4-workflow.sh` | Drives net transitions (`T_spawn`, `T_verify`, `T_accept`, `T_early_cutoff`, `T_invalidate`, `T_recover`, `T_halt`, `T_preflight_all`, `T_land`, `T_compensate`), bridging directly to `v2-workspace.py`, `worktree-placement.py`, `v2-gate.py`, `v2-contract.py`, and real Git ff-only landing / reverse-order Saga rollback (while retaining synthetic `--verdict`/`--digest` dry-run flags for offline simulation); E2E covers cyclic recovery (`limit=0` & `limit=2`), early-cutoff suppression vs. real digest invalidation, dynamic edge add (`v4-net.py extend`), crash replay, mid-land Saga compensation, real-Git execution, and `--workflow v4` install checks |
| **W1-D** | Docs & instruction-budget sync | `docs/adr/0010-colored-workflow-net-orchestration.md`, `docs/adr/README.md`, `README.md`, `docs/install.md`, `docs/workflow.md`, `docs/runtime-architecture.md` | `install.sh --workflow v4` rendered Antigravity prompt `<= 24,000` B; `v2` remains default; zero PII; full offline CI green |

## 8. Non-Goals & Reversibility

- **Non-goals**: No V3 (`dag_*.py` / `quintet-rt task`) changes; no external SMT/Petri-net solver dependencies; no new authoring DSL for users/agents.
- **Reversibility**: Workflow v4 (`--workflow v4`, `workflows/v4.md`, `v4-net.py`, `v4-ledger.py`, `v4-driver.py`) is additive and opt-in; `v2` remains the default workflow and `check-graph.sh` remains callable standalone as the static DAG projection.
