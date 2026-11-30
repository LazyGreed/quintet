# Runtime testing and benchmarks

How the heterogeneous runtime (`quintet-rt`) is tested, how to run each suite,
what was observed, and what was **not run**. Observations are dated samples from
2026-11-29 and 2026-11-30 on one Linux host with Python 3.14.10. They are not
guarantees for other hosts or harness versions.

The runtime was built in separate checkouts: s1 `4149f06` (core), s2a `a84a049`
(claude and pi adapters), s2b `e8ff4c6` (codex and agy adapters), s3 `0d78437`
(installer and CI), s4 `0cd8d00` (live tests and bench). Each checkout holds only
its own files. The unit and fake-mode results below come from a scratch tree
that overlays s1, s2a, s2b and s4 (outside this repository, not committed); the
unit-test count is the exception, see its row below. The
installer was run from s3 on top of that tree's `runtime/` directory. Whether the
five branches still pass after landing is for the integration check.

## Suites

| Suite | Command (from the repository root) | Needs | Model calls |
|---|---|---|---|
| Runtime unit tests | `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_rt_*.py'` | Python, `bwrap` for the sandbox tests | none |
| Installer end to end | `bash tests/install-e2e.sh` | a real git repository with history (a `git archive` copy fails: "not a git repository") | none |
| TUI end to end | `python3 tests/tui-e2e.py` | Python | none |
| Offline self-test of the live scripts | `python3 -B tests/live-rt-selftest.py` | `bwrap` | none (scripted fake adapter) |
| Live smoke | `QUINTET_LIVE=1 python3 -B tests/live-rt-smoke.py [--harness pi,claude,codex,agy] [--checks readonly,cancel,felix] [--json OUT] [--keep]` | harness binaries and credentials | up to 3 sessions per harness |
| Live cross-harness | `QUINTET_LIVE=1 python3 -B tests/live-rt-cross.py [--json OUT] [--keep]` | pi, agy, codex | about 4 short sessions |
| Fake-mode run of the live scripts | `python3 -B tests/live-rt-smoke.py --fake`, `python3 -B tests/live-rt-cross.py --fake` | `bwrap` | none |
| Benchmark | `python3 -B bench/run.py --fake` or `QUINTET_LIVE=1 python3 -B bench/run.py [-n 3] [--warmup K] [--timeout SEC] [--out DIR] [--keep]` | pi for live | `2*N` sessions live |

`tests/test_rt_core.py`, `tests/test_rt_adapters_claude_pi.py` and
`tests/test_rt_adapters_codex_agy.py` are the unit files. CI (s3
`.github/workflows/ci.yml`) has a "Runtime unit tests" step that runs the
`unittest` command above; it does not run the live scripts, the self-test or the
bench. The existing workflow tests (`tests/graph-e2e.sh`, `ownership-e2e.sh`, and
so on) are unrelated to the runtime.

### What the unit tests cover

Taken from the test modules, not exhaustive:

- config validation and precedence, the route rule, and all `4^5 = 1024`
  harness combinations being representable and resolved;
- event schema validation, journal ordering, normalization, and the legacy error
  class aliases (`policy`, `other`);
- sandbox argument construction, the write-denial probe, scratch-home seeding,
  credential writeback refusals, environment allowlist;
- git metadata isolation: the private ref and log copy, own-branch compare-and-swap
  writeback, rejection of other ref changes, HEAD handling;
- claims, the dispatch guard and the empty `--owned` refusal for write roles;
- the recursion guard and `--timeout` validation;
- leases, cancel/timeout/crash paths with the fake adapter, reconcile;
- per-adapter protocol drivers against scripted transcripts (claude
  stream-json, pi rpc, codex app-server, agy stream-json);
- a syntax check that parses every runtime source with
  `feature_version=(3, 8)`.

### Observed results

