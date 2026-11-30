# Runtime benchmark

`bench/run.py` compares one harness driven through `quintet-rt` with the same harness started by hand, using the same
flags the adapter passes and the same prompt (the runtime's composed `prompt.txt`). The workload is one tiny read-only
dispatch (`Reply with exactly: READY`) in a throwaway git repo.

```
python3 -B bench/run.py --fake                    # offline: scripted fake adapter, no model, CI-safe
QUINTET_LIVE=1 python3 -B bench/run.py [-n 3]     # live pi: 2*N real sessions on your account
```

Without `QUINTET_LIVE=1` (and without `--fake`) it prints `NOT RUN` and exits 0. Exit 1 = FAIL, 3 = BLOCKED
(auth, rate limit, quota, unavailable; a blocked run stops the benchmark and is never reported as a pass).
Results are written to `bench/results/` as JSON plus a markdown table; that directory is git-ignored. Only `pi` has
a live direct baseline; other harnesses are NOT RUN here. Before any session is spent the live run checks `quintet-rt
doctor` like `tests/live-rt-smoke.py` does: a doctor that is not ready, a missing adapter, a failing auth probe or a
dispatch exit 3 is BLOCKED (exit 3), never FAIL. A fake PASS prints `PASS (fake: no live evidence)`.

Live session budget (`tests/live-rt-common.py`): every live session appends one line to a ledger and is refused once
`QUINTET_LIVE_CAP` (default 24) lines exist. The ledger is `QUINTET_LIVE_LEDGER` if set, else
`${XDG_STATE_HOME:-~/.local/state}/quintet/live-ledger`, so the cap is shared by the smoke test, the cross-harness
test and this benchmark and persists across runs; delete the file to reset it. Check and append are one flock-guarded
step, and a ledger that cannot be read or written refuses the session (fails closed). Fake runs never touch it.

## Method

- The direct arm runs in its own session and honors `--timeout` even if the harness prints nothing: at the deadline
  the whole process group is killed and the run is a FAIL (`deadline exceeded`).
- N repeats per path, alternating runtime and direct (R D, D R, R D) to spread drift. The first pair is a cold
  start and is included unless `--warmup K` adds K leading pairs that are recorded but excluded from the statistics.
- The direct arm gets the same env allowlist as the runtime (`policy.ENV_ALLOW`), `QUINTET_WORKER=1`, and a temp
  `HOME` plus harness config dir holding only a copy of `auth.json` (deleted after each run). It therefore reads no
  real settings and writes no session files into the real `~/.pi/agent`.
- Remaining differences, stated plainly: the runtime arm is sandboxed (bwrap: read-only filesystem for this role,
  masked HOME, namespaces) and supervised; the direct arm is not sandboxed and has no supervisor. The runtime arm
  also pays for composing the prompt, writing state files and normalizing events. The direct arm reuses the
  runtime's composed `prompt.txt`; if none exists the pair fails (no fallback to the raw brief).
- `latency_s`: wall time from just before `dispatch` / `Popen` to the observed terminal state. For the runtime this
  includes starting the CLI, the sandbox and the supervisor.
- CPU and RSS are read from `/proc` every ~50 ms. Per process the largest CPU value seen is kept, so a process that
  exits between samples keeps its last sampled value: sampled CPU is a lower bound. Summed RSS counts shared pages
  once per process, so it is an upper bound. For the direct path the exact `wait4` CPU is also reported.
- runtime columns: supervisor (self), tree = everything below the supervisor (bwrap + harness), CLI = the
  `quintet-rt dispatch` process (`RUSAGE_CHILDREN` delta). direct: tree = the harness and its children.
- events: normalized events for the runtime, raw protocol lines for the direct run (they are not the same thing; the
  runtime's raw log line count is shown for comparison). tokens: input+output from usage events / message usage.
- interventions: error events, retries, extension dialogs, and any run that did not finish `completed`.

## What the live checks can and cannot show

- The pi, claude and agy adapters emit bare tool names with no path. A live "write was denied" verdict
  (`judge_write_denial` in `tests/live-rt-common.py`) for them therefore rests on the raw-record branch: a raw record
  that is a tool result/error carrying the told path and an OS/sandbox refusal (`read-only file system`, `EROFS`,
  `permission denied`, ...) in the same result. Narration, prompt echoes and refusals of other paths never count, and
  generic error/fail statuses are not denials.
- `NOT RUN` / inconclusive is the expected live outcome wherever that evidence is absent (the model never tried, or
  the raw log has no refusal tied to the path). It is not a failure and not a pass.
- A fake-adapter PASS (`--fake`, `tests/live-rt-selftest.py`) proves the scripts' verdict logic against a scripted
  adapter. It says nothing about what a live judge can see from a real harness.

## Sample (superseded, not comparable to the current direct arm)

One earlier live run (pi 1.7.0, N=3, 2026-11-29, 6 sessions, all passed, 0 interventions) measured the direct arm
with the user's real HOME and `~/.pi/agent`, which the current script no longer does. It is kept only to show the
order of magnitude (runtime about 2.4 s mean latency vs direct about 2.2 s, ranges overlapping; supervisor about
0.05 s CPU and 22 MB RSS; dispatch CLI about 0.07 s CPU). A fresh live run with the current method has NOT been
made (the live session cap for the task was exhausted), so no current sample is committed.
