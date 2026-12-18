#!/usr/bin/env bash

assert_v4_rendered() {
  local file="$1"
  [[ "$(grep -Ec '^## Workflow v[124]( \(Experimental\))?$' "$file")" -eq 1 ]]
  grep -Fqx '## Workflow v4 (Experimental)' "$file"
  assert_absent 'QUINTET WORKFLOW\|workflows/v[124]\.md' "$file"
  grep -Fq 'scripts/v4-net.py' "$file"
  grep -Fq 'scripts/v4-ledger.py' "$file"
  grep -Fq 'scripts/v4-driver.py' "$file"
  grep -Fq '0 = unlimited' "$file"
  [[ "$(grep -Fxc '<!-- QUINTET MANAGED START -->' "$file")" -eq 1 ]]
  [[ "$(grep -Fxc '<!-- QUINTET MANAGED END -->' "$file")" -eq 1 ]]
}

test_v4_workflow_install() {
  # workflows/v4.md itself stays compact (<= 8,500 B).
  local v4_src_bytes
  v4_src_bytes="$(wc -c < "$root/workflows/v4.md" | tr -d '[:space:]')"
  [[ "$v4_src_bytes" -le 8500 ]]

  # Invalid workflow values remain rejected cleanly (exit 2).
  local rc=0
  "$root/install.sh" --harness claude --scope project --target "$tmp" --workflow v3 --no-tui --no-web \
    > "$tmp/v4-bad-out" 2> "$tmp/v4-bad-err" || rc=$?
  [[ "$rc" -eq 2 ]]
  grep -Fq 'Invalid workflow:' "$tmp/v4-bad-err"

  # Default (no --workflow) still installs v2 while copying v4.md into references.
  local def_proj="$tmp/v4-default-proj"
  mkdir -p "$def_proj"
  "$root/install.sh" --harness antigravity --scope project --target "$def_proj" --no-tui --no-web \
    > "$tmp/v4-def-out"
  grep -Fxq 'WORKFLOW v2' "$tmp/v4-def-out"
  grep -Fxq 'DONE' "$tmp/v4-def-out"
  assert_workflow v2 "$def_proj/.agents/rules/AGENTS.md"
  assert_absent '^## Workflow v4' "$def_proj/.agents/rules/AGENTS.md"
  cmp -- "$root/workflows/v4.md" "$def_proj/.agents/skills/verification/references/v4.md"

  # Project scope: pi, claude, codex, antigravity with --workflow v4.
  local v4_home="$tmp/v4-home"
  local v4_proj="$tmp/v4-proj"
  mkdir -p "$v4_home" "$v4_proj"
  HOME="$v4_home" PI_CODING_AGENT_DIR="$v4_home/.pi/agent" CODEX_HOME="$v4_home/.codex" \
    "$root/install.sh" --harness pi,claude,codex,antigravity --scope project --target "$v4_proj" \
    --workflow v4 --no-tui --no-web > "$tmp/v4-proj-out"
  grep -Fxq 'WORKFLOW v4' "$tmp/v4-proj-out"
  grep -Fxq 'DONE' "$tmp/v4-proj-out"

  assert_v4_rendered "$v4_proj/AGENTS.md"
  assert_v4_rendered "$v4_proj/CLAUDE.md"
  assert_v4_rendered "$v4_proj/.agents/rules/AGENTS.md"

  cmp -- "$root/workflows/v4.md" "$v4_proj/.pi/skills/verification/references/v4.md"
  cmp -- "$root/workflows/v4.md" "$v4_proj/.claude/skills/verification/references/v4.md"
  cmp -- "$root/workflows/v4.md" "$v4_proj/.agents/skills/verification/references/v4.md"

  local agy_proj_bytes codex_proj_bytes
  agy_proj_bytes="$(wc -c < "$v4_proj/.agents/rules/AGENTS.md" | tr -d '[:space:]')"
  codex_proj_bytes="$(wc -c < "$v4_proj/AGENTS.md" | tr -d '[:space:]')"
  [[ "$agy_proj_bytes" -le 24000 ]]
  [[ "$codex_proj_bytes" -le 32768 ]]

  # Global scope: pi, claude, codex, antigravity with --workflow v4.
  local v4_ghome="$tmp/v4-ghome"
  mkdir -p "$v4_ghome"
  HOME="$v4_ghome" PI_CODING_AGENT_DIR="$v4_ghome/.pi/agent" CODEX_HOME="$v4_ghome/.codex" \
    "$root/install.sh" --harness pi,claude,codex,antigravity --scope global \
    --workflow v4 --no-tui --no-web > "$tmp/v4-global-out"
  grep -Fxq 'WORKFLOW v4' "$tmp/v4-global-out"
  grep -Fxq 'DONE' "$tmp/v4-global-out"

  assert_v4_rendered "$v4_ghome/.pi/agent/AGENTS.md"
  assert_v4_rendered "$v4_ghome/.claude/CLAUDE.md"
  assert_v4_rendered "$v4_ghome/.codex/AGENTS.md"
  assert_v4_rendered "$v4_ghome/.gemini/config/plugins/quintet/rules/AGENTS.md"

  cmp -- "$root/workflows/v4.md" "$v4_ghome/.pi/agent/skills/verification/references/v4.md"
  cmp -- "$root/workflows/v4.md" "$v4_ghome/.claude/skills/verification/references/v4.md"
  cmp -- "$root/workflows/v4.md" "$v4_ghome/.codex/skills/verification/references/v4.md"
  cmp -- "$root/workflows/v4.md" "$v4_ghome/.gemini/config/plugins/quintet/skills/verification/references/v4.md"

  local agy_global_bytes codex_global_bytes
  agy_global_bytes="$(wc -c < "$v4_ghome/.gemini/config/plugins/quintet/rules/AGENTS.md" | tr -d '[:space:]')"
  codex_global_bytes="$(wc -c < "$v4_ghome/.codex/AGENTS.md" | tr -d '[:space:]')"
  [[ "$agy_global_bytes" -le 24000 ]]
  [[ "$codex_global_bytes" -le 32768 ]]

  # V4 + --with-runtime (routed mode) stays within Antigravity (24,000 B) and Codex (32,768 B) limits.
  local v4_rt_home="$tmp/v4-rt-home"
  local v4_rt_agy="$tmp/v4-rt-agy"
  local v4_rt_codex="$tmp/v4-rt-codex"
  mkdir -p "$v4_rt_home" "$v4_rt_agy" "$v4_rt_codex"
  HOME="$v4_rt_home" XDG_CONFIG_HOME="$v4_rt_home/.config" XDG_DATA_HOME="$v4_rt_home/.local/share" \
    "$root/install.sh" --harness antigravity --scope project --target "$v4_rt_agy" \
    --workflow v4 --with-runtime --no-tui --no-web > "$tmp/v4-rt-agy-out"
  grep -Fxq 'WORKFLOW v4' "$tmp/v4-rt-agy-out"
  grep -Fxq 'DONE' "$tmp/v4-rt-agy-out"
  assert_v4_rendered "$v4_rt_agy/.agents/rules/AGENTS.md"

  HOME="$v4_rt_home" XDG_CONFIG_HOME="$v4_rt_home/.config" XDG_DATA_HOME="$v4_rt_home/.local/share" \
    CODEX_HOME="$v4_rt_home/.codex" \
    "$root/install.sh" --harness codex --scope project --target "$v4_rt_codex" \
    --workflow v4 --with-runtime --no-tui --no-web > "$tmp/v4-rt-codex-out"
  grep -Fxq 'WORKFLOW v4' "$tmp/v4-rt-codex-out"
  grep -Fxq 'DONE' "$tmp/v4-rt-codex-out"
  assert_v4_rendered "$v4_rt_codex/AGENTS.md"

  local agy_rt_proj_bytes codex_rt_proj_bytes
  agy_rt_proj_bytes="$(wc -c < "$v4_rt_agy/.agents/rules/AGENTS.md" | tr -d '[:space:]')"
  codex_rt_proj_bytes="$(wc -c < "$v4_rt_codex/AGENTS.md" | tr -d '[:space:]')"
  [[ "$agy_rt_proj_bytes" -le 24000 ]]
  [[ "$codex_rt_proj_bytes" -le 32768 ]]

  local v4_rt_gagy_home="$tmp/v4-rt-gagy-home"
  local v4_rt_gcodex_home="$tmp/v4-rt-gcodex-home"
  mkdir -p "$v4_rt_gagy_home" "$v4_rt_gcodex_home"
  HOME="$v4_rt_gagy_home" XDG_CONFIG_HOME="$v4_rt_gagy_home/.config" XDG_DATA_HOME="$v4_rt_gagy_home/.local/share" \
    "$root/install.sh" --harness antigravity --scope global \
    --workflow v4 --with-runtime --no-tui --no-web > "$tmp/v4-rt-gagy-out"
  grep -Fxq 'WORKFLOW v4' "$tmp/v4-rt-gagy-out"
  grep -Fxq 'DONE' "$tmp/v4-rt-gagy-out"
  assert_v4_rendered "$v4_rt_gagy_home/.gemini/config/plugins/quintet/rules/AGENTS.md"

  HOME="$v4_rt_gcodex_home" XDG_CONFIG_HOME="$v4_rt_gcodex_home/.config" XDG_DATA_HOME="$v4_rt_gcodex_home/.local/share" \
    CODEX_HOME="$v4_rt_gcodex_home/.codex" \
    "$root/install.sh" --harness codex --scope global \
    --workflow v4 --with-runtime --no-tui --no-web > "$tmp/v4-rt-gcodex-out"
  grep -Fxq 'WORKFLOW v4' "$tmp/v4-rt-gcodex-out"
  grep -Fxq 'DONE' "$tmp/v4-rt-gcodex-out"
  assert_v4_rendered "$v4_rt_gcodex_home/.codex/AGENTS.md"

  local agy_rt_global_bytes codex_rt_global_bytes
  agy_rt_global_bytes="$(wc -c < "$v4_rt_gagy_home/.gemini/config/plugins/quintet/rules/AGENTS.md" | tr -d '[:space:]')"
  codex_rt_global_bytes="$(wc -c < "$v4_rt_gcodex_home/.codex/AGENTS.md" | tr -d '[:space:]')"
  [[ "$agy_rt_global_bytes" -le 24000 ]]
  [[ "$codex_rt_global_bytes" -le 32768 ]]

  printf 'V4_BYTES src=%d agy_proj=%d agy_global=%d codex_proj=%d codex_global=%d agy_rt_proj=%d agy_rt_global=%d codex_rt_proj=%d codex_rt_global=%d\n' \
    "$v4_src_bytes" "$agy_proj_bytes" "$agy_global_bytes" "$codex_proj_bytes" "$codex_global_bytes" \
    "$agy_rt_proj_bytes" "$agy_rt_global_bytes" "$codex_rt_proj_bytes" "$codex_rt_global_bytes"
}
