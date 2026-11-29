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

- N repeats per path, alternating runtime and direct (R D, D R, R D) to spread drift.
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

## Sample (one clean live run, pi 1.7.0, N=3, 2026-11-29)

All 6 sessions passed with 0 interventions. Cells are mean (min-max).

| metric | runtime | direct |
|---|---|---|
| latency (s) | 2.41 (2.30-2.61) | 2.22 (1.92-2.78) |
| supervisor CPU (s) | 0.047 (0.040-0.050) | n/a |
| supervisor peak RSS (MB) | 22.11 (22.02-22.18) | n/a |
| harness tree CPU, sampled (s) | 0.440 (0.430-0.450) | 0.380 (0.370-0.390) |
| harness tree peak RSS (MB) | 132.15 (128.88-134.49) | 118.85 (117.20-121.41) |
| harness CPU, exact wait4 (s) | n/a | 0.419 (0.413-0.424) |
| dispatch CLI CPU (s) | 0.071 (0.068-0.074) | n/a |
| events | 4 normalized (raw log 16 lines) | 16 raw lines |
| tokens (in+out) | 2041 (2041-2041) | 2599 (210-7378) |

Reading it: the runtime added roughly 0.2 s of latency on a ~2 s run, about 0.05 s CPU in the supervisor plus
0.07 s in the CLI, and about 22 MB RSS for the supervisor. The latency ranges overlap, so with N=3 the latency
difference is not established. The direct token counts varied (7378, then 210 twice); the cause was not
investigated (provider-side caching is a guess), so tokens are not a like-for-like comparison.
