# ADR 0009: Multi-Project V2 Workflow (Disconnected & Connected Repos)

- Status: Proposed
- Date: 2026-12-18
- Scope: `personal` branch — **Workflow v2 only** (`workflows/v2.md`, `skills/verification/scripts/*`, optional `quintet-rt` session dispatch/wait; zero V3 `dag_*.py` / `quintet-rt task` dependency)

## Context

Workflow v2 (`workflows/v2.md`) is currently single-repository bound: `v2-gate.py` and `check-graph.sh` require all bound worktrees to share one Git common directory and one `--base-ref`. Two multi-project V2 workflows are needed without adding V3 ceremony or breaking existing single-repo V2 commands:

1. **Disconnected projects**: Independent repositories orchestrated concurrently in parallel V2 paths (single-stream fast path, independent parallel path, or promoted DAG path) with isolated `.wt/`, `plan`/`evidence`, and optional host-wide visibility/caps.
2. **Connected projects**: Cross-repo V2 plans where upstream repositories export versioned contracts/artifacts to downstream repositories, with exact content-addressed invalidation and coordinated two-phase landing.

## Decision

Keep V2's low-ceremony, script-driven design (`v2-gate.py`, `worktree-placement.py`, `check-graph.sh`, `check-ownership.sh`, `check-readonly.sh`, `check-recovery.py`, native subagents or `quintet-rt dispatch/wait`) and extend it across three bounded contexts:

1. **V2 Portfolio / Workspace Context** (`skills/verification/scripts/v2-workspace.py`, optional `runtime/quintet_rt/quota.py`):
   - `ProjectRef(project_id, repo_root, common_dir, default_branch)` resolved via `realpath` + `git-common-dir` and stored in `~/.config/quintet/workspaces.json` (fail-closed on nested/overlapping git roots).
   - Optional host-wide admission ledger (`~/.local/state/quintet/global/quota.sqlite3`) shared across V2 native/routed sessions, strictly enforcing **unlimited-by-zero** (`0` = no limit).
2. **Disconnected Multi-Project V2 Context** (`v2-gate.py`, `workflows/v2.md`, optional `notify.py` multi-store `wait`):
   - Zero cross-repo edges; each repo runs its own adaptive V2 path (`fast` / `independent` / `promoted DAG`), its own `<repo>/.wt/<task-id>/<stream-id>`, its own `plan`/`evidence` outside checkouts, and its own lazy `check-recovery.py` ledger.
   - `v2-workspace.py status` / `quintet-rt wait --projects ...` multiplexes across `N` project stores via one `DefaultSelector` loop ($O(S)$ sockets, $O(1)$ per wakeup, zero polling).
3. **Connected Multi-Project V2 Context** (`v2-gate.py`, `check-graph.sh`, `skills/verification/scripts/v2-contract.py`, `check-recovery.py`):
   - Extend V2's blank-line-separated `key: value` `plan` and `evidence` format with optional multi-repo fields (omitted = single-repo V2, 100% backwards-compatible):
     - Plan: `project: <pid>`, `repo: <abs-path>`, `base: <branch@sha>`, `contract_depends: <upstream_stream_id>`, `contract_exports: <glob>`.
     - Evidence: `project: <pid>`, `contract_digest: <sha256>`.
   - `v2-contract.py` computes deterministic `sha256` digests over exported globs in upstream clean worktrees and emits read-only `CONTRACT_BINDINGS` for downstream Felix/Vera V2 briefs.
   - `check-graph.sh ready|invalidate` evaluates cross-repo `contract_depends` by `contract_digest`: upstream edits outside `contract_exports` leave `contract_digest` unchanged (zero false invalidation); edits matching `contract_exports` invalidate downstream streams transitively.
   - **Two-Phase V2 Federated Join (Saga)** via `v2-gate.py join-federated`:
     - Phase 1: Parallel per-repo `check-graph.sh join` + combined Vera (`JOIN` verdict per repo binding `INTEGRATION_REF`, `BASE`, `INPUT_REFS`, and `CONTRACT_DIGESTS`).
     - Phase 2: Pre-flight clean/fast-forward check across ALL repos before first write -> topologically ordered landing (`upstream -> downstream`) -> `check-recovery.py` records each landed `(project, branch@sha)` and outputs a deterministic compensation plan if repo $k$ fails.

