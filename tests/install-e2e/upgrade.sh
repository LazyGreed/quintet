#!/usr/bin/env bash

test_managed_marker_upgrade() {
  # Old markers are the same block: identical inner text is still rewritten, and outside text stays.
  cp -- "$project/AGENTS.md" "$tmp/agents-quintet"
  awk '
  $0 == "<!-- QUINTET MANAGED START -->" { print "<!-- ALBERT MANAGED START -->"; next }
  $0 == "<!-- QUINTET MANAGED END -->" { print "<!-- ALBERT MANAGED END -->"; next }
  { print }
' "$project/AGENTS.md" > "$tmp/agents-old-markers"
  cp -- "$tmp/agents-old-markers" "$project/AGENTS.md"
  "$root/install.sh" --harness pi --scope project --target "$project" > "$tmp/marker-rewrite"
  grep -Fxq "WRITE $project/AGENTS.md" "$tmp/marker-rewrite"
  [[ "$(grep -c '^WRITE ' "$tmp/marker-rewrite")" -eq 1 ]]
  cmp -- "$tmp/agents-quintet" "$project/AGENTS.md"
  grep -Fxq 'Keep this rule.' "$project/AGENTS.md"
}

test_global_upgrade_and_settings() {
  # Upgrading a global file with a managed block preserves every byte outside the markers,
  # including blank-line layout, while leaving sibling files alone.
  upgrade_home="$tmp/upgrade-home"
  upgrade_agents="$upgrade_home/.pi/agent/AGENTS.md"
  run_upgrade_install() {
    HOME="$upgrade_home" XDG_CONFIG_HOME="$upgrade_home/.config" PI_CODING_AGENT_DIR="$upgrade_home/.pi/agent" \
      "$root/install.sh" --harness pi --scope global "$@"
  }
  seed_old_global() {
    {
      printf "$1"
      printf '<!-- ALBERT MANAGED START -->\n# Quintet | cross-project policy\n<!-- ALBERT MANAGED END -->\n'
    } > "$upgrade_agents"
  }
  mkdir -p "$upgrade_home/.pi/agent"
  PI_CODING_AGENT_DIR="$upgrade_home/.pi/agent" pi seed "$subagents_pin" "$web_pin"
  printf '{ "model" : "user-owned", "packages": ["%s", "%s"] }\n' "$subagents_pin" "$web_pin" \
    > "$upgrade_home/.pi/agent/settings.json"
  cp "$upgrade_home/.pi/agent/settings.json" "$tmp/upgrade-settings"
  seed_old_global '\n# Machine notes\nKeep my global note.\n\n'
  prefix_bytes "$upgrade_agents" > "$tmp/upgrade-prefix-before"
  run_upgrade_install > "$tmp/upgrade"
  grep -q '^## Dynamic workstreams, ownership, and acceptance$' "$upgrade_agents"
  grep -q '^## Dispatch$' "$upgrade_agents"
  grep -q '^## Main-agent personality' "$upgrade_agents"
  assert_absent 'cross-project policy' "$upgrade_agents"
  [[ "$(grep -Fxc '<!-- QUINTET MANAGED START -->' "$upgrade_agents")" -eq 1 ]]
  assert_absent '<!-- ALBERT MANAGED' "$upgrade_agents"
  prefix_bytes "$upgrade_agents" > "$tmp/upgrade-prefix-after"
  cmp "$tmp/upgrade-prefix-before" "$tmp/upgrade-prefix-after"
  grep -Fqx 'Keep my global note.' "$upgrade_agents"
  cmp "$tmp/upgrade-settings" "$upgrade_home/.pi/agent/settings.json"
  cp "$upgrade_agents" "$tmp/upgrade-once"
  run_upgrade_install > "$tmp/upgrade-again"
  assert_absent '^WRITE ' "$tmp/upgrade-again"
  cmp "$tmp/upgrade-once" "$upgrade_agents"

  # Upgrading from a file whose only outside text is blank lines keeps them byte-for-byte.
  seed_old_global '\n\n'
  prefix_bytes "$upgrade_agents" | od -An -c > "$tmp/upgrade-blank-before"
  run_upgrade_install > "$tmp/upgrade-blank"
  prefix_bytes "$upgrade_agents" | od -An -c > "$tmp/upgrade-blank-after"
  cmp "$tmp/upgrade-blank-before" "$tmp/upgrade-blank-after"
  grep -q '^## Dispatch$' "$upgrade_agents"

  # Normal reinstalls must not replace unrelated settings or erase user-managed legacy config.
  printf '{ "model" : "user-owned" }\n\n' > "$tmp/claude-settings"
  cp "$tmp/claude-settings" "$project/.claude/settings.json"
  cp "$tmp/claude-settings" "$tmp/linked-settings"
  ln -s "$tmp/linked-settings" "$HOME/.claude/settings.json"
  printf '{ "packages" : ["npm:pi-blackhole", "npm:other"] }\n\n' > "$tmp/pi-project-settings"
  printf '{ "packages" : ["npm:pi-blackhole", "npm:other", "%s", "%s"] }\n\n' "$subagents_pin" "$web_pin" \
    > "$tmp/pi-settings"
  cp "$tmp/pi-project-settings" "$project/.pi/settings.json"
  cp "$tmp/pi-settings" "$PI_CODING_AGENT_DIR/settings.json"
  printf '{ "mcpServers" : { "user-tool" : { "command" : "user-tool" } } }\n' > "$tmp/mcp-registration"
  cp "$tmp/mcp-registration" "$project/.mcp.json"
  cp "$tmp/mcp-registration" "$HOME/.claude.json"
  printf '{ "compactionEngine" : "blackhole" }\n\n' > "$tmp/legacy-blackhole"
  mkdir -p "$PI_CODING_AGENT_DIR/pi-blackhole"
  cp "$tmp/legacy-blackhole" "$PI_CODING_AGENT_DIR/pi-blackhole/pi-blackhole-config.json"
  "$root/install.sh" --harness pi,claude --scope project --target "$project" > "$tmp/preserve-project"
  "$root/install.sh" --harness pi,claude --scope global > "$tmp/preserve-global"
  cmp "$tmp/claude-settings" "$project/.claude/settings.json"
  [[ "$(readlink "$HOME/.claude/settings.json")" == "$tmp/linked-settings" ]]
  cmp "$tmp/claude-settings" "$HOME/.claude/settings.json"
  cmp "$tmp/pi-project-settings" "$project/.pi/settings.json"
  cmp "$tmp/pi-settings" "$PI_CODING_AGENT_DIR/settings.json"
  cmp "$tmp/legacy-blackhole" "$PI_CODING_AGENT_DIR/pi-blackhole/pi-blackhole-config.json"
  cmp "$tmp/mcp-registration" "$project/.mcp.json"
  cmp "$tmp/mcp-registration" "$HOME/.claude.json"
  assert_absent 'pi-blackhole' "$MOCK_PI_LOG"
}

