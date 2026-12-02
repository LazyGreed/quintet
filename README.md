<div align="center">

# Quintet

**A coordinator and four worker roles that run coding tasks through native subagents.**

<a href="docs/install.md"><img alt="Harnesses: Pi, Claude Code, Antigravity, Codex" src="https://img.shields.io/badge/harnesses-Pi%20%7C%20Claude%20Code%20%7C%20Antigravity%20%7C%20Codex-informational"></a>
<a href="docs/workflow.md"><img alt="Default workflow: v2" src="https://img.shields.io/badge/default%20workflow-v2-informational"></a>
<a href="docs/runtime-limitations.md"><img alt="Runtime: experimental" src="https://img.shields.io/badge/runtime-experimental-orange"></a>
<a href="docs/runtime-compatibility.md"><img alt="Runtime platform: Linux with bwrap" src="https://img.shields.io/badge/runtime%20platform-Linux%20%2B%20bwrap-lightgrey"></a>
<a href="docs/adr/0001-stdlib-python-no-daemon.md"><img alt="Runtime: Python 3 standard library only" src="https://img.shields.io/badge/runtime-Python%203%20stdlib-blue"></a>

[Quickstart](docs/quickstart.md) · [Install](#install) · [Workflows](#choose-a-workflow) · [Runtime](#optional-heterogeneous-runtime) · [Docs](docs/README.md)

</div>

Quintet is a coordinator and four worker roles that run coding tasks through native
subagents in Pi, Claude Code, Antigravity CLI and Codex. It is for people who already use
one of these harnesses and want delegation, independent review and explicit evidence. It
is not a hosted service, and it does not replace your harness or its model settings.

## Status

> [!WARNING]
> - Native-only use (the default) is covered by the offline tests: installers, terminal
>   UI and ownership gates. **NOT RUN:** Pi native-only byte-compatibility with the
>   pre-runtime installer ([status](docs/status.md)).
> - The optional runtime (`quintet-rt`) needs Linux and `bwrap` and has known gaps. Treat
>   it as experimental.
> - **NOT RUN:** no live harness session has run on the runtime's final code, and the
>   live `v1` versus `v2` comparison has not run.
> - **BLOCKED:** live Antigravity (`agy`) checks were not completed.
> - Resume is unsupported on every real adapter. The sandbox does not enforce the network.
>
> Evidence: [Status and evidence](docs/status.md). Labels:
> [Evidence labels](docs/evidence-labels.md).

## Install

```sh
git clone https://github.com/LazyGreed/quintet.git
cd quintet
./install.sh
```

Choose harness, scope and workflow (`v2` is the default) in the terminal UI. For scripts,
pass `--harness pi|claude|antigravity|codex`, `--scope global|project` and
`--workflow v1|v2`, and add `--dry-run` to preview. Restart the harness afterward. Pi
needs Pi 1.1.0 or later, Python 3 and two pinned packages. Options, paths, Pi
prerequisites and rollback are in [Install Quintet](docs/install.md).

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

*Figure: the shared task path and both workflows. Final merge, push and deployment need
your explicit approval.*

## Choose a workflow

| Task | Workflow | What it does |
| --- | --- | --- |
| Routine single stream | Either | Felix implements. Review is by risk. |
| Parallel work with simple handoffs | [`v1`](workflows/v1.md) | The coordinator sequences named handoffs and reviews actual diffs. |
| Parallel work with dependencies | [`v2`](workflows/v2.md) | A dependency graph with `ready`, `invalidate` and `join` gates and a recovery ledger. |

Details: [Workflow](docs/workflow.md) and [Model guide](docs/model-guide.md).

## Optional: heterogeneous runtime

By default every role is a native subagent of the coordinator's harness. The runtime,
`quintet-rt`, lets a role run on a different harness, model, effort or account (for
example, Claude Code coordinating with Felix on Pi) inside a sandbox that fails closed.

> [!IMPORTANT]
> Read [Runtime limitations](docs/runtime-limitations.md) first, then the
> [runtime guide](runtime/README.md).

## Limitations and security

> [!CAUTION]
> The sandbox enforces filesystem scope only. The network is shared, and a worker can read
> its own harness credentials. Read-only roles use native tool controls that are advisory
> or unverified on some harnesses, and path ownership is advisory inside a session.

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
```

These run offline (Pi mocked, fake adapters) and call no model. Live scripts and the
benchmark are opt-in and spend a shared budget. See
[Runtime testing and benchmarks](docs/runtime-testing-and-benchmarks.md).

## Documentation and license

- [Documentation index](docs/README.md), [decision records](docs/adr/README.md) and
  [references](docs/references.md).
- [Shared contract](AGENTS.md), [worker profiles](agents/) and [skills](skills/),
  including Alien Science Ideation (installed by default, loaded only on explicit
  request) and the weight-space network audit.

> [!NOTE]
> License: the repository has no license file. Do not assume a license.
