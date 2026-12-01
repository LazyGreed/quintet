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
- Before landing parallel or v2 work, verify ownership mechanically (`scripts/check-ownership.sh`) and confirm Vera's independent verdict under the brief's `WORKFLOW`. In `v1`, confirm the verdict covers the diff and acceptance; in `v2`, also require a clean tree, branch/HEAD matching `REF`, current `BASE`, and fresh `VERIFIED_AGAINST` inputs.
- Use `scripts/check-ownership.sh --help` (`--head` for committed diffs, `--worktree` for uncommitted changes). Vera requires the observed checker output.
- The coordinator runs the v2 graph gates. `scripts/v2-gate.py` consolidates `preflight`, `verify-stream` (ownership + optional readonly verify + Vera bindings), and `record-verdict`. `scripts/check-graph.sh` (`ready`, `invalidate`, `join`) enforces full DAG invariants. See [dependency graph](../../docs/workflow.md#dependency-graph) and `scripts/check-graph.sh --help`.
- The coordinator reserves v2 retries with `scripts/check-recovery.py` lazily on the first failure (`--help` for commands). See [v2 recovery](../../docs/workflow.md#v2-recovery).
- Report exact commands and outcomes (absent = `NOT RUN` or `BLOCKED`); do not weaken tests or expand scope to get green output.

## Read-only verification protocol

- When a reviewer lacks shell/file tools, the coordinator runs the gates (`scripts/check-readonly.sh run-codex <repo-dir> -- <command>` for Codex checks) and supplies the worktree/ref, diff, exit statuses, and output.
- Record checkout integrity with `scripts/check-readonly.sh snapshot <repo-dir>` before checks and `verify <snapshot-file> <repo-dir>` afterward (`READONLY_OK` / `READONLY_VIOLATION`). See [read-only verification](../../docs/read-only-verification.md).
