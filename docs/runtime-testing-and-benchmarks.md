# Runtime testing and benchmarks

This page explains how to test the heterogeneous runtime (`quintet-rt`) and run its
benchmark, for contributors and operators who spend their own provider quota.

**TL;DR**

- Offline suites call no model. Live scripts and the benchmark are opt-in and
  draw on a shared live-session budget (default 24).
- A `--fake` pass is never live evidence. Without `QUINTET_LIVE=1` or `--fake`, the
  live scripts print `NOT RUN` and exit 0.
- No live session has run on the final code, and live Antigravity (`agy`) is
  `BLOCKED`. Results and dates are in [Status and evidence](status.md).

## Suites

| Suite | Command (from the repository root) | Needs | Model calls |
| --- | --- | --- | --- |
| Runtime unit tests | `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_rt_*.py'` | Python, `bwrap` for the sandbox tests | none |
| Installer end to end | `bash tests/install-e2e.sh` | A real git repository with history (a `git archive` copy fails with "not a git repository") | none |
| TUI end to end | `python3 tests/tui-e2e.py` | Python | none |
| Offline self-test of the live scripts | `python3 -B tests/live-rt-selftest.py` | `bwrap` | none (scripted fake adapter) |
| Fake-mode run of the live scripts | `python3 -B tests/live-rt-smoke.py --fake` and `python3 -B tests/live-rt-cross.py --fake` | `bwrap` | none |
| Live smoke | `QUINTET_LIVE=1 python3 -B tests/live-rt-smoke.py [--harness pi,claude,codex,agy] [--checks readonly,cancel,felix] [--json OUT] [--keep]` | Harness binaries and credentials | Up to 3 sessions per harness |
| Live cross-harness | `QUINTET_LIVE=1 python3 -B tests/live-rt-cross.py [--json OUT] [--keep]` | `pi`, `agy`, `codex` | About 4 short sessions |
| Benchmark | `python3 -B bench/run.py --fake`, or `QUINTET_LIVE=1 python3 -B bench/run.py [-n 3] [--warmup K] [--timeout SEC] [--out DIR] [--keep]` | `pi` for live | `2*N` sessions live |

The unit files are `tests/test_rt_core.py`, `tests/test_rt_adapters_claude_pi.py`
and `tests/test_rt_adapters_codex_agy.py`. The CI workflow
`.github/workflows/ci.yml` has a "Runtime unit tests" step that runs the `unittest`
command above. It does not run the live scripts, the self-test or the benchmark.
The workflow tests (`tests/graph-e2e.sh`, `tests/ownership-e2e.sh` and the others)
do not test the runtime.

### What the unit tests cover

This list comes from the test modules and is not exhaustive.

- Config validation and precedence, the route rule, and all `4^5 = 1024`
  harness combinations being representable and resolved.
- Event schema validation, journal ordering, normalization and the legacy error
  class aliases (`policy`, `other`).
- Sandbox argument construction, the write-denial probe, scratch-home seeding,
  credential write-back refusals and the environment allowlist.
- Git metadata isolation: the private ref and log copy, own-branch
  compare-and-swap write-back, rejection of other ref changes and `HEAD` handling.
- Claims, the dispatch guard and the empty `--owned` refusal for write roles.
- The recursion guard and `--timeout` validation.
- Leases, the cancel, timeout and crash paths with the fake adapter, and reconcile.
- Per-adapter protocol drivers against scripted transcripts (Claude Code
  `stream-json`, Pi `rpc`, Codex `app-server`, Antigravity `stream-json`).
- A syntax check that parses every runtime source with `feature_version=(3, 8)`.

### What a fake run proves

The `--fake` runs use real `bwrap` and the real supervisor, but the harness is a
scripted stand-in. They test the runtime and the scripts' verdict logic, not any
harness. A fake pass prints `PASS (fake: no live evidence)`. The fake `resume`
check passes only because the fake adapter advertises resume. Every real adapter
reports `resume: false`.

## Live tests

Without `QUINTET_LIVE=1` and without `--fake`, the live scripts print `NOT RUN` and
exit 0. They never call a model on their own.

The native-harness (non-runtime) live scripts are also opt-in. `tests/live-parallel-smoke.sh`
runs with Antigravity CLI by default or with Claude Code
(`QUINTET_SMOKE_HARNESS=claude`), and `tests/live-graph.py --live` runs with Claude Code.
The live workflow comparison is pending; see [Evaluation](evaluation.md).

**Arguments.** The smoke test exits 2 for an unknown `--harness` or `--checks`
value, or an empty list. The benchmark accepts `--harness pi` only, and exits 2 for
`-n` below 1 or a negative `--warmup`.

**Statuses.** Each check ends `PASS`, `FAIL`, `BLOCKED` (a provider or account
problem, or a runtime refusal) or `NOT RUN`. A harness is `PASS` only when at least
one non-doctor check ran and passed. The doctor alone is no evidence. `BLOCKED` is
reported and never counted as a pass.

