# Runtime limitations and open issues

Known gaps in the heterogeneous runtime (`quintet-rt`), its installer, and the
live test and benchmark scripts, ordered by priority. Each item was checked
against the hardened refs (core `4149f06`, adapters `a84a049` and `e8ff4c6`,
installer `0d78437`, tests and bench `0cd8d00`) on 2026-11-30. Labels:

- **observed**: reproduced by running it.
- **code**: read from source only, not run.
- **unverified**: no evidence either way.
- **reported**: found by independent review of the code and not re-run here.

Priorities are a judgment about operator impact:

- P0: breaks a stated safety guarantee in normal use.
- P1: weakens a boundary or blocks a documented use.
- P2: wrong or surprising behavior with a workaround.
- P3: polish, or a concern not reproduced.

No P0 item was found. The sandbox fails closed and the probes passed on the
development host; see [runtime-security.md](runtime-security.md).

## P1

1. **Scratch-home credentials are readable by read tools.** The harness needs
   its token at `/tmp/qhome`, so a read-only role's `Read` tool, or a
   prompt-injected worker, can read it, and the network is shared. Scope: that
   harness's seeded files only, in a per-session home. Credential write-back
   is limited to the allowlisted names, regular files up to 1 MiB, and is
   skipped on a failed refresh. No mitigation beyond that. (code)
2. **The network is not enforced.** `bwrap --share-net` is required for
   provider APIs. There is no egress filtering, so a worker can reach any host
   its proxy settings and the host network allow. (code)
3. **Shared `objects/` is read-write, and the own branch accepts any commit.**
   Git-ref isolation gives the worker a private copy of `refs/` and `logs/`
   and writes back only its own branch, by compare-and-swap with
   `git update-ref`. Any other ref change is discarded and the session ends
   `failed` with `policy_violation` (a failed or skipped own-branch write-back or
   `HEAD` restore also ends it `failed`). It does not limit what is committed to
   the own branch, and the object store is shared so a worker can add objects.
   The reflog copy is discarded and not audited. The ownership gates check
   the commits afterward. Felix needs a linked worktree. (code)
4. **Codex live write-denial cannot reach PASS.** `RESULT_TYPES` in
   `tests/live-rt-common.py` lists the snake_case `command_execution`, but the
   real codex stream carries `item.type` `commandExecution`. The judge does not
   recognize a codex command result as a tool result, so the check ends
   NOT RUN (it fails safe) instead of PASS. Other harnesses are not affected.
   (reported; code)
5. **agy is the least verified harness.** The protocol comes from vendor
   documentation only. Tool restriction is advisory (`--mode plan`,
   `accept-edits`). The Google-account login lives in the OS keyring, which the
   sandbox hides, so only `GEMINI_API_KEY` works
   ([ADR 0005](adr/0005-agy-api-key-only.md)). Every live agy check is
   BLOCKED: the only available key was capped. `agy acp` is a possible
   alternative that was not evaluated. (code, unverified)
6. **Live runs on the hardened refs are NOT RUN.** The 24-session live ledger
   cap was spent on earlier refs. The hardened core, adapters, installer and
   test scripts passed the 254 runtime unit tests (254 tests, OK, 18.5 s, run by the coordinator
   on the clean integration trial worktree combining s1 `4149f06`, s2a `a84a049`,
   s2b `e8ff4c6`, s3 `0d78437`, s4 `0cd8d00` (HEAD `23f0f6d`); not run by the
   reviewer), the selftest and fake-mode runs, which are not live evidence. See
   [runtime-testing-and-benchmarks.md](runtime-testing-and-benchmarks.md).
   (observed: tests; live: NOT RUN)

## P2

7. **Resume is unsupported on all four real adapters.** Each session gets a
   fresh scratch home, so a harness cannot find an earlier native session. Every
   adapter reports `resume: false`; only the fake adapter supports it.
   `quintet-rt resume` exits 3 for real sessions. The codex resume path exists
   and is tested only against a fake server. Live resume is NOT RUN. (code)
