# Documentation index

This page lists every Quintet document, grouped by what you want to do.

> [!NOTE]
> **TL;DR**
>
> - New to Quintet: start with the [quickstart](quickstart.md).
> - Using the optional heterogeneous runtime: read [Runtime limitations](runtime-limitations.md)
>   before the [runtime guide](../runtime/README.md).
> - Every claim carries an [evidence label](evidence-labels.md). Evidence behind the labels
>   is in [Status and evidence](status.md).

## Install

| Page | Use it to |
| --- | --- |
| [Quickstart](quickstart.md) | Install and run a first task in about five minutes. |
| [Install Quintet](install.md) | Choose harness, scope and workflow, and see which files the installer writes. |
| [Model and effort guide](model-guide.md) | Choose models and effort per role. |

## Use

| Page | Use it to |
| --- | --- |
| [Workflow](workflow.md) | Choose coordinator-sequenced V1, adaptive V2, or experimental V4. |
| [Workflow v4 (experimental)](../workflows/v4.md) | Review the experimental Colored Workflow Net orchestration protocol and driver commands. |
| [Peer messaging](peer-messaging.md) | See which harnesses support direct worker handoffs. |
| [Read-only verification](read-only-verification.md) | Understand how read-only roles are restricted and how check evidence is supplied. |
| [Glossary](glossary.md) | Look up a term. |

## Operate the runtime

The runtime is optional. Native-only installs do not use it.

| Page | Use it to |
| --- | --- |
| [Runtime guide](../runtime/README.md) | Configure host account bindings and permissions. Run direct sessions or optional V3 tasks. |
| [Runtime limitations](runtime-limitations.md) | Check harness behavior, installer limits and evidence gaps. |
| [Runtime security](runtime-security.md) | Understand host access, harness controls and workflow guards. |
| [Runtime compatibility](runtime-compatibility.md) | Check requirements, harness versions, and installer flags and rollback. |
| [Runtime testing and benchmarks](runtime-testing-and-benchmarks.md) | Run the test suites, live tests and benchmark. |

## Understand

| Page | Use it to |
| --- | --- |
| [Runtime architecture](runtime-architecture.md) | Learn the components, adapters, session lifecycle and error classes. |
| [Workflow evaluation](evaluation.md) | See the V1/V2 trial design and evidence limits. |
| [Status and evidence](status.md) | See what was observed, what was not run and what is blocked. |
| [Evidence labels](evidence-labels.md) | Learn what `observed`, `code-read`, `unverified`, `NOT RUN` and `BLOCKED` mean. |

## Decisions

| Page | Use it to |
| --- | --- |
| [Decision records](adr/README.md) | Read why the runtime and Workflow v2 are built the way they are. Includes the template and status table. |

## Reference

| Page | Use it to |
| --- | --- |
| [Shared coordinator contract](../AGENTS.md) | Read the rules every harness loads. |
| [Worker profiles](../agents/) | Read the Nora, Felix, Vera and Iris profiles. |
| [Skills](../skills/) | Browse the installed skills. |
| [Benchmark commands](../bench/README.md) | Find the runtime benchmark commands. |
| [V2 vs V4 workflow benchmark](../bench/compare_v2_v4.py) | Run the offline V2 vs experimental V4 real-execution comparison benchmark. |
| [References and acknowledgements](references.md) | Trace where ideas and integrations came from. |
