# Quintet

**Pi-native coding team. V2 only.**

Quintet adds four specialized subagents to Pi's coordinator. It uses native extensions, Git worktrees, dependency-aware scheduling and revision-bound verification.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/LazyGreed/quintet/main/install.sh | sh
```

Unattended Linux/macOS installation. Installs missing Pi, Node.js, all five extensions, agents, skills and V2 instructions. Rerun to update. Restart Pi afterward.

Project installation:

```sh
curl -fsSL https://raw.githubusercontent.com/LazyGreed/quintet/main/install.sh | sh -s -- --scope project
```

From a checkout, run `./install.sh`.

| Option | Purpose |
| --- | --- |
| `--scope global\|project` | Global by default; project scope writes to the project root and `.pi/`. |
| `--target PATH` | Project location; defaults to the current directory. |
| `--dry-run` | Preview without configuration or dependency installation. |
| `--no-web` | Disable worker web grants, retaining all five extensions. |

Global installation honors `PI_CODING_AGENT_DIR` (default `~/.pi/agent`). Existing user instructions, unrelated settings, packages, and MCP servers are preserved. Quintet applies the managed defaults; conflicting package registrations or unsafe configuration fail closed.

## Defaults

The installer registers these unpinned npm packages and uses the three configuration templates below.

| Extension | Purpose |
| --- | --- |
| `@tintinweb/pi-subagents` | Native delegation |
| `pi-web-access` | Web research |
| `pi-blackhole` | Project memory |
| `@narumitw/pi-lsp` | Language server tools |
| `@monotykamary/pi-tps` | Token throughput metrics |

- [settings.json](config/settings.json): codemode enabled, thinking blocks hidden, quiet startup.
- [subagents.json](config/subagents.json): grouped joins, depth 1, no fallback agent.
- [mcp.json](config/mcp.json): Chrome DevTools MCP enabled with codemode exposure and a 120-second timeout. Pi starts it via `npx -y chrome-devtools-mcp`; Chrome/Chromium is required for browser actions.

Previously managed Quintet package pins migrate to unpinned registrations. Arbitrary third-party pins and project-local overrides are not silently replaced.

## Team

| Role | Responsibility |
| --- | --- |
| Coordinator | Scope, delegation, evidence, decisions |
| Nora | Research and root-cause analysis |
| Felix | Implementation and focused checks |
| Vera | Independent diff and evidence review |
| Iris | Acceptance and smoke verification |

## Workflow

Routine tasks: delegate → implement → verify → report. Parallel work: assign exclusive ownership → execute dependency-ready streams in worktrees → independently review → integrate and verify the combined result.

- [Coordinator instructions](AGENTS.md)
- [V2 workflow](skills/verification/references/v2.md)
- [Gate and recovery reference](skills/verification/references/workflow.md)

## Requirements and limits

Pi >= 1.1.0 with native MCP support; tested with Pi 1.10.0. Automatic Node provisioning uses Node.js 24.24.0 on Linux/glibc and macOS x64/arm64. Installing missing system packages requires sufficient permissions. Provider authentication is separate.

Updates replace Quintet's managed instruction block, preserve surrounding rules and existing user-owned files, and back up modified configuration. Previously installed optional files are not automatically deleted.

The multi-harness implementation remains on [personal](https://github.com/LazyGreed/quintet/tree/personal). Tests cover installer and Git gates; live model behavior is not guaranteed.

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
