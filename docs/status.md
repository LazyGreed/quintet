# Status and evidence

This page is the evidence appendix for the optional heterogeneous runtime
(`quintet-rt`), its installer and its test scripts. It is for readers who need to
know exactly what was run, where and when, and what was not. Other pages state a
claim and link here for the detail. Label meanings are in
[Evidence labels](evidence-labels.md).

> [!NOTE]
> **TL;DR**
>
> - Trusted host execution (`5cda565`) uses host account bindings and harness
>   permission controls. Source and offline fixtures cover direct continuation and
>   permission modes. Live sessions, live continuation and macOS checks are `NOT RUN`.
> - The dated observations below describe earlier Linux revisions. The historical
>   Antigravity live trial was `BLOCKED`. See [Runtime security](runtime-security.md)
>   for current controls.

**Contents**

- [Host and revisions](#host-and-revisions)
- [Current implementation evidence](#current-implementation-evidence)
- [Remote CI](#remote-ci)
- [Observed results](#observed-results)
  - [Hardening round (reviewer findings fixed)](#hardening-round-reviewer-findings-fixed)
  - [Harness versions seen on the host](#harness-versions-seen-on-the-host)
  - [Installer run](#installer-run)
  - [Antigravity rules file size](#antigravity-rules-file-size)
- [Not run or blocked](#not-run-or-blocked)
  - [Live budget](#live-budget)
- [Superseded benchmark sample](#superseded-benchmark-sample)
- [Workflow benchmark baseline revision](#workflow-benchmark-baseline-revision)
- [Limits](#limits)
- [Related](#related)

## Host and revisions

The historical observations come from one Linux development host running Python
3.14.10 with `bwrap` available. Checks were observed on 2026-11-30 unless another
date is given. The Antigravity rules sample is dated 2026-12-02, and the superseded
benchmark sample is dated 2026-11-29.

The runtime was built in separate checkouts and then integrated. The ids below
are the internal stream names and commits of the reviewed code.

| Stream | Commit | Contents |
| --- | --- | --- |
| s1 | `4149f06` | Core (`config`, `policy`, `state`, `events`, `supervisor`, `cli`) |
| s2a | `a84a049` | Claude Code and Pi adapters |
| s2b | `e8ff4c6` | Codex and Antigravity adapters |
| s3 | `0d78437` | Installer and CI |
| s4 | `0cd8d00` | Live test scripts and benchmark |

The combined trial used a clean integration worktree at `23f0f6d` that merged the
five commits. Earlier project installs from the intermediate installer commit
`f04d72b` kept runtime code inside the project. Older copies can remain.

## Current implementation evidence

- `5cda565` launches workers on the host and adds per-binding permission modes.
  The offline unit fixtures cover host environment, native continuation commands,
  Codex protocol exchanges, permission arguments and runtime guards.
- Installer revision `2826937` adds Codex to the TUI, handles path slashes and
  unreadable configuration, and uses safer file-mode changes (`code-read`).
- `67ef600` batches per-commit Git ownership proofs and task recovery publications
  (`code-read`). The change has no measured latency, throughput, token or cost result.
- ADR 0009 (`9591d4d`) adds multi-project V2 federation and unlimited-by-zero limits;
  ADR 0010 (`5f17fe1`, `7bed483`) adds the experimental V4 Colored Workflow Net kernel
  (`v4-net.py`, `v4-ledger.py`, `v4-driver.py`), bridged to real V2/Git execution with
  `bench/compare_v2_v4.py` in `319f8b8` and hardened in `fb4f2f1` with
  `_quintet_common.py`, 2-stage `T_verify` and typed failure classes, the `brief`
  compiler, semantic contract hashing (`v2-contract.py`), multi-stream per-repo
  integration landing (`land --exec`), Vera `JOIN` verdict and contract manifest
  verification in `preflight-all --exec`, atomic ledger locking, quota/limits
  coverage, and real-execution V2 vs V4 benchmarking. Both have offline unit/E2E
  and benchmark coverage in CI (`tests/test_v2_*.py`, `tests/test_rt_quota.py`,
  `tests/test_v4_*.py`, `tests/test_v2_v4_bench.py`,
  `tests/install-e2e/v4-workflow.sh`); live V4/V2 comparisons are `NOT RUN`.

## Remote CI

Observed on 2026-12-02 from GitHub Actions job `test`. These runs do not include live provider calls or benchmarks.

| Commit | Run | Result |
| --- | --- | --- |
| `3d0b552` (includes `f98b57d`) | [46855026851](https://github.com/LazyGreed/quintet/actions/runs/46855026851) | success, head `3d0b552c7442a6f19338940af71556deca2e9ed4` |
| `811e4cd` | [46859449688](https://github.com/LazyGreed/quintet/actions/runs/46859449688) | success, head `811e4cde603c091471d8583ced18cd7f032c1210` |

`3d0b552` places new worktrees under `<project>/.wt/<task>/<stream>/`. `811e4cd` ships the updated coordinator voice and the optional private profile contract. The job steps for runtime unit tests, installer E2E, and TUI E2E passed in both runs.

## Observed results

The table records historical baseline runs on `main` before trusted host execution
(254 runtime unit tests on 2026-11-30 at `23f0f6d`). Current `personal` branch
revisions run trusted-host execution with expanded `test_rt_*.py` coverage; re-run
the suite locally to observe current counts rather than treating the historical
baseline below as current totals.

| Check | Result | Date | Where |
| --- | --- | --- | --- |
| Runtime unit tests, `python3 -B -m unittest discover -s tests -p 'test_rt_*.py'` | 254 tests, OK, 18.5 s. Run by the coordinator, not by the reviewer. | 2026-11-30 | Integration trial worktree at `23f0f6d` |
| `tests/live-rt-selftest.py` | `selftest: PASS`, exit 0 | 2026-11-30 | Scratch overlay of s1, s2a, s2b and s4 |
| `tests/live-rt-smoke.py --fake` | Exit 0. Each harness prints `PASS (fake: no live evidence)`. | 2026-11-30 | Same overlay |
| `tests/live-rt-cross.py --fake` | Exit 0. `live-rt-cross: PASS (fake: no live evidence)`. | 2026-11-30 | Same overlay |
| `bench/run.py --fake -n 2` | Table printed, exit 0 | 2026-11-30 | Same overlay |
| `tests/live-rt-smoke.py` with no flags | Prints `NOT RUN`, exit 0 | 2026-11-30 | Same overlay |
| `tests/live-rt-smoke.py --checks bogus` and `--harness x` | Exit 2 | 2026-11-30 | Same overlay |
| `tests/install-e2e.sh` | `install E2E PASS: ... and heterogeneous runtime`, exit 0 | 2026-11-30 | Scratch clone of s3 with the overlay's `runtime/` copied in, scratch `HOME` |
| `tests/tui-e2e.py` | `TUI E2E PASS: ... and runtime routing`, exit 0 | 2026-11-30 | Same clone. Without `runtime/` in the clone it timed out waiting for the all-native routing line, so s3 alone is not self-contained. |

The scratch overlay is outside this repository and is not committed. Whether the
five streams still pass after landing is for the integration check.

### Hardening round (reviewer findings fixed)

Six reviewer findings were fixed on branch `dev/rt-hardening` and confirmed by code
read. Each has a regression test in `tests/test_rt_hardening.py` that fails on the
previous code (`a3314cb`) and passes on `dev/rt-hardening` (`observed`, offline: fake
adapters and stub executables, no real harness, no network, 2026-12-01). None of this
is live evidence; no live session ran on the fixed code.

| Finding | Fix | Offline test |
| --- | --- | --- |
| Terminal-state precedence | `_finish` applies policy violation (`failed`) > `timeout` > `cancelled` > adapter verdict (`failed`, `completed`) > `crashed`, so a late `completed` no longer wins over a recorded timeout or cancel. | `TerminalPrecedenceTests`, `TerminalRaceTests` |
| Cancel could wedge the supervisor | The in-band adapter cancel runs on a daemon thread that is never waited for, and the escalation clock starts at the request. SIGTERM and SIGKILL no longer depend on a write to a harness that stopped reading stdin. | `CancelNeverDependsOnProtocolIoTests` (real `claude` and `pi` adapters, stub executable that never reads stdin, prompt larger than the pipe buffer) |
| Credential write-back lost update | `seed_scratch` and `writeback` serialize per account directory under an `flock` outside the account dir; `writeback` compare-and-swaps against the current destination hash and refuses concurrent updates as `refresh conflict` (`policy_violation` error event) without clobbering the newer file. | `WritebackCompareAndSwapTests` |
| Worktree lease scoped to state dir | Added a repository-wide worktree `flock` under `<git common dir>/quintet-rt/leases/`, keyed by canonical git common dir plus worktree realpath, independent of `QUINTET_STATE_DIR` (keeping existing per-state-dir leases). | `WorktreeLeaseCrossStateDirTests` |
| Account isolation | Project `.quintet/runtime.json` may only select an `account` path identical to one in the global config's bindings or global `accounts` allow-list (`accounts` is rejected in project config; control characters rejected). `sandbox_argv` masks every configured/allowed `account` directory outside `$HOME` (including the session's own) with `tmpfs`. | `AccountIsolationTests` |
| Readiness reporting | Added opt-in `doctor --strict` (exits 3 when `dispatch_ready` is false) while keeping default `doctor` exit codes unchanged for `install.sh`; verified `dispatch` exits 3 (`Blocked`) when a harness executable is missing from `PATH`. | `DoctorStrictAndDispatchReadinessTests` |

Offline hardening checks observed on `dev/rt-hardening`:

- `python3 -B -m unittest discover -s tests -p 'test_rt_*.py'`: 271 tests, OK.
- `python3 -B tests/live-rt-selftest.py`, `python3 -B tests/live-rt-smoke.py --fake`, `python3 -B tests/live-rt-cross.py --fake`, `python3 -B tests/tui-e2e.py`, `bash tests/graph-e2e.sh`: all exit 0.
- `bash tests/install-e2e.sh`: exited 1 on the pre-existing `--scope project --account` case (`install.sh` writes project `account` without global allow-listing, triggering the new `ConfigError` in `doctor`; awaiting integration update to `install.sh` / `tests/install-e2e.sh`).

### Harness versions seen on the host

| Harness | Version observed |
| --- | --- |
| Claude Code | 2.1.332 |
| Pi | 1.7.0 |
| Codex | 0.172.0 |
| Antigravity CLI | 1.5.20 |

### Installer run

Observed on 2026-11-30 with the s3 installer and the runtime directory from s1,
s2a and s2b combined in a scratch tree, a scratch `HOME` and no model call:
`--harness antigravity --scope global --coordinator agy --felix pi --vera codex
--no-tui` wrote `runtime.json` under the scratch `~/.config/quintet/` and the
runtime and `agents/` under `~/.local/share/quintet/`. It printed
`RUNTIME adapter pi installed`, `RUNTIME adapter codex installed` and
`RUNTIME doctor ok; dispatch_ready=True`.

The s3 commit alone has no `runtime/` directory. An installer run from it with a
routed role stops with "The runtime is missing from .../runtime".

A native-only Antigravity install wrote no `.quintet*` files and no
`runtime.json`.

### Antigravity rules file size

Observed on 2026-12-02 by the coordinator on the same host, with the installer at
commit `5edbf79`: `./install.sh --no-tui --harness antigravity --scope global
--workflow v2`, with scratch `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME` and
`PI_CODING_AGENT_DIR` under `/tmp`. The measured file is
`~/.gemini/config/plugins/quintet/rules/AGENTS.md`. The limit is 24,000 bytes.

| Install | Bytes | Margin | Exit |
| --- | --- | --- | --- |
| Native only (the same with `--no-web`) | 18,316 | 5,684 | 0 |
| `--coordinator agy --felix pi --vera codex` | 13,361 | 10,639 | 0 |

The routed install is now smaller than the native one because it uses the shorter
routed workflow block (labelled `routed_v3` by `tests/install-e2e.sh`; its heading
is still `## Workflow v2`, see [ADR 0008](adr/0008-v2-low-ceremony.md)).
`tests/install-e2e.sh` at `6c85dd9` corroborates both sizes: it printed
`RULE_BYTES agy native_v2=18316 routed_v3=13361` (project scope, routed case
`--felix codex --vera pi --iris claude --nora codex`).

These numbers are a dated sample. Another configuration, a longer data path or a
longer personality can exceed the limit.

**Superseded earlier sample.** Global scope, workflow `v2`, s3 installer,
2026-11-30. It predates the current sample and no longer describes the margin.

| Install | Bytes | Margin |
| --- | --- | --- |
| Native only | 23,848 | 152 |
| `--coordinator agy --felix pi --vera codex` (adds the routing section) | 23,990 | 10 |

## Not run or blocked

This is the only full list. Other pages summarize it in one line.

| Item | Label | Reason |
| --- | --- | --- |
| Live sessions on trusted-host code | `NOT RUN` | The 24-session cap was reported spent on earlier revisions. The documenting host had no default ledger to recheck the count. |
| Earlier Antigravity CLI live trial | `BLOCKED` | The historical sandbox hid the OS login. The available `GEMINI_API_KEY` was capped (HTTP 429). Host-login behavior remains unverified. |
| Live direct continuation | `NOT RUN` | All four adapters have source and offline evidence for [direct continuation](../runtime/README.md#direct-session-continuation). |
| Python 3.8 interpreter | `NOT RUN` | None installed. Only the `feature_version=(3, 8)` syntax parse ran. |
| macOS | `NOT RUN` | Historical observations were on Linux. |
| Historical sandbox-enabled CI | `NOT RUN` | No runner observation was recorded for the earlier sandbox-era revision. Current `.github/workflows/ci.yml` runs the runtime unit tests, offline self-tests (`tests/live-rt-selftest.py`, `tests/live-graph.py --self-test`), installer/TUI E2E, V2/V4 E2E, and `tests/test_v2_v4_bench.py`, while skipping live provider runs and `bench/run.py`. |
| Byte-for-byte compatibility of native-only Pi installs with the pre-runtime installer | `NOT RUN` | No comparison was made on the s3 installer. |
| Live comparison of workflow `v1` and `v2` | `NOT RUN` | The benchmark has offline fixtures and a trial plan only. See [Workflow evaluation](evaluation.md). |
| Live comparison of workflow `v4` and `v2` | `NOT RUN` | Experimental V4 (`5f17fe1`, `7bed483`, bridged to real V2/Git execution in `319f8b8`, hardened in `fb4f2f1` with 2-stage `T_verify`, `brief` compiler, semantic contracts, multi-stream per-repo landing, Vera `JOIN` + contract manifest verification in `preflight-all --exec`, atomic ledger locking, and real-execution [`bench/compare_v2_v4.py`](../bench/compare_v2_v4.py)) has offline unit/E2E and benchmark coverage in CI only; no live model trial has run. |
| Historical Codex live write-denial | `NOT RUN` | The historical judge missed the Codex result shape. Earlier denial evidence was specific to the harness and test setup. |
| Pi result shapes against the real stream | `unverified` | The Pi adapter and fixtures are synthetic. |
| Codex policy in a live trusted-host turn | `NOT RUN` | Offline fixtures check the policy request and echo. |
| Steering (`steer`) | `NOT RUN` | Only the Pi adapter advertises it, and no CLI command calls it. |

### Live budget

Every live session appends one line to a ledger and is refused once the cap
exists. The cap is `QUINTET_LIVE_CAP` (default 24). The cap was reached on earlier
revisions, so no live run exists for the final code. The commands and the
ledger rules are in
[Runtime testing and benchmarks](runtime-testing-and-benchmarks.md#live-budget).

## Superseded benchmark sample

One earlier live run measured Pi 1.7.0 through the runtime and directly: N=3,
2026-11-29, 6 sessions, all passed, 0 interventions. The runtime showed about 2.4 s
mean latency against about 2.2 s direct, with overlapping ranges. The supervisor
used about 0.05 s CPU and 22 MB peak RSS, and the dispatch CLI about 0.07 s CPU.

> [!WARNING]
> The sample is **superseded**. It ran the direct arm with the operator's real `HOME`
> and `~/.pi/agent`. A later benchmark revision changed that method. There is no
> measured latency or overhead result for the trusted-host runtime.

## Workflow benchmark baseline revision

The historical workflow comparison in [Workflow evaluation](evaluation.md) pins its
baseline source (`--q0`) at commit `6715d8d52a1d69480be2f2bec778184fb7abd3cf`. No live
comparison has run (see the table above).

## Limits

- Every result is a dated sample from one Linux host. Another host, harness version or
  configuration can differ.
- The known gaps are in [Runtime limitations](runtime-limitations.md).

## Related

- [Evidence labels](evidence-labels.md)
- [Runtime limitations](runtime-limitations.md)
- [Runtime testing and benchmarks](runtime-testing-and-benchmarks.md)
