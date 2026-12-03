#!/usr/bin/env bash

test_claude_skill_rollback_and_retry() {
  # A skill path blocked by a regular file must fail closed. Files this run created
  # disappear, overwritten files come back, and the blocker is left untouched.
  blocked="$tmp/blocked-skill"
  mkdir -p "$blocked/.claude/agents" "$blocked/.claude/skills"
  printf 'user nora\n' > "$blocked/.claude/agents/nora.md"
  printf 'not a skill directory\n' > "$blocked/.claude/skills/verification"
  printf '# Claude contract\nKeep this blocker text.\n' > "$blocked/CLAUDE.md"
  printf 'leave me\n' > "$blocked/NOTES.txt"
  snapshot_tree "$blocked" "$tmp/blocked-before"
  "$root/install.sh" --harness claude --scope project --target "$blocked" --workflow v2 --no-tui --dry-run --no-web \
    > "$tmp/blocked-dry"
  snapshot_tree "$blocked" "$tmp/blocked-dry-tree"
  diff -u "$tmp/blocked-before" "$tmp/blocked-dry-tree"
  rc=0
  "$root/install.sh" --harness claude --scope project --target "$blocked" --workflow v2 --no-tui --no-web \
    > "$tmp/blocked-out" 2> "$tmp/blocked-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  [[ "$(tail -n 1 "$tmp/blocked-out")" == "WRITE $blocked/.claude/skills/verification/"* ]]
  [[ "$(grep -Fc "WRITE $blocked/.claude/skills/verification/" "$tmp/blocked-out")" == 1 ]]
  grep -Fq "$blocked/.claude/skills/verification" "$tmp/blocked-err"
  grep -Fxq 'Install failed; undid writes from this run.' "$tmp/blocked-err"
  assert_absent '^DONE$' "$tmp/blocked-out"
  snapshot_tree "$blocked" "$tmp/blocked-after"
  diff -u "$tmp/blocked-before" "$tmp/blocked-after"
  [[ -z "$(find "$blocked" -name '*.quintet-backup-*' -print -quit)" ]]
  cmp -- <(printf 'not a skill directory\n') "$blocked/.claude/skills/verification"
  cmp -- <(printf 'user nora\n') "$blocked/.claude/agents/nora.md"
  # Removing the blocker lets the same project install finish, back up the
  # nonidentical contract, and keep the text outside the managed markers.
  rm -- "$blocked/.claude/skills/verification"
  "$root/install.sh" --harness claude --scope project --target "$blocked" --workflow v2 --no-tui --no-web > "$tmp/blocked-retry"
  assert_workflow v2 "$blocked/CLAUDE.md"
  grep -Fxq 'Keep this blocker text.' "$blocked/CLAUDE.md"
  for role in nora felix vera iris; do
    [[ -f "$blocked/.claude/agents/$role.md" ]]
  done
  [[ -n "$(find "$blocked" -maxdepth 1 -name 'CLAUDE.md.quintet-backup-*' -print -quit)" ]]
  [[ -f "$blocked/.claude/skills/verification/SKILL.md" ]]
}

