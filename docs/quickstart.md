# Quickstart

This page walks a new user from a fresh checkout to a first Quintet task in
about five minutes, using native subagents only. No runtime, sandbox or extra
service is involved.

> [!NOTE]
> **TL;DR**
>
> - Preview with `--dry-run`, install, restart your harness, then ask for a task.
> - The coordinator delegates and ends with a `DONE`, `PARTIAL` or `BLOCKED` report.
> - Every role stays a native subagent unless you opt into the
>   [runtime](../runtime/README.md).

## 1. Preview the install

The example uses Claude Code at global scope. Other harnesses and scopes are in
[Install Quintet](install.md).

```sh
git clone https://github.com/LazyGreed/quintet.git
cd quintet
./install.sh --harness claude --scope global --workflow v2 --no-tui --dry-run
```

Expected output (observed): one `WORKFLOW` line, then one `WRITE <path>` line for
each file the installer would write, then the web and model notes and `DONE`.
No file is written.

```text
WORKFLOW v2
WRITE /home/you/.claude/CLAUDE.md
WRITE /home/you/.claude/agents/nora.md
...
WEB: added worker tool grants for Nora/Felix/Vera. Runtime access depends on the harness and provider configuration.
MODELS: choose per-agent model/effort; model and provider settings unchanged.
DONE
```

## 2. Install

```sh
./install.sh --harness claude --scope global --workflow v2 --no-tui
```

The output has the same shape. Afterward, `~/.claude/` holds `CLAUDE.md`, the
worker profiles `nora.md`, `felix.md`, `vera.md` and `iris.md` under `agents/`,
and the skills under `skills/` (observed).

> [!IMPORTANT]
> Restart your Claude Code session so it loads the new rules.

## 3. Run a first task

In a Git repository, start the harness and describe a small task with a check
that can be run. For example:

```text
Add a --verbose flag to the CLI and test it. Acceptance: the new test passes.
```

What to expect (`code-read`, from the coordinator contract in
[AGENTS.md](../AGENTS.md); not run live):

1. Denia, the default coordinator, states the outcome and one observable
   acceptance condition.
2. Felix implements inside the paths he owns and runs a focused check.
   Nora researches a missing fact first only if one is needed.
3. For consequential changes, Vera reviews the actual diff independently. Iris
   checks user-facing acceptance when it is practical.
4. The final message starts with `DONE`, `PARTIAL` or `BLOCKED` and lists the
   checks observed. A check that was not run is marked `NOT RUN`.

> [!NOTE]
> The coordinator does not merge, push or deploy without your explicit approval.

## 4. Optional: preview routing to another harness

Role routing is off by default. `--routing-preview` prints which roles would use
the runtime. It writes no files (observed). The `ROUTING` lines below were
observed with `claude`, `pi` and `codex` replaced by stub executables, and no
model was called.

```sh
./install.sh --harness claude --scope global --coordinator claude \
  --felix pi --vera codex --no-tui --routing-preview
```

```text
COORDINATOR harness=claude route=host
ROUTING felix harness=pi route=runtime access=write note=quintet-rt sandbox: ...
ROUTING vera harness=codex route=runtime access=read-only note=quintet-rt sandbox: ...
ROUTING iris harness=claude route=native access=read-only note=native subagent; ...
ROUTING nora harness=claude route=native access=read-only note=native subagent; ...
RUNTIME runtime.json: /home/you/.config/quintet/runtime.json
```

After a real routed install, `quintet-rt doctor` checks the sandbox and adapters
without calling a model. On the development host with stub harness binaries it
printed `sandbox: ok`, one `adapter` line per harness, one line per role and
`dispatch_ready: True` (observed).

> [!WARNING]
> The runtime needs Linux and `bwrap`. Read
> [Runtime limitations](runtime-limitations.md) before you use it.

## Limits

- Step 3 is described from the contract. No live harness run of this exact task
  was made for this page. See [Status and evidence](status.md).
- Steps 1 and 2 were observed on Linux with a scratch `HOME`.

## Related

- [Install Quintet](install.md)
- [Choose a workflow](workflow.md)
- [Glossary](glossary.md)
- [Documentation index](README.md)
