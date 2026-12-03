# Runtime limitations and open issues

The optional runtime launches trusted processes with the operator's permissions.
The host filesystem, Git metadata, home directory, environment, local services and
network are accessible subject to the OS and the selected harness's own controls.
Linked worktrees, ownership claims, checkout snapshots and the recursion guard serve
coordination and verification. See [Runtime security](runtime-security.md).

## P1

- **Live behavior remains unverified.** Direct native continuation and opt-in
  permission modes have source and offline fixture evidence. Live sessions on the
  trusted-host runtime and macOS checks are `NOT RUN`. The historical Antigravity
  live trial was `BLOCKED` by a capped API key. See [Status and evidence](status.md).
- **Antigravity policy is advisory.** `plan`, `accept-edits` and settings deny rules
  are harness controls. `stream-json` and `--conversation` are unverified in a live
  turn. A host login may be available, and `doctor` can check only for the presence
  of `GEMINI_API_KEY`, not the OS login or account quota.

## P2

- **`doctor` checks launch prerequisites.** Routed roles with missing binaries,
  unsupported versions or failed probes make `dispatch_ready` false. Probe auth
  hints may reflect the default configuration. The runtime does not check provider
  access or quota. Dispatch probes the routed harness, checks its minimum version
  when one is defined and validates the run spec.
- **Harness controls vary.** Pi offers its role tool list. Codex requires the thread
  reply to echo the requested working directory (`cwd`) and sandbox type. Read-only
  permits absent or empty writable roots. In role mode, `turn/start` requests
  network access. A live turn under these controls is `NOT RUN`.
- **Claims and the recursion guard cover Quintet commands.** `--owned` blocks
  overlapping dispatches. Prompt instructions and post-run ownership gates cover
  writes. Direct harness launches and native subagents fall outside the recursion
  guard. See [Runtime security](runtime-security.md#workflow-guards).
- **Orphaned write sessions.** Reconciliation on Linux uses a pidfd and
  `PIDFD_SIGNAL_PROCESS_GROUP` to stop a harness leader whose recorded Linux
  start-time token still matches. A legacy session with a live child PID and no
  Linux start-time token, a surviving process group without a verifiable leader,
  or unreadable procfs requires operator cleanup before an overlapping dispatch
  can proceed. Confirm the group is gone and retry reconciliation. The runtime
  does not signal by numeric PID or process group as a fallback.
- **Config and logs.** A write-role working directory cannot contain a global or
  project runtime config. Use a separate linked checkout under the project's `.wt`
  with project scope. Log redaction covers known literals and cannot cover every secret
  a host process can read.

## P3

- **Early project installs.** Older project-local runtime copies can remain after
  reinstall. See [Migration, rollback, uninstall](runtime-compatibility.md#migration-rollback-uninstall).
- **Task recovery.** A merge conflict blocks trial or integration assembly. V3
  preserves worktrees and recovery records for inspection. Final target merges
  still require approval.
- **Resource limits.** `raw.jsonl` is capped at 64 MiB. The fallback result is
  capped at 1 Mi characters. Wall-clock timeouts default to 3600 s. CPU, memory and
  disk use outside these log limits are unbounded by the runtime.

## Process support

Linux launch and cancellation need readable procfs, POSIX process groups and
Unix sockets. Dispatch reports the missing capability and does not launch the
supervisor. A live supervisor sees its cancellation marker without a direct PID
signal. Orphan recovery additionally needs `os.pidfd_open`,
`signal.pidfd_send_signal`, poll and kernel support for process-group signaling.
When any of those is absent while the group still exists, reconciliation names
the missing capability and leaves ownership held until the operator confirms
that the group has stopped.

Non-Linux POSIX launch and cancellation were checked by forcing the non-Linux
identity path on Linux. They use POSIX process groups, Unix sockets and `ps`
with readable `stat` and `lstart` fields. That check does not establish native
macOS behavior. Non-Linux orphan recovery has no automatic signaling path.
Reconciliation reports that it requires Linux pidfds and waits for manual
confirmation that the group is gone.

## Not run or blocked

[Status and evidence](status.md#not-run-or-blocked) records the full list, including
native-only Pi byte compatibility and the Python 3.8 interpreter check. The
[three-arm provider trial](runtime-testing-and-benchmarks.md#matched-pi-trial-preparation)
remains `NOT RUN`. Model identity, account readiness and billing are unverified.
The historical profiler covered its instrumented launch points. Shell descendants
that ran neither traced Git nor instrumented Python fell outside the count.
Native macOS process-group, Unix-socket, `ps` and launch behavior remains
`NOT RUN`. The non-Linux path above is a Linux simulation, not a macOS run.
