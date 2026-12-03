#!/usr/bin/env bash

write_personality() {
  local dest="$1" extra="$2"
  python3 - "$dest" "$extra" <<'PY'
import pathlib, sys
dest, extra = sys.argv[1], int(sys.argv[2])
pathlib.Path(dest).write_text("Name: Kanade\n\nShort.\n" + ("x" * extra) + "\n")
PY
}

test_instruction_size_limits() {
  # A coordinator file over the harness limit is not published. Antigravity and
  # Codex use different limits. The message must not claim a tail cut.
  size_fit="$tmp/size-fit"
  mkdir -p "$size_fit"
  write_personality "$size_fit/PERSONALITY.md" 0
  "$root/install.sh" --harness antigravity --scope project --target "$size_fit" --workflow v2 --no-tui --no-web \
    > "$tmp/size-fit-out"
  fit_bytes="$(wc -c < "$size_fit/.agents/rules/AGENTS.md" | tr -d '[:space:]')"
  [[ "$fit_bytes" -le 24000 ]]
  agy_pad="$((24000 - fit_bytes + 1))"
  size_agy="$tmp/size-agy"
  size_codex_ok="$tmp/size-codex-ok"
  mkdir -p "$size_agy" "$size_codex_ok"
  write_personality "$size_agy/PERSONALITY.md" "$agy_pad"
  cp -- "$size_agy/PERSONALITY.md" "$size_codex_ok/PERSONALITY.md"
  printf 'Keep this user rule.\n' > "$size_agy/RULE.txt"
  mkdir -p "$size_agy/.agents/rules"
  cp -- "$size_agy/RULE.txt" "$size_agy/.agents/rules/AGENTS.md"
  snapshot_tree "$size_agy" "$tmp/size-agy-before"
  size_dry_tmp="$tmp/size-dry-tmp"
  mkdir -p "$size_dry_tmp"
  rc=0
  TMPDIR="$size_dry_tmp" "$root/install.sh" --harness antigravity --scope project --target "$size_agy" \
    --workflow v2 --no-tui --no-web --dry-run > "$tmp/size-agy-dry" 2> "$tmp/size-agy-dry-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/size-agy-dry"
  assert_absent 'truncat' "$tmp/size-agy-dry-err"
  assert_absent 'tail' "$tmp/size-agy-dry-err"
  grep -Fq "Cannot publish $size_agy/.agents/rules/AGENTS.md:" "$tmp/size-agy-dry-err"
  grep -Fq 'exceeds 24000' "$tmp/size-agy-dry-err"
  grep -Fq 'cannot load this file whole' "$tmp/size-agy-dry-err"
  [[ -z "$(find "$size_dry_tmp" -mindepth 1 -print -quit)" ]]
  snapshot_tree "$size_agy" "$tmp/size-agy-dry-tree"
  diff -u "$tmp/size-agy-before" "$tmp/size-agy-dry-tree"
  rc=0
  "$root/install.sh" --harness antigravity --scope project --target "$size_agy" --workflow v2 --no-tui --no-web \
    > "$tmp/size-agy-out" 2> "$tmp/size-agy-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/size-agy-out"
  grep -Fq 'exceeds 24000' "$tmp/size-agy-err"
  grep -Fq 'cannot load this file whole' "$tmp/size-agy-err"
  assert_absent 'truncat' "$tmp/size-agy-err"
  assert_absent 'tail' "$tmp/size-agy-err"
  cmp -- "$size_agy/RULE.txt" "$size_agy/.agents/rules/AGENTS.md"
  [[ ! -e "$size_agy/.agents/agents" && ! -e "$size_agy/.agents/skills" ]]
  "$root/install.sh" --harness codex --scope project --target "$size_codex_ok" --workflow v2 --no-tui --no-web \
    > "$tmp/size-codex-ok-out"
  grep -Fxq 'DONE' "$tmp/size-codex-ok-out"
  codex_fit_bytes="$(wc -c < "$size_codex_ok/AGENTS.md" | tr -d '[:space:]')"
  [[ "$codex_fit_bytes" -gt 24000 && "$codex_fit_bytes" -le 32768 ]]

  codex_pad="$((32768 - fit_bytes + 1))"
  size_codex="$tmp/size-codex"
  size_pi="$tmp/size-pi"
  mkdir -p "$size_codex" "$size_pi"
  write_personality "$size_codex/PERSONALITY.md" "$codex_pad"
  cp -- "$size_codex/PERSONALITY.md" "$size_pi/PERSONALITY.md"
  printf '# User contract\nKeep the user contract.\n' > "$size_codex/AGENTS.md"
  cp -- "$size_codex/AGENTS.md" "$tmp/size-codex-user"
  snapshot_tree "$size_codex" "$tmp/size-codex-before"
  rc=0
  "$root/install.sh" --harness codex --scope project --target "$size_codex" --workflow v2 --no-tui --no-web \
    > "$tmp/size-codex-out" 2> "$tmp/size-codex-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/size-codex-out"
  grep -Fq "Cannot publish $size_codex/AGENTS.md:" "$tmp/size-codex-err"
  grep -Fq 'exceeds 32768' "$tmp/size-codex-err"
  grep -Fq 'cannot load this file whole with the default Codex budget' "$tmp/size-codex-err"
  assert_absent 'truncat' "$tmp/size-codex-err"
  assert_absent 'tail' "$tmp/size-codex-err"
  cmp -- "$tmp/size-codex-user" "$size_codex/AGENTS.md"
  [[ ! -e "$size_codex/.codex" ]]
  snapshot_tree "$size_codex" "$tmp/size-codex-after"
  diff -u "$tmp/size-codex-before" "$tmp/size-codex-after"
  "$root/install.sh" --harness pi --scope project --target "$size_pi" --workflow v2 --no-tui --no-web \
    > "$tmp/size-pi-out"
  grep -Fxq 'DONE' "$tmp/size-pi-out"
  pi_large_bytes="$(wc -c < "$size_pi/AGENTS.md" | tr -d '[:space:]')"
  [[ "$pi_large_bytes" -gt 32768 ]]

  # An unchanged managed block is accepted at the byte boundary. Adding user text
  # then refuses the same block on a reinstall without changing the rule.
  size_boundary="$tmp/size-boundary"
  mkdir -p "$size_boundary"
  write_personality "$size_boundary/PERSONALITY.md" "$((32768 - fit_bytes))"
  "$root/install.sh" --harness codex --scope project --target "$size_boundary" --workflow v2 --no-tui --no-web \
    > "$tmp/size-boundary-ok"
  grep -Fxq 'DONE' "$tmp/size-boundary-ok"
  [[ "$(wc -c < "$size_boundary/AGENTS.md")" -eq 32768 ]]
  printf '\n' >> "$size_boundary/AGENTS.md"
  cp -- "$size_boundary/AGENTS.md" "$tmp/size-boundary-before"
  rc=0
  "$root/install.sh" --harness codex --scope project --target "$size_boundary" --workflow v2 --no-tui --no-web \
    > "$tmp/size-boundary-out" 2> "$tmp/size-boundary-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$\|^WRITE ' "$tmp/size-boundary-out"
  grep -Fq '32769 bytes exceeds 32768' "$tmp/size-boundary-err"
  cmp -- "$tmp/size-boundary-before" "$size_boundary/AGENTS.md"

  # The legacy text can push an otherwise valid global rule over the cap.
  size_legacy_home="$tmp/size-legacy-home"
  size_legacy_plugins="$size_legacy_home/.gemini/config/plugins"
  seed_legacy "$size_legacy_home"
  printf '\nKeep the legacy user rule.\n' >> "$size_legacy_plugins/albert/rules/AGENTS.md"
  python3 -c 'print("x" * 24000)' >> "$size_legacy_plugins/albert/rules/AGENTS.md"
  snapshot_tree "$size_legacy_home" "$tmp/size-legacy-before"
  for mode in preview write; do
    args=()
    if [[ "$mode" == preview ]]; then args+=(--dry-run); fi
    rc=0
    HOME="$size_legacy_home" TMPDIR="$size_dry_tmp" \
      "$root/install.sh" --harness antigravity --scope global --workflow v2 --no-tui --no-web "${args[@]}" \
      > "$tmp/size-legacy-$mode-out" 2> "$tmp/size-legacy-$mode-err" || rc=$?
    [[ "$rc" -ne 0 ]]
    assert_absent '^DONE$\|^CARRY \|^ARCHIVE ' "$tmp/size-legacy-$mode-out"
    grep -Fq "Cannot publish $size_legacy_plugins/quintet/rules/AGENTS.md:" "$tmp/size-legacy-$mode-err"
    grep -Fq 'exceeds 24000' "$tmp/size-legacy-$mode-err"
    [[ -z "$(find "$size_dry_tmp" -mindepth 1 -print -quit)" ]]
    snapshot_tree "$size_legacy_home" "$tmp/size-legacy-$mode-after"
    diff -u "$tmp/size-legacy-before" "$tmp/size-legacy-$mode-after"
  done
  cmp -- "$tmp/size-legacy-preview-err" <(grep -F 'Cannot publish ' "$tmp/size-legacy-write-err")

  # A later size failure rolls back writes from earlier harnesses in the same run.
  size_roll="$tmp/size-roll"
  mkdir -p "$size_roll"
  printf 'leave me\n' > "$size_roll/NOTES.txt"
  printf '# Claude contract\nKeep this blocker text.\n' > "$size_roll/CLAUDE.md"
  cp -- "$size_codex/PERSONALITY.md" "$size_roll/PERSONALITY.md"
  snapshot_tree "$size_roll" "$tmp/size-roll-before"
  rc=0
  "$root/install.sh" --harness claude,codex --scope project --target "$size_roll" --workflow v2 --no-tui --no-web \
    > "$tmp/size-roll-out" 2> "$tmp/size-roll-err" || rc=$?
  [[ "$rc" -ne 0 ]]
  assert_absent '^DONE$' "$tmp/size-roll-out"
  grep -Fq 'Install failed; undid writes from this run.' "$tmp/size-roll-err"
  grep -Fq 'exceeds 32768' "$tmp/size-roll-err"
  assert_absent 'truncat' "$tmp/size-roll-err"
  snapshot_tree "$size_roll" "$tmp/size-roll-after"
  diff -u "$tmp/size-roll-before" "$tmp/size-roll-after"
  [[ ! -e "$size_roll/.claude" && ! -e "$size_roll/.codex" ]]
  cmp -- <(printf '# Claude contract\nKeep this blocker text.\n') "$size_roll/CLAUDE.md"
}