test_install_rollback() {
  # The same blocked skill on a global Antigravity install must not archive or
  # remove an eligible legacy tree, and must not leave the partial quintet plugin.
  legacy_block_home="$tmp/legacy-block-home"
  mkdir -p "$legacy_block_home"
  seed_legacy "$legacy_block_home"
  legacy_block_quintet="$legacy_block_home/.gemini/config/plugins/quintet"
  mkdir -p "$legacy_block_quintet/rules" "$legacy_block_quintet/skills"
  printf 'old rule\n' > "$legacy_block_quintet/rules/AGENTS.md"
  printf 'block verification\n' > "$legacy_block_quintet/skills/verification"
  snapshot_tree "$legacy_block_home/.gemini" "$tmp/legacy-block-before"
  rc=0
  HOME="$legacy_block_home" XDG_CONFIG_HOME="$legacy_block_home/.config" \
    "$root/install.sh" --harness antigravity --scope global --workflow v2 --no-tui --no-web \
    > "$tmp/legacy-block-out" 2> "$tmp/legacy-block-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  [[ "$(tail -n 1 "$tmp/legacy-block-out")" == "WRITE $legacy_block_quintet/skills/verification/"* ]]
  [[ "$(grep -Fc "WRITE $legacy_block_quintet/skills/verification/" "$tmp/legacy-block-out")" == 1 ]]
  grep -Fq "$legacy_block_quintet/skills/verification" "$tmp/legacy-block-err"
  grep -Fxq 'Install failed; undid writes from this run.' "$tmp/legacy-block-err"
  assert_absent '^ARCHIVE \|^DONE$' "$tmp/legacy-block-out"
  snapshot_tree "$legacy_block_home/.gemini" "$tmp/legacy-block-after"
  diff -u "$tmp/legacy-block-before" "$tmp/legacy-block-after"
  [[ ! -e "$legacy_block_home/.gemini/config/quintet-backups" ]]
  [[ ! -e "$legacy_block_home/.gemini/config/quintet-rule-backups" ]]
  cmp -- <(printf 'old rule\n') "$legacy_block_quintet/rules/AGENTS.md"
  cmp -- <(printf 'block verification\n') "$legacy_block_quintet/skills/verification"

  # Pi packages are installed before project writes. A blocked workflow reference
  # rolls back the project tree and the Pi settings registered in this run.
  pi_block="$tmp/pi-block"
  pi_block_home="$tmp/pi-block-home"
  mkdir -p "$pi_block/.pi/skills/verification" "$pi_block_home"
  printf 'block\n' > "$pi_block/.pi/skills/verification/references"
  printf '# Pi contract\nKeep the pi rule.\n' > "$pi_block/AGENTS.md"
  snapshot_tree "$pi_block" "$tmp/pi-block-before"
  : > "$MOCK_PI_LOG"
  rc=0
  HOME="$pi_block_home" PI_CODING_AGENT_DIR="$pi_block_home/.pi/agent" \
    "$root/install.sh" --harness pi --scope project --target "$pi_block" --workflow v2 --no-tui --no-web \
    > "$tmp/pi-block-out" 2> "$tmp/pi-block-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  grep -Fxq "WRITE $pi_block/.pi/skills/verification/references/v1.md" "$tmp/pi-block-out"
  grep -Fxq 'Install failed; undid writes from this run.' "$tmp/pi-block-err"
  grep -Fxq "pi install $subagents_pin --no-approve" "$MOCK_PI_LOG"
  grep -Fxq "pi install $web_pin --no-approve" "$MOCK_PI_LOG"
  [[ ! -e "$pi_block_home/.pi/agent/subagents.json" && ! -e "$pi_block_home/.pi/agent/settings.json" ]]
  snapshot_tree "$pi_block" "$tmp/pi-block-after"
  diff -u "$tmp/pi-block-before" "$tmp/pi-block-after"
  [[ -z "$(find "$pi_block" -name '*.quintet-backup-*' -print -quit)" ]]
  # The package manager can write settings before failing. Roll back the exact
  # original bytes after a first or second package failure.
  for pi_fail_case in first second; do
    pi_fail="$tmp/pi-fail-$pi_fail_case"
    pi_fail_home="$tmp/pi-fail-home-$pi_fail_case"
    mkdir -p "$pi_fail" "$pi_fail_home"
    printf 'leave me\n' > "$pi_fail/NOTES.txt"
    snapshot_tree "$pi_fail" "$tmp/pi-fail-$pi_fail_case-before"
    settings="$pi_fail_home/.pi/agent/settings.json"
    mkdir -p "${settings%/*}"
    printf '{ "packages": ["npm:user-tool"], "model": "custom" }\n\n' > "$settings"
    cp "$settings" "$tmp/pi-settings-before"
    fail_pin="$subagents_pin"
    if [[ "$pi_fail_case" == second ]]; then fail_pin="$web_pin"; fi
    : > "$MOCK_PI_LOG"
    rc=0
    MOCK_PI_INSTALL_FAIL="$fail_pin" \
      HOME="$pi_fail_home" PI_CODING_AGENT_DIR="$pi_fail_home/.pi/agent" \
      "$root/install.sh" --harness pi --scope project --target "$pi_fail" --workflow v2 --no-tui --no-web \
      > "$tmp/pi-fail-$pi_fail_case-out" 2> "$tmp/pi-fail-$pi_fail_case-err" || rc=$?
    [[ "$rc" -ne 0 ]]
    assert_absent '^DONE$' "$tmp/pi-fail-$pi_fail_case-out"
    grep -Fxq "pi install $subagents_pin --no-approve" "$MOCK_PI_LOG"
    grep -Fxq "pi install $fail_pin --no-approve" "$MOCK_PI_LOG"
    if [[ "$pi_fail_case" == first ]]; then assert_absent 'pi install npm:pi-web-access' "$MOCK_PI_LOG"; fi
    cmp -- "$tmp/pi-settings-before" "$settings"
    [[ ! -e "$pi_fail_home/.pi/agent/subagents.json" ]]
    [[ ! -e "$pi_fail/PERSONALITY.md" && ! -e "$pi_fail/.pi" && ! -e "$pi_fail/AGENTS.md" ]]
    snapshot_tree "$pi_fail" "$tmp/pi-fail-$pi_fail_case-after"
    diff -u "$tmp/pi-fail-$pi_fail_case-before" "$tmp/pi-fail-$pi_fail_case-after"
  done
  # An unreadable agent body must not be installed as frontmatter and must not
  # print DONE. Files this run created are removed.
  unread_source="$tmp/unread-source"
  unread_project="$tmp/unread-project"
  mkdir -p "$unread_source" "$unread_project"
  copy_installer_source "$unread_source"
  chmod a-r "$unread_source/agents/nora.md"
  printf 'leave me\n' > "$unread_project/NOTES.txt"
  snapshot_tree "$unread_project" "$tmp/unread-before"
  rc=0
  "$unread_source/install.sh" --harness claude --scope project --target "$unread_project" --workflow v2 --no-tui --no-web \
    > "$tmp/unread-out" 2> "$tmp/unread-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/unread-out"
  grep -Fq 'Install failed; undid writes from this run.' "$tmp/unread-err"
  [[ ! -e "$unread_project/.claude/agents/nora.md" ]]
  snapshot_tree "$unread_project" "$tmp/unread-after"
  diff -u "$tmp/unread-before" "$tmp/unread-after"
  cmp -- <(printf 'leave me\n') "$unread_project/NOTES.txt"

  # A failing date while backing up a nonidentical contract must not exit 0,
  # print DONE, leave an empty-stamp backup, or overwrite the user text.
  date_project="$tmp/date-fail"
  mkdir -p "$date_project" "$tmp/fail-date"
  printf '# Claude contract\nKeep this user text.\n' > "$date_project/CLAUDE.md"
  printf 'leave me\n' > "$date_project/NOTES.txt"
  cat > "$tmp/fail-date/date" <<'EOF'
#!/bin/sh
exit 1
EOF
  chmod +x "$tmp/fail-date/date"
  snapshot_tree "$date_project" "$tmp/date-before"
  rc=0
  PATH="$tmp/fail-date:$PATH" "$root/install.sh" --harness claude --scope project --target "$date_project" --workflow v2 --no-tui --no-web \
    > "$tmp/date-out" 2> "$tmp/date-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/date-out"
  grep -Fq 'Install failed; undid writes from this run.' "$tmp/date-err"
  [[ -z "$(find "$date_project" -name '*.quintet-backup-*' -print -quit)" ]]
  [[ -z "$(find "$date_project" -name 'CLAUDE.md.quintet-backup--*' -print -quit)" ]]
  cmp -- <(printf '# Claude contract\nKeep this user text.\n') "$date_project/CLAUDE.md"
  assert_absent 'QUINTET MANAGED' "$date_project/CLAUDE.md"
  snapshot_tree "$date_project" "$tmp/date-after"
  diff -u "$tmp/date-before" "$tmp/date-after"
}