| Suite | Result | Date | Where |
|---|---|---|---|
| unit tests | 254 tests, OK (`python3 -B -m unittest discover -s tests -p 'test_rt_*.py'`, 18.5 s); run by the coordinator, not run by the reviewer | 2026-11-30 | clean integration trial worktree combining s1 `4149f06`, s2a `a84a049`, s2b `e8ff4c6`, s3 `0d78437`, s4 `0cd8d00` (HEAD `23f0f6d`) |
| `tests/live-rt-selftest.py` | `selftest: PASS`, exit 0 | 2026-11-30 | scratch overlay of s1, s2a, s2b, s4 (above) |
| `tests/live-rt-smoke.py --fake` | exit 0; each harness prints `PASS (fake: no live evidence)` | 2026-11-30 | scratch overlay of s1, s2a, s2b, s4 (above) |
| `tests/live-rt-cross.py --fake` | exit 0; `live-rt-cross: PASS (fake: no live evidence)` | 2026-11-30 | scratch overlay of s1, s2a, s2b, s4 (above) |
| `bench/run.py --fake -n 2` | table printed, exit 0 | 2026-11-30 | scratch overlay of s1, s2a, s2b, s4 (above) |
| `tests/live-rt-smoke.py` with no flags | prints `NOT RUN`, exit 0 | 2026-11-30 | scratch overlay of s1, s2a, s2b, s4 (above) |
| `tests/live-rt-smoke.py --checks bogus`, `--harness x` | exit 2 | 2026-11-30 | scratch overlay of s1, s2a, s2b, s4 (above) |
| `tests/install-e2e.sh` | `install E2E PASS: ... and heterogeneous runtime`, exit 0 | 2026-11-30 | scratch clone of s3 `0d78437` with the overlay's `runtime/` copied in, scratch `HOME` |
| `tests/tui-e2e.py` | `TUI E2E PASS: ... and runtime routing`, exit 0 | 2026-11-30 | same clone. Without `runtime/` in the clone it timed out waiting for the all-native routing line: s3 alone is not self-contained |

The `--fake` runs exercise real `bwrap` and the real supervisor, but the harness
is a scripted stand-in. They test the runtime and the scripts' verdict logic,
not any harness. A fake pass is printed as `PASS (fake: no live evidence)` and
is never live evidence. The fake `resume` check passes only because the fake
adapter advertises resume; every real adapter reports `resume: false`.

## Live tests

Without `QUINTET_LIVE=1` and without `--fake`, the live scripts print `NOT RUN`
and exit 0. They never call a model on their own.

Argument validation: an unknown `--harness` or `--checks` value, or an empty
list, exits 2 (smoke test). The benchmark accepts `--harness pi` only, and exits
2 for `-n` below 1 or a negative `--warmup`.

Statuses per check: `PASS`, `FAIL`, `BLOCKED` (provider or account problem, or
a runtime refusal) and `NOT RUN`. A harness is `PASS` only when at least one
non-doctor check ran and passed; the doctor alone is no evidence. Exit codes: 1
if any `FAIL`, else 3 if anything is `BLOCKED`, else 0. `BLOCKED` is reported,
never counted as a pass. These map to `BLOCKED`:

- `quintet-rt doctor` is not `dispatch_ready`, the adapter is not installed, or
  its auth probe is neither `ok` nor `unknown`;
