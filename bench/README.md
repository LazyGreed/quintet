# Runtime benchmark

`bench/run.py` compares one harness driven through `quintet-rt` with the same harness
started by hand. The method, columns, exit codes, live-session budget and sampling
caveats are in
[Runtime testing and benchmarks](../docs/runtime-testing-and-benchmarks.md#benchmark).

```sh
python3 -B bench/run.py --fake                    # offline: scripted fake adapter, no model
QUINTET_LIVE=1 python3 -B bench/run.py [-n 3]     # live pi: 2*N real sessions on your account
```

> [!NOTE]
> Without `QUINTET_LIVE=1` and without `--fake`, it prints `NOT RUN` and exits 0. A fake
> pass is not live evidence. Results go to `bench/results/`, which is git-ignored.

## Benchmark test opt-in

Default runtime unit tests skip benchmark replays, replay profiling and isolated
probe execution. To include those tests, set `QUINTET_BENCH_TESTS=1`. The probe
checks require working `bwrap` and system Python.

```sh
QUINTET_BENCH_TESTS=1 python3 -B -m unittest discover -s tests -p 'test_rt_bench_compare.py'
QUINTET_BENCH_TESTS=1 python3 -B tests/live-rt-selftest.py
```

For `live-rt-selftest.py`, the opt-in adds the offline `bench/run.py` smoke and
direct-arm deadline checks. Both commands use offline fixtures for benchmark execution.
