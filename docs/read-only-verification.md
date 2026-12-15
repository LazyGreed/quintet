# Read-only verification

Nora, Vera and Iris have read-only Pi tool profiles. Nora and Vera may additionally have web research tools when enabled. Felix implements changes; reviewers do not edit, commit, delegate or land.

When a reviewer cannot execute a check, the coordinator runs the exact command in the prepared checkout and supplies its ref, command, exit code and output. The reviewer independently evaluates that evidence. Do not fabricate results or interpret a dispatch as a passing test.

## Checkout integrity

From the verification skill directory:

```sh
scripts/check-readonly.sh snapshot /path/to/worktree > /tmp/quintet-review.snapshot
# Coordinator runs requested checks against this checkout.
scripts/check-readonly.sh verify /tmp/quintet-review.snapshot /path/to/worktree
```

The snapshot binds HEAD, its ref, staged/unstaged diffs and untracked non-ignored files. Exit 0 means unchanged; exit 1 indicates a violation. Keep the snapshot outside the checkout. This detects observable checkout changes; it is not an OS security sandbox and does not prove absence of side effects elsewhere.

For consequential V2 review, bind the verdict to the independently observed stream revision and base. See [V2](../workflows/v2.md) and [gate reference](workflow.md).
