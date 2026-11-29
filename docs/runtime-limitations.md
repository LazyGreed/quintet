# Runtime limitations and open issues

Known gaps in the heterogeneous runtime (`quintet-rt`) and its installer,
ordered by priority. Each item was checked against the code on 2026-11-29. Labels:
**observed** (reproduced by running it), **code** (read from source only),
**unverified**. Priorities are a judgment about operator impact:

- P0: breaks a stated safety guarantee in normal use.
- P1: weakens a boundary or blocks a documented use.
- P2: wrong or surprising behavior with a workaround.
- P3: polish, or a concern not reproduced.

No P0 item was found. The sandbox fails closed and the probes passed on the
development host; see [runtime-security.md](runtime-security.md).

## P1

1. **Scratch-home credentials are readable by read tools.** The harness needs
   its token at `/tmp/qhome`, so a read-only role's `Read` tool, or a prompt-injected
   worker, can read it, and the network is shared. Scope: that harness's seeded
   files only, in a per-session home. Mitigation idea: none implemented. (code)
2. **The network is shared.** `bwrap --share-net` is required for provider APIs.
   No egress filtering. (code)
3. **`account` from a project config is unrestricted.** Validation accepts any
   absolute path without `..` (`config.py`), and the allowlisted credential
   file inside it is copied into the scratch home. A project that ships
   `.quintet/runtime.json` can point a role at any readable directory. Needs a
   policy (global-only `account`, or an allowlist). (code)
4. **Codex `check_thread` is incomplete.** The adapter verifies the echoed
   sandbox `type`, `networkAccess` and `approvalPolicy`, but not `writableRoots`
   or `approvalsReviewer`. bwrap remains the boundary, so this weakens only the
   defense in depth. (code)
5. **Resume is unsupported for all four real adapters.** Each session gets a
   fresh scratch home, so a harness cannot find an earlier native session. Every
   adapter reports `resume: false` (the codex resume code path exists and is
   tested against a fake server). `quintet-rt resume` therefore cannot
   continue real sessions. (code; fake-adapter tests pass)
6. **agy is the least verified harness.** Protocol from vendor documentation
   only; tool restriction is advisory (`--mode plan`, `accept-edits`); the
   Google-account login lives in the OS keyring, which the sandbox hides, so
   only `GEMINI_API_KEY` works ([ADR 0005](adr/0005-agy-api-key-only.md)). A
   live agy run was blocked here by the sandbox keyring and a 429 cap on the
   available key. `agy acp` is a possible alternative that was not evaluated.
   (code, unverified)

## P2

7. **Harness `min_version` is reported, not enforced.** `claude` (2.1.259) and
   `codex` (0.172.0) declare minimums; `doctor` shows them, `dispatch` does not
   refuse an older binary. (code)
8. **Possible `OverflowError` in usage parsing.** The `_int` helper in the
   claude and pi adapters calls `int()` on any JSON number, and a non-finite
   float (`Infinity`, accepted by Python's JSON parser) raises `OverflowError`.
   Whether a harness would ever send one, and how the session would end, was
   not tested. (code)
9. **Installer `--account` accepts a newline.** In `install.sh`, a value such as
   `felix=/tmp/acct<newline>ROUTING vera ...` produced a forged
   `ROUTING vera harness=claude route=native ...` line in the
   `--routing-preview` output. Observed. The core config validator also accepts
   newlines in `account` (it rejects only non-absolute paths, NUL and `..`).
   Whether the forged text can affect `runtime.json` or the coordinator
   instructions beyond the report was not established. Hardening pending.
10. **Installer needs `HOME` or an absolute `XDG_DATA_HOME`.** With `HOME` unset
    `rt_paths` fails with `install.sh: line 594: HOME: unbound variable`.
    Observed. Also affects `--routing-preview`.
11. **`doctor` `dispatch_ready` ignores missing adapters.** It is
    `sandbox.ok and no config error`. A role bound to a harness whose adapter
    is absent still reports ready; the gap shows only as
    `adapters.<harness>.installed: false` and a matrix row without restriction
    fields. Observed in the installer-only checkout, whose installer printed
    `RUNTIME doctor ok; dispatch_ready=True` next to two
    `adapter ... not installed` warnings. (code, observed)
12. **`--owned` is advisory.** Paths are written into the prompt header, but the
    sandbox binds the whole cwd read-write for Felix. The ownership gates catch
    violations afterward. (code)
13. **`QUINTET_WORKER` covers only runtime-launched workers.** Native Bash
    subagents of a native coordinator do not carry it, so the guard does not
    stop them from calling `quintet-rt dispatch`. The guard is a CLI check, not
    a sandbox rule ([ADR 0007](adr/0007-recursion-guard.md)). (code)
14. **Project config cannot serve a write role whose cwd contains it.**
    `guard_cwd` refuses it, also for the global config path. Use a separate
    worktree outside the project or a global install. This is intended; listed
    because it surprises operators who run Felix in the project root. (code)
15. **Other branches' refs stay writable for Felix.** Shared `objects/` and
    `refs/`. The verification gates check it, the sandbox does not. (code)

## P3

16. **TUI harness checkboxes have no Codex coordinator entry.** The routing
    screen (`r`) cycles roles through pi, claude, codex, agy, but the harness
    selection list does not offer Codex as a coordinator. Use flags. (code)
17. **Round-0 project installs are not migrated.** Project installs from the
    intermediate installer commit `f04d72b` kept runtime code inside the project;
    the later installer writes it under the user data path and does not move
    or remove the old copy. Only trees built from that commit are affected.
    (code)
18. **Codex `--disable` feature names.** The adapter disables `multi_agent`,
    `multi_agent_v2`, `plugins`, `apps`, `hooks`, `browser_use`, `computer_use`.
    The names are accepted by codex 0.172.0 with `--strict-config` (observed
    start). What each flag changes in a real turn is unverified.
19. **Codex binary realpath under bwrap.** The adapter passes the resolved path
    of the `codex` binary because a PATH lookup inside the sandbox was a concern.
    A failure from a bare-name install was not reproduced. (unverified)
20. **Codex's own sandbox nested in bwrap.** Unverified (adapter docstring);
    a nested failure would show as failed commands, not weaker isolation.
21. **No resource limits.** CPU, memory and disk are unbounded apart from the
    64 MiB `raw.jsonl` cap and the 1 MiB fallback result cap; the wall-clock
    timeout defaults to 3600 s. (code)
22. **Not run:** a real Python 3.8, macOS (unsupported), CI with real `bwrap`,
    live agy, live resume. See
    [runtime-testing-and-benchmarks.md](runtime-testing-and-benchmarks.md).

## Compatibility notes

Antigravity rules for a routed install sat 10 bytes under the 24,000-byte cap in
one measured configuration; see
[runtime-compatibility.md](runtime-compatibility.md#instruction-size-limits).
