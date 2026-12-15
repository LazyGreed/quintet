# Quintet

**A five-role coding team for Pi. One workflow: V2.**

Quintet adds a coordinator and four specialized subagents to your existing Pi session. It uses native extensions, Git worktrees, and revision-bound verification; no daemon, external runtime, or replacement harness.

## Install

Linux/macOS, unattended:

```sh
curl -fsSL https://raw.githubusercontent.com/LazyGreed/quintet/main/install.sh | sh
```

Installs Pi if missing, Node.js if needed, both required extensions, agents, skills and the V2 workflow. No prompts. Rerun to update Quintet; an existing compatible Pi is preserved.

For a project:

```sh
curl -fsSL https://raw.githubusercontent.com/LazyGreed/quintet/main/install.sh | sh -s -- --scope project
```

Use `--dry-run` to preview installation, or run `./install.sh` from a checkout. Restart Pi after installation. Existing user rules and model settings are preserved. Model-provider authentication is separate.

The installer registers exactly these required extensions when missing:

| Extension | Pin | Purpose |
| --- | --- | --- |
| [pi-subagents](https://www.npmjs.com/package/@tintinweb/pi-subagents) | 0.26.3 | Native delegation |
| [pi-web-access](https://www.npmjs.com/package/pi-web-access) | 0.48.0 | Web research |

## Team

| Agent | Responsibility |
| --- | --- |
| Denia (coordinator) | Scope, delegation, evidence, decisions |
| Nora | Research and root-cause analysis |
| Felix | Implementation and focused checks |
| Vera | Independent diff and evidence review |
| Iris | Acceptance and smoke verification |

## V2

```mermaid
flowchart TD
    A[Define acceptance] --> B{Independent streams?}
    B -->|One| C[Felix implements]
    B -->|Several| D[Assign exclusive ownership and DAG]
    D --> E[Run ready streams in linked worktrees]
    C --> F[Verify current revision]
    E --> F
    F --> G[Independent review when required]
    G --> H{Evidence stale?}
    H -->|Yes| F
    H -->|No| I[Verified integration and combined checks]
    I --> J[Report observed results and gaps]
```

Routine changes use the single-stream fast path. Parallel work uses dependency-aware readiness, stale-evidence invalidation, revision-bound review and a separate integration check. Recovery is scoped; never infer success from a dispatch.

## Documentation

[Quickstart](docs/quickstart.md) · [Installer](docs/install.md) · [V2 workflow](workflows/v2.md) · [Gate reference](docs/workflow.md) · [Read-only verification](docs/read-only-verification.md) · [Peer messaging](docs/peer-messaging.md)

## Status and scope

Main supports Pi/V2 only. The previous multi-harness/V1/V3 implementation is preserved on the `personal` branch. Existing non-Pi installations are not automatically removed.

Offline tests exercise installer behavior and Git verification. Live model behavior, provider costs, and performance comparisons are not established by these tests.

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