test_codex_agent_rollback() {
  # A TOML literal delimiter in an agent body fails closed and rolls back earlier writes.
  quote_source="$tmp/quote-source"
  quote_project="$tmp/quote-project"
  mkdir -p "$quote_source" "$quote_project"
  copy_installer_source "$quote_source"
  printf '%s\n' "'''" >> "$quote_source/agents/nora.md"
  printf 'leave me\n' > "$quote_project/NOTES.txt"
  printf '# Pi contract\nKeep the pi rule.\n' > "$quote_project/AGENTS.md"
  snapshot_tree "$quote_project" "$tmp/quote-before"
  rc=0
  "$quote_source/install.sh" --harness pi,codex --scope project --target "$quote_project" \
    --workflow v2 --no-tui --no-web > "$tmp/quote-out" 2> "$tmp/quote-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/quote-out"
  grep -Fq 'TOML literal delimiter' "$tmp/quote-err"
  grep -Fq 'Install failed; undid writes from this run.' "$tmp/quote-err"
  [[ ! -e "$quote_project/.codex" && ! -e "$quote_project/.pi" ]]
  snapshot_tree "$quote_project" "$tmp/quote-after"
  diff -u "$tmp/quote-before" "$tmp/quote-after"

  # An unreadable Codex agent body is not installed as a partial TOML file.
  unread_codex_source="$tmp/unread-codex-source"
  unread_codex_project="$tmp/unread-codex-project"
  mkdir -p "$unread_codex_source" "$unread_codex_project"
  copy_installer_source "$unread_codex_source"
  chmod a-r "$unread_codex_source/agents/nora.md"
  printf 'leave me\n' > "$unread_codex_project/NOTES.txt"
  snapshot_tree "$unread_codex_project" "$tmp/unread-codex-before"
  rc=0
  "$unread_codex_source/install.sh" --harness codex --scope project --target "$unread_codex_project" \
    --workflow v2 --no-tui --no-web > "$tmp/unread-codex-out" 2> "$tmp/unread-codex-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/unread-codex-out"
  grep -Fq 'Cannot read agent body' "$tmp/unread-codex-err"
  grep -Fq 'Install failed; undid writes from this run.' "$tmp/unread-codex-err"
  [[ ! -e "$unread_codex_project/.codex" ]]
  snapshot_tree "$unread_codex_project" "$tmp/unread-codex-after"
  diff -u "$tmp/unread-codex-before" "$tmp/unread-codex-after"
}
