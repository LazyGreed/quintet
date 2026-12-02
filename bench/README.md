# Runtime benchmark

`bench/run.py` compares one harness driven through `quintet-rt` with the same harness
started by hand. The method, columns, exit codes, live-session budget and sampling
caveats are in
[Runtime testing and benchmarks](../docs/runtime-testing-and-benchmarks.md#benchmark).

```sh
python3 -B bench/run.py --fake                    # offline: scripted fake adapter, no model, CI-safe
QUINTET_LIVE=1 python3 -B bench/run.py [-n 3]     # live pi: 2*N real sessions on your account
```

> [!NOTE]
> Without `QUINTET_LIVE=1` and without `--fake`, it prints `NOT RUN` and exits 0. A fake
> pass is not live evidence. Results go to `bench/results/`, which is git-ignored.
