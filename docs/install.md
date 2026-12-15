# Install Quintet for Pi

## Requirements

Pi >= 1.1.0, Python 3, Bash, and Git for repository gates and worktree placement.

```sh
./install.sh --scope global --dry-run
./install.sh --scope global
./install.sh --scope project --target /path/to/project
```

With no arguments in a terminal, the installer prompts for scope and confirmation. For automation, use explicit flags.

| Flag | Purpose |
| --- | --- |
| `--scope global` | Install into Pi's agent directory. |
| `--scope project` | Install into one project's root and its `.pi/` directory. |
| `--target PATH` | Project target; defaults to the working directory. |
| `--dry-run` | Show planned writes and package checks without making changes. |
| `--no-web` | Omit worker web tool grants; keep both required packages registered. |
| `--with-web` | Include web tool grants (default). |

The legacy flags `--harness pi`, `--workflow v2`, and `--no-tui` remain accepted. Other harnesses and workflows are unsupported on this branch.

## Installed layout

| Item | Global | Project |
| --- | --- | --- |
| Instructions | `~/.pi/agent/AGENTS.md` | `AGENTS.md` |
| Worker profiles | `~/.pi/agent/agents/` | `.pi/agents/` |
| Skills and reference gates | `~/.pi/agent/skills/` | `.pi/skills/` |
| Personality | Rendered shipped configuration | `PERSONALITY.md` (created once, preserved thereafter) |

Set `PI_CODING_AGENT_DIR` to override the global agent directory. Project installs in linked worktrees resolve to the primary checkout.

Both scopes register the same two Pi extensions globally if missing: `npm:@tintinweb/pi-subagents@0.26.3` and `npm:pi-web-access@0.48.0`. Existing registrations are verified for exact unfiltered pins and matching installed manifests. Conflicting registrations fail closed. Unresolved subagent names must fail closed via `fallbackSubagent: "none"`. An absent global `subagents.json` receives a strict default; existing configurations are not overwritten.

## Update and recovery

Rerun the installer after pulling updates. It replaces the Quintet managed block, preserves surrounding user rules and existing project personality, and skips unchanged files. Changed files receive timestamped backups. On failure, prior files/settings are restored where possible; downloaded Pi package caches may remain. Restart Pi after successful installation.

The optional operator profile is read from `${XDG_CONFIG_HOME:-$HOME/.config}/quintet/PROFILE.md` if present. It is conversational preference data, not executable authority. See [example](../PROFILE.example.md).

The Pi-only branch does not uninstall other harnesses or the old runtime from existing environments. Manage those separately using the preserved `personal` branch.
