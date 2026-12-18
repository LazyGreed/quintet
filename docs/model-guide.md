# Model and effort guide

This page explains how to choose models and thinking effort for each Quintet role, for
users configuring their harness.

> [!NOTE]
> **TL;DR**
>
> - Quintet uses the models and providers configured in your harness. All workflows (`v1`, `v2`, `v4`)
>   install the same profiles and leave those settings in place.
> - Use stronger reasoning for the coordinator, Felix and Vera. Use medium effort for Nora
>   (medium to high) and Iris.
> - Use lighter settings for routine tasks and stronger reasoning for risky changes.

## Suggested settings

| Role | Capability | Suggested effort |
| --- | --- | --- |
| Coordinator | Planning, delegation and judgment | High |
| Nora | Research and codebase tracing | Medium to high |
| Felix | Implementation and focused checks | High |
| Vera | Independent review | High |
| Iris | Tool use and acceptance checks | Medium |

> [!TIP]
> Consider a different model family for Vera when independent review would benefit from it.

## Set a model per role

| Harness | How |
| --- | --- |
| Pi | Configure per-agent model and thinking overrides through `@tintinweb/pi-subagents`. |
| Claude Code | A subagent can inherit the session model or use a dedicated model. |
| Codex | Set per-agent `model` and `model_reasoning_effort` in standalone TOML profiles under `.codex/agents/` or `~/.codex/agents/`. |
| Antigravity CLI | Configure per-agent model overrides in the subagent profile or session configuration. |
| Any, with the optional runtime | Route a role through `quintet-rt` with a `model` and `effort` in `runtime.json`. See the [runtime guide](../runtime/README.md#configuration-runtimejson-version-1). |

## Limits

- The suggested efforts are guidance. Quintet has not measured them against alternatives.
- A runtime `effort` that the target harness cannot map is `BLOCKED` at dispatch. See the
  [runtime guide](../runtime/README.md).

## Related

- [Install](install.md)
- [Workflow](workflow.md)
- [Runtime guide](../runtime/README.md)
