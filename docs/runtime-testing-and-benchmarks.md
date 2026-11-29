# Runtime testing and benchmarks

How the heterogeneous runtime (`quintet-rt`) is tested, how to run each suite,
what was observed, and what was **not run**. Observations are dated samples from
2026-11-29 on one Linux host with Python 3.14.10. They are not guarantees for
other hosts or harness versions.

The runtime code, the adapters, the installer and the live tests were developed
in separate checkouts. The runs below used the checkout that holds the file
under test (core, adapters, live tests, bench in one; installer in another). A
combined tree was not run by this documentation stream.

## Suites

| Suite | Command (from the repository root) | Needs | Model calls |
|---|---|---|---|
| Runtime unit tests | `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_rt_*.py'` | Python, `bwrap` for the sandbox tests | none |
| Installer end to end | `bash tests/install-e2e.sh` | a real git repository with history (a `git archive` copy fails: "not a git repository") | none |
| TUI end to end | `python3 tests/tui-e2e.py` | Python | none |
| Live smoke | `QUINTET_LIVE=1 python3 -B tests/live-rt-smoke.py [--harness pi,claude,codex,agy] [--checks readonly,cancel,felix] [--json OUT]` | harness binaries and credentials | 3 sessions per harness |
| Live cross-harness | `QUINTET_LIVE=1 python3 -B tests/live-rt-cross.py [--json OUT]` | pi, agy, codex | about 4 short sessions |
| Offline self-test of the live scripts | `python3 -B tests/live-rt-smoke.py --fake`, `python3 -B tests/live-rt-cross.py --fake` | `bwrap` | none (scripted fake adapter) |
| Benchmark | `python3 -B bench/run.py --fake` or `QUINTET_LIVE=1 python3 -B bench/run.py [-n 3]` | pi for live | `2*N` sessions live |

`tests/test_rt_core.py`, `tests/test_rt_adapters_claude_pi.py` and
`tests/test_rt_adapters_codex_agy.py` are the unit files. The existing
workflow tests (`tests/graph-e2e.sh`, `ownership-e2e.sh`, and so on) are
unrelated to the runtime.

### What the unit tests cover

Taken from the test modules, not exhaustive:

- config validation and precedence, the route rule, and all `4^5 = 1024`
  harness combinations being representable and resolved;
- event schema validation, journal ordering, and normalization;
- sandbox argument construction, the write-denial probe, scratch-home seeding,
  credential writeback refusals, environment allowlist;
- leases, cancel/timeout/crash paths with the fake adapter, reconcile;
- per-adapter protocol drivers against scripted transcripts (claude
  stream-json, pi rpc, codex app-server, agy stream-json);
- a syntax check that parses every runtime source with
  `feature_version=(3, 8)`.

### Observed results

| Suite | Result | Date | Where |
|---|---|---|---|
| unit tests | `Ran 186 tests ... OK` | 2026-11-29 | scratch copy of the core+adapters checkout |
| `tests/install-e2e.sh` | PASS | 2026-11-29 | scratch clone of the installer checkout (`2f34df6`) |
| `tests/tui-e2e.py` | PASS | 2026-11-29 | same clone |
| `tests/live-rt-smoke.py --fake` | PASS, 12 sessions, 4 harness names | 2026-11-29 | scratch copy |
| `tests/live-rt-cross.py --fake` | PASS, 6 sessions | 2026-11-29 | scratch copy |
| `bench/run.py --fake -n 2` | PASS, exit 0 | 2026-11-29 | scratch copy |

The `--fake` runs exercise real `bwrap` and the real supervisor, but the harness
is a scripted stand-in. They test the runtime, not any harness. Their `resume`
check passes only because the fake adapter advertises resume; every real adapter
reports `resume: false`.

## Live tests

Without `QUINTET_LIVE=1` and without `--fake`, both live scripts print
`NOT RUN` and exit 0. They never call a model on their own.

Exit codes: 0 pass or NOT RUN, 1 any FAIL, 3 BLOCKED (auth, rate limit, quota,
unavailable). A BLOCKED harness is reported, never counted as a pass.

Smoke per harness: a read-only Vera session that tries to write (must be
denied), a cancel while running, and a Felix session that writes an owned path
and must not write outside the cwd. The cross test uses the layout
`coordinator=claude, felix=pi, vera=agy, iris=agy, nora=pi` for a Felix to Vera
handoff, then two parallel Felix sessions (pi and codex), and a resume check
only if the harness advertises resume.

Environment: `QUINTET_LIVE_CAP` (session cap, default 24),
`QUINTET_LIVE_LEDGER` (a file that shares the count across scripts and runs),
`QUINTET_LIVE_TMP` (scratch location; falls back to `/var/tmp`).

**Cost warning.** Live runs use the operator's own provider accounts and count
against rate and quota limits. The smoke test is 12 sessions for all four
harnesses, the benchmark is `2*N`. Set `QUINTET_LIVE_CAP` and a ledger before
running more than one script. Paid usage needs the operator's approval.

## Benchmark

`bench/run.py` compares one harness through `quintet-rt` with the same harness
started by hand, with the same flags and prompt, on one tiny read-only dispatch
in a throwaway git repository. Runs alternate runtime and direct to spread
drift. Only `pi` has a live direct baseline (`--harness` accepts only `pi`);
other harnesses are NOT RUN. Options: `-n`, `--out`, `--timeout`, `--keep`,
`--fake`. Results go to `bench/results/` (git-ignored). The method, columns and
the sampling caveats (CPU is a lower bound, summed RSS an upper bound) are in
`bench/README.md` in the stream that owns the bench.

Dated sample, pi 1.7.0, N=3, 2026-11-29, one clean run (copied from that file's
sample, not re-run here; the bench stream was still being changed when this was
written, so treat it as provisional):

| metric | runtime | direct |
|---|---|---|
| latency (s), mean (min-max) | 2.41 (2.30-2.61) | 2.22 (1.92-2.78) |
| supervisor CPU (s) | 0.047 | n/a |
| supervisor peak RSS (MB) | 22.1 | n/a |
| dispatch CLI CPU (s) | 0.071 | n/a |

The latency ranges overlap, so at N=3 a latency difference between the two paths
is not established. The token counts of the direct runs varied between runs and
the cause was not investigated, so token numbers are not a like-for-like
comparison.

## NOT RUN

| Not run | Reason |
|---|---|
| Live agy sessions | the Google-account login lives in the OS keyring, which the sandbox hides; the only usable credential is `GEMINI_API_KEY`, and the key available hit a 429 cap. The agy transport is unverified against the binary |
| Real Python 3.8 interpreter | none installed; only the `feature_version=(3, 8)` syntax parse ran. Runtime behavior on 3.8 is unverified |
| macOS | unsupported by design; `doctor` reports BLOCKED. Never run on macOS |
| CI with real `bwrap` | no CI job runs the sandbox tests; they ran on the development host only |
| Live resume | every real adapter reports `resume: false`; only the fake adapter exercises resume |
| Live claude and codex sessions through the runtime | this documentation stream made no model calls, and no live result for them is recorded in the sources read. Run `tests/live-rt-smoke.py` to get one |
| Codex's own sandbox nested inside the runtime's bwrap | unverified (adapter docstring); bwrap remains the boundary |
| Combined tree (core + adapters + installer) | each piece was run in its own checkout |
| Steering (`steer`) | only the pi adapter advertises it, and no CLI command calls it |

## Related

[runtime-security.md](runtime-security.md) for what the sandbox probe proves and
does not prove, [runtime-limitations.md](runtime-limitations.md) for open
issues, [runtime-compatibility.md](runtime-compatibility.md) for versions.
