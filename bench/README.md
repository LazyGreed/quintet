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
Results are written to `bench/results/` as JSON plus a markdown table; that directory is git-ignored. Live runs
count against `QUINTET_LIVE_CAP` / `QUINTET_LIVE_LEDGER` (see `tests/live-rt-common.py`). Only `pi` has a live direct
baseline; other harnesses are NOT RUN here.

## Method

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

## Sample (superseded, not comparable to the current direct arm)

One earlier live run (pi 1.7.0, N=3, 2026-11-29, 6 sessions, all passed, 0 interventions) measured the direct arm
with the user's real HOME and `~/.pi/agent`, which the current script no longer does. It is kept only to show the
order of magnitude (runtime about 2.4 s mean latency vs direct about 2.2 s, ranges overlapping; supervisor about
0.05 s CPU and 22 MB RSS; dispatch CLI about 0.07 s CPU). A fresh live run with the current method has NOT been
made (the live session cap for the task was exhausted), so no current sample is committed.
