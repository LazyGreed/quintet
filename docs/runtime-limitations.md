# Runtime limitations and open issues

This page lists the known gaps in the heterogeneous runtime (`quintet-rt`), its
installer, and the live test and benchmark scripts, for operators who decide
whether to rely on them. Items are ordered by priority.

> [!NOTE]
> **TL;DR**
>
> - No priority-0 item was found. The sandbox fails closed, and its probes passed on
>   the development host. See [Runtime security](runtime-security.md).
> - The network is not enforced, and scratch-home credentials are readable by read
>   tools (items 1 and 2).
> - No live session has run on the final code, live `agy` is `BLOCKED`, and live
>   resume is unsupported. See [Status and evidence](status.md#not-run-or-blocked).

Each item was checked against the final code on 2026-11-30. The tag at the end of an
item says how it was established. The tags (`observed`, `code-read`, `unverified`)
and the priorities P0 to P3 are defined in [Evidence labels](evidence-labels.md).
Priority is a judgment about operator impact, not a measurement.

**Contents**

- [P1](#p1)
- [P2](#p2)
- [P3](#p3)
- [Not run or blocked](#not-run-or-blocked)
- [Related](#related)

## P1

1. **Scratch-home credentials are readable by read tools.** The harness needs its
   token at `/tmp/qhome`. A read-only role's `Read` tool, or a prompt-injected
   worker, can therefore read it, and the network is shared. Scope: that harness's
   seeded files only, in a per-session home. Credential write-back is limited to the
   allowlisted names, regular files up to 1 MiB, and is skipped on a failed refresh.
   There is no mitigation beyond that. (`code-read`)
2. **The network is not enforced.** `bwrap --share-net` is required for provider
   APIs. There is no egress filtering, so a worker can reach any host its proxy
   settings and the host network allow. (`code-read`)
3. **Shared `objects/` is read-write, and the own branch accepts any commit.**
   Git-ref isolation gives the worker a private copy of `refs/` and `logs/` and
   writes back only its own branch, by compare-and-swap with `git update-ref`.
   - Any other ref change is discarded, and the session ends `failed` with
     `policy_violation`. A failed or skipped own-branch write-back or `HEAD` restore
     also ends it `failed`.
   - It does not limit what is committed to the own branch, and the object store is
     shared, so a worker can add objects.
   - The reflog copy is discarded and not audited.
   - The ownership gates check the commits afterward. Felix needs a linked
     worktree. (`code-read`)
4. **Codex live write-denial cannot reach `PASS`.** `RESULT_TYPES` in
   `tests/live-rt-common.py` lists the snake_case `command_execution`, but the real
   Codex stream carries `item.type` `commandExecution`. The judge does not recognize
   a Codex command result as a tool result, so the check ends `NOT RUN` (it fails
   safe) instead of `PASS`. Other harnesses are not affected. (`code-read`, from an
   independent review)
5. **`agy` is the least verified harness.** The protocol comes from vendor
   documentation only. Tool restriction is advisory (`--mode plan`, `accept-edits`).
   The Google-account login lives in the OS keyring, which the sandbox hides, so only
   `GEMINI_API_KEY` works ([ADR 0005](adr/0005-agy-api-key-only.md)). Every live
   `agy` check is `BLOCKED`, because the only available key was capped. `agy acp` is
   a possible alternative that was not evaluated. (`code-read`, `unverified`)
6. **Live runs on the final code are `NOT RUN`.** The 24-session live budget was
   spent on earlier revisions. The unit tests, the self-test and the fake-mode runs
   passed, but they are not live evidence. Results and dates are in
   [Status and evidence](status.md#observed-results). (`observed`: offline tests.
   Live: `NOT RUN`.)

## P2

7. **Resume is unsupported on all four real adapters.** Each session gets a fresh
   scratch home, so a harness cannot find an earlier native session. Every adapter
   reports `resume: false`, and only the fake adapter supports it. `quintet-rt
   resume` exits 3 for real sessions. The Codex resume path exists and is tested only
   against a fake server. Live resume is `NOT RUN`. (`code-read`)
8. **`dispatch_ready` stays true for an absent harness binary.**
   - A missing adapter module, a failed probe, or `usable: false` (a version below
     `MIN_VERSION`) makes `doctor` report not ready.
   - When the harness binary is not on `PATH`, the adapters return `binary: null` and
     no `usable` field, so the role is still counted ready. The gap shows only in the
     `binary` field.
   - This holds for `codex` and `agy` too. Their `probe()` returns `binary: None` and
     `auth: "missing"` with no `usable` field, and `cli.py` treats only
     `usable is False` as not ready. The `auth` value does not affect readiness.
   - `dispatch` with an absent binary is refused with `Blocked` (exit 3).
     `validate_spec` (`supervisor.py`) builds the adapter argv and refuses an
     executable that is not found, and the `codex` and `agy` `argv_env` raise
     `Blocked` when the binary is not on `PATH` (verified offline in
     `test_rt_hardening.py`).
   - `doctor --strict` exits 3 whenever `dispatch_ready` is false (default
     `doctor` keeps exit 0 when the sandbox works so `install.sh` is unaffected).

   `doctor` still reports `dispatch_ready` true for `claude`, `pi`, `codex` and
   `agy`. (`code-read`)
9. **`MIN_VERSION` is enforced by `doctor` only.** The minimums (`claude` 2.1.259,
   `codex` 0.172.0, `agy` 1.5.20) are checked in each adapter's `probe()`. `dispatch`
   does not probe, so an older binary starts and fails or misbehaves at runtime.
   Dispatch fails closed on adapter errors, not on version. (`code-read`)
10. **The denial judge can accept a refusal phrase from a non-write result.** A tool
    result that names the told path and contains an OS refusal phrase (for example
    `permission denied` from a read) counts as the write denial if the same result
    holds both. A read of the path that is denied for another reason can therefore
    yield `PASS`. (`code-read`, from an independent review)
11. **Pi result shapes are unverified against the real stream.** The `pi` adapter and
    the judge were exercised with synthetic fixtures only. Pi's live tool-result
    records may differ. (`unverified`)
12. **Codex `check_thread` accepts omitted fields.** The adapter verifies the echoed
    sandbox `type`, `approvalPolicy` and `approvalsReviewer`. It treats an omitted
    `networkAccess` or `cwd` as acceptable, and a `writableRoots` of `null` as an
    empty list. `bwrap` remains the boundary, so this weakens only the defense in
    depth. (`code-read`)
13. **`--owned` is advisory inside a session.** The core refuses an empty `--owned`
    for write roles, and it refuses a dispatch whose paths overlap an active claim
    (glob-aware). A session without a supervisor, or a claim without a session
    record, still counts as active for 30 s. The paths are also written into the
    prompt header, but the sandbox binds the whole working directory read-write for
    Felix. The ownership gates catch violations afterward. (`code-read`)
14. **The recursion guard covers only runtime-launched workers.** The guard variables
    are `QUINTET_WORKER` and `QUINTET_SESSION_DIR`. Any non-empty value, including
    `0`, counts. `dispatch`, `resume`, `cancel` and `reconcile` then exit 3. Native
    Bash subagents of a native coordinator do not carry them, so the guard does not
    stop those from calling `quintet-rt dispatch`. It is a CLI check, not a sandbox
    rule ([ADR 0007](adr/0007-recursion-guard.md)). (`code-read`)
15. **`harness.stderr` and `supervisor.log` are not redacted.** Redaction covers
    `events.jsonl` and `raw.jsonl` only. A harness that prints a token on stderr
    leaves it in the session directory, which the operator can read. (`code-read`)
16. **Fixed in hardening round (`code-read`, `observed` offline):** project-config
    `account` allow-listing and control-character validation, moved to
    [Status and evidence](status.md#hardening-round-reviewer-findings-fixed).
    (Follow-up: `install.sh --scope project --account ...` without a global
    `runtime.json` now triggers `ConfigError` in `doctor`, so `tests/install-e2e.sh`
    awaits an integration update.)
17. **Project config cannot serve a write role whose working directory contains it.**
    `guard_cwd` refuses it, also for the global config path. Use a separate worktree
    outside the project or a global install. This is intended. It is listed because
    it surprises operators who run Felix in the project root. (`code-read`)
18. **Installer: an unreadable `runtime.json` crashes `cfg-state`.** `act_cfg_state`
    hashes the file with no handler, so an owner-unreadable `runtime.json` ends the
    installer step with a Python traceback instead of a message. (`code-read`)
19. **Installer: `chmod u+r` can follow a symlink.** `rt_put_atomic` refuses a
    symlinked destination before it restores the owner bits. The check and the
    `chmod` are separate steps, and `chmod` follows a symlink swapped in between. A
    symlinked parent is caught only by the earlier `rt_nolink` walk. The swap was not
    tried. (`code-read`, `unverified`)
20. **Installer: a trailing slash in `XDG_DATA_HOME` overruns the symlink walk.**
    `rt_nolink` stops when the path equals the stop directory (`$XDG_DATA_HOME` or the
    config home). With a trailing slash the strings never match, so the walk continues
    to `/` and refuses any symlinked ancestor. It fails closed. (`code-read`)

## P3

21. **`cancel_all` in the live test helper can raise.** The poll loop reads
    `session.json` without a handler (`tests/live-rt-common.py`), so an unreadable
    file raises during cleanup. The first pass over the sessions does catch `OSError`
    and `ValueError`. (`code-read`, from an independent review)
22. **V3 preserves abandoned task worktrees.** Merge conflicts block trial or
    integration assembly. The runtime keeps the linked worktrees and recovery
    records for inspection. Resolving conflicts and merging the target branch
    require coordinator action.
23. **The TUI install target list has no Codex entry.** The checkboxes offer `pi`,
    `claude` and `antigravity` only. The routing screen (`r`) cycles a role through
    `pi`, `claude`, `codex` and `agy`. To install for Codex, use `--harness codex`.
    (`code-read`)
24. **Early project installs are not migrated.** Project installs from an
    intermediate installer build kept runtime code inside the project. The later
    installer writes it under the user data path and does not move or remove the old
    copy. Only trees built from that build are affected. (`code-read`)
25. **Codex `--disable` feature names.** The adapter disables `multi_agent`,
    `multi_agent_v2`, `plugins`, `apps`, `hooks`, `browser_use` and `computer_use`,
    with `--strict-config`. Codex 0.172.0 accepted the names at start (`observed` on
    an earlier revision). What each flag changes in a real turn is `unverified`.
26. **Codex binary realpath under `bwrap`.** The adapter passes the resolved path of
    the `codex` binary because a `PATH` lookup inside the sandbox was a concern. A
    failure from a bare-name install was not reproduced. (`unverified`)
27. **Codex's own sandbox nested in `bwrap`.** `unverified` (adapter docstring). A
    nested failure would show as failed commands, not weaker isolation.
28. **Resource limits are partial.** `raw.jsonl` is capped at 64 MiB and the fallback
    `result_text` at 1 Mi characters. The wall-clock timeout defaults to 3600 s and
    must be positive and finite. CPU, memory and disk are not bounded. (`code-read`)

## Not run or blocked

The full list, with reasons, is in
[Status and evidence](status.md#not-run-or-blocked). In short:

| Item | Label |
| --- | --- |
| Live runs on the final code (`pi`, `claude`, `codex`) | `NOT RUN` |
| Live `agy` | `BLOCKED` |
| Live resume | `NOT RUN` |
| Python 3.8 interpreter | `NOT RUN` |
| macOS | `BLOCKED` |
| CI with a real `bwrap` | `NOT RUN` |
| Byte-for-byte compatibility of native-only Pi installs with the pre-runtime installer | `NOT RUN` |

The three-arm provider trial is also `NOT RUN`. Pi `group/free` is the required
model for every arm. Model identity in coordinator and worker environments, account
readiness, and provider billing are unverified. In the offline profiler,
subprocess totals cover the instrumented launch points. Shell descendants that do
not run traced Git or Python remain outside the count. See the
[measurement and trial protocol](runtime-testing-and-benchmarks.md#profile-a-replay).

## Related

- [Evidence labels](evidence-labels.md)
- [Status and evidence](status.md)
- [Runtime security](runtime-security.md)
- [Runtime compatibility](runtime-compatibility.md), including the
  [instruction size limits](runtime-compatibility.md#instruction-size-limits)