test_routed_instruction_budgets() {
  # Antigravity must fit the runtime section within 24,000 bytes in both scopes.
  rt_agy_cap=24000
  for sc in project global; do
    rt_fresh
    rt_scope_args=(--scope "$sc"); [[ "$sc" != project ]] || rt_scope_args+=(--target "$rt_proj")
    rt_inst --harness antigravity "${rt_scope_args[@]}" --coordinator agy --felix pi --vera claude --iris codex --nora pi
    [[ "$rt_rc" -eq 0 ]] || { cat "$tmp/rt-err" >&2; exit 1; }
    grep -Fqx 'DONE' "$tmp/rt-out"
    if [[ "$sc" == project ]]; then rt_rules="$rt_proj/.agents/rules/AGENTS.md"; else rt_rules="$HOME/.gemini/config/plugins/quintet/rules/AGENTS.md"; fi
    [[ "$(wc -c < "$rt_rules")" -le "$rt_agy_cap" ]]
    [[ "$(rt_runtime_block_count "$rt_rules")" -eq 1 ]]
    grep -Fq 'quintet-rt plan <role>' "$rt_rules"
    grep -Fq 'ROUTING felix harness=pi route=runtime access=write' "$tmp/rt-out"
    grep -Fq 'ROUTING vera harness=claude route=runtime access=read-only' "$tmp/rt-out"
    [[ -x "$XDG_DATA_HOME/quintet/runtime/quintet-rt" ]]
    assert_routed_workflow "$rt_rules" ../skills/verification/references
    rt_fresh
    rt_scope_args=(--scope "$sc"); [[ "$sc" != project ]] || rt_scope_args+=(--target "$rt_proj")
    rt_inst --harness antigravity "${rt_scope_args[@]}"
    [[ "$rt_rc" -eq 0 ]]
    if [[ "$sc" == project ]]; then rt_plain="$rt_proj/.agents/rules/AGENTS.md"; else rt_plain="$HOME/.gemini/config/plugins/quintet/rules/AGENTS.md"; fi
    [[ "$(rt_runtime_block_count "$rt_plain")" -eq 0 ]]
    assert_workflow v2 "$rt_plain"
    [[ "$(wc -c < "$rt_rules")" -lt "$(wc -c < "$rt_plain")" ]]
  done
  # Measure each harness with and without routing. Codex and Antigravity have byte limits.
  rt_cases=(
    "pi|pi|AGENTS.md|.pi/skills|--felix claude --vera codex --iris agy"
    "claude|claude|CLAUDE.md|.claude/skills|--felix codex --vera pi --nora agy"
    "codex|codex|AGENTS.md|.agents/skills|--felix agy --vera claude --iris pi"
    "agy|antigravity|.agents/rules/AGENTS.md|../skills|--felix codex --vera pi --iris claude --nora codex"
  )
  for entry in "${rt_cases[@]}"; do
    IFS='|' read -r coord harness file skills extra <<< "$entry"
    rt_fresh
    # shellcheck disable=SC2086
    rt_inst --harness "$harness" --scope project --target "$rt_proj" --coordinator "$coord" $extra
    [[ "$rt_rc" -eq 0 ]] || { cat "$tmp/rt-err" >&2; exit 1; }
    grep -Fqx 'DONE' "$tmp/rt-out"
    [[ "$(rt_runtime_block_count "$rt_proj/$file")" -eq 1 ]]
    grep -Fq 'route: runtime' "$rt_proj/$file"
    [[ "$(grep -rlFx '## Runtime' "$rt_proj" | wc -l)" -eq 1 ]]
    assert_routed_workflow "$rt_proj/$file" "$skills/verification/references"
    routed_bytes="$(wc -c < "$rt_proj/$file")"
    case "$coord" in
      codex) [[ "$routed_bytes" -le 32768 ]] ;;
      agy) [[ "$routed_bytes" -le "$rt_agy_cap" ]] ;;
    esac
    assert_rendered_identity "$rt_proj/$file"
    [[ -x "$XDG_DATA_HOME/quintet/runtime/quintet-rt" && "$(find "$rt_proj/.quintet" -type f | wc -l)" -eq 1 ]]
    rt_fresh
    rt_inst --harness "$harness" --scope project --target "$rt_proj" --workflow v2
    [[ "$rt_rc" -eq 0 ]]
    assert_workflow v2 "$rt_proj/$file"
    plain_bytes="$(wc -c < "$rt_proj/$file")"
    case "$coord" in
      codex) [[ "$plain_bytes" -le 32768 ]] ;;
      agy) [[ "$plain_bytes" -le "$rt_agy_cap" ]] ;;
    esac
    [[ "$routed_bytes" -lt "$plain_bytes" ]]
    printf 'RULE_BYTES %s native_v2=%d routed_v3=%d\n' "$coord" "$plain_bytes" "$routed_bytes"
  done
}
