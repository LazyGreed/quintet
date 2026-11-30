# Runtime compatibility, installer and migration

What the optional heterogeneous runtime (`quintet-rt`) needs, what the installer
writes, and how to back out. Native-only installs are unaffected by anything
here. Operator commands are in [runtime/README.md](../runtime/README.md);
sandbox details in [runtime-security.md](runtime-security.md).

Evidence labels: **observed** means a command was run on 2026-11-29 or 2026-11-30
on the development host (Linux, Python 3.14.10) in a scratch copy or scratch
`HOME`. **Code** means read from source only. **Unverified** means neither. The
reviewed refs are s1 `4149f06` (core), s2a `a84a049` and s2b `e8ff4c6`
(adapters), s3 `0d78437` (installer), s4 `0cd8d00` (live tests and bench).

## Requirements

| Item | Requirement | Status |
|---|---|---|
| OS | Linux with `bwrap` (bubblewrap) in `PATH` and unprivileged user namespaces | `doctor` reports BLOCKED (exit 3) otherwise. macOS and other platforms are not supported. |
| Python | 3.8 or newer, stdlib only | Python 3.14.10 observed. A unit test parses every runtime source with `ast.parse(..., feature_version=(3, 8))`, which checks syntax only. The runtime was **not run on a real Python 3.8**. |
| git | needed for write-role git binds; Felix needs a linked worktree (`.git` and `HEAD` regular files) | `git` is called with `GIT_*` variables removed |
| Harness binaries | only for harnesses a role is bound to | see table |

### Harness versions

| Harness | Transport | `MIN_VERSION` in adapter | Enforced? | Observed on host |
|---|---|---|---|---|
| claude | `stream-json` | 2.1.259 | `doctor` only | 2.1.332 |
| pi | `--mode rpc` | none declared | no | 1.7.0 |
| codex | `app-server --listen stdio://` | 0.172.0 | `doctor` only | 0.172.0 |
| agy | `stream-json` | 1.5.20 | `doctor` only | 1.5.20 |

`MIN_VERSION` is checked in each adapter's `probe()`. `quintet-rt doctor` runs
the probes and reports `dispatch_ready: false` for a harness below its minimum.
`dispatch` does not probe: it calls the adapter's `validate_spec` and the
sandbox, and fails closed (exit 3, BLOCKED) when an adapter reports an error or
cannot be built. A binary below its minimum that `doctor` has not been asked
about can therefore still be started by `dispatch`; run `doctor` after upgrading
or downgrading a harness.

For comparison, the existing native installer separately requires Pi 1.1.0 or
newer when Pi is selected. The runtime's own pi minimum is not declared.

Protocol evidence, from the adapter docstrings (code, not re-run here):

- claude: flags checked against `claude --help` 2.1.332; one fixture (an auth
  failure) was recorded from the real binary, the rest are hand-written from the
  documented message types.
- pi: flags checked against `pi --help` 1.7.0; protocol shapes come from the
  installed docs and the adapter fixtures are synthetic. The dated bench sample
  in [runtime-testing-and-benchmarks.md](runtime-testing-and-benchmarks.md)
  records live pi sessions through the runtime.
- codex: handshake, `thread/start` and `thread/resume` were exchanged with the
  0.172.0 binary without a model call. The notification stream of a real turn is
  covered by synthetic fixtures only. Whether Codex's own sandbox starts nested
  inside the runtime's bwrap is unverified.
- agy: from vendor documentation only; **unverified against the binary** in a
  live turn. The live agy checks are BLOCKED because the available
  `GEMINI_API_KEY` is capped ([runtime-testing-and-benchmarks.md](runtime-testing-and-benchmarks.md)).

## Installer

`install.sh` is unchanged for native-only choices. The runtime options below are
additive and have no effect unless a role is routed to another harness or
`--with-runtime` is passed.

### Flags

```
./install.sh --harness pi|claude|antigravity|codex --scope global|project
             [--workflow v1|v2] [--target PROJECT_DIR] [--with-web|--no-web]
             [--dry-run] [--no-tui | --tui]
             [--coordinator H] [--felix H] [--vera H] [--iris H] [--nora H]
             [--model ROLE=MODEL] [--effort ROLE=LEVEL] [--account ROLE=DIR]
             [--with-runtime] [--routing-preview] [--uninstall-runtime]
```