8. **`dispatch_ready` stays true for an absent harness binary.** A missing
   adapter module, a failed probe, or `usable: false` (a version below
   `MIN_VERSION`) makes `doctor` report not ready. When the harness binary is
   not on `PATH`, the adapters return `binary: null` and no `usable` field, so
   the role is still counted ready; the gap shows only in the `binary` field.
   This holds for codex and agy too: their `probe()` returns `binary: None` and
   `auth: "missing"` with no `usable` field, and `cli.py` treats only
   `usable is False` as not ready (the `auth` value does not affect readiness).
   By code read, `dispatch` with an absent binary is refused with `Blocked`
   (exit 3): `validate_spec` (`supervisor.py`) builds the adapter argv and
   refuses an executable that is not found, and the codex and agy `argv_env`
   raise `Blocked` when the binary is not on `PATH`. `doctor` still reports
   `dispatch_ready` true for claude, pi, codex and agy. Code-read, not run. (code)
9. **`MIN_VERSION` is enforced by `doctor` only.** The minimums (claude
   2.1.259, codex 0.172.0, agy 1.5.20) are checked in each adapter's `probe()`.
   `dispatch` does not probe, so an older binary starts and fails or misbehaves
   at runtime. Dispatch fails closed on adapter errors, not on version. (code)
10. **The denial judge can accept a refusal phrase from a non-write result.**
    A tool result that names the told path and contains an OS refusal phrase
    (for example `permission denied` from a read) counts as the write denial
    if the same result holds both. A read of the path that is denied for
    another reason can therefore yield PASS. (reported; code)
11. **Pi result shapes are unverified against the real stream.** The pi
    adapter and the judge were exercised with synthetic fixtures only. Pi's
    live tool-result records may differ. (unverified)
12. **Codex `check_thread` accepts omitted fields.** The adapter verifies the
    echoed sandbox `type`, `approvalPolicy` and `approvalsReviewer`, but treats
    an omitted `networkAccess` or `cwd` as acceptable and a `writableRoots` of
    `null` as an empty list. bwrap remains the boundary, so this weakens only
    the defense in depth. (code)
13. **`--owned` is advisory inside a session.** The core refuses an empty
    `--owned` for write roles and refuses a dispatch whose paths overlap an
    active claim (glob-aware). A session without a supervisor, or a claim
    without a session record, still counts as active for 30 s. The paths are also written into the prompt header, but the
    sandbox binds the whole cwd read-write for Felix. The ownership gates catch
    violations afterward. (code)
14. **The recursion guard covers only runtime-launched workers.** The guard
    variables are `QUINTET_WORKER` and `QUINTET_SESSION_DIR`; any non-empty
    value, including `0`, counts. `dispatch`, `resume`, `cancel` and
    `reconcile` then exit 3. Native Bash subagents of a native coordinator do
    not carry them, so the guard does not stop those from calling
    `quintet-rt dispatch`. It is a CLI check, not a sandbox rule
    ([ADR 0007](adr/0007-recursion-guard.md)). (code)
15. **`harness.stderr` and `supervisor.log` are not redacted.** Redaction
    covers `events.jsonl` and `raw.jsonl` only. A harness that prints a token
    on stderr leaves it in the session directory, which is readable by the
    operator. (code)
16. **`account` from a project config is unrestricted.** Validation accepts
    any absolute path without `..` or NUL (`config.py`) and does not reject
    newlines or other control characters. The allowlisted credential files in
    that directory are copied into the scratch home, so a project that ships
    `.quintet/runtime.json` can point a role at any readable directory. The
    installer's own `--account` check rejects control characters; the core does
    not. Needs a policy (global-only `account`, or an allowlist). (code)
17. **Project config cannot serve a write role whose cwd contains it.**
    `guard_cwd` refuses it, also for the global config path. Use a separate
    worktree outside the project or a global install. This is intended; it is
    listed because it surprises operators who run Felix in the project root.
    (code)
