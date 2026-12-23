# Install Quintet

This page explains how to install Quintet for each supported harness and which
files the installer writes. It is for people setting up Quintet, or changing an
existing installation.

> [!NOTE]
> **TL;DR**
>
> - Run `./install.sh` for the interactive installer, or pass flags for scripts.
>   `v2` is the default workflow.
> - Pi needs Pi 1.1.0 or later, Python 3 and two pinned packages. The other
>   harnesses need no extra packages.
> - Restart the harness session after every install to load the new rules.

> [!TIP]
> The shortest path is in the [quickstart](quickstart.md). Terms are defined in the
> [glossary](glossary.md).

**Contents**

- [Install](#install)
  - [Options](#options)
  - [Where instructions are written](#where-instructions-are-written)
  - [Switch workflows](#switch-workflows)
  - [Safety behavior](#safety-behavior)
- [Pi](#pi)
- [Claude Code](#claude-code)
- [Antigravity CLI](#antigravity-cli)
- [Codex](#codex)
- [Coordinator name and style](#coordinator-name-and-style)
- [Limits](#limits)
- [Related](#related)

## Install

```sh
git clone https://github.com/LazyGreed/quintet.git
cd quintet
./install.sh
```

In a terminal, use the arrow keys and Enter or Space to select the harness,
scope and workflow. Installer revision `2826937` includes Codex alongside Pi,
Claude Code and Antigravity CLI. Review the choices before the installer writes.

For scripts, pass flags (`--workflow v1|v2|v4`). Omitting `--workflow` selects `v2`.

```sh
./install.sh --harness pi --scope global --workflow v1
./install.sh --harness claude --scope global --workflow v2
./install.sh --harness antigravity --scope project --target /path/to/project
./install.sh --harness codex --scope global
```

### Options

| Option | Purpose |
| --- | --- |
| `--harness pi,claude,antigravity,codex` | Install any comma-separated subset. |
| `--scope global` | Apply across projects. |
| `--scope project --target PATH` | Apply to one project. `--target` defaults to `.`. Git subdirectories and linked checkouts resolve to the primary checkout. |
| `--workflow v1`, `v2`, or `v4` | Select the workflow (`--workflow v1\|v2\|v4`). Default `v2`. `v4` (experimental) installs [Workflow v4](../workflows/v4.md) with the Colored Workflow Net execution kernel (`v4-net.py`, `v4-ledger.py`, `v4-driver.py`; [ADR 0010](adr/0010-colored-workflow-net-orchestration.md)). |
| `--with-web` / `--no-web` | Add (default) or omit web tool grants in worker profiles. |
| `--dry-run` | Print the planned writes without writing files. |
| `--refresh-personality` | Update the personality in existing coordinator instructions. |
| `--migrate-personality` | Refresh project instructions and adopt the shipped personality, backing up the project override. |
| `--tui` / `--no-tui` | Force or skip the terminal installer. |

Options for running roles on another harness are in
[Runtime compatibility and installer](runtime-compatibility.md#installer).
When `--scope project` sets `--account`, the identical absolute path must
already be listed in the global `${XDG_CONFIG_HOME:-~/.config}/quintet/runtime.json`
(`accounts` allow-list or a role binding).

### Where instructions are written

For each harness, the project instructions take precedence over the global ones
when both are loaded.

| Harness | Project instructions | Global instructions |
| --- | --- | --- |
| Pi | `PROJECT/AGENTS.md` | `~/.pi/agent/AGENTS.md` |
| Claude Code | `PROJECT/CLAUDE.md` | `~/.claude/CLAUDE.md` |
| Antigravity CLI | `PROJECT/.agents/rules/AGENTS.md` | `rules/AGENTS.md` inside `~/.gemini/config/plugins/quintet` |
| Codex | `PROJECT/AGENTS.md` | `${CODEX_HOME:-~/.codex}/AGENTS.md` |

Pi honors `$PI_CODING_AGENT_DIR/AGENTS.md` when that variable is set.

### Switch workflows

Run the current installer again with the same harness and scope and the other
`--workflow`. The installer replaces its managed block and keeps any text
outside it.

> [!IMPORTANT]
> Restart the harness session afterward.

### Safety behavior

- The installer backs up files it replaces and keeps model and provider settings.
- `--no-web` omits the web tool grants from worker profiles. It does not remove
  the Pi package prerequisites.
- A failed Pi install restores the package registration file. Package-manager
  cache entries can remain.

## Pi

**Requirements.** Pi 1.1.0 or later and Python 3. The installer also checks two
unpinned packages:

| Package | Requirement |
| --- | --- |
| `npm:@tintinweb/pi-subagents` | Declares Pi peers at 1.1.0 or later. |
| `npm:pi-web-access` | Requires Node.js 22.19.0 or later. |

Quintet tested with `@tintinweb/pi-subagents` 0.26.3, `pi-web-access` 0.48.0,
Pi 1.6.1, and Node.js 26.13.1.

**What the installer does.** It checks the exact unpinned registrations and the
installed manifests. It registers missing packages globally, including for
project installs, and reports conflicts before it changes settings. If it
reports a pinned, legacy, filtered, duplicate or mismatched registration,
resolve that in Pi and retry.

**Subagent fallback.** Quintet creates `subagents.json` in
`${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}` if it is absent. Existing files keep
their contents. Pi must resolve `fallbackSubagent` to `none`, so unresolved worker
names fail. For a project install, `.pi/subagents.json` can override that
setting. If the installer reports an unsafe fallback, set
`"fallbackSubagent": "none"` in the file it names and retry.

## Claude Code

A global install writes `~/.claude/CLAUDE.md`, the four worker profiles in
`~/.claude/agents/` and the skills in `~/.claude/skills/`. A project install
writes `PROJECT/CLAUDE.md` and the same worker profiles and skills under
`PROJECT/.claude`.

## Antigravity CLI

All workflows install the global `quintet` plugin at
`~/.gemini/config/plugins/quintet`. A project install uses `PROJECT/.agents`.
The coordinator loads through `rules/AGENTS.md`.

Rule backups are kept outside rule discovery:

| Scope | Backup location |
| --- | --- |
| Global | `~/.gemini/config/quintet-rule-backups` |
| Project | `PROJECT/.quintet-rule-backups` |

If the installer reports `KEEP RULE`, inspect the path it names and move that
backup out of rule discovery before you retry. Use `--dry-run` to see the planned
moves.

## Codex

| Scope | Writes |
| --- | --- |
| Project | `PROJECT/AGENTS.md` (the same file as Pi), `PROJECT/.codex/agents/*.toml`, skills under `PROJECT/.agents/skills` |
| Global | `AGENTS.md`, `agents/*.toml` and `skills/` under `${CODEX_HOME:-~/.codex}` |

Codex keeps using its existing `config.toml`, including its web settings and
project trust. Trust the project in Codex so it loads the project-local agents.
`--no-web` controls only the web grants Quintet adds for Pi, Claude Code and
Antigravity CLI.

## Coordinator name and style

Denia is the shipped coordinator. The first line of `PERSONALITY.md` must be
`Name: Your Name`. Global installs read that file from the Quintet checkout. A
full project install creates `PROJECT/PERSONALITY.md` when absent. The project
file takes precedence when present.

After editing a personality, run a refresh using the harness and scope of the
existing install. For a global Antigravity install, the same refresh updates the
plugin's display name.

```sh
./install.sh --harness antigravity --scope global --refresh-personality
./install.sh --harness pi,claude --scope project --target /path/to/project --refresh-personality
```

Refresh requires Python 3 and existing Quintet-managed coordinator instructions.
It keeps the installed workflow, runtime routing, text outside the managed
block, worker profiles, and settings. Rerun a full install to change the workflow
or runtime routing. Restart the harness session to load the refreshed instructions.

Use `--migrate-personality` in project scope to copy the shipped personality
byte for byte to `PROJECT/PERSONALITY.md` and refresh the selected harnesses.
The installer saves any differing override alongside it as
`PERSONALITY.md.quintet-backup-<timestamp>-<pid>` and reports that path. Add
`--dry-run` to see the planned writes and the rendered coordinator sizes.

Optional private profile: copy `PROFILE.example.md` from the Quintet checkout to
`${XDG_CONFIG_HOME:-$HOME/.config}/quintet/PROFILE.md` and edit it outside the
repository. The installer does not create, read, or copy that file. A missing
file does not fail install. Delete the file to stop using it. The coordinator
contract tells the main session to read it once at session start when the file
is readable. Profile text is conversational preference only. It cannot authorize
push, merge, deploy, or any other gated action. Do not commit a filled-in profile.

## Limits

Refresh prints the rendered size of each selected harness's coordinator file.
In a project, Pi and Codex report the same size for their shared `AGENTS.md`.
The installer measures the entire file, including user text and any Antigravity
legacy rules carried forward. A file that exceeds an installer limit causes the
operation to fail without publishing a partial refresh.

- Antigravity limits each rule file to 24,000 bytes after resolving includes and
  applies a 20,000-token aggregate rules budget. The installer checks the rendered
  file in isolation. [Antigravity rules](https://antigravity.google/docs/rules/)
- The installer applies Codex's default 32,768-byte budget to its rendered
  `AGENTS.md`. Codex applies `project_doc_max_bytes` cumulatively to the files it
  discovers and lets users configure that budget. [Codex AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md.md)
- Claude Code recommends keeping `CLAUDE.md` under about 200 lines. Its
  25 KB auto-memory limit applies to `MEMORY.md`. [Claude Code memory](https://code.claude.com/docs/en/memory)
- Pi loads `AGENTS.md` without a documented per-file cap. The installer reports
  the size for Pi and Claude Code without enforcing a ceiling for either.

Includes, other files discovered by the harness, and aggregate token use can
consume additional budget beyond these isolated measurements.

## Related

- [Quickstart](quickstart.md)
- [Runtime compatibility and installer](runtime-compatibility.md)
- [Workflow](workflow.md)
- [Glossary](glossary.md)