- `H` is `pi|claude|codex|agy`; `antigravity` is accepted for `agy`.
- `ROLE` is `coordinator|felix|vera|iris|nora`. `LEVEL` is
  `low|medium|high|xhigh|max`. `DIR` is an absolute path; the installer never
  reads or writes it.
- `--harness` takes a comma-separated list (`--harness pi,claude`); a repeated
  flag replaces the earlier value. `--coordinator` names the main harness and
  must be in that list; with a single harness it defaults to it, with several
  it is required. Without a role option a role uses the coordinator's harness.
  Observed: `--harness antigravity --harness pi --coordinator agy` fails with
  "The coordinator harness agy is not among the installed harnesses (pi)",
  because the second `--harness` replaced the first.
- The routed harnesses (`--felix pi`) do not have to be installed through
  `--harness`; they are only bound in `runtime.json`.
- `--routing-preview` prints the resolved routing and exits.
- `--uninstall-runtime` removes what the installer added for this scope. It
  exits 2 when combined with `--with-runtime`, `--routing-preview` or any
  routing option (harness, model, effort, account).
- `--tui` cannot be combined with `--uninstall-runtime` or `--routing-preview`
  (exit 2, "use --no-tui"): the interface cannot carry them.
- Free-form values (harness, model, effort, account) are rejected with exit 2
  when they contain control characters (newline, tab, DEL), exceed a length cap
  (harness 32, model 128, effort 32, account 4096 characters), or, for
  `--account`, are not absolute. The runtime paths (`HOME`, `XDG_DATA_HOME`,
  `XDG_CONFIG_HOME`, the project path) are rejected for control characters only
  when the runtime is being installed.
- Environment seeds (flags win): `QUINTET_COORDINATOR`,
  `QUINTET_FELIX`, `QUINTET_VERA`, `QUINTET_IRIS`, `QUINTET_NORA`,
  `QUINTET_<ROLE>_MODEL`, `QUINTET_<ROLE>_EFFORT`, `QUINTET_<ROLE>_ACCOUNT`,
  `QUINTET_WITH_RUNTIME=1`.
- The interactive TUI has a routing screen (`r`) that cycles each role through
  inherit, pi, claude, codex, agy. Its harness checkboxes have no Codex
  coordinator entry yet ([runtime-limitations.md](runtime-limitations.md)).

### What gets written

A role routes through the runtime when its harness differs from the
coordinator's, or it has a model, effort or account. Only then, or with
`--with-runtime`, the installer:

1. writes `runtime.json` (global: `${XDG_CONFIG_HOME:-~/.config}/quintet/`;
   project: `PROJECT/.quintet/`);
2. copies the runtime code and the agent profiles to
   `${XDG_DATA_HOME:-~/.local/share}/quintet/runtime` and `.../agents`, for both
   scopes. The launcher is `runtime/quintet-rt`;
3. adds a short `## Runtime` routing section to the coordinator's instruction
   file (not for all-native choices);
4. runs `quintet-rt doctor` (read-only, no model calls).

A project-scope install writes nothing runtime-related under `PROJECT/` except
`.quintet/runtime.json`, so a write-role worker cannot change code the
coordinator later runs. The runtime paths come from `XDG_DATA_HOME` or `HOME`
(absolute, else exit 2). All-native choices write nothing runtime-related and
never read `HOME` or the XDG variables for the runtime, so a missing or relative
`HOME` does not break them (observed: a native-only Antigravity install wrote no
`.quintet*` files and no `runtime.json`).

