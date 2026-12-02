# 0005. Antigravity CLI inside the sandbox authenticates with an API key only

| Status | Date | Area | Index |
| --- | --- | --- | --- |
| Superseded | 2026-11-29 | Runtime (`quintet-rt`) | [Decision records](README.md) |

> [!IMPORTANT]
> Historical record. Since `5cda565`, Antigravity inherits the host login
> environment. The runtime's use of that login remains unverified. See
> [Runtime compatibility](../runtime-compatibility.md#protocol-evidence-per-harness).

## Context

Antigravity CLI normally keeps the Google-account login in the OS keyring. The
sandbox hides `$HOME`, `/run/user/*` and the host session bus, so the keyring is
unreachable by construction. Making it reachable would mean exposing the host
bus or the user's credential store to the worker.

## Decision

The `agy` adapter copies no credential files (`CredSpec.files` is empty) and
passes `GEMINI_API_KEY` through the environment allowlist. It uses the API key
or nothing. The keyring stays unreachable on purpose.

`agy acp` (a server mode) is a possible future transport, not implemented or
evaluated.

## Consequences

- Without `GEMINI_API_KEY` an agy session is expected to end with an auth error
  or no result. `doctor` reports auth `ok` when `GEMINI_API_KEY` is set and
  `unknown` otherwise. It does not test the key.
- API-key usage bills against that key's quota, which can differ from the
  account the user logs in with interactively.
- Live Antigravity checks were not completed. See
  [testing](../runtime-testing-and-benchmarks.md).

## Alternatives considered

- **Make the OS keyring reachable inside the sandbox.** Not chosen. It would mean exposing the host session bus or the user's credential store to the worker.
- **Use `agy acp` (a server mode) as the transport.** A possible future transport. It is not implemented or evaluated.

## Related

[Runtime compatibility](../runtime-compatibility.md), [Runtime testing and benchmarks](../runtime-testing-and-benchmarks.md)