### Unlimited-by-Zero Policy (No Hard Caps)

Every numeric limit across V2 scripts (`v2-workspace.py`, `v2-gate.py`, `check-recovery.py`), config, and `quintet-rt` treats `0` as **unlimited / disabled** (no enforced limitation on anything):

| Knob / Flag | `0` Meaning |
| --- | --- |
| `max_workers` | Unlimited concurrent Felix/Vera/Nora/Iris workers across all projects |
| `max_per_project` | Unlimited concurrent workers per repository |
| `max_per_account` | Unlimited concurrent sessions per `(harness, account)` |
| `cpu_cap_pct` | No CPU throttle |
| `max_memory_mb` | No memory admission cap |
| `cooldown_sec` | No per-account cooldown delay |
| `check-recovery.py --limit 0` | Unlimited recovery attempts (no attempt cap) |
| `stagnation=0` | Disable automatic stagnation halt |
| `timeout_sec=0` | No session/wait/gate timeout |
| `max_output_bytes=0` / `max_stderr_bytes=0` | No output capture truncation cap |

When a knob is `0`, enforcement is bypassed completely (observability counters only). Positive integers enforce the bound; negative integers are rejected at validation time.

## Architecture Diagrams (Workflow v2)

### Bounded Contexts & V2 Script Flow

```mermaid
flowchart TB
    COORD["Coordinator (Workflow v2: native subagents or quintet-rt dispatch/wait)"]

    subgraph Global["Global V2 Substrate (0 = unlimited on every knob)"]
        WS["v2-workspace.py (ProjectRef registry)"]
        Q["quota.py (optional admission pool, 0 = bypass)"]
        MUX["notify.py (DefaultSelector AF_UNIX wait mux)"]
    end

    subgraph Disconnected["Disconnected Projects (isolated V2 paths)"]
        P1["Repo A (.wt/, plan/evidence, check-recovery.py)"]
        P2["Repo B (.wt/, plan/evidence, check-recovery.py)"]
    end

    subgraph Connected["Connected Projects (V2 Multi-Repo Plan)"]
        GATE["v2-gate.py (preflight / verify-stream / record-verdict / join-federated)"]
        CON["v2-contract.py (sha256 export digest)"]
        CG["check-graph.sh (ready / invalidate / join)"]
        REC["check-recovery.py (lazy SQLite + Saga ledger, --limit 0 = unlimited)"]
    end

    COORD --> WS
    COORD --> MUX
    COORD --> GATE
    GATE --> CON
    GATE --> CG
    GATE --> REC
    Q --> P1
    Q --> P2
    Q --> GATE
    CON --> P1
    CON --> P2
    MUX --> P1
    MUX --> P2
```

### Connected Cross-Repo Contract Propagation (V2)

```mermaid
flowchart LR
    PROTO["Repo proto: stream schema (write: proto/**)"]
    API["Repo api: stream server (write: api/**)"]
    WEB["Repo web: stream ui (write: web/**)"]

    PROTO -->|"contract_depends (exports: proto/*.proto)"| API
    API -->|"contract_depends (exports: api/openapi.yaml)"| WEB
```

Invalidation rule: editing `proto/README.md` (outside `contract_exports`) leaves `contract_digest` unchanged -> `api` and `web` keep `PASS`. Editing `proto/user.proto` changes `contract_digest` -> `check-graph.sh invalidate` marks `api` and `web` `stale` transitively.

### Two-Phase V2 Federated Join & Landing (Saga)

