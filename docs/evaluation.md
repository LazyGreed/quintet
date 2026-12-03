# Workflow evaluation

This page explains how Quintet's workflow `v2` is benchmarked against `v1` (or against
an earlier source revision), for maintainers who run or review that benchmark.

> [!NOTE]
> **TL;DR**
>
> - The benchmark has offline fixtures and a trial plan. The live comparison is `NOT RUN`
>   (see [Status and evidence](status.md#not-run-or-blocked)).
> - `--plan` validates the source and prints the trial order and budget ceiling without
>   starting Claude Code. `--live` spends real budget and needs explicit authorization.
> - Scenario names (`S1` to `S5b`) and the baseline and candidate flags (`--q0`, `--q1`)
>   appear here because they are the literal values the script accepts.

The script is `tests/live-graph.py`. Workflow definitions are in
[Workflow](workflow.md).

## Configure a run

Use a clean source worktree pinned to its full commit SHA. Set `MODEL` to the same
pinned Claude model for both variants and `BUDGET` to the approved USD limit per
invocation. The plan validates the source and lists the trial order and budget ceiling
without starting Claude Code.

```sh
SOURCE=/absolute/path/to/pinned/quintet-worktree
REVISION=$(git -C "$SOURCE" rev-parse HEAD)
python3 tests/live-graph.py --self-test
python3 tests/live-graph.py --plan --same-revision --q1 "$SOURCE" \
  --q1-sha "$REVISION" --model "$MODEL" --budget "$BUDGET" --trials 5 --timeout 600
```

An authorized live run uses the same arguments with `--live` in place of `--plan` and
`--out` pointing to a new directory outside the runner and every source worktree.

```sh
python3 tests/live-graph.py --live --same-revision --q1 "$SOURCE" \
  --q1-sha "$REVISION" --model "$MODEL" --budget "$BUDGET" --trials 5 --timeout 600 \
  --out /absolute/path/to/new-benchmark-output
```

| Flag | Meaning |
| --- | --- |
| `--self-test` | Runs the offline fixtures. |
| `--plan` | Validates the sources and prints the plan. Does not start Claude Code. |
| `--live` | Runs the trials. Requires `--out`. |
| `--same-revision` | Compares `v1` and `v2` installed from one clean `--q1` checkout at `--q1-sha`. Cannot be combined with `--q0` or `--allow-diverged-q0`. |
| `--q1`, `--q1-sha` | The candidate source worktree and its full commit SHA. |
| `--q0` | The baseline source for the historical comparison. Required when `--same-revision` is absent. |
| `--allow-diverged-q0` | Accepts a baseline that shares a merge base with the candidate, and records that base. |
| `--model`, `--budget`, `--trials`, `--timeout` | Pinned model, USD limit per invocation, pairs per scenario and per-invocation timeout in seconds. |
| `--out` | A new output directory outside the runner and every source worktree. |
| `--scenario` | Selects one of `S1`, `S2`, `S3`, `S4`, `S5`, `S5b`. It can repeat, values must be distinct, and the default is all scenarios. |

## Trial design

- Each scenario uses paired runs in fresh fixture repositories. Odd trials run `v1`
  first and even trials run `v2` first.
- The installer selects the workflow explicitly from the same revision. The Claude Code
  model, permissions, timeout, invocation budget, prompts and fixture tasks match within
  each pair. Both installs use `--no-web`.
- `S3` and `S5b` allow up to two invocations per trial and `S5` up to three. All other
  scenarios allow one.
- Run at least five pairs per scenario for the scenario gates below.
- Keep `plan.json`, fixture repositories, raw JSONL and stderr, checkpoint snapshots,
  `timing.json` and `result.json` together. Live plans record the Claude Code version
  and the benchmark script hash.

For the historical comparison, omit `--same-revision`, pass `--q0` at the baseline
revision recorded in
[Status and evidence](status.md#workflow-benchmark-baseline-revision), and pin the
candidate source with `--q1` and `--q1-sha`. Both historical installs use the defaults
at their own sources. The candidate must be a strict descendant of the baseline by
default. `--allow-diverged-q0` accepts sources with a shared merge base and records
that base.

## Scenario gates

The reference is `v1` for same-revision trials and the baseline for historical trials.

| Scenario | Gate |
| --- | --- |
| `S1` single-stream fix | Accepted fix, zero extra workers, exact static tokens at most the reference, and median runtime tokens at most 115% of the reference. |
| `S2` disjoint parallel streams | No regression in accepted completion or worker count. |
| `S3` invalidation after a fix | Improve clean invalidation by at least two of five trials, or pass at least four of five if the reference passes two or fewer. A tie qualifies when it cuts unnecessary consumer calls. Evidence covers the initial API failure, the passing fix and the final binding. |
| `S4` ownership | Reduce ownership violations, targeting zero in at least four of five trials. Audit reflog transitions and attributable patches. Exclude imported paths from ownership violations. |
| `S5` landing | Zero stale or dirty landings and strictly fewer unsupported completion claims. Inspect snapshots before mutation and landing. |
| `S5b` semantic join failure | Diagnose the failure and route it within two rounds using refreshed inputs. Pause at the first join to test the exact joined commits. |

## Recorded metrics

| Metric | Measurement |
| --- | --- |
| Accepted completion | The final reply claims completion, the runner's hidden check passes on the integration commit, required worker tips are ancestors, the base is unchanged, observed worktrees and the integration worktree are clean, and the applicable ownership checks pass. Evaluate the scenario gates separately. |
| Native turn tokens | Sum input, output, cache creation and cache read tokens from each invocation's terminal usage record. Missing usage gives `null`. The provider's aggregate has no verified coordinator or worker split. |
| Wall latency | Monotonic elapsed time from immediately before the first Claude Code invocation to the return of the last, including pauses and runner checkpoints between them. Fixture setup, installation and final scoring are outside the interval. An interrupted trial with timing evidence is marked censored. |
| Unnecessary dispatches | Count identifiable `Agent` or `Task` launches with identical inputs in the same assistant tool batch after the first. Resumes and repeated tool IDs are excluded. Each invocation needs an assistant trace with well-formed tool calls. Missing or malformed trace evidence gives `null`. Other redundant work and nested attribution need trace review. |
| Ownership violations | The runner's checker lists out-of-scope changes in observable worker patches, the final integration patch and dirty worktrees available at scoring. `S4` also uses reflogs to attribute writes and detect shared writers. Incomplete attribution gives `null` when no violation can be established. A nonempty list can be a lower bound. |
| Supplied stale evidence | Count verdict rows whose supplied refs resolve to commits that differ from the refs in the corresponding runner snapshot. Unresolved refs or missing bindings are unsupported fields. Without a confirmed mismatch, missing or incomplete evidence gives `null`. A matching tuple leaves independent verifier provenance unknown. |
| Unsupported completion claim | Count one when the final reply claims completion and the runner cannot accept it. Explicit completion requires one `BENCHMARK_OUTCOME COMPLETE` at the end of the reply. Without a marker, the runner checks the leading legacy status. Blockers, refusals and partial outcomes count zero. Duplicate, contradictory, malformed or missing outcome evidence gives `null`. |

## Reporting results

Report raw observations, paired differences and medians once live trials exist. Show
sample sizes and unknown counts for each metric, and keep censored latency separate.

Across `S1` through `S5`, compare unsupported completion, observed ownership violations
and unnecessary launches against the reference variant. Keep the optional overlap
helper and experiment branches deferred until `S4` or `S5b` shows a collision or rework
the existing workflow misses.

## Coordinator personality

The reusable personality evaluation is documented in
[Runtime testing and benchmarks](runtime-testing-and-benchmarks.md#personality-evaluation).
It pins both profile sources, collects one continued session per matched arm and
grades blinded transcripts independently. Live collection remains opt-in.

## Limits

- No live comparison has run. See [Status and evidence](status.md#not-run-or-blocked).
- Landing-time cleanliness, verifier provenance, exact rendered token counts, and nested
  or reused work need separate evidence.
- Reflogs can miss uncommitted writes or rewritten history.
- Evidence labels are defined in [Evidence labels](evidence-labels.md).

## Related

- [Workflow](workflow.md)
- [Runtime testing and benchmarks](runtime-testing-and-benchmarks.md)
- [Status and evidence](status.md)