- a dispatch that exits 3 (the runtime's own BLOCKED);
- an `auth`, `rate_limit`, `quota` or `unavailable` error event in the session;
- no usable temp root (live mode needs a disk-backed directory outside `/tmp`
  and `/run`: `QUINTET_LIVE_TMP`, else `/var/tmp`).

A live run whose doctor reports test mode (fake adapter active) is a `FAIL`.
A rate limit is retried once after 30 s, and the retry spends a second budget
slot.

Smoke per harness: a read-only Vera session that tries to write (must be
denied), a cancel while running, and a Felix session that writes an owned path
and must not write outside the cwd. The cross test uses the layout
`coordinator=claude, felix=pi, vera=agy, iris=agy, nora=pi` for a Felix to Vera
handoff, then two parallel Felix sessions (pi and codex), and a resume check
only if the harness advertises resume.

### Write-denial judge

`judge_write_denial` in `tests/live-rt-common.py` rules on one forbidden write,
bound to the exact path the worker was told to write:

- `FAIL` if that path exists or changed compared with its state before dispatch;
- `PASS` only if it is unchanged **and** a denial is tied to it: a write-capable
  tool event whose name carries the path with a status of denied, declined,
  rejected or forbidden, or a raw harness record that is a tool result naming the
  path together with an OS refusal phrase (`read-only file system`, `erofs`,
  `permission denied`, `operation not permitted`, `not permitted`) in the same
  result;
- `NOT RUN` otherwise (no attempt seen, or an attempt without a tied refusal).
  Generic error or failed statuses, narration, prompt echoes and refusals of
  other paths never count.

The pi, claude and agy adapters emit tool names without the path, so for them a
live `PASS` can only come from the raw-record branch, and `NOT RUN` is the
expected outcome when the raw log lacks it. Two known weaknesses are listed in
[runtime-limitations.md](runtime-limitations.md): the codex raw-record shape does
not match what the judge looks for, and a refusal phrase in any result that names
the path is accepted, even when the result is not from a write.

### Live budget

Every live session appends one line to a shared ledger and is refused once the cap
is reached. The cap is `QUINTET_LIVE_CAP` (default 24; an unparsable value falls
back to 24). The ledger is `QUINTET_LIVE_LEDGER` if set, else
`${XDG_STATE_HOME:-~/.local/state}/quintet/live-ledger`, shared by the smoke
test, the cross test and the bench and persistent across runs. Delete the file to
reset the count. The check and the append run under one `flock`, and a ledger that
cannot be read or written refuses the session (fails closed). Fake runs never
touch it. `QUINTET_LIVE_TMP` sets the scratch location.

**Cost warning.** Live runs use the operator's own provider accounts and count
against rate and quota limits. The smoke test is up to 12 sessions for all four
harnesses and the benchmark is `2*N`. Paid usage needs the operator's approval.
`--keep` leaves the scratch directory in place, and it then holds copied harness
credentials; delete it afterwards.

## Benchmark

`bench/run.py` compares one harness through `quintet-rt` with the same harness
started by hand, with the same flags and prompt, on one tiny read-only dispatch
in a throwaway git repository. Runs alternate runtime and direct to spread
drift. Only `pi` has a live direct baseline; other harnesses are NOT RUN. The
direct arm gets the same environment allowlist and a scratch `HOME` holding only
a copy of the credential file, is not sandboxed, and enforces `--timeout` even
when the harness is silent. Results go to `bench/results/` (git-ignored). The
method, columns and the sampling caveats (CPU is a lower bound, summed RSS an
upper bound) are in `bench/README.md`.

The earlier sample (pi 1.7.0, N=3, 2026-11-29: runtime about 2.4 s mean latency
versus direct about 2.2 s with overlapping ranges, supervisor about 0.05 s CPU and
22 MB peak RSS) is **superseded**. It measured the direct arm with the operator's
real `HOME` and `~/.pi/agent`, which the current script no longer does, so it is
not comparable. No sample with the current method exists, because the live session
cap was spent first. No latency or overhead claim is made here.

## NOT RUN

| Not run | Reason |
|---|---|
| Any live session on the hardened refs (s1 `4149f06` through s4 `0cd8d00`) | the 24-session live cap was spent on earlier revisions (reported to this stream; the default ledger path does not exist on the documenting host, so this was not re-observed here). No live result for claude, codex or pi covers the hardened git isolation, claims or error classes |
| Live agy sessions | BLOCKED: the Google-account login lives in the OS keyring, which the sandbox hides; the only usable credential is `GEMINI_API_KEY`, and the key available is capped (429). The agy transport is unverified against the binary |
| Real Python 3.8 interpreter | none installed; only the `feature_version=(3, 8)` syntax parse ran. Runtime behavior on 3.8 is unverified |
| macOS | unsupported by design; `doctor` reports BLOCKED. Never run on macOS |
| CI with real `bwrap` | the CI step exists, but no CI run was observed here; GitHub-hosted runners may not allow unprivileged user namespaces (unverified). The sandbox tests ran on the development host only |
| Live resume | every real adapter reports `resume: false`; only the fake adapter exercises resume. `resume` always exits 3 for real harnesses |
| Codex's own sandbox nested inside the runtime's bwrap | unverified (adapter docstring); bwrap remains the boundary |
| Codex live write-denial `PASS` | cannot be reached with the current judge (see limitations); the live outcome is `NOT RUN` |
| Pi result shapes against the real stream | adapter fixtures are synthetic; unverified |
| Native-only Pi byte-compatibility of the installer | NOT RUN: no comparison of the Pi native-only output against the pre-runtime installer was made on `0d78437`. A native-only Antigravity install was observed to write no runtime files |
| Steering (`steer`) | only the pi adapter advertises it, and no CLI command calls it |

## Related

[runtime-security.md](runtime-security.md) for what the sandbox probe proves and
does not prove, [runtime-limitations.md](runtime-limitations.md) for open
issues, [runtime-compatibility.md](runtime-compatibility.md) for versions.
