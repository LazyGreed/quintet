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

For scripts, pass flags. Omitting `--workflow` selects `v2`.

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
| `--workflow v1` or `--workflow v2` | Select the workflow. Default `v2`. |
| `--with-web` / `--no-web` | Add (default) or omit web tool grants in worker profiles. |
| `--dry-run` | Print the planned writes without writing files. |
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
pinned packages:

| Package | Requirement |
| --- | --- |
| `npm:@tintinweb/pi-subagents@0.26.3` | Declares Pi peers at 1.1.0 or later. |
| `npm:pi-web-access@0.48.0` | Requires Node.js 22.19.0 or later. |

Quintet tested these pins with Pi 1.6.1 and Node.js 26.13.1.

**What the installer does.** It checks the exact registrations and the installed
manifests. It registers missing pins globally, including for project installs,
and reports conflicts before it changes settings. If it reports a legacy,
filtered, duplicate or mismatched registration, resolve that in Pi and retry.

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

Both workflows install the global `quintet` plugin at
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

Denia is the default coordinator. One `PERSONALITY.md` supplies the name and the
default voice. The project file wins over the file in the Quintet checkout. The
installer does not combine them.

- Global: edit `PERSONALITY.md` beside `AGENTS.md` in the Quintet checkout. Rerun
  `./install.sh` to refresh coordinator instructions, including the global
  Antigravity display name.
- Project: a new project install copies the shipped default to
  `PROJECT/PERSONALITY.md` once. An existing project file is kept. The installer
  does not overwrite, merge, or replace it with a newer default.
- The first line must be `Name: Your Name`.
- Reinstall and workflow changes rewrite coordinator instructions from the
  selected file. They do not migrate an existing project `PERSONALITY.md`. To
  adopt the shipped text, replace or merge that file yourself, then rerun the
  installer.
- Nora, Felix, Vera, and Iris keep their own profiles.

Optional private profile: copy `PROFILE.example.md` from the Quintet checkout to
`${XDG_CONFIG_HOME:-$HOME/.config}/quintet/PROFILE.md` and edit it outside the
repository. The installer does not create, read, or copy that file. A missing
file does not fail install. Delete the file to stop using it. The coordinator
contract tells the main session to read it once at session start when the file
is readable. Profile text is conversational preference only. It cannot authorize
push, merge, deploy, or any other gated action. Do not commit a filled-in profile.

## Limits

- The installer refuses Antigravity rules over 24,000 bytes. It applies the
  32,768-byte default Codex budget to `AGENTS.md`. Both checks include existing
  user instructions and any Antigravity legacy rules carried over. A long custom
  personality can exceed these limits. See
  [Instruction size limits](runtime-compatibility.md#instruction-size-limits).

## Related

- [Quickstart](quickstart.md)
- [Runtime compatibility and installer](runtime-compatibility.md)
- [Workflow](workflow.md)
- [Glossary](glossary.md)
