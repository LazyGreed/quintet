# Workflow

Quintet installs three native coordinator workflows: V1, V2 (default), and V4 (opt-in).

> [!NOTE]
> **TL;DR**
>
> - V1 sequences named handoffs in the native coordinator.
> - V2 (the default) adapts from a single-stream fast path to whole-plan or dependency
>   gates, with revision-bound verification and per-scope recovery.
> - V4 (opt-in) compiles V2 manifests into a Colored Workflow Net execution kernel
>   (`v4-net.py`, `v4-ledger.py`, `v4-driver.py`) with polynomial soundness checks,
>   early-cutoff contract tokens, and federated Saga landing
>   (ADR 0010, `docs/adr/0010-colored-workflow-net-orchestration.md`).
> - Live workflow comparisons and validation of V2 retry defaults are `NOT RUN`.
>   See the [README status section](../README.md#status).

Terms used here:

- A **stream** is one unit of work with one writer.
- A **worktree** is a separate git checkout of the same repository.
- A **ledger** is the SQLite file for `v2` recovery attempts, or the append-only
  JSONL marking journal (`net-events.jsonl`) for `v4`.
- A **harness** is the agent CLI that hosts a session (Pi, Claude Code, Antigravity CLI
  or Codex).
- Evidence labels are `observed`, `code-read`, `unverified`, `NOT RUN` and `BLOCKED`.

**Contents**

- [Select a workflow](workflow.md#select-a-workflow)
- [Task flow](workflow.md#task-flow)
- [v1 coordinator sequencing](workflow.md#v1-coordinator-sequencing)
- [Dependency graph](workflow.md#dependency-graph)
  - [Ready, invalidate and join](workflow.md#ready-invalidate-and-join)
- [Blockers and recovery](workflow.md#blockers-and-recovery)
  - [v2 recovery](workflow.md#v2-recovery)
- [v4 Colored Workflow Net](workflow.md#v4-colored-workflow-net)
- [Specialized skills](workflow.md#specialized-skills)
- [v2 evaluation](workflow.md#v2-evaluation)
- [Harness notes](workflow.md#harness-notes)
- [Limits](workflow.md#limits)
- [Related](workflow.md#related)

## Select a workflow

Use the installer's **Workflow** selector (`v1`, `v2`, or hotkey `4` for `v4` in
`lib/tui.sh`) or pass `--workflow v1|v2|v4`.
The installer defaults to `v2`. Rerun it at the same scope and restart the harness to
switch. Each managed block contains the shared contract, one workflow and the
coordinator personality.

| | `v1` | `v2` (default) | `v4` (experimental) |
| --- | --- | --- | --- |
| Coordination | The coordinator schedules dependent work by hand once a handoff is available. | A fast path for one isolated writer, whole-plan gates for independent streams and a full directed acyclic graph (DAG) for dependent streams. | Compiles the V2 manifest into a Colored Workflow Net (`v4-net.py`, `v4-driver.py`) with polynomial pre-flight checks, early-cutoff contract invalidation, and two-phase federated Saga landing. |
| Recovery | A retry cap. | A SQLite ledger with per-scope limits, created on the first failure that needs recovery. | Append-only `flock` JSONL marking ledger (`v4-ledger.py`) with crash replay, orphan lock/permit reclamation, and `0 = unlimited` semantics. |
| Definition | [v1 instructions](../workflows/v1.md) | [v2 instructions](../workflows/v2.md) | [v4 instructions](../workflows/v4.md) (ADR 0010) |

For each harness, the project workflow takes precedence over the global workflow when
both are loaded.

| Harness | Project instructions | Global instructions |
| --- | --- | --- |
| Pi | `PROJECT/AGENTS.md` | `~/.pi/agent/AGENTS.md` |
| Claude Code | `PROJECT/CLAUDE.md` | `~/.claude/CLAUDE.md` |
| Antigravity CLI | `PROJECT/.agents/rules/AGENTS.md` | `rules/AGENTS.md` |
| Codex | `PROJECT/AGENTS.md` | `${CODEX_HOME:-~/.codex}/AGENTS.md` |

- Pi honors `$PI_CODING_AGENT_DIR/AGENTS.md` when configured.
- Antigravity's global `rules/AGENTS.md` is inside `~/.gemini/config/plugins/quintet`.
- Codex project agents live in `PROJECT/.codex/agents`, with skills in
  `PROJECT/.agents/skills`. Global Codex installs put `agents/` and `skills/` under
  `${CODEX_HOME:-~/.codex}`.
- Project Codex and Pi share `PROJECT/AGENTS.md`.
- Codex requires project trust to load project-local agents. The installer preserves the
  existing trust settings.

When working directly in Quintet with no project installation, the root
[AGENTS.md](../AGENTS.md) points to the default [v2 workflow](../workflows/v2.md). The
coordinator puts `WORKFLOW: v1`, `WORKFLOW: v2`, or `WORKFLOW: v4` in workstream briefs so Felix and Vera
use the task's evidence rules even if both scopes are loaded.

## Task flow

1. Define the outcome and one observable acceptance condition.
2. Use Nora to resolve a concrete missing fact or prerequisite when needed.
3. Assign bounded implementation to Felix. The coordinator handles authorized Git
   operations. Workers never delegate.
4. Use Vera for independent review of consequential changes. Use Iris for meaningful
   user-facing acceptance or smoke checks.
5. Report `DONE`, `PARTIAL` or `BLOCKED` with observed results. Mark unrun checks
   `NOT RUN`.

All native workflows use risk-based review for routine single-stream work. For parallel work:

- Give each writer exclusive ownership and an isolated native checkout.
- Assign shared and planned files, including lockfiles and generated outputs, to one
  writer or serialize.
- A worker that needs an unowned path reports it to the coordinator.
- Every parallel, `v2`, or `v4` graph stream needs a mechanical ownership check and a separate
  Vera `PASS` on the diff and its acceptance evidence before landing on the task
  integration branch.
- Use `skills/verification/scripts/check-ownership.sh` to check changed and untracked
  paths. Read-only specialists can verify checkout integrity with
  `skills/verification/scripts/check-readonly.sh`.
- Run a separate combined check after the streams land.

## Checkout placement

The coordinator prepares native V1, V2, and V4 checkouts. V3 uses the same layout
under the target repository's primary checkout:

| Checkout | Path relative to the primary checkout |
| --- | --- |
| Stream | `.wt/<task-id>/<stream-id>` |
| Integration | `.wt/<task-id>/_integration` |
| Detached review trial | `.wt/<task-id>/.review/<stream-id>-<attempt>` |

Use `worktree-placement.py` from the selected verification skill. From the
Quintet source checkout, with `$project` set to the project path, `$base` set to
its pinned commit SHA and `$candidate` set to the reviewed trial commit SHA:

```bash
helper=skills/verification/scripts/worktree-placement.py
python3 -B "$helper" --repo "$project" create stream --task parser-fix --stream api --commit "$base"
python3 -B "$helper" --repo "$project" create integration --task parser-fix --commit "$base"
python3 -B "$helper" --repo "$project" create review --task parser-fix --stream api --attempt 1 --commit "$candidate"
```

Each command reports the actual absolute path, branch and commit. Run `verify
--path PATH --commit SHA --branch BRANCH` to confirm an existing registered
checkout. Omit `--branch` to verify a detached checkout. Bind the prepared path
and branch or detached commit in `CHECKOUT` and pass that directory to the host,
including hosts with automatic worktree isolation. On recovery, keep the bound
checkout and validate its registration and revision before proceeding.

The helper adds `/.wt/` to the common Git directory's `info/exclude` and checks
that Git ignores the path. A tracked `.wt` in the primary index, HEAD or intended
commit, an overriding negation, a symlink, or a destination collision blocks
creation. An operator may authorize an external `create --root DIR` outside
existing checkouts. Git scratch indexes, plans and evidence can use temporary
storage outside worker checkouts.

For native V1, V2, and V4, remove a completed checkout only after its workers and
verification have finished, the clean checkout still matches its pinned ref, and
the landed or authorized integration contains that tip. Run
`git -C "$checkout" ls-files --others` without exclusion flags to check for
untracked files, including ignored files. If the output is empty, run
`git worktree remove -- "$checkout"` from the primary checkout. Keep legacy,
external, or unlanded checkouts unless the operator explicitly authorizes removal.

## v1 coordinator sequencing

Name the required handoff in `DEPENDENCIES`. The coordinator schedules the dependent work once the
handoff is available and updates affected briefs if it changes. Felix identifies the
actual diff or worktree. Vera independently reviews that evidence, which can include an
uncommitted diff. The coordinator verifies each parallel stream before integration and runs the
separate combined check after landing. See the [v1 instructions](../workflows/v1.md).

An example provider brief follows.

```text
WORKFLOW: v1
STREAM: api
INSTANCE/ROLE: felix-api / felix
GOAL: Return stable validation errors
WRITE OWNERSHIP: server/validation/**, tests/validation/**
DO NOT EDIT: server/routes/**, shared/config/**
CHECKOUT: /src/parser/.wt/parser-fix/api (wt/parser-fix/api)
ACCEPT: valid input succeeds, invalid input returns documented fields
CHECKS: focused API tests and an error-path regression
DEPENDENCIES: none; hand off the verified error fields to the UI stream
VERIFIER: vera-api / vera
```

## Dependency graph

- **Single-stream fast path.** For one isolated writer, run
  `skills/verification/scripts/v2-gate.py verify-stream` against the pinned local
  target (`--base TARGET@SHA`). Pass `--stream ID`, `--worktree PATH` and one
  `--write GLOB` per owned path pattern. The gate checks for a clean worktree and a
  nonempty patch with linear, owned commits. Keep the emitted `REF` and repeat the gate
  immediately before landing with `--expected-ref REF`. For consequential changes,
  send the first check to Vera and include `--landing --verdict-file FILE` on the
  landing recheck. The gate requires Vera's independent `PASS` for the same `REF`,
  `BASE` and `VERIFIED_AGAINST none`. The fast path skips the graph plan, graph gates
  and integration branch. The recovery ledger starts on failure.
- **Independent parallel path.** For two or more disjoint streams without dependency
  edges, run `skills/verification/scripts/v2-gate.py preflight` once with `--plan`.
  Require one whole-plan `check-graph.sh ready` pass with empty evidence and no
  `--stream` before dispatch. Use `verify-stream` and `record-verdict` per stream.
  Skip per-stream graph gates and combined trials. Immediately before landing, run one
  whole-plan `check-graph.sh invalidate`. Run combined checks and `check-graph.sh join`
  on the integration branch.
- **Promoted DAG path.** Streams with `depends` or `read_depends` use the full
  `ready`, `invalidate` and `join` gates. Edges point from provider or writer to
  dependent or reader.

Give each path one writer per plan. Resolve overlapping writes by reassigning shared
paths to one stream or serializing the work across plans.

The coordinator observes the stream `REF` from the checkout, for example with
`v2-gate.py verify-stream`. Supply it to `record-verdict` via `--ref` or reuse the
stream's previously recorded `ref`. The helper records Vera's `REF` separately as
`verdict_ref`, along with Vera's `BASE` and `VERIFIED_AGAINST` bindings. See the
[v2 instructions](../workflows/v2.md).

An independent `v2` stream needs no dependency or read fields. For example:

```text
WORKFLOW: v2 | STREAM: graph-help | CHECKOUT: /src/quintet/.wt/gate-docs/graph-help (wt/gate-docs/graph-help)
GOAL: Clarify the graph gate usage text
WRITE OWNERSHIP: skills/verification/scripts/check-graph.sh; DO NOT EDIT: tests/**
ACCEPT: skills/verification/scripts/check-graph.sh --help exits 0 and lists all three gate commands
```

### Ready, invalidate and join

| Gate | When | What it checks |
| --- | --- | --- |
| `ready` | Before dispatch | Ownership and dependency order in the plan, the pinned target base and prerequisite evidence. Serialize overlapping readers and writers unless the speculative-reader conditions are met. |
| `invalidate` | Before landing | Stream evidence is still current. A change can invalidate a hard input binding or affect a declared read scope. |
| `join` | After combined checks on a clean integration branch | The combined result covers the tested integration ref, target base and reviewed stream refs. Recheck the binding before final merge. |

- If a binding or gate failure makes a prior Vera `PASS` stale, record the failure in the
  original scope and reserve a retry before Vera's first recovery re-verification
  against the intended inputs. Felix edits when the recheck finds a defect.
- If a binding or gate failure invalidates the prior combined result, record the failure
  in `integration` and reserve a retry before the first combined recovery recheck. Route
  join fixes to the responsible writer.

Use the [v2 workflow](../workflows/v2.md) for the exact gate commands, input schema and
evidence requirements.

For example, if API stream `a1` fails and Felix fixes it at `a2`, consumer `b1` can be
re-verified in a clean checkout combining `a2` and `b1`. If the input change invalidates
`b1`'s prior verdict, record the binding failure and reserve an attempt before the trial.
When the trial passes, keep `b1` and carry its new evidence into the join. An unrelated
stream keeps its verdict if its inputs are still current.

On resume, derive `pending`, `dispatched`, `reported`, `verified`, `stale`, `abandoned`
or `landed` from native sessions, Git and verdicts. Skip unstarted work and keep
abandoned worktrees. Use an existing issue or PR for durable status when needed.

## Blockers and recovery

| Blocker | Action |
| --- | --- |
| Missing evidence or contract | Ask Nora the narrow question |
| Implementation defect | Assign Felix the fix and focused checks |
| Missing tool, access or permission | Inspect and report the blocker |
| User-only decision or authority boundary | Ask the user |

Follow the [v1 recovery cap](../workflows/v1.md) when using `v1`. Report failed checks
and the next action when recovery stops. Use evidence to choose each retry and retain
the acceptance checks.

### v2 recovery

The coordinator owns one SQLite ledger per task. On the first failed check or
stale-binding invalidation, `baseline` initializes the ledger, records the failure
and pins the per-scope `--limit` (default eight) in one transaction. Run `status`
without a scope to check initialization. It returns `initialized: false` in read-only
mode when the file is missing or the schema is empty after an interrupted first
transaction. `init` remains available for explicit initialization.

Keep the ledger with the plan and check evidence at a durable path outside worker
checkouts. Record the path and original scope IDs in the task's handoff. Eight retries
and two consecutive unproductive attempts are policy defaults without live validation.

Use `check-recovery.py` from the verification skill's `scripts` directory. The installer
copies it for Pi, Claude Code, Antigravity and Codex.

> [!IMPORTANT]
> Running `v2` recovery requires Python 3.7 or newer with the standard-library `sqlite3`
> module on the coordinator's machine, including on hosts whose installer can run
> without Python.

<details>
<summary><strong>Ledger rules: scopes, attempts, failure IDs, strategy, blockers and resume</strong></summary>

- **Scopes.** Use the original stream ID for the scope. When a stream is renamed or
  recreated, record the mapping in the task evidence and keep using that ID.
  Route a fix to the stream that owns the affected paths. Charge dedicated
  integration fixes and combined rechecks to the shared `integration` scope.
  Reserve that name for integration across the task, including new integration
  branches or fix streams. A routed fix and a later combined recheck are two
  attempts in their respective scopes.
- **Attempts.** Initial verification can discover a failure without spending a retry. A
  known binding or gate failure that makes a Vera `PASS` or a combined result
  stale already triggers recovery. Use that failure to `baseline` the scope
  or `reopen` it after a recorded pass. Reopening starts a new episode with
  the existing history and spent retries. It stops if the scope has exhausted
  its slots. Reserve `next_attempt` with `begin` before the first recovery
  re-verification and each subsequent retry, including no-edit trials,
  combined rechecks, and Felix edits with Vera re-review. Bind each attempt
  to its checkout, ref, intended check, or native session in the evidence.
  Record its result with `finish` and the same attempt number.
- **Failure IDs and progress.** Give each failure a stable `--failure` ID, such as `join:billing-contract`.
  Keep branches, SHAs, logs, and timestamps in `--evidence`. The checker
  sorts and deduplicates IDs before hashing them. Fingerprints depend on
  failure IDs alone. Use `--check-set ID` with `baseline`, `reopen`, and failed
  `finish` to name the checks whose counts can be compared. The set is named
  `default` when omitted. Give a binding check and a trial with different
  coverage distinct IDs. The first comparable observation in a set establishes
  its count for the current episode. A later count below that set's best count
  is progress. Revisiting a set preserves its best count. For a partial or
  otherwise unreliable observation of a set, `--incomparable` excludes its
  count entirely and still records its fingerprint. A clearer cause or measured
  advance can count through `--progress-key` and `--progress-evidence` describing
  the observation. A previously recorded key or whitespace-equivalent evidence
  cannot earn credit again in that scope, even in a new episode.
- **Strategy and replan.** When `change_strategy` is pending, ask Nora to investigate and record her
  finding and the changed tactic with `strategy`. When evidence invalidates
  an architecture or dependency assumption, record `assumption` or pass
  `--assumption` with the observation. If both requirements are pending,
  record `strategy` first and then resolve `replan`. Status reports this with
  `state: change_strategy` and `replan_pending: true`. Revise the plan, check
  affected ownership, dependencies, and acceptance, then record `replan` with
  the evidence. These actions reset the unproductive streak. They preserve the
  retry count, each set's best comparable count, and prior observations.
  After a replan, stop if a fingerprint already observed in the current
  episode recurs. This includes fingerprints first seen after the replan.
  A pass ends the episode, so the next failure can open a new episode even
  if its fingerprint appeared before the pass.
- **Blockers.** When only the user can remove a blocker, record the blocker and required
  intervention with `block`. After observing the intervention, run
  `unblock --block SEQUENCE` with evidence. Use the active scope's
  `block_sequence` from `status`. The token binds the evidence to that blocker.
  Unblocking restores the prior state, including pending attempts and any
  strategy or replan requirements. A scope stopped by exhaustion or recurrence
  has no automatic retry path. An observed pass on the final allowed attempt
  completes recovery.
- **Resume.** Use `status` on resume to inspect every scope and its history. Reconcile an
  in-flight attempt with Git, verdicts, and native sessions, then finish it or
  record `--result abandoned` with the evidence. Abandoning an attempt keeps
  its reservation charged and counts toward stagnation. A stale attempt
  number is rejected. Status reads, baseline observations, and recovery
  decisions consume zero retries. A new reservation is allowed only in
  `ready`.

</details>

This example uses the Quintet source path. In an installed project, set `recovery` to
`scripts/check-recovery.py` under the selected verification skill and use the ledger path
recorded with the task plan.

```sh
recovery=skills/verification/scripts/check-recovery.py
ledger=/absolute/path/to/task-evidence/recovery.sqlite3
"$recovery" --ledger "$ledger" baseline api --limit 8 --failure api:validation \
  --evidence 'Initial validation test failed at api-work@abc123'
"$recovery" --ledger "$ledger" status api
"$recovery" --ledger "$ledger" begin api --attempt 1 --kind edit \
  --evidence 'Felix to fix validation and Vera to review the targeted check'
"$recovery" --ledger "$ledger" finish api --attempt 1 --result pass \
  --evidence 'Vera PASS and validation test passed at api-work@def456'
```

Commands emit JSON with the scope's state, retry counters and history. See `--help` and
`finish --help` for the command options.

| Exit code | Meaning |
| --- | --- |
| 0 | The command succeeded, even when it records a stop. |
| 1 | The action was rejected. |
| 2 | Usage, storage or runtime error. |

The checker validates ledger transitions and compares caller-supplied IDs. The
coordinator and verifier substantiate evidence, scope identity, comparability and pass
claims. Continue to require independent review and applicable ownership, `ready`,
`invalidate` and `join` gates. See the [v2 workflow](../workflows/v2.md#recovery).

## v4 Colored Workflow Net

Workflow v4 (experimental; `--workflow v4`, defined in [v4 instructions](../workflows/v4.md) and
ADR 0010, `docs/adr/0010-colored-workflow-net-orchestration.md`) compiles the standard V2
stream manifest, `workspaces.json`, and `quota.py` limits into a Colored Workflow Net
execution kernel with zero extra manifest authoring tax:

- `skills/verification/scripts/v4-net.py`: compiles the net and runs four polynomial
  pre-flight checks (dependency acyclicity, canonical lock-order deadlock-freedom,
  permit-pool starvation, and sink reachability with `0 = unlimited` bypass).
- `skills/verification/scripts/v4-ledger.py`: maintains the append-only `flock` JSONL
  marking journal (`0o600`), materializes marking snapshots, and replays state after
  coordinator crash or compaction.
- `skills/verification/scripts/v4-driver.py`: drives net transitions (`T_spawn`,
  `T_verify`, `T_accept`, `T_early_cutoff`, `T_invalidate`, `T_recover`, `T_halt`,
  `T_preflight_all`, `T_land`, `T_compensate`) with Salsa-style early-cutoff contract
  tokens and reverse-topological Saga compensation. Supports both real V2/Git
  execution—bridging to `v2-workspace.py`, `worktree-placement.py`, `v2-gate.py`,
  `v2-contract.py`, and Git via `--exec`, `--worktree`, and `--repo-root`/`--base`—and
  synthetic dry-run flags (`--verdict`, `--digest`) for offline simulation. Includes
  2-stage `T_verify` (Stage 1 mechanical gates + `--mechanical-only` before Stage 2
  Vera verdict), typed failure classes (`ownership`, `test_fail`, `contract_drift`,
  `merge_conflict`, `flake`, `unknown`), the `brief` compiler (`T_spawn`, `T_retry`,
  `T_verify`), Vera `JOIN` verdict and contract manifest checks in `preflight-all --exec`,
  and multi-stream per-repo integration landing in `land --exec`.

## Specialized skills

[Alien Science Ideation](../skills/alien-science-ideation/SKILL.md) requires an explicit
request for alien science, alien ideation, cognitively unavailable research directions,
or the skill. The worker brief must confirm the request.

The [weight-space audit skill](../skills/weight-space-network-audit/SKILL.md) has three
activation modes.

- [skills/weight-space-network-audit/references/relu-audit.md](../skills/weight-space-network-audit/references/relu-audit.md)
  is the specialized path for small feed-forward ReLU decision networks with accessible
  weights and an explicit protocol.
- `AUDIT_ONLY` inspects checkpoints without editing weights.
- `AUTO_IMPROVE`, `DIRECT_ONLY` and `RESEARCH` require an explicit request for model
  improvement or the universal methodology. Authorized reversible edits use safe copies
  only.

Test behavior against the protocol. Independently check candidate deviations, collateral
regressions and deployment precision. Preserve original artifacts, report sampling
limits, and get separate authorization for deployment.

## v2 evaluation

The benchmark has offline fixtures and a trial plan. The live comparison is pending.
The configuration, scenario gates and recorded metrics are in `docs/evaluation.md` in
the Quintet source repository. The benchmark script is `tests/live-graph.py`.

## Harness notes

- See the [README installation instructions](../README.md#install) for installer usage.
  Tested Pi prerequisites and package requirements are in `docs/install.md` in the
  Quintet source repository.
- See [Read-only verification](read-only-verification.md) for tested native restrictions
  and snapshot checks.
- Use native peer messaging only when the host exposes it. Otherwise relay through the
  coordinator. See [Peer messaging by harness](peer-messaging.md).
- Background work may stop when the parent session exits. Check native state on resume.
  Push, final target merges, production deployment, irreversible cleanup, and credential
  or permission changes need explicit approval. See the
  [shared coordinator contract](../AGENTS.md).

## Limits

- The `v2` retry limit of eight and the two-attempt stagnation rule are policy defaults
  without live validation.
- The recovery checker validates ledger transitions only. Evidence, scope identity and
  pass claims need the coordinator's and verifier's judgment.
- The live comparison of `v1` and `v2` is pending.

## Related

- [Peer messaging by harness](peer-messaging.md)
- [Read-only verification](read-only-verification.md)
- [Installation (README)](../README.md#install)
- [v1 instructions](../workflows/v1.md), [v2 instructions](../workflows/v2.md), and [v4 instructions](../workflows/v4.md) (ADR 0010)
