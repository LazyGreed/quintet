<div align="center">

# Quintet

**A coordinator and four worker roles that run coding tasks through native subagents.**

<a href="docs/install.md"><img alt="Harnesses: Pi, Claude Code, Antigravity, Codex" src="https://img.shields.io/badge/harnesses-Pi%20%7C%20Claude%20Code%20%7C%20Antigravity%20%7C%20Codex-informational"></a>
<a href="docs/workflow.md"><img alt="Default workflow: v2" src="https://img.shields.io/badge/default%20workflow-v2-informational"></a>
<a href="docs/runtime-limitations.md"><img alt="Runtime: experimental" src="https://img.shields.io/badge/runtime-experimental-orange"></a>
<a href="docs/runtime-security.md"><img alt="Runtime: trusted host execution" src="https://img.shields.io/badge/runtime-trusted%20host-lightgrey"></a>
<a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache%202.0-blue"></a>

[Quickstart](docs/quickstart.md) · [Install](#install) · [Workflows](#choose-a-workflow) · [Runtime](#optional-heterogeneous-runtime) · [Docs](docs/README.md)

</div>

Quintet is a coordinator and four worker roles that run coding tasks through native
subagents in Pi, Claude Code, Antigravity CLI and Codex. It is for people who already use
one of these harnesses and want delegation, independent review and explicit evidence. It
is not a hosted service, and it does not replace your harness or its model settings.

## Status

> [!WARNING]
> Offline coverage includes the installer, ownership gates and scripted runtime adapters.
> Live sessions and native continuation on the trusted-host runtime, the live workflow
> comparisons, and macOS validation are `NOT RUN`. The earlier Antigravity live trial
> was `BLOCKED`. See [Status and evidence](docs/status.md).

## Install

```sh
git clone https://github.com/LazyGreed/quintet.git
cd quintet
./install.sh
```

Choose harness, scope and workflow (`v2` is the default) in the terminal UI. For scripts,
pass `--harness pi|claude|antigravity|codex`, `--scope global|project` and
`--workflow v1|v2|v4`, and add `--dry-run` to preview. Restart the harness afterward. Pi
needs Pi 1.1.0 or later, Python 3 and two pinned packages. Options, paths, Pi
prerequisites and rollback are in [Install Quintet](docs/install.md). Name, project
identity, and the optional private profile are in
[Coordinator name and style](docs/install.md#coordinator-name-and-style).

### First task in five minutes

1. Preview the install:

   ```sh
   ./install.sh --harness claude --scope global --workflow v2 --no-tui --dry-run
   ```

   Expected output: a `WORKFLOW v2` line, one `WRITE <path>` line per file the installer
   would write, the web and model notes, and `DONE`. No file is written.
2. Rerun without `--dry-run`, then restart Claude Code.
3. Describe a small task with a runnable check. The coordinator states one acceptance
   condition, Felix implements, Vera reviews consequential diffs, and the final message
   starts with `DONE`, `PARTIAL` or `BLOCKED`.

See the [quickstart](docs/quickstart.md).

## How it works

| Role | Responsibility | Access |
| --- | --- | --- |
| **Coordinator** (Denia by default) | Delegates, sequences work and verifies | Main session |
| **Nora** | Researches contracts and root causes | Read-only |
| **Felix** | Implements changes and runs focused checks | Owned paths |
| **Vera** | Independently reviews diffs and evidence | Read-only |
| **Iris** | Checks acceptance and smoke behavior | Read-only |

```mermaid
flowchart TD
  A["Shared: define acceptance and assign roles"] --> B{"Task path"}
  B -->|"Routine single stream"| S["Felix implements, review by risk"]
  B -->|"v1"| V1["Denia sequences named dependency handoffs"]
  V1 --> D1["Ownership check and independent Vera diff verdict"]
  D1 --> I1["Land verified streams and run a separate combined check"]
  B -->|"v2"| V2["DAG: check ownership, inputs, and readiness"]
  V2 --> D2["Ownership check and revision-bound Vera verdict"]
  D2 -->|"Evidence stale"| T2["Trial recheck, edit if needed"]
  T2 --> D2
  D2 -->|"Verdicts current"| I2["Land streams and run revision-bound join"]
  S --> R["Shared: report evidence, gaps, and approvals"]
  I1 --> R
  I2 --> R
```

*Native workflow paths. Final merge, push and deployment need
your explicit approval.*

## Choose a workflow

| Task | Workflow | What it does |
| --- | --- | --- |
| Routine single stream | Either | Felix implements. Review is by risk. |
| Coordinator-sequenced work | [V1](workflows/v1.md) | The native coordinator sequences named handoffs and checks actual diffs. |
| Adaptive verification (default) | [V2](workflows/v2.md) | The native coordinator uses a single-stream fast path, whole-plan gates for independent streams, or dependency gates and scoped recovery as needed. Supports disconnected and connected multi-project repos ([ADR 0009](docs/adr/0009-multi-project-federation.md)). |
| Runtime-managed tasks (experimental) | [V3](runtime/README.md#v3-task-orchestration) | Experimental: `quintet-rt task` advances stages and runs V2 gates. The coordinator launches any native roles and attaches their evidence. |
| Colored Workflow Net (experimental) | [V4](workflows/v4.md) | Experimental: compiles V2 stream manifests into a Colored Workflow Net with polynomial pre-flight soundness (`v4-net.py`), an append-only marking ledger (`v4-ledger.py`), early-cutoff contract invalidation, and federated Saga landing (`v4-driver.py`; [ADR 0010](docs/adr/0010-colored-workflow-net-orchestration.md)). |

The installer accepts `--workflow v1|v2|v4` (`v2` is the default; `v4` is experimental). V3 (experimental) is available through
`--with-runtime` or a routed install. All workflows place linked checkouts
under `<primary-project>/.wt/<task-id>/`. See [Checkout placement](docs/workflow.md#checkout-placement)
and [Model guide](docs/model-guide.md).

## Optional: heterogeneous runtime

By default every role is a native subagent of the coordinator's harness. The optional
`quintet-rt` launches workers as trusted host processes and lets a binding select a
harness, model, effort or host account. For example, Claude Code can coordinate with
Felix on Pi.

> [!IMPORTANT]
> Read [Runtime limitations](docs/runtime-limitations.md) first, then the
> [runtime guide](runtime/README.md).

## Limitations and security

> [!CAUTION]
> Routed workers inherit the operator's environment and network access. `permissions`
> defaults to `role`. Harness controls vary, and `bypass` opts a routed binding into
> the harness's supported bypass mode. Worktree leases, ownership gates and the recursion
> guard coordinate trusted workers. Host filesystem isolation depends on controls outside
> these guards.

See [Runtime limitations](docs/runtime-limitations.md),
[Runtime security](docs/runtime-security.md) and
[Read-only verification](docs/read-only-verification.md).

## Checks

```sh
bash tests/install-e2e.sh
python3 tests/tui-e2e.py
bash tests/workstream-e2e.sh
python3 tests/live-graph.py --self-test
python3 -m unittest discover -s tests -p 'test_rt_*.py'
python3 -m unittest tests/test_v2_workspace.py tests/test_v2_contract.py tests/test_v2_federation.py
python3 -m unittest discover -s tests -p 'test_v4_*.py'
python3 -m unittest tests/test_v2_v4_bench.py
```

These checks use offline fixtures and call no model. See
[Runtime testing and benchmarks](docs/runtime-testing-and-benchmarks.md) for the live
budget, historical measurements and benchmark compatibility.

## Documentation and license

- [Documentation index](docs/README.md), [decision records](docs/adr/README.md) and
  [references](docs/references.md).
- [Shared contract](AGENTS.md), [worker profiles](agents/) and [skills](skills/),
  including Alien Science Ideation (installed by default, loaded only on explicit
  request) and the weight-space network audit.

[Apache License, Version 2.0](LICENSE) · [Copyright notice](NOTICE)