An existing `runtime.json` is kept unchanged ("KEEP ... existing runtime.json
unchanged") when the run gives no routing option at all, for example a plain
`--with-runtime` rerun. Any `--coordinator`, role, model, effort or account
option rewrites it.

A project `runtime.json` cannot serve Felix when his cwd is the project or a
parent: `quintet-rt` refuses a write role whose cwd contains a config path. The
installer prints a `RUNTIME WARN` for a project-scope install that routes a
write role. Use a global install or a worktree outside the project.

Bookkeeping files in `${XDG_DATA_HOME:-~/.local/share}/quintet/`:
`.quintet-runtime-manifest` (copied files with SHA-256),
`.quintet-runtime-scope.<scope>` (one per install scope: `global` or `p-` plus
16 hex characters of the SHA-256 of the project's realpath), and, after a
blocked doctor, `.quintet-runtime-blocked`. The scope record holds the
`runtime.json` path, its SHA-256 and the backup name.

Observed (2026-11-30, installer from s3 `0d78437` with the runtime directory
from the s1, s2a and s2b refs combined in a scratch tree, scratch `HOME`, no
model call): `--harness antigravity --scope global --coordinator agy --felix pi
--vera codex --no-tui` wrote `runtime.json` under the scratch
`~/.config/quintet/` and the runtime and `agents/` under
`~/.local/share/quintet/`, and printed `RUNTIME adapter pi installed`,
`RUNTIME adapter codex installed` and `RUNTIME doctor ok; dispatch_ready=True`.
The s3 ref alone has no `runtime/` directory, so an installer run from it with a
routed role stops with "The runtime is missing from .../runtime".

### Migration, rollback, uninstall

- **Existing runtime.json.** A file the installer did not write ("foreign") is
  backed up beside itself as `runtime.json.quintet-backup-<stamp>-<pid>` before
  replacement, and the backup name is recorded in the scope record. A file the
  installer wrote and that is unchanged ("ours") is replaced without a new
  backup. A file the installer wrote that was changed since ("edited") is backed
  up too, the original backup stays the restore point, and the run prints
  `BACKUP existing runtime.json -> ...`. When such a file is kept (no routing
  option given), the record is left alone so the edit is not adopted as the
  installer's output.
- **Failed install.** The installer rolls back the files written during that
  run (created files removed, replaced files restored). If rollback itself cannot
  restore a file it says so.
- **Blocked doctor** (no `bwrap`, probe failure): the config is kept,
  `.quintet-runtime-blocked` is written, and the installer exits 3. Fix the
  sandbox and rerun the install, or uninstall.
- **Uninstall.** `./install.sh --uninstall-runtime [--scope ...] [--target ...]`
  removes only what this scope added. Files whose SHA-256 differs from the
  manifest are kept and reported (`KEEP ... modified since install`), symlinks
  are kept, and `runtime.json` is restored from its backup when it is still the
  file the installer wrote. Shared runtime code is removed only with the last
  scope that uses it. A scope whose `runtime.json` backup is missing or not
  beside it has the file removed instead of restored. The uninstall refuses (exit 1)
  a symlink at the runtime root or config path, or a symlinked directory in the
  install tree that resolves outside the root. `--dry-run` prints the plan. Rerun the plain install to
  refresh the coordinator's instructions without the runtime section.
- **Earlier project installs** from the intermediate commit `f04d72b` placed
  runtime code inside the project; the later layout does not migrate them. They
  can be deleted by hand. Only trees built from that commit are affected.
- **Native-only users** need no migration.

### Instruction size limits

The runtime routing section adds text to the coordinator's rules file, and two
harnesses have hard limits:

| Harness | Limit | Check |
|---|---|---|
| Antigravity | 24,000 bytes for `rules/AGENTS.md` (`agy_rule_max_bytes`) | the installer refuses larger; this applies to the coordinator's routing section too |
| Codex | 32,768 bytes for `AGENTS.md` (`codex_agents_max_bytes`) | the installer checks the default budget |

Observed sizes of the Antigravity rules file, global scope, workflow v2,
installer from s3 `0d78437`, 2026-11-30:

| Install | Bytes | Margin to 24,000 |
|---|---|---|
| native only | 23,848 | 152 |
| `--coordinator agy --felix pi --vera codex` (adds the routing section) | 23,990 | 10 |

The margin is 10 bytes for that configuration. The routing section length
depends on the choices (and on the launcher path, which is shown with `~` only
under `HOME`), and the base text depends on the workflow, so another
configuration, a longer data path or a longer personality can exceed the limit.
The installer then refuses ("Cannot publish ...: N bytes exceeds 24000") and
suggests a shorter personality or `XDG_DATA_HOME` path rather than truncating.
The numbers are a dated sample, not a guarantee.

## Related

- [runtime-testing-and-benchmarks.md](runtime-testing-and-benchmarks.md) lists
  what was and was not run, including Python 3.8 and macOS.
- [runtime-limitations.md](runtime-limitations.md) lists open compatibility and
  installer issues.