```mermaid
sequenceDiagram
    participant C as Coordinator (v2)
    participant G as v2-gate.py join-federated
    participant R1 as Repo A (upstream)
    participant R2 as Repo B (downstream)
    participant L as check-recovery.py

    C->>G: join-federated --plan plan.txt --evidence ev.txt
    Note over G,R2: Phase 1: Parallel per-repo integration + combined Vera (JOIN verdict)
    par Join A
        G->>R1: check-graph.sh join + combined Vera
    and Join B
        G->>R2: check-graph.sh join + combined Vera (pinned to contract_digest A)
    end
    R1-->>G: JOIN PASS (integrationA@shaA, digestA)
    R2-->>G: JOIN PASS (integrationB@shaB, verified_contract=digestA)

    Note over G,R2: Pre-flight check on ALL repos before first write
    G->>R1: verify clean + target tip + fast-forwardable
    G->>R2: verify clean + target tip + fast-forwardable

    Note over G,R2: Phase 2: Topological land (upstream -> downstream)
    G->>R1: land integrationA -> targetA
    R1-->>G: landed @ shaA
    G->>L: record landed(A, shaA)
    G->>R2: land integrationB -> targetB
    alt B succeeds
        R2-->>G: landed @ shaB
        G->>L: record landed(B, shaB)
    else B fails
        R2-->>G: error
        G->>L: record compensation_plan(revert/hold A)
        G-->>C: partial failure + deterministic recovery plan
    end
```

### Parallel Implementation Waves (Disjoint Subagent Scopes)

```mermaid
flowchart LR
    subgraph WA["Wave A: V2 Workspace & Disconnected Multi-Project"]
        A1["A1: v2-workspace.py (ProjectRef registry)"]
        A2["A2: quota.py + check-recovery.py --limit 0"]
        A3["A3: notify.py multi-store AF_UNIX wait"]
        A4["A4: cli.py + config.py (0 = unlimited)"]
        GA["Gate A: 3-repo disconnected V2 E2E"]
    end

    subgraph WB["Wave B: Connected Cross-Repo V2 Gates"]
        B1["B1: v2-contract.py (sha256 export digest)"]
        B2["B2: v2-gate.py (multi-repo preflight/verify/verdict)"]
        B3["B3: check-graph.sh (project + contract_depends)"]
        B4["B4: workflows/v2.md + worker brief bindings"]
        GB["Gate B: proto->api->web V2 E2E"]
    end

    subgraph WC["Wave C: V2 Federated Join, Fault Tests & Docs"]
        C1["C1: v2-gate.py join-federated + check-recovery.py Saga"]
        C2["C2: tests/v2-federation-e2e.sh + CI"]
        C3["C3: docs + AGENTS.md sync"]
    end

    A1 & A2 & A3 & A4 --> GA
    GA --> B1 & B2 & B3 & B4
    B1 & B2 & B3 & B4 --> GB
    GB --> C1
    C1 --> C2 & C3
```

## Invariants

- **V2-native, zero V3 dependency**: Runs strictly with `workflows/v2.md`, `skills/verification/scripts/*`, and optional `quintet-rt` session dispatch/wait. No `quintet-rt task` or `dag_*.py` required.
- **Single-repo backwards compatibility**: Omitting `project:`/`repo:`/`contract_depends:` runs unchanged single-repo V2 paths.
- **Unlimited-by-zero**: Setting any cap/limit (`max_workers`, `check-recovery.py --limit`, `timeout_sec`, `cpu_cap_pct`, etc.) to `0` disables that cap completely.
- **Strict write isolation**: Stream `s` in `project=P` writes only inside `P`'s `.wt/<task>/<stream>`; upstream repos are read-only verified via `check-ownership.sh` + `check-readonly.sh`.
- **Deadlock freedom**: Fixed lock order `quota.lock -> claim_guard(sorted project_id) -> recovery.sqlite3 -> session.lock`.
- **Complexity**: Quota check $O(1)$ (`perf_counter_ns` profiled); contract digest $O(\text{exported bytes})$; multi-project `wait` $O(1)$ per wakeup.
