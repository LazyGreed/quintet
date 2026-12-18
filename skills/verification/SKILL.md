---
name: verification
description: Verification-first workflow for bug fixes, user-facing features, and consequential refactors. Use to plan focused acceptance checks, reproduce bugs, and verify critical behavior without bloating scope.
---

# Verification-first workflow

Use this skill when debugging, implementing a user-facing feature, or changing consequential behavior. Keep it proportional to risk; this is not a mandate for exhaustive test plans.

## Before editing

- State the expected observable outcome and how it can be checked; inspect the relevant call path, conventions, and tests first.
- Follow the smallest vertical slice that establishes the outcome; avoid unrelated refactors.

## Bug fixes, features, and refactors

- **Bug fixes:** capture expected vs actual behavior, attempt a minimal reproduction before editing, isolate the evidence-backed cause, and preserve a regression check (or record the gap).
- **Features and refactors:** trace entry point → domain/state → persistence or external boundary → visible output; verify the primary path plus one failure/edge case (or preserved contracts for refactors). Prefer focused automated checks, then E2E/smoke evidence when feasible.

## Evidence and reporting

- Run the most discriminating check after the last edit. Never infer runtime success from inspection or dispatch acknowledgements.
- Prepare native linked checkouts with `python3 -B scripts/worktree-placement.py create` and verify an existing registered checkout with `verify`. See [checkout placement](../../docs/workflow.md#checkout-placement).
- In v1, check ownership with `scripts/check-ownership.sh` (`--head` for committed diffs, `--worktree` for uncommitted changes) and bind Vera's verdict to the actual diff and acceptance evidence.
- For a single v2 stream, run `scripts/v2-gate.py verify-stream` against `--base TARGET@SHA` and keep the emitted `REF`. Repeat with `--expected-ref REF` immediately before landing. For consequential work, use `--landing --verdict-file FILE` to bind Vera's independent `PASS` to the reviewed `REF` and `BASE`.
- The coordinator runs the v2 graph gates. For parallel streams, use `v2-gate.py` (`preflight`, `verify-stream`, `record-verdict`) and `check-graph.sh` (`ready`, `invalidate`, `join`) to check clean worktrees, ownership, current refs, and fresh `VERIFIED_AGAINST` inputs. See [dependency graph](../../docs/workflow.md#dependency-graph) and `scripts/check-graph.sh --help`.
- The coordinator reserves v2 retries with `scripts/check-recovery.py` lazily on the first failure (`--help` for commands). See [v2 recovery](../../docs/workflow.md#v2-recovery).
- For experimental v4 (ADR 0010), use `scripts/v4-net.py` (`compile`, `check`, `eval-cutoff`, `extend`; exit `0` pass, `1` soundness fail, `2` malformed), `scripts/v4-ledger.py` (`init`, `append`, `status`, `replay`), and `scripts/v4-driver.py` (`init`, `spawn`, `verify`, `recover`, `extend`, `brief`, `preflight-all`, `land`, `compensate`, `replay`, `status`). `v4-driver.py` bridges directly to V2/Git (`--exec`, `--worktree`, 2-stage `T_verify` with typed failure classes, `brief` compiler, Vera `JOIN` `preflight-all --exec`, and multi-stream `land --exec`), while keeping `--verdict`/`--digest` dry-run flags for offline simulation. See [v4 instructions](../../workflows/v4.md).
- Report exact commands and outcomes (absent = `NOT RUN` or `BLOCKED`); do not weaken tests or expand scope to get green output.

## Read-only verification protocol

- When a reviewer lacks shell/file tools, the coordinator runs the gates (`scripts/check-readonly.sh run-codex <repo-dir> -- <command>` for Codex checks) and supplies the worktree/ref, diff, exit statuses, and output.
- Record checkout integrity with `scripts/check-readonly.sh snapshot <repo-dir>` before checks and `verify <snapshot-file> <repo-dir>` afterward (`READONLY_OK` / `READONLY_VIOLATION`). See [read-only verification](../../docs/read-only-verification.md).
