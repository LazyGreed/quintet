# Install Quintet for Pi

## One-command install

```sh
curl -fsSL https://raw.githubusercontent.com/LazyGreed/quintet/main/install.sh | sh
```

Global installation is the default; the installer never prompts. For a project, preview, or local checkout:

```sh
curl -fsSL https://raw.githubusercontent.com/LazyGreed/quintet/main/install.sh | sh -s -- --scope project
curl -fsSL https://raw.githubusercontent.com/LazyGreed/quintet/main/install.sh | sh -s -- --dry-run
./install.sh
./install.sh --scope project --target /path/to/project
```

### Prerequisites

- Linux/macOS; network access; `sh`, `curl` and standard shell utilities.
- Missing Python 3, Bash, Git, curl or tar are installed through an available supported package manager (apt, dnf, pacman, apk, zypper or Homebrew). System package installs require root or passwordless sudo. The installer stops rather than asking for credentials.
- If Pi is missing, Quintet uses the [official Pi installer](https://docs.pi.dev/latest/quickstart) in a detached, noninteractive session. Existing compatible Pi installations are preserved; Pi >= 1.1.0 is required.
- If Node.js >= 22.19 and npm are unavailable, Quintet downloads Node.js 24.24.0 from nodejs.org, checks its SHA-256 against the release checksum, and installs it user-locally for Pi. Automatic binary provisioning supports Linux/glibc and macOS on x64/arm64; other platforms need compatible Node/npm beforehand.
- No login or provider credentials are requested. Authenticate in Pi separately. If your shell does not include the installed Pi directory, add it to PATH.

The installer accepts its own installation actions automatically. It does **not** grant trust to arbitrary project-local Pi settings. Dry-run does not install dependencies or write configuration.

| Flag | Purpose |
| --- | --- |
| `--scope global` | Install into Pi's agent directory. |
| `--scope project` | Install into one project's root and its `.pi/` directory. |
| `--target PATH` | Project target; defaults to the working directory. |
| `--dry-run` | Show planned writes and package checks without making changes. |
| `--no-web` | Omit worker web tool grants; keep both required packages registered. |
| `--with-web` | Include web tool grants (default). |

The legacy flags `--harness pi`, `--workflow v2`, and `--no-tui` remain accepted; no interactive installer remains. Other harnesses and workflows are unsupported on this branch.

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

Rerun the installer after pulling updates. It replaces the Quintet managed block, preserves surrounding user rules and existing project personality, and skips unchanged files. Changed files receive timestamped backups. On failure, prior Quintet files/settings are restored where possible; newly installed prerequisites, Pi, Node.js, and downloaded package caches may remain. Restart Pi after successful installation.

The optional operator profile is read from `${XDG_CONFIG_HOME:-$HOME/.config}/quintet/PROFILE.md` if present. It is conversational preference data, not executable authority. See [example](../PROFILE.example.md).

The Pi-only branch does not uninstall other harnesses or the old runtime from existing environments. Manage those separately using the preserved `personal` branch.
