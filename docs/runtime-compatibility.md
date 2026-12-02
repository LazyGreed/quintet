# Runtime compatibility, installer and migration

This page explains what the optional heterogeneous runtime (`quintet-rt`) needs,
what the installer writes and how to back out, for operators who route roles to
other harnesses. Native-only installs are unaffected by anything here.

> [!NOTE]
> **TL;DR**
>
> - The runtime needs Linux with `bwrap`. Python 3.8 or newer is the stated floor
>   but was not run on a real 3.8. macOS is unsupported.
> - The installer's runtime options are additive. They do nothing unless a role is
>   routed to another harness or you pass `--with-runtime`.
> - Gaps: Python 3.8, macOS, CI with `bwrap` and live `agy` are `NOT RUN` or `BLOCKED`.
>   See [Status and evidence](status.md#not-run-or-blocked). Labels are defined in
>   [Evidence labels](evidence-labels.md).

Operator commands are in the [runtime guide](../runtime/README.md). Sandbox detail
is in [Runtime security](runtime-security.md).

**Contents**

- [Requirements](#requirements)
  - [Harness versions](#harness-versions)
  - [Protocol evidence per harness](#protocol-evidence-per-harness)
- [Installer](#installer)
  - [Flags](#flags)
  - [What gets written](#what-gets-written)
  - [Migration, rollback, uninstall](#migration-rollback-uninstall)
  - [Instruction size limits](#instruction-size-limits)
- [Limits](#limits)
- [Related](#related)

## Requirements

| Item | Requirement | Status |
| --- | --- | --- |
| OS | Linux with `bwrap` (bubblewrap) in `PATH` and unprivileged user namespaces | Otherwise `doctor` reports `BLOCKED` (exit 3). macOS and other platforms are not supported. |
| Python | 3.8 or newer, stdlib only | Python 3.14.10 `observed`. A unit test parses every runtime source with `ast.parse(..., feature_version=(3, 8))`, which checks syntax only. The runtime was **not run on a real Python 3.8**. |
| git | Needed for write-role git binds. Felix needs a linked worktree (`.git` and `HEAD` regular files). | `git` is called with `GIT_*` variables removed. |
| Harness binaries | Only for the harnesses a role is bound to | See the next table. |

### Harness versions

| Harness | Transport | `MIN_VERSION` in adapter | Enforced? | Observed on host |
| --- | --- | --- | --- | --- |
| `claude` | `stream-json` | 2.1.259 | `doctor` only | 2.1.332 |
| `pi` | `--mode rpc` | none declared | No | 1.7.0 |
| `codex` | `app-server --listen stdio://` | 0.172.0 | `doctor` only | 0.172.0 |
| `agy` | `stream-json` | 1.5.20 | `doctor` only | 1.5.20 |

`MIN_VERSION` is checked in each adapter's `probe()`. `quintet-rt doctor` runs the
probes and reports `dispatch_ready: false` for a harness below its minimum.
`dispatch` does not probe. It calls the adapter's `validate_spec` and the sandbox,
and fails closed (exit 3, `BLOCKED`) when an adapter reports an error or cannot be
built. A binary below its minimum can therefore still be started by `dispatch`
if `doctor` was not run.

> [!TIP]
> Run `doctor` after you upgrade or downgrade a harness.

The native installer separately requires Pi 1.1.0 or newer when Pi is selected.
The runtime's own Pi minimum is not declared.

### Protocol evidence per harness

This comes from the adapter docstrings (`code-read`, not re-run here).

- **`claude`:** flags checked against `claude --help` 2.1.332. One fixture (an auth
  failure) was recorded from the real binary. The rest are hand-written from the
  documented message types.
- **`pi`:** flags checked against `pi --help` 1.7.0. Protocol shapes come from the
  installed docs, and the adapter fixtures are synthetic. A dated benchmark sample
  recorded live Pi sessions through the runtime. It is superseded, see
  [Status and evidence](status.md#superseded-benchmark-sample).
- **`codex`:** the handshake, `thread/start` and `thread/resume` were exchanged with
  the 0.172.0 binary without a model call. The notification stream of a real turn
  is covered by synthetic fixtures only. Whether Codex's own sandbox starts nested
  inside the runtime's `bwrap` is `unverified`.
- **`agy`:** from vendor documentation only, and **`unverified` against the binary**
  in a live turn. The live `agy` checks are `BLOCKED` because the available
  `GEMINI_API_KEY` is capped. See [Status and evidence](status.md#not-run-or-blocked).

## Installer

`install.sh` is unchanged for native-only choices. The runtime options below are
additive and have no effect unless a role is routed to another harness or
`--with-runtime` is passed. For the general install, see [Install](install.md).

### Flags

```text
./install.sh --harness pi|claude|antigravity|codex --scope global|project
             [--workflow v1|v2] [--target PROJECT_DIR] [--with-web|--no-web]
             [--dry-run] [--no-tui | --tui]
             [--coordinator H] [--felix H] [--vera H] [--iris H] [--nora H]
             [--model ROLE=MODEL] [--effort ROLE=LEVEL] [--account ROLE=DIR]
             [--with-runtime] [--routing-preview] [--uninstall-runtime]
```

| Value | Meaning |
| --- | --- |
| `H` | `pi`, `claude`, `codex` or `agy`. `antigravity` is accepted for `agy`. |
| `ROLE` | `coordinator`, `felix`, `vera`, `iris` or `nora`. |
| `LEVEL` | `low`, `medium`, `high`, `xhigh` or `max`. |
| `DIR` | An absolute path. The installer never reads or writes it. |

Rules for the flags:

- `--harness` takes a comma-separated list (`--harness pi,claude`). A repeated flag
  replaces the earlier value.
- `--coordinator` names the main harness and must be in that list. With a single
  harness it defaults to it. With several it is required. Without a role option, a
  role uses the coordinator's harness. For example, `--harness antigravity
  --harness pi --coordinator agy` fails with "The coordinator harness agy is not
  among the installed harnesses (pi)", because the second `--harness` replaced the
  first (`observed`).
- The routed harnesses (`--felix pi`) do not have to be installed through
  `--harness`. They are only bound in `runtime.json`.
- `--routing-preview` prints the resolved routing and exits.
- `--uninstall-runtime` removes what the installer added for this scope. It exits 2
  when combined with `--with-runtime`, `--routing-preview` or any routing option
  (harness, model, effort, account).
- `--tui` cannot be combined with `--uninstall-runtime` or `--routing-preview`
  (exit 2, "use --no-tui"). The interface cannot carry them.
- Free-form values (harness, model, effort, account) are rejected with exit 2 when
  they contain control characters (newline, tab, DEL), exceed a length cap, or, for
  `--account`, are not absolute. The caps are harness 32, model 128, effort 32 and
  account 4096 characters. The runtime paths (`HOME`, `XDG_DATA_HOME`,
  `XDG_CONFIG_HOME` and the project path) are rejected for control characters only
  when the runtime is being installed.
- Flags win over these environment seeds: `QUINTET_COORDINATOR`, `QUINTET_FELIX`,
  `QUINTET_VERA`, `QUINTET_IRIS`, `QUINTET_NORA`, `QUINTET_<ROLE>_MODEL`,
  `QUINTET_<ROLE>_EFFORT`, `QUINTET_<ROLE>_ACCOUNT` and `QUINTET_WITH_RUNTIME=1`.
- The interactive TUI has a routing screen (`r`) that cycles each role through
  inherit, `pi`, `claude`, `codex` and `agy`. Its harness checkboxes have no Codex
  entry yet. See [Runtime limitations](runtime-limitations.md#p3).

### What gets written

A role routes through the runtime when its harness differs from the coordinator's,
or it has a model, effort or account. Only then, or with `--with-runtime`, the
installer does these steps:

1. It writes `runtime.json`. Global scope uses `${XDG_CONFIG_HOME:-~/.config}/quintet/`.
   Project scope uses `PROJECT/.quintet/`.
2. It copies the runtime code and the agent profiles to
   `${XDG_DATA_HOME:-~/.local/share}/quintet/runtime` and `.../agents`, for both
   scopes. The launcher is `runtime/quintet-rt`.
3. It adds a short `## Runtime` routing section to the coordinator's instruction
   file. With workflow `v2`, it also replaces the full workflow body in that file
   with the shorter routed workflow block, which keeps the `## Workflow v2`
   heading. Without a routed role or `--with-runtime`, neither change is made.
4. It runs `quintet-rt doctor` (read-only, no model calls).

A project-scope install writes nothing runtime-related under `PROJECT/` except
`.quintet/runtime.json`, so a write-role worker cannot change code the coordinator
later runs. The runtime paths come from `XDG_DATA_HOME` or `HOME` (absolute, else
exit 2). All-native choices without `--with-runtime` write nothing runtime-related
and never read `HOME` or the XDG variables for the runtime, so a missing or relative
`HOME` does not break them. A native-only Antigravity install wrote no
`.quintet*` files and no `runtime.json` (`observed`, see
[Status and evidence](status.md#installer-run)).

An existing `runtime.json` is kept unchanged ("KEEP ... existing runtime.json
unchanged") when the run gives no routing option at all, for example a plain
`--with-runtime` rerun. Any `--coordinator`, role, model, effort or account option
rewrites it.

A project `runtime.json` cannot serve Felix when his working directory is the
project or a parent: `quintet-rt` refuses a write role whose working directory
contains a config path. The installer prints a `RUNTIME WARN` for a project-scope
install that routes a write role. Use a global install or a worktree outside the
project.

The installer keeps bookkeeping files in `${XDG_DATA_HOME:-~/.local/share}/quintet/`.

| File | Contents |
| --- | --- |
| `.quintet-runtime-manifest` | Copied files with SHA-256 |
| `.quintet-runtime-scope.<scope>` | One per install scope: `global`, or `p-` plus 16 hex characters of the SHA-256 of the project's realpath. It holds the `runtime.json` path, its SHA-256 and the backup name. |
| `.quintet-runtime-blocked` | Written after a blocked doctor |

A dated run of the installer with a routed role is in
[Status and evidence](status.md#installer-run). The installer stops with "The
runtime is missing from .../runtime" if the checkout has no `runtime/` directory.

### Migration, rollback, uninstall

- **Existing `runtime.json`.** A file the installer did not write ("foreign") is
  backed up beside itself as `runtime.json.quintet-backup-<stamp>-<pid>` before
  replacement. The backup name is recorded in the scope record. A file the installer
  wrote and that is unchanged ("ours") is replaced without a new backup. A file the
  installer wrote that was changed since ("edited") is backed up too. The original
  backup stays the restore point, and the run prints `BACKUP existing runtime.json
  -> ...`. When such a file is kept (no routing option given), the record is left
  alone so the edit is not adopted as the installer's output.
- **Failed install.** The installer rolls back the files written during that run
  (created files removed, replaced files restored). If rollback cannot restore a
  file, it says so.
- **Blocked doctor** (no `bwrap`, probe failure). The config is kept,
  `.quintet-runtime-blocked` is written, and the installer exits 3. Fix the sandbox
  and rerun the install, or uninstall.
- **Uninstall.** `./install.sh --uninstall-runtime [--scope ...] [--target ...]`
  removes only what this scope added.
  - Files whose SHA-256 differs from the manifest are kept and reported
    (`KEEP ... modified since install`). Symlinks are kept.
  - `runtime.json` is restored from its backup when it is still the file the
    installer wrote. A scope whose backup is missing or not beside it has the file
    removed instead of restored.
  - Shared runtime code is removed only with the last scope that uses it.
  - The uninstall refuses (exit 1) a symlink at the runtime root or config path, or
    a symlinked directory in the install tree that resolves outside the root.
  - `--dry-run` prints the plan.
  - Rerun the plain install to refresh the coordinator's instructions without the
    runtime section.
- **Earlier project installs** from an intermediate installer build placed runtime
  code inside the project. The later layout does not migrate them, and you can
  delete them by hand. Only trees built from that build are affected
  ([limitation 24](runtime-limitations.md#p3)).
- **Native-only users** need no migration.

### Instruction size limits

The runtime routing section adds text to the coordinator's rules file, and two
harnesses have hard limits. With workflow `v2`, a routed install also swaps the full
workflow body for the shorter routed block, so the file can shrink overall.

| Harness | Limit | Check |
| --- | --- | --- |
| Antigravity | 24,000 bytes for `rules/AGENTS.md` (`agy_rule_max_bytes`) | The installer refuses a larger file. The coordinator's routing section counts toward it. |
| Codex | 32,768 bytes for `AGENTS.md` (`codex_agents_max_bytes`) | The installer checks the default budget. |

> [!NOTE]
> The margin depends on configuration. In a sample dated 2026-12-02, a native-only
> Antigravity install had 5,684 bytes of margin and a routed install
> (`--coordinator agy --felix pi --vera codex`) had 10,639. See
> [Status and evidence](status.md#antigravity-rules-file-size).

The routing section length depends on your choices and on the launcher path (shown
with `~` only under `HOME`). The base text depends on the workflow. Another
configuration, a longer data path or a longer personality can therefore exceed the
limit. The installer then refuses ("Cannot publish ...: N bytes exceeds 24000") and
suggests a shorter personality or `XDG_DATA_HOME` path. It does not truncate.

## Limits

- Python 3.8, macOS and CI with a real `bwrap` are `NOT RUN` or `BLOCKED`. Live
  `agy` is `BLOCKED`. See [Status and evidence](status.md#not-run-or-blocked).
- `MIN_VERSION` is enforced by `doctor` only
  ([limitation 9](runtime-limitations.md#p2)).
- Byte-for-byte compatibility of native-only Pi installs with the pre-runtime
  installer is `NOT RUN`.

## Related

- [Install](install.md)
- [Runtime testing and benchmarks](runtime-testing-and-benchmarks.md)
- [Runtime limitations](runtime-limitations.md)
- [Evidence labels](evidence-labels.md)
