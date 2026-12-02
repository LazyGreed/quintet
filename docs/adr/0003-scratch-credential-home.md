# 0003. Per-session scratch credential home with guarded writeback

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Superseded | 2026-11-29 | Runtime (`quintet-rt`) | [Decision records](README.md) |

> [!IMPORTANT]
> Historical record. `5cda565` replaced credential seeding and writeback with
> [host account bindings](../runtime-security.md#host-accounts-and-permissions).

## Context

Harness logins live under `$HOME` (`~/.claude/.credentials.json`,
`~/.pi/agent/auth.json`, `~/.codex/auth.json`). Exposing `$HOME` to a sandboxed
worker would also expose SSH keys, other harnesses' logins and shell history.
Some harnesses refresh OAuth tokens during a session, and a refresh that is
thrown away forces a new login.

## Decision

Each session gets a fresh 0700 scratch home that appears inside the sandbox as
`/tmp/qhome` (`HOME` and the harness config-dir variable point there). It is
seeded only with the credential files the adapter lists (`CredSpec.files`),
copied from the harness default directory or from the role's `account`
directory. The real `$HOME` is masked.

When the session ends the supervisor copies a credential file back only if it
changed, and only if it is a regular file with one link, at most 1 MiB, opened
without following symlinks, valid JSON when named `*.json`, and the destination
is not a symlink or special file. The write is a temp file plus atomic rename.
Refusals become `error` events of class `policy_violation` (the earlier
spelling `policy` is still accepted on input). A refusal does not by itself fail
the session: a session that would have been `completed` stays `completed`. Only the
git-ref audit ends a session `failed`: a git-ref violation, or a failed or skipped
own-branch write-back or `HEAD` restore (which is reported as class `unknown`).

## Consequences

- A worker sees only the credentials of its own harness and account.
- The scratch home is readable by the worker, including read-only roles, so a
  prompt-injected worker can read and exfiltrate its own token over the shared
  network. This is a residual risk, not mitigated.
- Because the scratch home is new for every session, harness session state is
  not carried over. All four adapters report `resume: false`, and
  `quintet-rt resume` returns BLOCKED.
- `account` is a path the operator trusts. Project config can set it; see
  [limitations](../runtime-limitations.md).
- **2026-12-01 hardening note (writeback CAS):** `seed_scratch` and `writeback`
  serialize per account directory under an `flock`, and `writeback` compares the
  destination's current hash against the seeded hash before replacing; a concurrent
  refresh raises a `refresh conflict` (`policy_violation` error event) without
  clobbering the newer destination.
- **2026-12-01 hardening note (account isolation):** A project `.quintet/runtime.json`
  may select an `account` path only if the identical absolute path appears in the
  global config's bindings or global `accounts` allow-list (`accounts` itself is
  global-only; control characters are rejected). Inside `bwrap`, every configured or
  allow-listed `account` directory outside `$HOME` (including the session's own) is
  masked with `tmpfs`, so credentials reach the worker only through `/tmp/qhome`.

## Alternatives considered

- **Expose the real `$HOME` to the worker.** Not chosen. It would also expose SSH keys, other harnesses' logins and shell history.
- **Discard credential changes at the end of a session.** Not chosen. Some harnesses refresh OAuth tokens during a session, and a refresh that is thrown away forces a new login.

## Related

[Runtime security](../runtime-security.md), [Runtime limitations](../runtime-limitations.md)
