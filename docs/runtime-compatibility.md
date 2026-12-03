# Runtime compatibility, installer and migration

This page explains what the optional heterogeneous runtime (`quintet-rt`) needs,
what the installer writes and how to back out, for operators who route roles to
other harnesses. Native-only installs are unaffected by anything here.

> [!NOTE]
> **TL;DR**
>
> - The runtime launches trusted host processes with Python and Git. The available
>   observations are from Linux. Native Python 3.8 and macOS checks are `NOT RUN`.
> - Install it with a routed role or `--with-runtime`. See [Status and evidence](status.md)
>   for dated installer, adapter and benchmark evidence.

See the [runtime guide](../runtime/README.md) for commands and
[Runtime security](runtime-security.md) for host access and harness controls.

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
| OS | Unix-like host with local process groups, file locks and Unix sockets | Linux observations require readable procfs for launch and cancellation, plus pidfd process-group signaling for automatic orphan recovery. A non-Linux POSIX launch and cancellation path was simulated on Linux with `ps` identity. Native macOS is `NOT RUN`. |
| Python | 3.8 or newer, stdlib only | Python 3.14.10 `observed`. A unit test parses every runtime source with `ast.parse(..., feature_version=(3, 8))`, which checks syntax only. The runtime was **not run on a real Python 3.8**. |
| Git | Needed for Felix and V3 task orchestration. Felix needs a linked worktree (`.git` and `HEAD` regular files). | The runtime's Git directory lookup removes `GIT_*` variables for that call. |
| Harness binaries | Only for the harnesses a role is bound to | See the next table. |

### Harness versions

| Harness | Transport | `MIN_VERSION` in adapter | Observed on host |
| --- | --- | --- | --- |
| `claude` | `stream-json` | 2.1.259 | 2.1.332 |
| `pi` | `--mode rpc` | none declared | 1.7.0 |
| `codex` | `app-server --listen stdio://` | 0.172.0 | 0.172.0 |
| `agy` | `stream-json` | 1.5.20 | 1.5.20 |

`MIN_VERSION` is checked in each adapter's `probe()`. `quintet-rt doctor` runs the
probes and reports `dispatch_ready: false` for a harness below its minimum.
Dispatch validates the run spec and probes the routed adapter for executable
and version readiness. `doctor` reports passive auth hints. A successful report
leaves a bound account's provider access, quota and billing unverified.

> [!TIP]
> Run `doctor` after you upgrade or downgrade a harness.

The native installer separately requires Pi 1.1.0 or newer when Pi is selected.
The runtime's own Pi minimum is not declared.

### Protocol evidence per harness

These are dated protocol observations from adapter notes and offline fixtures.
Direct continuation for all four adapters is implemented and exercised offline.
See the [continuation flags](../runtime/README.md#direct-session-continuation).

- **`claude`:** flags checked against `claude --help` 2.1.332. One fixture (an auth
  failure) was recorded from the real binary. The rest are hand-written from the
  documented message types.
- **`pi`:** flags checked against `pi --help` 1.7.0. Protocol shapes come from the
  installed docs, and the adapter fixtures are synthetic. A dated benchmark sample
  recorded live Pi sessions through the runtime. It is superseded, see
  [Status and evidence](status.md#superseded-benchmark-sample).
- **`codex`:** an earlier handshake, `thread/start` and `thread/resume` exchanged
  messages with 0.172.0 without a model call. Current policy and turn handling use
  offline fixtures. Live enforcement remains unverified.
- **`agy`:** message shapes follow vendor documentation and offline fixtures. The
  earlier live checks were `BLOCKED` by a capped `GEMINI_API_KEY`. Live host login
  and continuation remain unverified. See [Status and evidence](status.md#not-run-or-blocked).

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
- The installer TUI includes Codex as an install target.
  The routing screen (`r`) cycles through inherit, `pi`, `claude`, `codex` and `agy`.

### What gets written

Select a different role harness or set a model, effort or account in the installer
to enable routing. `--with-runtime` also installs the runtime. You can set binding
permissions in `runtime.json` after installation. The installer does these steps:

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

New project-scope installs put only `.quintet/runtime.json` under `PROJECT/` for
runtime setup. Keeping the launcher in the user data directory reduces accidental
edits in the project. A trusted worker can still have host write access. The runtime
paths come from `XDG_DATA_HOME` or `HOME` (absolute, else exit 2). All-native choices without `--with-runtime` write nothing runtime-related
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
install that routes a write role. Give Felix a separate linked checkout under the
project's `.wt`.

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
- **Blocked doctor.** If `doctor` reports a config error, produces no usable
  report, or exits unexpectedly, the installer keeps the config, writes
  `.quintet-runtime-blocked`, and exits 3. If only dispatch readiness checks
  fail, the installer reports `dispatch_ready=False` and succeeds so you can
  provision workers later. Run `quintet-rt doctor --strict` to check readiness.
  It exits 3 when a configured runtime worker's adapter or binary is missing
  or unsupported.
- **Installer path handling.** The installer trims trailing slashes before
  path checks, reports unreadable runtime configs, and uses a file descriptor
  for owner-mode changes without following a swapped symlink.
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
- **Earlier project installs** from an intermediate build placed runtime code
  inside the project. Older project-local copies can remain after reinstall.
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

- Native macOS and live trusted-host sessions are `NOT RUN`.
  See [Status and evidence](status.md#not-run-or-blocked).
- Linux process identity comes from procfs. Non-Linux POSIX identity uses `ps`
  `stat` and `lstart` fields. The runtime does not switch token formats when
  Linux procfs is missing or malformed.
- Automatic orphan cleanup is Linux-only and requires a kernel with
  `PIDFD_SIGNAL_PROCESS_GROUP` (6.9 or newer) and Python support for pidfds and
  poll. Older Linux kernels, missing pidfd support and non-Linux hosts keep the
  ownership claim until the operator confirms the group has stopped.
- Byte-for-byte compatibility of native-only Pi installs with the pre-runtime
  installer is `NOT RUN`.

## Related

- [Install](install.md)
- [Runtime testing and benchmarks](runtime-testing-and-benchmarks.md)
- [Runtime limitations](runtime-limitations.md)
- [Evidence labels](evidence-labels.md)