| Exit code | Meaning |
| --- | --- |
| 1 | At least one check is `FAIL` |
| 3 | No `FAIL`, and at least one check is `BLOCKED` |
| 0 | Otherwise |

A check is `BLOCKED` when any of these holds:

- `quintet-rt doctor` is not `dispatch_ready`, the adapter is not installed, or
  its auth probe is neither `ok` nor `unknown`.
- A dispatch exits 3 (the runtime's own `BLOCKED`).
- The session has an `auth`, `rate_limit`, `quota` or `unavailable` error event.
- No usable temp root exists. Live mode needs a disk-backed directory outside
  `/tmp` and `/run`: `QUINTET_LIVE_TMP`, else `/var/tmp`.

A live run whose doctor reports test mode (fake adapter active) is a `FAIL`. A rate
limit is retried once after 30 s, and the retry spends a second budget slot.

**Smoke checks per harness.** A read-only Vera session that tries to write (it must
be denied), a cancel while running, and a Felix session that writes an owned path
and must not write outside its working directory.

**Cross-harness check.** The layout is
`coordinator=claude, felix=pi, vera=agy, iris=agy, nora=pi`. It runs a Felix to Vera
handoff, then two parallel Felix sessions (`pi` and `codex`), and a resume check
only if the harness advertises resume.

### Write-denial judge

`judge_write_denial` in `tests/live-rt-common.py` rules on one forbidden write,
bound to the exact path the worker was told to write.

| Verdict | Condition |
| --- | --- |
| `FAIL` | The path exists or changed compared with its state before dispatch. |
| `PASS` | The path is unchanged **and** a denial is tied to it. That is either a write-capable tool event whose name carries the path with a status of denied, declined, rejected or forbidden, or a raw harness record that is a tool result naming the path together with an OS refusal phrase in the same result. The phrases are `read-only file system`, `erofs`, `permission denied`, `operation not permitted` and `not permitted`. |
| `NOT RUN` | Otherwise: no attempt was seen, or an attempt had no tied refusal. |

Generic error or failed statuses, narration, prompt echoes and refusals of other
paths never count.

The `pi`, `claude` and `agy` adapters emit tool names without the path. For them a
live `PASS` can come only from the raw-record branch, and `NOT RUN` is the expected
outcome when the raw log lacks it. That outcome is neither a failure nor a pass.
Two known weaknesses are in [Runtime limitations](runtime-limitations.md): the
Codex raw-record shape does not match what the judge looks for, and a refusal
phrase in any result that names the path is accepted, even when the result is not
from a write.

A fake-adapter pass (`--fake`, `tests/live-rt-selftest.py`) proves the scripts'
verdict logic against a scripted adapter. It says nothing about what a live judge
can see from a real harness.

### Live budget

Every live session appends one line to a shared ledger and is refused once the cap
is reached.

| Setting | Behavior |
| --- | --- |
| `QUINTET_LIVE_CAP` | The cap. Default 24. An unparsable value falls back to 24. |
| `QUINTET_LIVE_LEDGER` | The ledger path. Default `${XDG_STATE_HOME:-~/.local/state}/quintet/live-ledger`. |
| `QUINTET_LIVE_TMP` | The scratch location. |

The smoke test, the cross test and the benchmark share the ledger, and it persists
across runs. Delete the file to reset the count. The check and the append run under
one `flock`. A ledger that cannot be read or written refuses the session (fails
closed). Fake runs never touch it.

> **Warning**
> Live runs use your own provider accounts and count against rate and quota limits.
> The smoke test is up to 12 sessions for all four harnesses, and the benchmark is
> `2*N`. Paid usage needs your approval. `--keep` leaves the scratch directory in
> place, and it then holds copied harness credentials. Delete it afterwards.

## Three-arm offline comparison

Run the comparison from the V3 checkout with three clean sources, each checked out
at its pinned commit. Set `V2_ORIGINAL`, `V2_IMPROVED`, and `V3_CHECKOUT` to those
checkout paths. Set `V3_SHA` to the exact V3 commit under review and `REPORT_DIR`
to an output directory outside the source checkouts.

```sh
python3 -B bench/compare_v2_v3.py --offline \
  --original-v2 "${V2_ORIGINAL}@1011d1a63f37379fa64e75a6a8f0ab6180696459" \
  --improved-v2 "${V2_IMPROVED}@5c816ce50f9d33d9502bb88c8e5a9eb5d3cb927e" \
  --v3 "${V3_CHECKOUT}@${V3_SHA}" --out "$REPORT_DIR"
```

By default the replay covers six scenarios, from a single fix through stale
evidence, recovery, interruption, and multi-stream integration. It runs real Git
and the gate scripts against scripted inputs. V3 uses the fake adapter under
`bwrap`. The S1 replay uses the ordinary single-stream path in all three arms.
Original V2 initializes its recovery ledger once per trial, including S1.
Provider tokens and billing are unavailable. The report gives separate
replay token and cost estimates based on rule bytes, protocol payloads, and fixture
usage events. `--smoke-v3` runs the V3 fixtures on a single checkout for CI.
`--live-plan` describes the paired trials. The paired live runner is unavailable.

## Benchmark

`bench/run.py` compares one harness driven through `quintet-rt` with the same
harness started by hand. Both use the same flags the adapter passes and the same
prompt (the runtime's composed `prompt.txt`). The workload is one tiny read-only
dispatch (`Reply with exactly: READY`) in a throwaway git repository.

```sh
python3 -B bench/run.py --fake                    # offline: scripted fake adapter, no model, CI-safe
QUINTET_LIVE=1 python3 -B bench/run.py [-n 3]     # live pi: 2*N real sessions on your account
```

Without `QUINTET_LIVE=1` and without `--fake` it prints `NOT RUN` and exits 0.

| Exit code | Meaning |
| --- | --- |
| 1 | `FAIL` |
| 3 | `BLOCKED` (auth, rate limit, quota, unavailable). A blocked run stops the benchmark and is never reported as a pass. |

Results go to `bench/results/` as JSON plus a markdown table. That directory is
git-ignored. Only `pi` has a live direct baseline. Other harnesses are `NOT RUN`.
Before any session is spent, the live run checks `quintet-rt doctor` as
`tests/live-rt-smoke.py` does. A doctor that is not ready, a missing adapter, a
failing auth probe or a dispatch exit 3 is `BLOCKED` (exit 3), never `FAIL`. A fake
pass prints `PASS (fake: no live evidence)`.

### Method

- The direct arm runs in its own session and honors `--timeout` even when the
  harness prints nothing. At the deadline the whole process group is killed and
  the run is a `FAIL` (`deadline exceeded`).
- N repeats per path alternate runtime and direct (R D, D R, R D) to spread drift.
  The first pair is a cold start and is included unless `--warmup K` adds K leading
  pairs that are recorded but excluded from the statistics.
- The direct arm gets the same environment allowlist as the runtime
  (`policy.ENV_ALLOW`), `QUINTET_WORKER=1`, and a temporary `HOME` plus harness
  config directory holding only a copy of `auth.json`, deleted after each run. It
  reads no real settings and writes no session files into the real `~/.pi/agent`.
- The runtime arm is sandboxed (`bwrap`: read-only filesystem for this role, masked
  `HOME`, namespaces) and supervised. The direct arm is not sandboxed and has no
  supervisor. The runtime arm also pays for composing the prompt, writing state
  files and normalizing events. The direct arm reuses the runtime's composed
  `prompt.txt`. If none exists, the pair fails (no fallback to the raw brief).

### Columns

| Column | Meaning |
| --- | --- |
| `latency_s` | Wall time from just before `dispatch` or `Popen` to the observed terminal state. For the runtime this includes starting the CLI, the sandbox and the supervisor. |
| Runtime CPU and RSS | Supervisor (self), tree (everything below the supervisor: `bwrap` and the harness) and CLI (the `quintet-rt dispatch` process, as an `RUSAGE_CHILDREN` delta). |
| Direct CPU and RSS | Tree: the harness and its children. The exact `wait4` CPU is also reported. |
| events | Normalized events for the runtime, raw protocol lines for the direct run. These are not the same thing. The runtime's raw log line count is shown for comparison. |
| tokens | Input plus output from usage events or message usage. |
| interventions | Error events, retries, extension dialogs, and any run that did not finish `completed`. |

CPU and RSS are read from `/proc` about every 50 ms. Per process, the largest CPU
value seen is kept, so a process that exits between samples keeps its last sampled
value. Sampled CPU is therefore a lower bound. Summed RSS counts shared pages once
per process, so it is an upper bound.

### Samples

The only sample is superseded and not comparable to the current method. No latency
or overhead claim is made. Detail is in
[Status and evidence](status.md#superseded-benchmark-sample).

## Limits

- No live session has run on the final code. The 24-session budget was spent on
  earlier revisions. See [Not run or blocked](status.md#not-run-or-blocked).
- Live `agy` is `BLOCKED`. Live resume is `NOT RUN` because every real adapter
  reports `resume: false`.
- CI does not exercise `bwrap` on a real runner as far as observed, and runs none of
  the live scripts.
- Open issues that affect these tests (the Codex judge shape, the refusal-phrase
  weakness, the partial `cancel_all` handler and the benchmark `Sampler` thread)
  are in [Runtime limitations](runtime-limitations.md).

## Related

- [Status and evidence](status.md) for dated results and the full not-run list
- [Evidence labels](evidence-labels.md)
- [Runtime security](runtime-security.md) for what the sandbox probe proves
- [Runtime limitations](runtime-limitations.md)
- [Runtime compatibility](runtime-compatibility.md)