test_workflow_switches_and_rule_backups() {
  # Switch every harness within each scope. Preview leaves existing rules alone,
  # switches write only the instructions, and reinstalling either version is a no-op.
  project_rules=("$project/AGENTS.md" "$project/CLAUDE.md" "$project/.agents/rules/AGENTS.md")
  global_rules=("$PI_CODING_AGENT_DIR/AGENTS.md" "$HOME/.claude/CLAUDE.md" "$agy_global/rules/AGENTS.md")
  printf 'Customized project coordinator\n' > "$project/.agents/agents/albert.md"
  for scope in project global; do
    if [[ "$scope" == project ]]; then
      scope_args=(--scope project --target "$project")
      rules=("${project_rules[@]}")
      rule_backups="$project/.quintet-rule-backups"
    else
      scope_args=(--scope global)
      rules=("${global_rules[@]}")
      rule_backups="$HOME/.gemini/config/quintet-rule-backups"
    fi
    agy_rule="${rules[2]}"
    for file in "${rules[@]}"; do assert_workflow v2 "$file"; done
    "$root/install.sh" --harness pi,claude,antigravity "${scope_args[@]}" --workflow v1 --dry-run > "$tmp/workflow-preview"
    grep -Fxq 'WORKFLOW v1' "$tmp/workflow-preview"
    for file in "${rules[@]}"; do assert_workflow v2 "$file"; done
    grep -Fq "BACKUP RULE '$agy_rule' under '$rule_backups' (dry run)" "$tmp/workflow-preview"
    [[ ! -e "$rule_backups" ]]

    backup_count=0
    for edition in v1 v2; do
      cp -- "$agy_rule" "$tmp/previous-rule-$edition"
      "$root/install.sh" --harness pi,claude,antigravity "${scope_args[@]}" --workflow "$edition" > "$tmp/workflow-switch"
      grep -Fxq "WORKFLOW $edition" "$tmp/workflow-switch"
      [[ "$(grep -c '^WRITE ' "$tmp/workflow-switch")" -eq 3 ]]
      for file in "${rules[@]}"; do
        grep -Fxq "WRITE $file" "$tmp/workflow-switch"
        assert_workflow "$edition" "$file"
      done
      [[ "$(wc -c < "$agy_rule")" -le 24000 ]]
      [[ "$(ls -A -- "${agy_rule%/*}")" == AGENTS.md ]]
      saved_rule="$(find "$rule_backups" -type f -name AGENTS.md -exec cmp -s -- {} "$tmp/previous-rule-$edition" \; -print)"
      [[ -f "$saved_rule" ]]
      grep -Fxq "BACKUP RULE '$agy_rule' -> '$saved_rule'" "$tmp/workflow-switch"
      backup_count=$((backup_count + 1))
      [[ "$(find "$rule_backups" -type f | wc -l)" -eq "$backup_count" ]]
      if [[ "$scope" == project ]]; then
        for file in "${global_rules[@]}"; do assert_workflow v2 "$file"; done
      fi
      "$root/install.sh" --harness pi,claude,antigravity "${scope_args[@]}" --workflow "$edition" > "$tmp/workflow-again"
      assert_absent '^WRITE \|^BACKUP RULE \|^RELOCATE RULE ' "$tmp/workflow-again"
    done

    # Switch v2 -> v4 -> v2 and verify no stale workflow headings leak.
    for edition in v4 v2; do
      cp -- "$agy_rule" "$tmp/previous-rule-$scope-$edition"
      "$root/install.sh" --harness pi,claude,antigravity "${scope_args[@]}" --workflow "$edition" > "$tmp/workflow-switch-v4"
      grep -Fxq "WORKFLOW $edition" "$tmp/workflow-switch-v4"
      [[ "$(grep -c '^WRITE ' "$tmp/workflow-switch-v4")" -eq 3 ]]
      for file in "${rules[@]}"; do
        grep -Fxq "WRITE $file" "$tmp/workflow-switch-v4"
        if [[ "$edition" == v4 ]]; then
          assert_v4_rendered "$file"
          assert_absent '^## Workflow v[12]' "$file"
        else
          assert_workflow v2 "$file"
          assert_absent '^## Workflow v4' "$file"
        fi
      done
      [[ "$(wc -c < "$agy_rule")" -le 24000 ]]
      [[ "$(ls -A -- "${agy_rule%/*}")" == AGENTS.md ]]
      backup_count=$((backup_count + 1))
      [[ "$(find "$rule_backups" -type f | wc -l)" -eq "$backup_count" ]]
      if [[ "$scope" == project ]]; then
        for file in "${global_rules[@]}"; do assert_workflow v2 "$file"; done
      fi
      "$root/install.sh" --harness pi,claude,antigravity "${scope_args[@]}" --workflow "$edition" > "$tmp/workflow-again-v4"
      assert_absent '^WRITE \|^BACKUP RULE \|^RELOCATE RULE ' "$tmp/workflow-again-v4"
    done

    # The exact old generated name also covers user-only first-install backups.
    stale="$agy_rule.albert-backup-20261127101515-202082"
    user_only="$agy_rule.albert-backup-20261127101515-202083"
    link="$agy_rule.albert-backup-20261127101515-202084"
    special="$agy_rule.albert-backup-20261127101515-202085"
    other="$agy_rule.albert-backup-20261127101515-notes"
    cp -- "$tmp/previous-rule-v2" "$tmp/stale-rule"
    printf '\nCustom text from the previous install.\n' >> "$tmp/stale-rule"
    printf '# User rule with no final newline' > "$tmp/user-only-rule"
    cp -- "$tmp/stale-rule" "$stale"
    cp -- "$tmp/stale-rule" "$other"
    cp -- "$tmp/user-only-rule" "$user_only"
    ln -s -- "$tmp/stale-rule" "$link"
    if "$root/install.sh" --harness antigravity "${scope_args[@]}" --dry-run > "$tmp/unsafe-preview"; then exit 1; fi
    grep -Fq "KEEP RULE '$link':" "$tmp/unsafe-preview"
    grep -Fq 'outside rule discovery' "$tmp/unsafe-preview"
    assert_absent '^WRITE \|^RELOCATE RULE ' "$tmp/unsafe-preview"
    [[ "$(readlink -- "$link")" == "$tmp/stale-rule" ]]
    mv -- "$link" "$tmp/manual-link-$scope"
    mkfifo -- "$special"
    if "$root/install.sh" --harness antigravity "${scope_args[@]}" > "$tmp/unsafe-relocate"; then exit 1; fi
    grep -Fq "KEEP RULE '$special':" "$tmp/unsafe-relocate"
    assert_absent '^WRITE \|^RELOCATE RULE ' "$tmp/unsafe-relocate"
    [[ -p "$special" ]]
    mv -- "$special" "$tmp/manual-fifo-$scope"
    "$root/install.sh" --harness antigravity "${scope_args[@]}" --dry-run > "$tmp/relocate-preview"
    grep -Fxq "RELOCATE RULE '$stale' under '$rule_backups' (dry run)" "$tmp/relocate-preview"
    grep -Fxq "RELOCATE RULE '$user_only' under '$rule_backups' (dry run)" "$tmp/relocate-preview"
    [[ "$(grep -c '^RELOCATE RULE ' "$tmp/relocate-preview")" -eq 2 ]]
    [[ "$(find "$rule_backups" -type f | wc -l)" -eq "$backup_count" ]]
    cmp -- "$tmp/stale-rule" "$stale"
    cmp -- "$tmp/user-only-rule" "$user_only"
    "$root/install.sh" --harness antigravity "${scope_args[@]}" > "$tmp/relocate"
    assert_absent '^WRITE \|^ARCHIVE \|^KEEP ' "$tmp/relocate"
    [[ ! -e "$stale" && ! -e "$user_only" && "$(grep -c '^RELOCATE RULE ' "$tmp/relocate")" -eq 2 ]]
    relocated="$(find "$rule_backups" -type f -name "${stale##*/}")"
    cmp -- "$tmp/stale-rule" "$relocated"
    cmp -- "$tmp/user-only-rule" "$(find "$rule_backups" -type f -name "${user_only##*/}")"
    grep -Fxq "RELOCATE RULE '$stale' -> '$relocated'" "$tmp/relocate"
    cmp -- "$tmp/stale-rule" "$other"
    "$root/install.sh" --harness antigravity "${scope_args[@]}" > "$tmp/relocate-again"
    assert_absent '^WRITE \|^BACKUP RULE \|^RELOCATE RULE ' "$tmp/relocate-again"
  done
  for file in "${project_rules[@]}" "${global_rules[@]}"; do
    grep -Fq 'Use the installed project workflow for the active' "$file"
    grep -Fq 'Otherwise use the installed global workflow.' "$file"
  done
  grep -Fxq 'Keep this rule.' "$project/AGENTS.md"
  grep -Fxq 'Keep this too.' "$project/CLAUDE.md"
  grep -Fxq 'Customized project coordinator' "$project/.agents/agents/albert.md"
}

test_legacy_plugin_upgrade() {
  # An eligible legacy tree is archived intact, including edits inside generated files.
  old_home="$tmp/old-home"
  old_dir="$old_home/.gemini/config/plugins/albert"
  seed_legacy "$old_home"
  printf '\nCustomized legacy worker instruction.\n' >> "$old_dir/agents/felix.md"
  printf '\nCustomized legacy skill.\n' >> "$old_dir/skills/verification/SKILL.md"
  printf 'Original user instructions.\n' > "$old_dir/rules/AGENTS.md.albert-backup-20261127101515-202082"
  cp -a "$old_dir" "$tmp/expected-archive"
  HOME="$old_home" XDG_CONFIG_HOME="$old_home/.config" "$root/install.sh" --harness antigravity --scope global \
    --workflow v1 > "$tmp/agy-old"
  [[ ! -e "$old_dir" ]]
  archives=("$old_home"/.gemini/config/quintet-backups/albert.*/albert)
  [[ "${#archives[@]}" -eq 1 ]]
  grep -Fxq "ARCHIVE '$old_dir' -> '${archives[0]}'" "$tmp/agy-old"
  diff -r -- "$tmp/expected-archive" "${archives[0]}"
  [[ -f "$old_home/.gemini/config/plugins/quintet/plugin.json" && -f "$old_home/.gemini/config/plugins/quintet/agents/felix.md" ]]
  assert_workflow v1 "$old_home/.gemini/config/plugins/quintet/rules/AGENTS.md"
  assert_absent '^CARRY ' "$tmp/agy-old"
  # A rerun after migration performs no writes and leaves a single active plugin.
  HOME="$old_home" XDG_CONFIG_HOME="$old_home/.config" "$root/install.sh" --harness antigravity --scope global \
    --workflow v1 > "$tmp/agy-old-again"
  assert_absent '^ARCHIVE ' "$tmp/agy-old-again"
  assert_absent '^KEEP ' "$tmp/agy-old-again"
  assert_absent '^WRITE ' "$tmp/agy-old-again"
  [[ "$(ls -A "$old_home/.gemini/config/plugins")" == quintet ]]

  # Switching a live Quintet install while carrying legacy rules writes twice. Both previous
  # versions survive. A matching fenced example is not an active copy of the carried rules.
  carry_home="$tmp/carry-home"
  carry_dir="$carry_home/.gemini/config/plugins/albert"
  carry_rules="$carry_dir/rules/AGENTS.md"
  carry_quintet="$carry_home/.gemini/config/plugins/quintet"
  carry_dest="$carry_quintet/rules/AGENTS.md"
  mkdir -p "$carry_home"
  HOME="$carry_home" "$root/install.sh" --harness antigravity --scope global --workflow v2 > "$tmp/agy-carry-seed"
  seed_legacy "$carry_home"
  printf '\n## House rules\nKeep our bespoke policy.\n' >> "$carry_rules"
  {
    printf 'Example of the old rules:\n\n```markdown\n<!-- QUINTET LEGACY CARRY START -->\n'
    awk '$0=="<!-- ALBERT MANAGED START -->" {inside=1; next}
    $0=="<!-- ALBERT MANAGED END -->" {inside=0; next} !inside {print}' "$carry_rules"
    printf '<!-- QUINTET LEGACY CARRY END -->\n```\n\n'
    cat -- "$carry_dest"
  } > "$tmp/carry-v2"
  cp -- "$tmp/carry-v2" "$carry_dest"
  HOME="$carry_home" "$root/install.sh" --harness antigravity --scope global --workflow v1 > "$tmp/agy-carry"
  grep -Fxq "CARRY '$carry_rules' -> '$carry_dest' (your text outside the managed block was preserved)" "$tmp/agy-carry"
  grep -Fq "ARCHIVE '$carry_dir' -> '$carry_home/.gemini/config/quintet-backups/" "$tmp/agy-carry"
  [[ "$(ls -A -- "$carry_quintet/rules")" == AGENTS.md ]]
  carry_backups=("$carry_home"/.gemini/config/quintet-rule-backups/rule.*/AGENTS.md)
  [[ "${#carry_backups[@]}" -eq 2 ]]
  [[ "$(grep -c '^BACKUP RULE ' "$tmp/agy-carry")" -eq 2 ]]
  saved_v2="$(grep -lFx -- '## Workflow v2' "${carry_backups[@]}")"
  saved_v1="$(grep -lFx -- '## Workflow v1' "${carry_backups[@]}")"
  cmp -- "$tmp/carry-v2" "$saved_v2"
  prefix_bytes "$tmp/carry-v2" > "$tmp/carry-v2-prefix"
  prefix_bytes "$saved_v1" > "$tmp/carry-v1-prefix"
  cmp -- "$tmp/carry-v2-prefix" "$tmp/carry-v1-prefix"
  assert_workflow v1 "$carry_dest"
  awk '
  /^```/ { fenced=!fenced; next }
  fenced { next }
  $0 == "<!-- QUINTET LEGACY CARRY START -->" { if (managed) exit 1; carry=1; next }
  $0 == "<!-- QUINTET LEGACY CARRY END -->" { carry=0; next }
  $0 == "<!-- QUINTET MANAGED START -->" { managed=1 }
  carry && $0 == "Keep our bespoke policy." { rules++ }
  END { if (rules != 1) exit 1 }
' "$carry_dest"
  [[ "$(grep -Fxc 'Keep our bespoke policy.' "$carry_dest")" -eq 2 ]]
  [[ ! -e "$carry_dir" ]]

  # A failed rename keeps the source intact. Retry leaves an unchanged carry alone and
  # replaces it in place if the source changes, backing up the prior rules.
  retry_home="$tmp/retry-home"
  retry_dir="$retry_home/.gemini/config/plugins/albert"
  retry_backup_root="$retry_home/.gemini/config/quintet-backups"
  retry_dest="$retry_home/.gemini/config/plugins/quintet/rules/AGENTS.md"
  seed_legacy "$retry_home"
  printf '\nKeep this on retry.\n' >> "$retry_dir/rules/AGENTS.md"
  cp -a -- "$retry_dir" "$tmp/retry-original"
  mkdir -p "$tmp/fail-rename"
  cat > "$tmp/fail-rename/mv" <<'MV'
#!/usr/bin/env bash
case "$1" in
  --help) printf '  --no-copy  do not copy across filesystems\n' ;;
  --no-copy) printf 'simulated cross-filesystem rename refusal\n' >&2; exit 1 ;;
  *) exec "$REAL_MV" "$@" ;;
esac
MV
  chmod +x "$tmp/fail-rename/mv"
  REAL_MV="$(command -v mv)" PATH="$tmp/fail-rename:$PATH" HOME="$retry_home" \
    "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-retry" 2>&1
  grep -Fxq 'simulated cross-filesystem rename refusal' "$tmp/agy-retry"
  grep -Fq "KEEP '$retry_dir': could not move the legacy plugin" "$tmp/agy-retry"
  diff -r -- "$tmp/retry-original" "$retry_dir"
  grep -Fxq 'Keep this on retry.' "$retry_dest"
  awk '$0 == "<!-- QUINTET MANAGED START -->" { print "User rule after the carry.\n" } { print }' \
    "$retry_dest" > "$tmp/retry-dest-before"
  cp -- "$tmp/retry-dest-before" "$retry_dest"
  REAL_MV="$(command -v mv)" PATH="$tmp/fail-rename:$PATH" HOME="$retry_home" \
    "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-retry-same" 2>&1
  assert_absent '^WRITE \|^BACKUP RULE ' "$tmp/agy-retry-same"
  cmp -- "$tmp/retry-dest-before" "$retry_dest"
  cp -- "$seed_plugin/rules/AGENTS.md" "$retry_dir/rules/AGENTS.md"
  printf '\nUse my updated rule instead.\n' >> "$retry_dir/rules/AGENTS.md"
  cp -- "$retry_dir/rules/AGENTS.md" "$tmp/retry-source-edited"
  HOME="$retry_home" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-retry-again"
  grep -Fq "ARCHIVE '$retry_dir' -> '$retry_backup_root/" "$tmp/agy-retry-again"
  [[ ! -e "$retry_dir" ]]
  retry_archive=("$retry_backup_root"/albert.*/albert/rules/AGENTS.md)
  [[ "${#retry_archive[@]}" -eq 1 ]]
  cmp -- "$tmp/retry-source-edited" "${retry_archive[0]}"
  assert_absent 'Keep this on retry\.' "$retry_dest"
  [[ "$(grep -Fxc '<!-- QUINTET LEGACY CARRY START -->' "$retry_dest")" -eq 1 ]]
  awk '
  $0 == "Use my updated rule instead." { rule=NR }
  $0 == "User rule after the carry." { after=NR }
  END { if (!rule || rule >= after) exit 1 }
' "$retry_dest"
  retry_backups=("$retry_home"/.gemini/config/quintet-rule-backups/rule.*/AGENTS.md)
  cmp -- "$tmp/retry-dest-before" "$(grep -lFx 'Keep this on retry.' "${retry_backups[@]}")"

  # A dry run previews the carry and archive and changes nothing.
  dry_home="$tmp/dry-home"
  dry_dir="$dry_home/.gemini/config/plugins/albert"
  seed_legacy "$dry_home"
  printf '\n## House rules\nDry run text.\n' >> "$dry_dir/rules/AGENTS.md"
  HOME="$dry_home" XDG_CONFIG_HOME="$dry_home/.config" "$root/install.sh" --harness antigravity --scope global --dry-run > "$tmp/agy-dry-legacy"
  grep -q "^CARRY '$dry_dir/rules/AGENTS.md' -> '$dry_home/.gemini/config/plugins/quintet/rules/AGENTS.md' (dry run; your text outside the managed block would be preserved)$" "$tmp/agy-dry-legacy"
  grep -Fxq "ARCHIVE '$dry_dir' under '$dry_home/.gemini/config/quintet-backups' (dry run; preserve the intact legacy plugin)" "$tmp/agy-dry-legacy"
  grep -Fq "BACKUP RULE '$dry_home/.gemini/config/plugins/quintet/rules/AGENTS.md' under '$dry_home/.gemini/config/quintet-rule-backups' (dry run;" "$tmp/agy-dry-legacy"
  [[ -f "$dry_dir/rules/AGENTS.md" ]]
  [[ ! -e "$dry_home/.gemini/config/plugins/quintet" && ! -e "$dry_home/.gemini/config/quintet-backups" ]]
  [[ ! -e "$dry_home/.gemini/config/quintet-rule-backups" ]]

  # Entries this installer does not write stop the migration and are named.
  keep_home="$tmp/keep-home"
  keep_dir="$keep_home/.gemini/config/plugins/albert"
  keep_quintet="$keep_home/.gemini/config/plugins/quintet"
  seed_legacy "$keep_home"
  mkdir -p "$keep_dir/skills/my-own-skill" "$keep_dir/skills/empty-dir"
  printf 'my own skill\n' > "$keep_dir/skills/my-own-skill/SKILL.md"
  printf 'my own notes\n' > "$keep_dir/notes.txt"
  keep_sum="$(cd "$keep_dir" && find . -type f -exec cksum {} + | sort)"
  keep_backup="$keep_dir/rules/AGENTS.md.albert-backup-20261127101515-202082"
  cp -- "$tmp/user-only-rule" "$keep_backup"
  HOME="$keep_home" XDG_CONFIG_HOME="$keep_home/.config" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-keep"
  grep -q "^KEEP '$keep_dir': legacy Antigravity plugin kept because it holds entries this installer does not write.$" "$tmp/agy-keep"
  grep -q "^  EXTRA '$keep_dir/notes.txt'$" "$tmp/agy-keep"
  grep -q "^  EXTRA '$keep_dir/skills/my-own-skill'$" "$tmp/agy-keep"
  grep -q "^  EXTRA '$keep_dir/skills/my-own-skill/SKILL.md'$" "$tmp/agy-keep"
  grep -q "^  EXTRA '$keep_dir/skills/empty-dir'$" "$tmp/agy-keep"
  grep -Fxq "  Inspect those entries before moving '$keep_dir' outside plugin discovery." "$tmp/agy-keep"
  assert_absent '^ARCHIVE ' "$tmp/agy-keep"
  assert_absent '^CARRY ' "$tmp/agy-keep"
  [[ ! -e "$keep_backup" ]]
  grep -Fq "RELOCATE RULE '$keep_backup' -> " "$tmp/agy-keep"
  cmp -- "$tmp/user-only-rule" "$(find "$keep_home/.gemini/config/quintet-rule-backups" -type f -name "${keep_backup##*/}")"
  [[ "$(cd "$keep_dir" && find . -type f -exec cksum {} + | sort)" == "$keep_sum" ]]
  [[ -d "$keep_dir/skills/empty-dir" && -f "$keep_quintet/plugin.json" ]]

  # Any symlink inside the legacy tree stops migration, is named as EXTRA, and survives intact.
  link_home="$tmp/link-home"
  link_dir="$link_home/.gemini/config/plugins/albert"
  link_target="$tmp/link-target"
  seed_legacy "$link_home"
  mkdir -p "$link_target"
  printf 'outside data\n' > "$link_target/keep.txt"
  ln -s "$link_target" "$link_dir/skills/linked"
  HOME="$link_home" XDG_CONFIG_HOME="$link_home/.config" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-link"
  grep -q "^KEEP '$link_dir': legacy Antigravity plugin kept because it holds entries this installer does not write.$" "$tmp/agy-link"
  grep -q "^  EXTRA '$link_dir/skills/linked'$" "$tmp/agy-link"
  assert_absent '^ARCHIVE ' "$tmp/agy-link"
  [[ -L "$link_dir/skills/linked" ]]
  [[ -f "$link_target/keep.txt" && "$(cat "$link_target/keep.txt")" == 'outside data' ]]

  # Unmergeable markers keep the tree and name the file instead of dropping text.
  broken_home="$tmp/broken-home"
  broken_dir="$broken_home/.gemini/config/plugins/albert"
  seed_legacy "$broken_home"
  # Even after a valid pair, a second unmatched START must not hide user rules.
  printf '\n<!-- ALBERT MANAGED START -->\nDo not drop this rule.\n' >> "$broken_dir/rules/AGENTS.md"
  cp -a -- "$broken_dir" "$tmp/broken-original"
  HOME="$broken_home" XDG_CONFIG_HOME="$broken_home/.config" "$root/install.sh" --harness antigravity --scope global 2>/dev/null > "$tmp/agy-broken"
  grep -Fxq "KEEP '$broken_dir': '$broken_dir/rules/AGENTS.md' has managed markers that cannot be merged safely." "$tmp/agy-broken"
  assert_absent '^ARCHIVE \|^CARRY ' "$tmp/agy-broken"
  diff -r -- "$tmp/broken-original" "$broken_dir"

  # An incomplete walk never archives the plugin.
  guard_home="$tmp/guard-home"
  guard_dir="$guard_home/.gemini/config/plugins/albert"
  seed_legacy "$guard_home"
  mkdir -p "$guard_dir/skills/locked"
  printf 'x\n' > "$guard_dir/skills/locked/file"
  chmod 000 "$guard_dir/skills/locked"
  HOME="$guard_home" XDG_CONFIG_HOME="$guard_home/.config" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-guard" 2>/dev/null
  grep -Fxq "KEEP '$guard_dir': the legacy plugin directory could not be enumerated." "$tmp/agy-guard"
  [[ -f "$guard_dir/plugin.json" ]]
  chmod 700 "$guard_dir/skills/locked"

  # A third-party plugin in plugins/albert is neither claimed nor reported.
  foreign_home="$tmp/foreign-home"
  foreign_dir="$foreign_home/.gemini/config/plugins/albert"
  mkdir -p "$foreign_dir/agents" "$foreign_dir/rules"
  printf '{\n  "name": "albert",\n  "displayName": "Albert"\n}\n' > "$foreign_dir/plugin.json"
  printf -- '---\nname: albert\nmainAgent: true\n---\n\nA third-party Albert plugin.\n' > "$foreign_dir/agents/albert.md"
  printf '# Third-party rules\n' > "$foreign_dir/rules/AGENTS.md"
  HOME="$foreign_home" XDG_CONFIG_HOME="$foreign_home/.config" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-foreign"
  assert_absent '^ARCHIVE ' "$tmp/agy-foreign"
  assert_absent '^KEEP ' "$tmp/agy-foreign"
  assert_absent 'rm -rf' "$tmp/agy-foreign"
  [[ -f "$foreign_dir/agents/albert.md" && -f "$foreign_dir/rules/AGENTS.md" ]]
  # Quintet's four worker filenames alone, without generated Quintet text, are not enough.
  partial_home="$tmp/partial-home"
  partial_dir="$partial_home/.gemini/config/plugins/albert"
  mkdir -p "$partial_dir/agents"
  for role in nora felix vera iris; do printf 'alpha worker\n' > "$partial_dir/agents/$role.md"; done
  printf 'alpha coordinator\n' > "$partial_dir/agents/albert.md"
  HOME="$partial_home" XDG_CONFIG_HOME="$partial_home/.config" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-partial"
  assert_absent '^ARCHIVE ' "$tmp/agy-partial"
  assert_absent '^KEEP ' "$tmp/agy-partial"
  [[ -f "$partial_dir/agents/albert.md" ]]
}