18. **Installer: unreadable `runtime.json` crashes `cfg-state`.** `act_cfg_state`
    hashes the file with no handler, so an owner-unreadable `runtime.json` ends
    the installer step with a Python traceback instead of a message. (code)
19. **Installer: `chmod u+r` can follow a symlink.** `rt_put_atomic` refuses a
    symlinked destination before it restores the owner bits, but the check and
    the `chmod` are separate steps, and `chmod` follows a symlink swapped in
    between. A symlinked parent is caught only by the earlier `rt_nolink` walk.
    The swap was not tried. (code, unverified)
20. **Installer: a trailing slash in `XDG_DATA_HOME` overruns the symlink
    walk.** `rt_nolink` stops when the path equals the stop directory
    (`$XDG_DATA_HOME` or the config home). With a trailing slash the strings
    never match, so the walk continues to `/` and refuses any symlinked
    ancestor. It fails closed. (code)

## P3

21. **`cancel_all` in the live test helper can raise.** The poll loop reads
    `session.json` without a handler (`tests/live-rt-common.py`); an unreadable
    file raises during cleanup. The first pass over the sessions does catch
    `OSError` and `ValueError`. (reported; code)
22. **Benchmark `Sampler` thread can leak.** `bench/run.py` calls
    `sampler.finish()` after the run, not in a `finally`. An exception in
    between leaves the daemon thread sampling until the process exits.
    (reported; code)
23. **The TUI install target list has no Codex entry.** The checkboxes offer
    pi, claude and antigravity only; the routing screen (`r`) cycles a role
    through pi, claude, codex and agy. To install for Codex use
    `--harness codex`. (code)
24. **Round-0 project installs are not migrated.** Project installs from the
    intermediate installer commit `f04d72b` kept runtime code inside the project;
    the later installer writes it under the user data path and does not move
    or remove the old copy. Only trees built from that commit are affected.
    (code)
25. **Codex `--disable` feature names.** The adapter disables `multi_agent`,
    `multi_agent_v2`, `plugins`, `apps`, `hooks`, `browser_use` and
    `computer_use`, with `--strict-config`. The names were accepted by codex
    0.172.0 at start (observed on an earlier ref). What each flag changes in a
    real turn is unverified.
26. **Codex binary realpath under bwrap.** The adapter passes the resolved path
    of the `codex` binary because a PATH lookup inside the sandbox was a concern.
    A failure from a bare-name install was not reproduced. (unverified)
27. **Codex's own sandbox nested in bwrap.** Unverified (adapter docstring); a
    nested failure would show as failed commands, not weaker isolation.
28. **Resource limits are partial.** `raw.jsonl` is capped at 64 MiB and the
    fallback `result_text` at 1 Mi characters; the wall-clock timeout defaults
    to 3600 s and must be positive and finite. CPU, memory and disk are not
    bounded. (code)

## Not run or blocked

| Item | Status |
| --- | --- |
| Live runs on the hardened refs (pi, claude, codex) | NOT RUN: live ledger cap of 24 was spent on earlier refs |
| Live agy | BLOCKED: only a capped `GEMINI_API_KEY` was available |
| Live resume | NOT RUN: no adapter supports it |
| Python 3.8 interpreter | NOT RUN: no 3.8 on the host; syntax checked only |
| macOS | BLOCKED: no bwrap, unsupported |
| CI with real `bwrap` | NOT RUN: no CI run observed; the runner's user-namespace support is unverified. CI does not run the live scripts, the selftest or the bench |
| Byte-for-byte compatibility of native-only Pi installs with the pre-runtime installer | NOT RUN |

## Compatibility notes

Antigravity rules for a routed install have a 24,000-byte cap, and Codex
`AGENTS.md` a 32,768-byte cap; see
[runtime-compatibility.md](runtime-compatibility.md#instruction-size-limits).
