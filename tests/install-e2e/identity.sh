#!/usr/bin/env bash

test_personality_and_profile() {
  # Project personality sits beside AGENTS.md and changes only the main agent.
  cat > "$project/PERSONALITY.md" <<'PERSONA'
Name: Kanade

# Personality
Use short, factual summaries.
PERSONA
  "$root/install.sh" --harness pi,claude,antigravity --scope project --target "$project" --workflow v1 > "$tmp/personalized"
  for file in "$project/AGENTS.md" "$project/CLAUDE.md" "$project/.agents/rules/AGENTS.md"; do
    grep -q 'Name: Kanade' "$file"
    grep -q 'Use short, factual summaries.' "$file"
    assert_rendered_identity "$file" "$project/PERSONALITY.md"
    assert_absent "$shipped_identity" "$file" -Fx
  done
  for role in nora felix vera iris; do
    assert_absent 'Name: Kanade' "$project/.pi/agents/$role.md"
    assert_absent 'Name: Kanade' "$project/.claude/agents/$role.md"
    assert_absent 'Name: Kanade' "$project/.agents/agents/$role.md"
  done
  "$root/install.sh" --harness pi,claude,antigravity --scope project --target "$project" --workflow v1 > "$tmp/personalized-again"
  assert_absent '^WRITE ' "$tmp/personalized-again"
  grep -q '^Name: Kanade' "$project/PERSONALITY.md"

  # Invalid project personality must fail before writes.
  printf 'Not a valid header\n' > "$project/PERSONALITY.md"
  if "$root/install.sh" --harness antigravity --scope project --target "$project" > "$tmp/invalid" 2>&1; then
    echo 'Invalid personality was accepted' >&2
    exit 1
  fi
  grep -q 'Personality must start' "$tmp/invalid"
  assert_absent '^WRITE ' "$tmp/invalid"

  # Global identity comes from the repository root; the installer never edits it.
  custom_source="$tmp/custom-source"
  copy_installer_source "$custom_source"
  "$custom_source/install.sh" --harness pi --scope project --target "$custom_source" --workflow v1 --no-web > "$tmp/install-in-source"
  "$custom_source/install.sh" --harness pi --scope project --target "$custom_source" --workflow v1 --no-web > "$tmp/install-in-source-again"
  assert_absent '^WRITE ' "$tmp/install-in-source-again"
  grep -Fqx '## Workflow v1' "$custom_source/AGENTS.md"
  grep -Fq 'QUINTET WORKFLOW' "$custom_source/AGENTS.md"
  "$custom_source/install.sh" --harness pi --scope project --target "$custom_source" --workflow v2 --no-web > "$tmp/switch-in-source"
  grep -Fqx '## Workflow v2' "$custom_source/AGENTS.md"
  assert_absent '^## Workflow v1$' "$custom_source/AGENTS.md"
  printf 'Name: Rei\n\n# Personality\nKeep it short.\n' > "$custom_source/PERSONALITY.md"
  HOME="$mock_home" XDG_CONFIG_HOME="$mock_home/.config" "$custom_source/install.sh" --harness antigravity --scope global > "$tmp/renamed-global"
  grep -q '"displayName": "Rei"' "$agy_global/plugin.json"
  grep -q 'Name: Rei' "$agy_global/rules/AGENTS.md"
  assert_rendered_identity "$agy_global/rules/AGENTS.md" "$custom_source/PERSONALITY.md"
  assert_workflow v2 "$agy_global/rules/AGENTS.md"
  grep -q '^Name: Rei' "$custom_source/PERSONALITY.md"
  [[ ! -e "$mock_home/.config/quintet/PERSONALITY.md" ]]
  for role in nora felix vera iris; do assert_absent 'Name: Rei' "$agy_global/agents/$role.md"; done
  HOME="$mock_home" XDG_CONFIG_HOME="$mock_home/.config" "$custom_source/install.sh" --harness antigravity --scope global > "$tmp/renamed-again"
  assert_absent '^WRITE ' "$tmp/renamed-again"

  # No final newline must not join the managed end marker or cause reinstall writes.
  printf 'Name: Kanade\n\n# Personality\nNo final newline' > "$project/PERSONALITY.md"
  "$root/install.sh" --harness pi,claude,antigravity --scope project --target "$project" > "$tmp/no-newline"
  for file in "$project/AGENTS.md" "$project/CLAUDE.md" "$project/.agents/rules/AGENTS.md"; do
    grep -Fqx 'No final newline' "$file"
    [[ "$(grep -Fxc '<!-- QUINTET MANAGED END -->' "$file")" -eq 1 ]]
    assert_absent 'No final newline<!-- QUINTET MANAGED END -->' "$file"
  done
  "$root/install.sh" --harness pi,claude,antigravity --scope project --target "$project" --dry-run > "$tmp/no-newline-preview"
  assert_absent '^WRITE ' "$tmp/no-newline-preview"
  "$root/install.sh" --harness pi,claude,antigravity --scope project --target "$project" > "$tmp/no-newline-again"
  assert_absent '^WRITE ' "$tmp/no-newline-again"

  # Reject both reserved marker lines, including CRLF, before writing anything.
  for marker in 'QUINTET MANAGED START' 'QUINTET MANAGED END' 'ALBERT MANAGED START' 'ALBERT MANAGED END'; do
    printf 'Name: Kanade\r\n\r\n<!-- %s -->\r\nMore style.\r\n' "$marker" > "$project/PERSONALITY.md"
    if "$root/install.sh" --harness antigravity --scope project --target "$project" > "$tmp/reserved" 2>&1; then
      echo "Accepted reserved marker: $marker" >&2
      exit 1
    fi
    grep -q 'Reserved managed marker' "$tmp/reserved"
    assert_absent '^WRITE ' "$tmp/reserved"
  done

  # CRLF headers and style lines should be accepted and rendered as LF.
  printf 'Name: Rei\r\n\r\n# Personality\r\nKeep CRLF.\r\n' > "$project/PERSONALITY.md"
  "$root/install.sh" --harness pi,claude,antigravity --scope project --target "$project" > "$tmp/crlf"
  for file in "$project/AGENTS.md" "$project/CLAUDE.md" "$project/.agents/rules/AGENTS.md"; do
    grep -qx 'Name: Rei' "$file"
    grep -qx 'Keep CRLF.' "$file"
  done
  "$root/install.sh" --harness pi,claude,antigravity --scope project --target "$project" > "$tmp/crlf-again"
  assert_absent '^WRITE ' "$tmp/crlf-again"

  # Shipped voice and private profile guidance. Profile text below is synthetic.
  profile_marker='SYNTHETIC-PROFILE-MARKER-7f3a push merge deploy'
  cp -- "$root/PERSONALITY.md" "$tmp/shipped-personality"
  for role in nora felix vera iris; do
    git -C "$root" diff --exit-code -- "agents/$role.md"
  done
  [[ ! -e "$root/PROFILE.md" ]]
  assert_absent "$profile_marker" "$root/PROFILE.example.md"
  assert_absent "$profile_marker" "$root/AGENTS.md"
  "$root/install.sh" --help > "$tmp/profile-help"
  grep -Fq 'PROFILE.example.md' "$tmp/profile-help"
  grep -Fq '${XDG_CONFIG_HOME:-$HOME/.config}/quintet/PROFILE.md' "$tmp/profile-help"
  assert_identity_contract "$root/AGENTS.md"
  grep -Fq 'Personality and user profile never alter technical judgment, authority, permissions' "$root/PERSONALITY.md"

  profile_home="$tmp/profile-home"
  profile_proj="$tmp/profile-proj"
  profile_pi="$profile_home/.pi/agent"
  mkdir -p "$profile_home" "$profile_proj" "$profile_pi"
  PI_CODING_AGENT_DIR="$profile_pi" pi seed "$subagents_pin" "$web_pin"
  mkdir -p "$profile_home/.config/quintet"
  printf '%s\n' "$profile_marker" > "$profile_home/.config/quintet/PROFILE.md"
  profile_install() {
    HOME="$profile_home" XDG_CONFIG_HOME="$profile_home/.config" XDG_DATA_HOME="$profile_home/.local/share" \
      PI_CODING_AGENT_DIR="$profile_pi" \
      "$root/install.sh" --no-tui --no-web "$@"
  }
  profile_install --harness pi,claude,antigravity,codex --scope project --target "$profile_proj" --workflow v2 \
    > "$tmp/profile-fresh"
  cmp -s "$root/PERSONALITY.md" "$profile_proj/PERSONALITY.md"
  [[ "$(find "$profile_proj" -name PERSONALITY.md | wc -l)" -eq 1 ]]
  [[ ! -e "$profile_proj/PROFILE.md" && ! -e "$profile_proj/PROFILE.example.md" ]]
  for file in "$profile_proj/AGENTS.md" "$profile_proj/CLAUDE.md" "$profile_proj/.agents/rules/AGENTS.md"; do
    assert_rendered_identity "$file"
    assert_absent "$profile_marker" "$file"
  done
  [[ "$(wc -c < "$profile_proj/.agents/rules/AGENTS.md")" -le 24000 ]]
  [[ "$(wc -c < "$profile_proj/AGENTS.md")" -le 32768 ]]
  for role in nora felix vera iris; do
    for worker in \
      "$profile_proj/.pi/agents/$role.md" \
      "$profile_proj/.claude/agents/$role.md" \
      "$profile_proj/.agents/agents/$role.md" \
      "$profile_proj/.codex/agents/$role.toml"; do
      assert_absent "$profile_marker" "$worker"
      assert_absent '## Coordinator identity and preferences' "$worker"
    done
  done
  assert_absent "$profile_marker" "$tmp/profile-fresh"
  profile_install --harness pi,claude,antigravity,codex --scope project --target "$profile_proj" --workflow v2 \
    > "$tmp/profile-fresh-again"
  assert_absent '^WRITE ' "$tmp/profile-fresh-again"
  [[ "$(grep -Fxc '## Main-agent personality (user configuration)' "$profile_proj/AGENTS.md")" -eq 1 ]]

  profile_dry="$tmp/profile-dry"
  mkdir -p "$profile_dry"
  snapshot_tree "$profile_dry" "$tmp/profile-dry-before"
  profile_install --harness claude --scope project --target "$profile_dry" --workflow v2 --dry-run > "$tmp/profile-dry-out"
  snapshot_tree "$profile_dry" "$tmp/profile-dry-after"
  diff -u "$tmp/profile-dry-before" "$tmp/profile-dry-after"
  [[ ! -e "$profile_dry/PROFILE.md" && ! -e "$profile_dry/PERSONALITY.md" ]]
  assert_absent "$profile_marker" "$tmp/profile-dry-out"
  rm -f -- "$profile_home/.config/quintet/PROFILE.md"
  profile_install --harness claude --scope project --target "$profile_proj" --workflow v2 > "$tmp/profile-missing"
  grep -Fxq 'DONE' "$tmp/profile-missing"
  [[ ! -e "$profile_home/.config/quintet/PROFILE.md" && ! -e "$profile_proj/PROFILE.md" ]]

  printf 'Name: Sable\n\n# Personality\nSynthetic short voice.\n' > "$profile_proj/PERSONALITY.md"
  cp -- "$profile_proj/PERSONALITY.md" "$tmp/sable-bytes"
  profile_install --harness pi,claude,antigravity,codex --scope project --target "$profile_proj" --workflow v1 \
    > "$tmp/profile-sable"
  cmp -- "$tmp/sable-bytes" "$profile_proj/PERSONALITY.md"
  profile_install --harness pi,claude,antigravity,codex --scope project --target "$profile_proj" --workflow v2 \
    > "$tmp/profile-sable-v2"
  cmp -- "$tmp/sable-bytes" "$profile_proj/PERSONALITY.md"
  for file in "$profile_proj/AGENTS.md" "$profile_proj/CLAUDE.md" "$profile_proj/.agents/rules/AGENTS.md"; do
    grep -Fq 'Name: Sable' "$file"
    grep -Fq 'Synthetic short voice.' "$file"
    assert_rendered_identity "$file" "$tmp/sable-bytes"
    assert_absent "$shipped_identity" "$file" -Fx
  done
  profile_install --harness pi,claude,antigravity,codex --scope project --target "$profile_proj" --workflow v2 \
    > "$tmp/profile-sable-again"
  cmp -- "$tmp/sable-bytes" "$profile_proj/PERSONALITY.md"
  assert_absent '^WRITE ' "$tmp/profile-sable-again"

  profile_roll="$tmp/profile-roll"
  mkdir -p "$profile_roll/.claude/skills"
  printf 'not a skill directory\n' > "$profile_roll/.claude/skills/verification"
  cp -- "$tmp/sable-bytes" "$profile_roll/PERSONALITY.md"
  snapshot_tree "$profile_roll" "$tmp/profile-roll-before"
  rc=0
  profile_install --harness claude --scope project --target "$profile_roll" --workflow v2 \
    > "$tmp/profile-roll-out" 2> "$tmp/profile-roll-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  cmp -- "$tmp/sable-bytes" "$profile_roll/PERSONALITY.md"
  [[ ! -e "$profile_roll/PROFILE.md" && ! -e "$profile_home/.config/quintet/PROFILE.md" ]]
  snapshot_tree "$profile_roll" "$tmp/profile-roll-after"
  diff -u "$tmp/profile-roll-before" "$tmp/profile-roll-after"

  profile_global="$tmp/profile-global"
  mkdir -p "$profile_global"
  HOME="$profile_global" XDG_CONFIG_HOME="$profile_global/.config" XDG_DATA_HOME="$profile_global/.local/share" \
    PI_CODING_AGENT_DIR="$profile_global/.pi/agent" \
    "$root/install.sh" --harness antigravity --scope global --no-tui --no-web > "$tmp/profile-global-out"
  profile_rules="$profile_global/.gemini/config/plugins/quintet/rules/AGENTS.md"
  assert_shipped_display_name "$profile_global/.gemini/config/plugins/quintet/plugin.json"
  assert_rendered_identity "$profile_rules"
  [[ "$(wc -c < "$profile_rules")" -le 24000 ]]
  [[ ! -e "$profile_global/.config/quintet/PROFILE.md" ]]
  cmp -- "$tmp/shipped-personality" "$root/PERSONALITY.md"

  export QUINTET_RT_TESTING=1 QUINTET_RT_FAKE_ADAPTER=1
  printf '%s\n' "$profile_marker" > "$profile_home/.config/quintet/PROFILE.md"
  profile_route="$tmp/profile-route"
  profile_codex_route="$tmp/profile-codex-route"
  mkdir -p "$profile_route" "$profile_codex_route"
  profile_install --harness antigravity --scope project --target "$profile_route" --coordinator agy --felix codex \
    > "$tmp/profile-route-out" 2> "$tmp/profile-route-err"
  grep -Fxq 'DONE' "$tmp/profile-route-out"
  [[ "$(wc -c < "$profile_route/.agents/rules/AGENTS.md")" -le 24000 ]]
  assert_rendered_identity "$profile_route/.agents/rules/AGENTS.md"
  assert_absent "$profile_marker" "$profile_route/.agents/rules/AGENTS.md"
  assert_absent "$profile_marker" "$tmp/profile-route-out"
  assert_absent "$profile_marker" "$tmp/profile-route-err"
  [[ -f "$profile_route/.quintet/runtime.json" ]]
  assert_absent "$profile_marker" "$profile_route/.quintet/runtime.json"
  for role in nora felix vera iris; do
    cmp -- "$root/agents/$role.md" "$profile_home/.local/share/quintet/agents/$role.md"
    assert_absent "$profile_marker" "$profile_home/.local/share/quintet/agents/$role.md"
  done
  profile_install --harness codex --scope project --target "$profile_codex_route" --coordinator codex --vera claude \
    > "$tmp/profile-codex-route-out"
  grep -Fxq 'DONE' "$tmp/profile-codex-route-out"
  [[ "$(wc -c < "$profile_codex_route/AGENTS.md")" -le 32768 ]]
  assert_rendered_identity "$profile_codex_route/AGENTS.md"
  assert_absent "$profile_marker" "$profile_codex_route/AGENTS.md"
  unset QUINTET_RT_TESTING QUINTET_RT_FAKE_ADAPTER
  rm -f -- "$profile_home/.config/quintet/PROFILE.md"
}
