# Read-only verification

This page explains how Quintet keeps Nora, Vera and Iris read-only and how the
coordinator supplies executable check evidence, for operators and reviewers.

> [!NOTE]
> **TL;DR**
>
> - Nora, Vera and Iris are read-only through native tool controls. The controls differ by
>   harness, and some are advisory or unverified (see the table).
> - When a reviewer cannot run commands, the coordinator runs the gates and supplies the
>   command, ref, exit status and output.
> - `check-readonly.sh snapshot` and `verify` detect changes to a worktree between two
>   observations. They are an integrity comparison, not a sandbox.

## Native restrictions by harness

| Harness | Restriction | Strength |
| --- | --- | --- |
| Pi | Profiles grant native read and search tools and omit general command execution. Pi disables extensions in workers without web access and configures the named web extension and exact tool selectors for web-enabled workers. | Tool controls within a trusted Pi installation. The extension loader can initialize extension factories before it filters which hooks and tools the worker session uses. |
| Claude Code | Profiles grant native read and search tools and omit general command execution. | Tool controls. |
| Antigravity CLI | Profiles list read tools and optional search. Antigravity CLI 1.5.18 recognizes the global plugin. | Effective worker tool enforcement is unverified. |
| Codex | Codex CLI 0.172.0 honors the worker role flags disabling `shell_tool` and `request_permissions_tool`. Roles inherit the parent session's sandbox and approval policy. | The read-only role instruction is advisory for other tools that the parent allows. |

- In a native probe, the parent's `read-only` sandbox denied a worker shell write in
  Codex.
- Shell commands launched directly by a Codex worker use the parent sandbox. Commands
  sent through `run-codex` use the wrapper profile described below.
- The installer leaves the parent's sandbox and approval configuration in place.
- See [Codex role application](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/agent/role.rs).

## Supply executable checks

When a reviewer lacks command access, the coordinator independently runs the relevant
gates, including `check-ownership.sh` for parallel and `v2` graph streams. The
coordinator supplies the exact command, worktree and ref, exit status and output. Vera
inspects the actual diff and decides whether the evidence covers the acceptance criteria.
If the worker lacks file tools, the coordinator also supplies the revision-bound diff and
relevant context.

Run executable Codex review checks through `check-readonly.sh run-codex`, including
checks performed by the coordinator on a worker's behalf. The helper requires
`codex sandbox -P` and `--include-managed-config`, tested on Linux with Codex CLI 0.172.0.

```sh
checker=/path/to/skills/verification/scripts/check-readonly.sh
repo=/path/to/review-worktree
"$checker" run-codex "$repo" -- git status --short
```

The helper:

- Starts the command at the Git root.
- Gives the command and its subprocesses filesystem-wide read access subject to OS
  restrictions, a private writable `TMPDIR` that the helper removes on exit, and disabled
  network access.
- Resolves its named profile in a temporary `CODEX_HOME` and inherits any OS sandbox
  restrictions on the process.
- Checks the startup configuration and stops if it reports managed requirements or an
  unrecognized response, because Codex can substitute a different sandbox when managed
  requirements are active.

> [!NOTE]
> On Linux, the native `:read-only` profile blocks creation of the helper's scratch
> directory. Keep that session profile and have the coordinator run the command through
> the wrapper. If the coordinator also cannot launch it, report the check as `BLOCKED`.
> A check that needs to write into a worktree requires an authorized disposable copy and
> separate execution as acceptance evidence.

## Check worktree integrity

The coordinator saves a snapshot outside the worktree before review and verifies it
afterward.

```sh
snapshot=$(mktemp /tmp/quintet-snapshot.XXXXXXXX)
"$checker" snapshot "$repo" > "$snapshot"
# Run the review checks.
"$checker" verify "$snapshot" "$repo"
rm -- "$snapshot"
```

| `verify` result | Exit code | Meaning |
| --- | --- | --- |
| `READONLY_OK` | 0 | The snapshots match. |
| `READONLY_VIOLATION` | 1 | The snapshots differ. |

Omit the repo argument to use the current directory's Git worktree.

| The snapshot covers | The snapshot excludes |
| --- | --- |
| HEAD commit and symbolic ref or detached state | Ignored files |
| Hashes of the staged and unstaged diffs | Other Git refs and metadata |
| Fingerprints of untracked, non-ignored files | Files outside the worktree |
| | Changes reverted between observations |

## Limits

- Antigravity worker tool enforcement is unverified, and Codex restrictions for tools
  other than the two disabled ones are advisory.
- The snapshot is an integrity comparison at two points in time. It does not prevent or
  attribute a write.

## Related

- [Workflow](workflow.md)
- [Peer messaging](peer-messaging.md)
