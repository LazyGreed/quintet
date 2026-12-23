#!/usr/bin/env bash

test_pi_claude_project_install() {
  # Validate before the TUI, Pi preflight, or any project writes. A later valid flag
  # must not mask an earlier invalid value.
  for bad_workflow in '' v3 ../v1; do
    rc=0
    "$root/install.sh" --tui --harness pi,claude,antigravity --scope project --target "$project" \
      --workflow "$bad_workflow" --workflow v2 > "$tmp/invalid-workflow" 2>&1 || rc=$?
    [[ "$rc" -eq 2 ]]
    grep -Fq 'Invalid workflow:' "$tmp/invalid-workflow"
    assert_absent '^WRITE ' "$tmp/invalid-workflow"
    [[ ! -e "$project/PERSONALITY.md" && ! -e "$project/.agents" && ! -e "$MOCK_PI_LOG" ]]
  done

  "$root/install.sh" --help > "$tmp/help"
  assert_absent '[Aa]lbert' "$tmp/help"
  "$root/install.sh" --harness pi,claude --scope project --target "$project" --dry-run > "$tmp/dry"
  [[ ! -d "$project/.pi" && ! -d "$project/.claude" && ! -e "$project/PERSONALITY.md" ]]
  [[ ! -e "$PI_CODING_AGENT_DIR/subagents.json" && ! -e "$MOCK_PI_LOG" && ! -e "$MOCK_PI_CALLS" ]]
  grep -Fxq 'CHECK Pi >=1.1.0 before install' "$tmp/dry"
  grep -Fxq "INSTALL IF ABSENT: pi install $subagents_pin --no-approve" "$tmp/dry"
  grep -Fxq "INSTALL IF ABSENT: pi install $web_pin --no-approve" "$tmp/dry"
  grep -Fxq "WRITE $PI_CODING_AGENT_DIR/subagents.json" "$tmp/dry"
  "$root/install.sh" --harness claude --scope project --target "$project" --dry-run > "$tmp/claude-dry"
  assert_absent 'pi install\|subagents.json' "$tmp/claude-dry"
  MOCK_PI_VERSION=0.87.1 "$root/install.sh" --harness pi,claude --scope project --target "$project" > "$tmp/version" 2>&1 && exit 1
  ! test -d "$project/.pi"
  [[ ! -e "$PI_CODING_AGENT_DIR/subagents.json" && ! -e "$project/PERSONALITY.md" ]]
  grep -q 'Pi >=1.1.0 required' "$tmp/version"
  PATH="/usr/bin:/bin" "$root/install.sh" --harness pi --scope project --target "$project" > "$tmp/no-pi" 2>&1 && exit 1
  [[ ! -e "$project/.pi" && ! -e "$PI_CODING_AGENT_DIR/subagents.json" && ! -e "$project/PERSONALITY.md" ]]
  grep -q 'Pi missing. Install Pi >=1.1.0 first.' "$tmp/no-pi"
  MOCK_PI_LIST_STATUS=1 "$root/install.sh" --harness pi --scope project --target "$project" > "$tmp/list-fail" 2>&1 && exit 1
  unset MOCK_PI_LIST_STATUS
  [[ ! -e "$project/.pi" && ! -e "$PI_CODING_AGENT_DIR/subagents.json" ]]
  grep -q 'Cannot inspect Pi packages' "$tmp/list-fail"
  [[ ! -s "$MOCK_PI_LOG" ]]

  # Missing packages are installed with the exact global commands, including project scope and --no-web.
  # A package already shown by pi list is not installed again. Claude-only installs do not run pi.
  pkg_home="$tmp/pkg-home"
  pkg_project="$tmp/pkg-project"
  mkdir -p "$pkg_home" "$pkg_project"
  cat > "$tmp/expected-subagents.json" <<'JSON'
{
  "maxSubagentDepth": 1,
  "defaultJoinMode": "group",
  "disableDefaultAgents": true,
  "packageAgents": false,
  "fallbackSubagent": "none",
  "fleetView": false,
  "widgetMode": "all"
}
JSON
  : > "$MOCK_PI_LOG"
  mkdir -p "$pkg_home/.pi/agent"
  printf '%s\n' '{"defaultModel":"user-owned","packages":["npm:@tintinweb/pi-subagents-extra",{"source":"npm:third-party","extensions":[]}]}' \
    > "$pkg_home/.pi/agent/settings.json"
  HOME="$pkg_home" PI_CODING_AGENT_DIR="$pkg_home/.pi/agent" \
    "$root/install.sh" --harness pi --scope project --target "$pkg_project" --no-web > "$tmp/pkg-install"
  grep -Fxq "pi install $subagents_pin --no-approve" "$MOCK_PI_LOG"
  grep -Fxq "pi install $web_pin --no-approve" "$MOCK_PI_LOG"
  grep -Fxq "INSTALL: pi install $subagents_pin --no-approve" "$tmp/pkg-install"
  grep -Fxq "INSTALL: pi install $web_pin --no-approve" "$tmp/pkg-install"
  python3 - "$pkg_home/.pi/agent/settings.json" "$subagents_pin" "$web_pin" <<'PY'
import json, sys
with open(sys.argv[1]) as settings:
    assert json.load(settings) == {
        'defaultModel': 'user-owned',
        'packages': ['npm:@tintinweb/pi-subagents-extra', {'source': 'npm:third-party', 'extensions': []}, *sys.argv[2:]],
    }
PY
  assert_absent 'install -l\|pi install -l' "$MOCK_PI_LOG"
  [[ "$(grep -c '^pi install ' "$MOCK_PI_LOG")" -eq 2 ]]
  assert_absent 'pi-web-access/' "$pkg_project/.pi/agents/nora.md"
  [[ ! -e "$pkg_project/.pi/subagents.json" ]]
  cmp -- "$tmp/expected-subagents.json" "$pkg_home/.pi/agent/subagents.json"
  [[ "$(tail -c 1 "$pkg_home/.pi/agent/subagents.json" | od -An -tx1 | tr -d ' ')" == 0a ]]
  printf '{ "defaultJoinMode": "wait", "fallbackSubagent": " NONE ", "extra": true }\n' > "$tmp/user-subagents.json"
  cp "$tmp/user-subagents.json" "$pkg_home/.pi/agent/subagents.json"
  : > "$MOCK_PI_LOG"
  HOME="$pkg_home" PI_CODING_AGENT_DIR="$pkg_home/.pi/agent" \
    "$root/install.sh" --harness pi --scope global --no-web > "$tmp/pkg-replace"
  assert_absent '^pi install ' "$MOCK_PI_LOG"
  grep -Fq "SKIP PI PACKAGE: $subagents_pin is already registered; unchanged." "$tmp/pkg-replace"
  grep -Fq "SKIP PI PACKAGE: $web_pin is already registered; unchanged." "$tmp/pkg-replace"
  cmp -- "$tmp/user-subagents.json" "$pkg_home/.pi/agent/subagents.json"

  # Refuse conflicting, filtered, stale, and ambiguous registrations before any change.
  for problem in pinned filtered mismatched empty-version missing duplicate shadowed spaced-shadow spaced-alias local-alias; do
    conflict="$tmp/pi-conflict-$problem"
    agent_home="$conflict/home/agent"
    conflict_project="$conflict/project"
    mkdir -p "$agent_home" "$conflict_project/.pi"
    PI_CODING_AGENT_DIR="$agent_home" pi seed "$subagents_pin" "$web_pin"
    settings="$agent_home/settings.json"
    message='needs an unfiltered exact'
    case "$problem" in
      pinned) printf '{"packages":["npm:@tintinweb/pi-subagents@0.26.3","%s"]}\n' "$web_pin" > "$settings" ;;
      filtered) printf '{"packages":[{"source":"%s","extensions":[]},"%s"]}\n' "$subagents_pin" "$web_pin" > "$settings" ;;
      mismatched)
        printf '%s\n' '{"name":"other-subagents","version":"0.25.0"}' \
          > "$agent_home/npm/node_modules/@tintinweb/pi-subagents/package.json"
        message='resolves to other-subagents@0.25.0'
        ;;
      empty-version)
        printf '%s\n' '{"name":"@tintinweb/pi-subagents","version":""}' \
          > "$agent_home/npm/node_modules/@tintinweb/pi-subagents/package.json"
        message='resolves to @tintinweb/pi-subagents@'
        ;;
      missing)
        rm -- "$agent_home/npm/node_modules/@tintinweb/pi-subagents/package.json"
        message='resolves to missing package manifest'
        ;;
      duplicate)
        printf '{"packages":["%s","%s","%s"]}\n' "$subagents_pin" "$subagents_pin" "$web_pin" > "$settings"
        message='ambiguous registrations'
        ;;
      shadowed|spaced-shadow|spaced-alias)
        case "$problem" in
          shadowed) source='npm:@tintinweb/pi-subagents@0.25.0' ;;
          spaced-shadow) source='npm: @tintinweb/pi-subagents@0.25.0' ;;
          spaced-alias) source='npm: worker-tools@npm:@tintinweb/pi-subagents@0.25.0' ;;
        esac
        printf '{"packages":["%s"]}\n' "$source" > "$conflict_project/.pi/settings.json"
        message='ambiguous registrations'
        ;;
      local-alias)
        mkdir "$conflict_project/.pi/worker-tools"
        printf '{"packages":["./worker-tools"]}\n' > "$conflict_project/.pi/settings.json"
        cp "$agent_home/npm/node_modules/@tintinweb/pi-subagents/package.json" "$conflict_project/.pi/worker-tools/"
        message='ambiguous registrations'
        ;;
    esac
    snapshot_tree "$conflict" "$tmp/conflict-before"
    rc=0
    HOME="$conflict/home" PI_CODING_AGENT_DIR="$agent_home" \
      "$root/install.sh" --harness pi --scope project --target "$conflict_project" \
      > "$tmp/conflict-out" 2> "$tmp/conflict-err" || rc=$?
    [[ "$rc" -ne 0 && ! -s "$MOCK_PI_LOG" ]]
    grep -Fq "$message" "$tmp/conflict-err"
    assert_absent '^WRITE \|^DONE$' "$tmp/conflict-out"
    snapshot_tree "$conflict" "$tmp/conflict-after"
    diff -u "$tmp/conflict-before" "$tmp/conflict-after"
  done

  # The pinned resolver merges the sanitized project key over the global key.
  fallback="$tmp/pi-fallback"
  agent_home="$fallback/home/agent"
  fallback_project="$fallback/project"
  global_config="$agent_home/subagents.json"
  project_config="$fallback_project/.pi/subagents.json"
  mkdir -p "$agent_home" "$fallback_project/.pi"
  install_pi_fallback() {
    HOME="$fallback/home" PI_CODING_AGENT_DIR="$agent_home" \
      "$root/install.sh" --harness pi,claude "$@" > "$tmp/fallback-out" 2> "$tmp/fallback-err"
  }
  assert_unsafe_fallback() {
    local path="$1"
    shift
    snapshot_tree "$fallback" "$tmp/fallback-before"
    if install_pi_fallback "$@"; then
      printf 'Accepted an unsafe Pi fallback in %s\n' "$path" >&2
      exit 1
    fi
    grep -Fq "set \"fallbackSubagent\": \"none\" in $path" "$tmp/fallback-err"
    assert_absent '^WRITE \|^DONE$' "$tmp/fallback-out"
    [[ ! -s "$MOCK_PI_LOG" ]]
    snapshot_tree "$fallback" "$tmp/fallback-after"
    diff -u "$tmp/fallback-before" "$tmp/fallback-after"
  }
  printf '{ "defaultJoinMode": "wait" }\n' > "$global_config"
  assert_unsafe_fallback "$global_config" --scope global
  printf '{ "widgetMode": "all" }\n' > "$project_config"
  assert_unsafe_fallback "$global_config" --scope project --target "$fallback_project"
  printf '{ "fallbackSubagent": "none", "defaultJoinMode": "wait" }\n' > "$global_config"
  printf '{ "fallbackSubagent": "general-purpose" }\n' > "$project_config"
  assert_unsafe_fallback "$project_config" --scope project --target "$fallback_project"
  printf '{ "fallbackSubagent": "general-purpose", "defaultJoinMode": "wait" }\n' > "$global_config"
  printf '{ "fallbackSubagent": false, "widgetMode": "all" }\n' > "$project_config"
  cp -- "$global_config" "$tmp/global-subagents-before"
  cp -- "$project_config" "$tmp/project-subagents-before"
  install_pi_fallback --scope project --target "$fallback_project"
  cmp -- "$tmp/global-subagents-before" "$global_config"
  cmp -- "$tmp/project-subagents-before" "$project_config"
  [[ "$(grep -c '^pi install ' "$MOCK_PI_LOG")" -eq 2 ]]

  claude_only="$tmp/claude-only-home"
  mkdir -p "$claude_only"
  : > "$MOCK_PI_CALLS"
  HOME="$claude_only" PI_CODING_AGENT_DIR="$claude_only/.pi/agent" \
    "$root/install.sh" --harness claude --scope global > "$tmp/claude-only"
  [[ ! -e "$claude_only/.pi/agent/subagents.json" && ! -s "$MOCK_PI_CALLS" ]]
  agy_only="$tmp/agy-only-home"
  mkdir -p "$agy_only"
  : > "$MOCK_PI_CALLS"
  HOME="$agy_only" PI_CODING_AGENT_DIR="$agy_only/.pi/agent" \
    "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-only"
  [[ ! -e "$agy_only/.pi/agent/subagents.json" && ! -s "$MOCK_PI_CALLS" ]]
  pi seed "$subagents_pin" "$web_pin"

  "$root/install.sh" --harness pi,claude --scope project --target "$project" > "$tmp/initial"
  [[ -f "$project/PERSONALITY.md" && ! -d "$project/.quintet" ]]
  cmp -s "$root/PERSONALITY.md" "$project/PERSONALITY.md"
  [[ -f "$project/.pi/agents/felix.md" && -f "$project/.claude/agents/vera.md" ]]
  [[ ! -e "$project/.pi/skills/ui-ux" ]]
  [[ ! -e "$project/.claude/skills/ui-ux" ]]
  [[ -f "$project/.pi/skills/verification/SKILL.md" ]]
  [[ -f "$project/.claude/skills/verification/SKILL.md" ]]
  [[ -x "$project/.pi/skills/verification/scripts/check-ownership.sh" ]]
  [[ -x "$project/.claude/skills/verification/scripts/check-ownership.sh" ]]
  [[ -x "$project/.pi/skills/verification/scripts/check-readonly.sh" ]]
  [[ -x "$project/.claude/skills/verification/scripts/check-readonly.sh" ]]
  grep -q 'regression check' "$project/.pi/skills/verification/SKILL.md"
  grep -q 'vertical slice' "$project/.claude/skills/verification/SKILL.md"
  # Alien Science Ideation stays installed. Profiles prove it is opt-in: the skill
  # is present, and coordinator instructions do not apply it unless the user asks.
  for tool in pi claude; do
    cmp -s "$root/skills/alien-science-ideation/SKILL.md" "$project/.$tool/skills/alien-science-ideation/SKILL.md"
    grep -q '^name: alien-science-ideation$' "$project/.$tool/skills/alien-science-ideation/SKILL.md"
    cmp -s "$root/skills/alien-science-ideation/references/discovery-workflow.md" "$project/.$tool/skills/alien-science-ideation/references/discovery-workflow.md"
    grep -q 'opt-in' "$project/.$tool/skills/alien-science-ideation/SKILL.md"
    assert_absent 'Always-on' "$project/.$tool/skills/alien-science-ideation/SKILL.md"
    cmp -s "$root/skills/weight-space-network-audit/SKILL.md" "$project/.$tool/skills/weight-space-network-audit/SKILL.md"
    assert_refs "$project/.$tool/skills/weight-space-network-audit/references"
    verification="$project/.$tool/skills/verification"
    assert_recovery_helper "$verification"
    assert_absent "${shipped_identity#Name: }" "$verification/SKILL.md" -F
    assert_absent '/blob/main/docs/workflow.md' "$verification/SKILL.md" -F
    grep -Fq 'The coordinator runs the v2 graph gates.' "$verification/SKILL.md"
    grep -Fq 'scripts/check-graph.sh --help' "$verification/SKILL.md"
    grep -Fq 'references/workflow.md#dependency-graph' "$verification/SKILL.md"
    for role in nora felix vera iris; do
      assert_absent 'Alien Science Ideation is always on' "$project/.$tool/agents/$role.md"
      assert_absent 'Always-on Alien Science' "$project/.$tool/agents/$role.md"
    done
  done
  for file in "$project/AGENTS.md" "$project/CLAUDE.md"; do
    assert_workflow v2 "$file"
    grep -q '^## Opt-in Alien Science Ideation$' "$file"
    grep -q '^## Dispatch$' "$file"
    grep -q '^## Delegation gate$' "$file"
    grep -q '^## Reporting$' "$file"
    grep -q '^## Main-agent personality (user configuration)$' "$file"
    assert_rendered_identity "$file"
    assert_absent 'Alien Science Ideation is always on' "$file"
    assert_absent 'Always-on Alien Science' "$file"
  done
  weight_skill="$project/.pi/skills/weight-space-network-audit/SKILL.md"
  assert_absent 'without further instructions, treat it as a request to improve' "$weight_skill"
  assert_absent 'load `alien-science-ideation` if installed' "$weight_skill"
  grep -q 'AUTO_IMPROVE` runs only after an explicit broader-method request' "$weight_skill"
  grep -q '^name: felix$' "$project/.pi/agents/felix.md"
  grep -q '^prompt_mode: append$' "$project/.pi/agents/felix.md"
  for role in nora vera iris; do
    pi_agent="$project/.pi/agents/$role.md"
    claude_agent="$project/.claude/agents/$role.md"
    if [[ "$role" == iris ]]; then
      grep -Fxq 'tools: read, grep, find, ls' "$pi_agent"
      grep -Fxq 'extensions: false' "$pi_agent"
      grep -Fxq 'tools: Read, Grep, Glob' "$claude_agent"
    else
      grep -Fxq 'tools: read, grep, find, ls, ext:pi-web-access/web_enable, ext:pi-web-access/web_search, ext:pi-web-access/fetch_content, ext:pi-web-access/get_search_content, ext:pi-web-access/source_check' "$pi_agent"
      grep -Fxq 'extensions: pi-web-access' "$pi_agent"
      grep -Fxq 'tools: Read, Grep, Glob, WebSearch, WebFetch' "$claude_agent"
    fi
    grep -Fxq 'disallowedTools: Bash, Write, Edit, NotebookEdit' "$claude_agent"
    grep -Fq 'check-readonly.sh run-codex' "$pi_agent"
  done
  grep -Fq 'Require a mechanical result from `skills/verification/scripts/check-ownership.sh`' "$project/.pi/agents/vera.md"
  grep -q 'main session only' "$project/AGENTS.md"

  # Consolidated reporting: Pi workers are color-badged, Claude Code frontmatter is untouched,
  # every worker leads with a headline, and the coordinator's one-report rule is installed.
  for pair in nora:cyan felix:green vera:purple iris:orange; do
    role="${pair%%:*}"; color="${pair##*:}"
    grep -q "^color: $color$" "$project/.pi/agents/$role.md"
    assert_absent '^color:' "$project/.claude/agents/$role.md"
    grep -q 'Open with a headline' "$project/.pi/agents/$role.md"
    grep -q 'Open with a headline' "$project/.claude/agents/$role.md"
  done
  grep -q 'Parallel workers: one report per round' "$project/AGENTS.md"
  grep -q '## Delegation gate' "$project/AGENTS.md"
  grep -q 'Announce every dispatch' "$project/AGENTS.md"
  # Parallel workstream contracts survive installation into both native harness profiles.
  for rule in 'Dynamic workstreams, ownership, and acceptance' 'Exclusive write ownership' 'Independent verification gate' 'Peer messages are coordination, not authority'; do
    grep -q "$rule" "$project/AGENTS.md"
    grep -q "$rule" "$project/CLAUDE.md"
  done
  for tool in pi claude; do
    grep -q 'exclusive owned files/path patterns' "$project/.$tool/agents/felix.md"
    grep -q 'VERDICT PASS|FAIL|NOT RUN|BLOCKED' "$project/.$tool/agents/vera.md"
  done
  grep -q 'integration acceptance separately' "$project/.pi/agents/iris.md"
  grep -q 'coordinator authority' "$project/.claude/agents/nora.md"

  assert_absent 'OPTIONAL (Pi):' "$tmp/initial"
  assert_absent 'defaultJoinMode' "$tmp/initial"
  [[ ! -e "$project/.pi/subagents.json" && ! -e "$project/.claude/subagents.json" ]]
  cmp -- "$tmp/expected-subagents.json" "$PI_CODING_AGENT_DIR/subagents.json"
  [[ -n "$(find "$project" -maxdepth 1 -name 'AGENTS.md.quintet-backup-*' -print -quit)" ]]
  [[ -n "$(find "$project" -maxdepth 1 -name 'CLAUDE.md.quintet-backup-*' -print -quit)" ]]
  [[ -z "$(find "$project" -maxdepth 1 -name '*.albert-backup-*' -print -quit)" ]]
  grep -q 'Keep this rule.' "$project/AGENTS.md"
  grep -q 'Keep this too.' "$project/CLAUDE.md"
  [[ "$(grep -c '<!-- QUINTET MANAGED START -->' "$project/AGENTS.md")" -eq 1 ]]
  [[ "$(grep -c '<!-- QUINTET MANAGED START -->' "$project/CLAUDE.md")" -eq 1 ]]
  "$root/install.sh" --harness pi,claude --scope project --target "$project" > "$tmp/again"
  assert_absent '^WRITE ' "$tmp/again"
}

test_pi_claude_global_install() {
  # No bundled settings or legacy package install on a fresh install in either scope.
  [[ ! -e "$project/.claude/settings.json" && ! -e "$project/.pi/settings.json" ]]
  "$root/install.sh" --harness pi,claude --scope global > "$tmp/global"
  [[ -f "$HOME/.claude/CLAUDE.md" && -f "$PI_CODING_AGENT_DIR/agents/felix.md" ]]
  [[ ! -e "$HOME/.claude/settings.json" && -e "$PI_CODING_AGENT_DIR/settings.json" ]]
  [[ ! -e "$PI_CODING_AGENT_DIR/pi-blackhole" && ! -e "$project/.pi/pi-blackhole" ]]
  assert_absent 'pi-blackhole' "$MOCK_PI_LOG"
  [[ ! -e "$project/.mcp.json" && ! -e "$HOME/.claude.json" ]]

  # Global scope installs the full coordinator contract and personality while preserving
  # user text outside the managed markers (including upgrading a prior policy-only block).
  for file in "$PI_CODING_AGENT_DIR/AGENTS.md" "$HOME/.claude/CLAUDE.md"; do
    grep -q '^## Dynamic workstreams, ownership, and acceptance$' "$file"
    grep -q '^## Dispatch$' "$file"
    grep -q '^## Delegation gate$' "$file"
    grep -q '^## Opt-in Alien Science Ideation$' "$file"
    grep -q '^## Main-agent personality' "$file"
    assert_absent 'cross-project policy' "$file"
    assert_absent 'Alien Science Ideation is always on' "$file"
    assert_absent 'Always-on Alien Science' "$file"
  done

  # Both scopes re-install as exact no-ops; the global files stay byte-identical.
  cp "$PI_CODING_AGENT_DIR/AGENTS.md" "$tmp/global-pi-once"
  cp "$HOME/.claude/CLAUDE.md" "$tmp/global-claude-once"
  for attempt in 1 2; do
    "$root/install.sh" --harness pi,claude --scope global > "$tmp/global-again-$attempt"
    assert_absent '^WRITE ' "$tmp/global-again-$attempt"
    assert_absent '^SHRINK ' "$tmp/global-again-$attempt"
    cmp "$tmp/global-pi-once" "$PI_CODING_AGENT_DIR/AGENTS.md"
    cmp "$tmp/global-claude-once" "$HOME/.claude/CLAUDE.md"
  done
}

test_web_access_install() {
  # Web access: dry-run writes nothing and does not run pi. Registered packages are not installed again.
  # Both harnesses expose the right tools without granting them to Iris.
  : > "$MOCK_PI_LOG"
  : > "$MOCK_PI_CALLS"
  "$root/install.sh" --harness pi,claude --scope project --target "$project" --with-web --dry-run > "$tmp/web-dry"
  grep -Fxq "INSTALL IF ABSENT: pi install $subagents_pin --no-approve" "$tmp/web-dry"
  grep -Fxq "INSTALL IF ABSENT: pi install $web_pin --no-approve" "$tmp/web-dry"
  [[ ! -s "$MOCK_PI_LOG" && ! -s "$MOCK_PI_CALLS" ]]
  "$root/install.sh" --harness pi,claude --scope project --target "$project" --with-web > "$tmp/web-initial"
  assert_absent '^pi install \|^WRITE ' "$tmp/web-initial"
  assert_absent '^pi install ' "$MOCK_PI_LOG"
  for role in nora felix vera; do
    grep -q 'ext:pi-web-access/web_search' "$project/.pi/agents/$role.md"
    grep -q 'ext:pi-web-access/fetch_content' "$project/.pi/agents/$role.md"
    grep -q 'ext:pi-web-access/web_enable' "$project/.pi/agents/$role.md"
    grep -q 'WebSearch, WebFetch' "$project/.claude/agents/$role.md"
  done
  assert_absent 'pi-web-access/' "$project/.pi/agents/iris.md"
  assert_absent 'WebSearch' "$project/.claude/agents/iris.md"
  grep -q '## Web research' "$project/AGENTS.md"
  : > "$MOCK_PI_LOG"
  printf '{"packages":["%s"]}\n' "$subagents_pin" > "$pkg_home/.pi/agent/settings.json"
  HOME="$pkg_home" PI_CODING_AGENT_DIR="$pkg_home/.pi/agent" \
    "$root/install.sh" --harness pi --scope project --target "$pkg_project" --no-web > "$tmp/web-one"
  grep -Fxq "pi install $web_pin --no-approve" "$MOCK_PI_LOG"
  assert_absent 'pi install npm:@tintinweb/pi-subagents\|install -l' "$MOCK_PI_LOG"
  [[ "$(grep -c '^pi install ' "$MOCK_PI_LOG")" -eq 1 ]]
  "$root/install.sh" --harness pi,claude --scope project --target "$project" --with-web > "$tmp/web-again"
  grep -Fq "SKIP PI PACKAGE: $web_pin is already registered; unchanged." "$tmp/web-again"
  assert_absent '^WRITE \|^pi install ' "$tmp/web-again"
  [[ "$(grep -c '^pi install ' "$MOCK_PI_LOG")" -eq 1 ]]
}

test_antigravity_install() {
  # Antigravity CLI project-scope install, parallel workstream contracts, and idempotence.
  "$root/install.sh" --harness antigravity --scope project --target "$project" > "$tmp/agy-project"
  [[ -f "$project/.agents/rules/AGENTS.md" && ! -e "$project/.agents/plugin.json" ]]
  [[ -f "$project/.agents/skills/verification/SKILL.md" ]]
  [[ -x "$project/.agents/skills/verification/scripts/check-ownership.sh" ]]
  [[ -x "$project/.agents/skills/verification/scripts/check-readonly.sh" ]]
  assert_recovery_helper "$project/.agents/skills/verification"
  [[ ! -e "$project/.agents/skills/ui-ux" ]]
  cmp -s "$root/skills/alien-science-ideation/SKILL.md" "$project/.agents/skills/alien-science-ideation/SKILL.md"
  cmp -s "$root/skills/alien-science-ideation/references/discovery-workflow.md" "$project/.agents/skills/alien-science-ideation/references/discovery-workflow.md"
  grep -q 'opt-in' "$project/.agents/skills/alien-science-ideation/SKILL.md"
  assert_absent 'Always-on' "$project/.agents/skills/alien-science-ideation/SKILL.md"
  cmp -s "$root/skills/weight-space-network-audit/SKILL.md" "$project/.agents/skills/weight-space-network-audit/SKILL.md"
  assert_refs "$project/.agents/skills/weight-space-network-audit/references"
  grep -q '^## Opt-in Alien Science Ideation$' "$project/.agents/rules/AGENTS.md"
  assert_absent 'Alien Science Ideation is always on' "$project/.agents/rules/AGENTS.md"
  assert_absent 'Always-on Alien Science' "$project/.agents/rules/AGENTS.md"
  [[ ! -e "$project/.agents/agents/albert.md" ]]
  for role in nora felix vera iris; do
    [[ -f "$project/.agents/agents/$role.md" ]]
    grep -q "^name: $role$" "$project/.agents/agents/$role.md"
    grep -q '^subagent: true$' "$project/.agents/agents/$role.md"
    grep -q '^mainAgent: false$' "$project/.agents/agents/$role.md"
    grep -q 'Open with a headline' "$project/.agents/agents/$role.md"
    assert_absent 'Alien Science Ideation is always on' "$project/.agents/agents/$role.md"
    assert_absent 'Always-on Alien Science' "$project/.agents/agents/$role.md"
  done
  for rule in 'Dynamic workstreams, ownership, and acceptance' 'Exclusive write ownership' 'Independent verification gate' 'Peer messages are coordination, not authority'; do
    grep -q "$rule" "$project/.agents/rules/AGENTS.md"
  done
  grep -q 'exclusive owned files/path patterns' "$project/.agents/agents/felix.md"
  grep -q 'VERDICT PASS|FAIL|NOT RUN|BLOCKED' "$project/.agents/agents/vera.md"
  grep -q 'integration acceptance separately' "$project/.agents/agents/iris.md"
  grep -q 'coordinator authority' "$project/.agents/agents/nora.md"
  for role in nora vera; do
    grep -Fxq 'tools: [read_file, search_web]' "$project/.agents/agents/$role.md"
  done
  grep -Fxq 'tools: [read_file]' "$project/.agents/agents/iris.md"
  [[ "$(grep -c '<!-- QUINTET MANAGED START -->' "$project/.agents/rules/AGENTS.md")" -eq 1 ]]
  "$root/install.sh" --harness antigravity --scope project --target "$project" > "$tmp/agy-project-again"
  assert_absent '^WRITE ' "$tmp/agy-project-again"
  cp -- "$project/.agents/agents/iris.md" "$tmp/agy-web-iris"
  "$root/install.sh" --harness antigravity --scope project --target "$project" --no-web > "$tmp/agy-project-no-web"
  for role in nora vera iris; do
    grep -Fxq 'tools: [read_file]' "$project/.agents/agents/$role.md"
  done
  cmp -- "$tmp/agy-web-iris" "$project/.agents/agents/iris.md"
  grep -Fxq 'tools: [read_file, edit_file, write_file, run_command, manage_task]' "$project/.agents/agents/felix.md"
  "$root/install.sh" --harness antigravity --scope project --target "$project" > "$tmp/agy-project-restore-web"

  # Antigravity CLI global-scope install under mocked HOME without touching real $HOME.
  # The preview must name the quintet plugin directory before anything is written.
  agy_dry_home="$tmp/agy-dry-home"
  mkdir -p "$agy_dry_home"
  HOME="$agy_dry_home" XDG_CONFIG_HOME="$agy_dry_home/.config" "$root/install.sh" --harness antigravity --scope global --dry-run > "$tmp/agy-global-preview"
  grep -q "^WRITE $agy_dry_home/.gemini/config/plugins/quintet/plugin.json$" "$tmp/agy-global-preview"
  grep -q "^WRITE $agy_dry_home/.gemini/config/plugins/quintet/agents/nora.md$" "$tmp/agy-global-preview"
  assert_absent 'agents/albert.md' "$tmp/agy-global-preview"
  assert_absent 'plugins/albert' "$tmp/agy-global-preview"
  [[ ! -e "$agy_dry_home/.gemini" ]]
  HOME="$mock_home" XDG_CONFIG_HOME="$mock_home/.config" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-global"
  [[ "$(basename -- "$agy_global")" == quintet ]]
  [[ -f "$agy_global/plugin.json" && -f "$agy_global/rules/AGENTS.md" ]]
  [[ ! -e "$mock_home/.gemini/config/plugins/albert" ]]
  [[ -x "$agy_global/skills/verification/scripts/check-ownership.sh" ]]
  [[ -x "$agy_global/skills/verification/scripts/check-readonly.sh" ]]
  cmp -s "$root/skills/alien-science-ideation/SKILL.md" "$agy_global/skills/alien-science-ideation/SKILL.md"
  cmp -s "$root/skills/alien-science-ideation/references/discovery-workflow.md" "$agy_global/skills/alien-science-ideation/references/discovery-workflow.md"
  grep -q 'opt-in' "$agy_global/skills/alien-science-ideation/SKILL.md"
  assert_absent 'Always-on' "$agy_global/skills/alien-science-ideation/SKILL.md"
  cmp -s "$root/skills/weight-space-network-audit/SKILL.md" "$agy_global/skills/weight-space-network-audit/SKILL.md"
  assert_refs "$agy_global/skills/weight-space-network-audit/references"
  grep -q '^## Opt-in Alien Science Ideation$' "$agy_global/rules/AGENTS.md"
  assert_absent 'Alien Science Ideation is always on' "$agy_global/rules/AGENTS.md"
  assert_absent 'Always-on Alien Science' "$agy_global/rules/AGENTS.md"
  grep -q '"name": "quintet"' "$agy_global/plugin.json"
  [[ ! -e "$mock_home/.config/quintet/PERSONALITY.md" ]]
  assert_shipped_display_name "$agy_global/plugin.json"
  # Global Antigravity rules carry the full coordinator contract; no redundant agents/albert.md is written.
  grep -q '^## Dynamic workstreams, ownership, and acceptance$' "$agy_global/rules/AGENTS.md"
  grep -q '^## Dispatch$' "$agy_global/rules/AGENTS.md"
  grep -q '^## Delegation gate$' "$agy_global/rules/AGENTS.md"
  grep -q '^## Main-agent personality' "$agy_global/rules/AGENTS.md"
  assert_rendered_identity "$agy_global/rules/AGENTS.md"
  [[ "$(wc -c < "$agy_global/rules/AGENTS.md")" -le 24000 ]]
  assert_absent 'cross-project policy' "$agy_global/rules/AGENTS.md"
  [[ ! -e "$agy_global/agents/albert.md" ]]
  for role in nora felix vera iris; do
    [[ -f "$agy_global/agents/$role.md" ]]
    assert_absent 'Alien Science Ideation is always on' "$agy_global/agents/$role.md"
    assert_absent 'Always-on Alien Science' "$agy_global/agents/$role.md"
  done
  for role in nora felix vera iris; do grep -q "^name: $role$" "$agy_global/agents/$role.md"; done
  grep -q 'exclusive owned files/path patterns' "$agy_global/agents/felix.md"
  grep -q 'VERDICT PASS|FAIL|NOT RUN|BLOCKED' "$agy_global/agents/vera.md"
  HOME="$mock_home" XDG_CONFIG_HOME="$mock_home/.config" "$root/install.sh" --harness antigravity --scope global > "$tmp/agy-global-again"
  assert_absent '^WRITE ' "$tmp/agy-global-again"
  assert_absent '^ARCHIVE ' "$tmp/agy-global-again"
  assert_absent '^KEEP ' "$tmp/agy-global-again"
}

test_claude_v1_install() {
  local v1_project="$tmp/workflow-v1-project" role
  mkdir -p "$v1_project"
  "$root/install.sh" --harness claude --scope project --target "$v1_project" --workflow v1 --no-tui --no-web > "$tmp/workflow-v1-out"
  assert_workflow v1 "$v1_project/CLAUDE.md"
  for role in nora felix vera iris; do
    [[ -f "$v1_project/.claude/agents/$role.md" ]]
  done
  "$root/install.sh" --harness claude --scope project --target "$v1_project" --workflow v1 --no-tui --dry-run --no-web > "$tmp/workflow-v1-dry"
  assert_absent '^WRITE ' "$tmp/workflow-v1-dry"
}

assert_codex_agents() {
  local agent_dir="$1"
  python3 - "$root" "$agent_dir" <<'PY'
import pathlib, sys, tomllib
root, agent_dir = map(pathlib.Path, sys.argv[1:])
expected = {
    "nora": "Read-only investigation, architecture, research, root-cause analysis.",
    "felix": "Implement one bounded code change; perform targeted verification.",
    "vera": "Independent, read-only consequential-change review.",
    "iris": "User-facing end-to-end and smoke acceptance without source edits.",
}
for role, desc in expected.items():
    path = agent_dir / f"{role}.toml"
    text = path.read_text()
    if "developer_instructions = '''" not in text:
        raise SystemExit(f"missing TOML literal: {path}")
    doc = tomllib.loads(text)
    keys = {"name", "description", "developer_instructions"}
    if role != 'felix':
        keys.add('features')
        assert doc['features'] == {'shell_tool': False, 'request_permissions_tool': False}, path
    if set(doc) != keys:
        raise SystemExit(f"unexpected keys in {path}: {sorted(doc)}")
    body = (root / "agents" / f"{role}.md").read_bytes()
    got = doc["developer_instructions"].encode()
    if got != body or doc["name"] != role or doc["description"] != desc:
        raise SystemExit(f"agent mismatch: {role}")
PY
}
assert_codex_skills() {
  local skills_dir="$1" skill tool
  for skill in architecture domain-modeling documentation research alien-science-ideation weight-space-network-audit; do
    diff -r -x __pycache__ -x '*.pyc' -- "$root/skills/$skill" "$skills_dir/$skill"
  done
  diff -r -x __pycache__ -x '*.pyc' -- "$root/skills/verification/scripts" "$skills_dir/verification/scripts"
  for tool in check-graph.sh check-ownership.sh check-readonly.sh; do
    [[ -x "$skills_dir/verification/scripts/$tool" ]] || return 1
  done
}

test_codex_install_and_workflow_links() {
  # Codex is a harness. Unknown names still exit 2, before any write.
  rc=0
  "$root/install.sh" --harness nope --scope project --target "$project" --no-tui --no-web \
    > "$tmp/bad-harness" 2>&1 || rc=$?
  [[ "$rc" -eq 2 ]]
  grep -Fq 'Invalid harness: nope' "$tmp/bad-harness"
  assert_absent '^WRITE \|^DONE$' "$tmp/bad-harness"
  rc=0
  "$root/install.sh" --harness codex,bogus --scope project --target "$project" --no-tui --no-web \
    > "$tmp/bad-codex-harness" 2>&1 || rc=$?
  [[ "$rc" -eq 2 ]]
  grep -Fq 'Invalid harness: bogus' "$tmp/bad-codex-harness"
  "$root/install.sh" --help > "$tmp/help-codex"
  grep -Fq -- '--harness pi|claude|antigravity|codex' "$tmp/help-codex"
  assert_absent 'tail' "$tmp/help-codex"
  assert_absent 'truncat' "$tmp/help-codex"

  # Project Codex writes one AGENTS.md and four literal-string agents. Dry-run
  # writes no TOML and leaves no size-check temp files.
  codex_project="$tmp/codex-project"
  codex_dry_tmp="$tmp/codex-dry-tmp"
  mkdir -p "$codex_project" "$codex_dry_tmp"
  printf 'leave me\n' > "$codex_project/NOTES.txt"
  snapshot_tree "$codex_project" "$tmp/codex-dry-before"
  TMPDIR="$codex_dry_tmp" "$root/install.sh" --harness codex --scope project --target "$codex_project" \
    --workflow v2 --no-tui --no-web --dry-run > "$tmp/codex-dry"
  snapshot_tree "$codex_project" "$tmp/codex-dry-after"
  diff -u "$tmp/codex-dry-before" "$tmp/codex-dry-after"
  [[ -z "$(find "$codex_dry_tmp" -mindepth 1 -print -quit)" ]]
  [[ -z "$(find "$codex_project" \( -name '*.toml' -o -name '*size*' \) -print -quit)" ]]
  grep -Fxq "WRITE $codex_project/AGENTS.md" "$tmp/codex-dry"
  grep -Fxq "WRITE $codex_project/.codex/agents/nora.toml" "$tmp/codex-dry"
  grep -Fxq "WRITE $codex_project/.agents/skills/verification/SKILL.md" "$tmp/codex-dry"
  for ref in workflow.md v1.md v2.md read-only-verification.md peer-messaging.md; do
    grep -Fxq "WRITE $codex_project/.agents/skills/verification/references/$ref" "$tmp/codex-dry"
  done
  assert_absent 'pi install\|subagents.json' "$tmp/codex-dry"
  : > "$MOCK_PI_CALLS"
  "$root/install.sh" --harness codex --scope project --target "$codex_project" --workflow v2 --no-tui --no-web \
    > "$tmp/codex-project-out"
  [[ ! -s "$MOCK_PI_CALLS" ]]
  assert_workflow v2 "$codex_project/AGENTS.md"
  [[ "$(find "$codex_project" -name AGENTS.md | wc -l)" -eq 1 ]]
  [[ ! -e "$codex_project/.codex/config.toml" && ! -e "$codex_project/.pi" && ! -e "$codex_project/.claude" ]]
  assert_codex_agents "$codex_project/.codex/agents"
  assert_codex_skills "$codex_project/.agents/skills"
  assert_recovery_helper "$codex_project/.agents/skills/verification"
  [[ ! -e "$codex_project/.codex/skills" ]]
  [[ "$(wc -c < "$codex_project/AGENTS.md")" -le 32768 ]]
  printf 'web_search = "cached"\n' > "$codex_project/.codex/config.toml"
  "$root/install.sh" --harness codex --scope project --target "$codex_project" --workflow v2 --no-tui --with-web \
    > "$tmp/codex-project-again"
  assert_absent '^WRITE \|^WEB:' "$tmp/codex-project-again"
  cmp -- <(printf 'web_search = "cached"\n') "$codex_project/.codex/config.toml"
  "$root/install.sh" --harness codex --scope project --target "$codex_project" --workflow v1 --no-tui --no-web \
    > "$tmp/codex-v1"
  assert_workflow v1 "$codex_project/AGENTS.md"

  # Pi and Codex share one project contract. A Pi-only install of the same
  # personality produces the same AGENTS.md.
  shared_pi="$tmp/shared-pi"
  shared_both="$tmp/shared-both"
  mkdir -p "$shared_pi" "$shared_both"
  "$root/install.sh" --harness pi --scope project --target "$shared_pi" --workflow v2 --no-tui --no-web \
    > "$tmp/shared-pi-out"
  "$root/install.sh" --harness pi,codex --scope project --target "$shared_both" --workflow v2 --no-tui --no-web \
    > "$tmp/shared-both-out"
  cmp -- "$shared_pi/AGENTS.md" "$shared_both/AGENTS.md"
  [[ "$(find "$shared_both" -name AGENTS.md | wc -l)" -eq 1 ]]
  [[ -f "$shared_both/.pi/agents/felix.md" && -f "$shared_both/.codex/agents/felix.toml" ]]
  assert_codex_agents "$shared_both/.codex/agents"

  # Global Codex follows CODEX_HOME and does not touch config.toml, Pi, or Claude.
  codex_global_home="$tmp/codex-global-home"
  mkdir -p "$codex_global_home/.codex" "$codex_global_home/.pi/agent" "$codex_global_home/.claude"
  printf 'leave config\n' > "$codex_global_home/.codex/config.toml"
  printf 'leave pi\n' > "$codex_global_home/.pi/agent/keep"
  printf 'leave claude\n' > "$codex_global_home/.claude/keep"
  HOME="$codex_global_home" PI_CODING_AGENT_DIR="$codex_global_home/.pi/agent" \
    "$root/install.sh" --harness codex --scope global --workflow v2 --no-tui --no-web > "$tmp/codex-global-out"
  assert_workflow v2 "$codex_global_home/.codex/AGENTS.md"
  assert_codex_agents "$codex_global_home/.codex/agents"
  assert_codex_skills "$codex_global_home/.codex/skills"
  [[ ! -e "$codex_global_home/.agents" ]]
  cmp -- <(printf 'leave config\n') "$codex_global_home/.codex/config.toml"
  cmp -- <(printf 'leave pi\n') "$codex_global_home/.pi/agent/keep"
  cmp -- <(printf 'leave claude\n') "$codex_global_home/.claude/keep"
  [[ ! -e "$codex_global_home/.pi/agent/AGENTS.md" && ! -e "$codex_global_home/.claude/CLAUDE.md" ]]
  [[ ! -e "$codex_global_home/.pi/agent/agents" && ! -e "$codex_global_home/.claude/agents" ]]
  codex_alt="$tmp/codex-alt-home"
  codex_alt_parent="$tmp/codex-alt-parent"
  mkdir -p "$codex_alt" "$codex_alt_parent"
  printf 'alt config\n' > "$codex_alt/config.toml"
  HOME="$codex_alt_parent" CODEX_HOME="$codex_alt" PI_CODING_AGENT_DIR="$codex_alt_parent/.pi/agent" \
    "$root/install.sh" --harness codex --scope global --workflow v2 --no-tui --no-web > "$tmp/codex-alt-out"
  assert_workflow v2 "$codex_alt/AGENTS.md"
  assert_codex_agents "$codex_alt/agents"
  assert_codex_skills "$codex_alt/skills"
  [[ ! -e "$codex_alt_parent/.agents" ]]
  cmp -- <(printf 'alt config\n') "$codex_alt/config.toml"
  [[ ! -e "$codex_alt_parent/.codex" && ! -e "$codex_alt_parent/.pi" && ! -e "$codex_alt_parent/.claude" ]]

  # Check relocated Markdown in both scopes of every harness, including the peer
  # guide's backlink and anchors such as the verification skill's dependency graph.
  python3 - "$root" \
    "$project/.pi/skills" "$PI_CODING_AGENT_DIR/skills" \
    "$project/.claude/skills" "$HOME/.claude/skills" \
    "$project/.agents/skills" "$agy_global/skills" \
    "$codex_project/.agents/skills" "$codex_global_home/.codex/skills" "$codex_alt/skills" <<'PY'
from pathlib import Path
import re
import sys

root, *installations = map(Path, sys.argv[1:])
upstream = 'https://github.com/LazyGreed/quintet/blob/main/'
link = re.compile(r'(?<=\]\()[^\s)]+(?=\))')


def check_anchor(path, anchor):
    headings = re.findall(r'^#{1,6} +(.+)$', path.read_text(), re.MULTILINE)
    slugs = {re.sub(r'[^\w -]', '', heading.lower()).replace(' ', '-') for heading in headings}
    assert anchor in slugs, f'{path}: missing #{anchor}'


for skills in installations:
    for source, installed in (
        ('docs/workflow.md', 'verification/references/workflow.md'),
        ('skills/verification/SKILL.md', 'verification/SKILL.md'),
        ('docs/peer-messaging.md', 'verification/references/peer-messaging.md'),
    ):
        source_file, installed_file = root / source, skills / installed
        original, relocated = source_file.read_text(), installed_file.read_text()
        assert link.sub('', relocated) == link.sub('', original), f'{installed_file}: changed content'
        for source_link, installed_link in zip(link.findall(original), link.findall(relocated), strict=True):
            if source_link.startswith('https://'):
                assert installed_link == source_link, (installed_file, installed_link)
                continue
            source_path, _, source_anchor = source_link.partition('#')
            installed_path, _, anchor = installed_link.partition('#')
            source_target = (source_file.parent / source_path).resolve()
            assert anchor == source_anchor, (installed_file, installed_link)
            if source_target in (root / 'AGENTS.md', root / 'README.md'):
                assert installed_path == upstream + source_target.name, (installed_file, installed_link)
                target = source_target
            else:
                target = (installed_file.parent / installed_path).resolve()
                assert target.is_relative_to(skills), (installed_file, installed_link)
                assert target.is_file(), f'{installed_file}: missing {installed_link}'
                if source_target == root / 'docs/workflow.md':
                    assert target == skills / 'verification/references/workflow.md', (installed_file, installed_link)
                else:
                    assert target.read_bytes() == source_target.read_bytes(), (installed_file, installed_link)
            if anchor:
                check_anchor(target, anchor)
    for edition in ('v1', 'v2'):
        bundled = skills / f'verification/references/{edition}.md'
        assert bundled.read_bytes() == (root / f'workflows/{edition}.md').read_bytes(), bundled
print(f'installed workflow links PASS: {len(installations)} layouts')
PY

  # Verify install_skills() skips repo __pycache__ / *.pyc and --uninstall-runtime sweeps
  # skills/verification/scripts/__pycache__ without leaving orphan directories behind.
  local pycache_src="$tmp/pycache-src" pycache_proj="$tmp/pycache-proj" pycache_rt_proj="$tmp/pycache-rt-proj"
  local pycache_data="$tmp/pycache-data" pycache_cfg="$tmp/pycache-cfg"
  mkdir -p "$pycache_src" "$pycache_proj" "$pycache_rt_proj" "$pycache_data" "$pycache_cfg"
  tar -C "$root" --exclude='.git' -cf - . | tar -C "$pycache_src" -xf -
  mkdir -p "$pycache_src/skills/verification/scripts/__pycache__"
  printf 'fake-pyc' > "$pycache_src/skills/verification/scripts/__pycache__/leaked.cpython-312.pyc"
  printf 'stray-pyc' > "$pycache_src/skills/verification/scripts/stray.pyc"
  "$pycache_src/install.sh" --harness claude --scope project --target "$pycache_proj" --no-tui --no-web > "$tmp/pycache-install"
  [[ -z "$(find "$pycache_proj" \( -name '__pycache__' -o -name '*.pyc' \) -print -quit)" ]]
  QUINTET_RT_TESTING=1 QUINTET_RT_FAKE_ADAPTER=1 XDG_DATA_HOME="$pycache_data" XDG_CONFIG_HOME="$pycache_cfg" \
    "$pycache_src/install.sh" --harness claude --scope project --target "$pycache_rt_proj" --felix codex --no-tui --no-web \
    > "$tmp/pycache-rt-install"
  [[ -z "$(find "$pycache_data/quintet" \( -name '__pycache__' -o -name '*.pyc' \) -print -quit)" ]]
  python3 -c "import sys; sys.path.insert(0, sys.argv[1]); import _quintet_common" \
    "$pycache_data/quintet/skills/verification/scripts"
  [[ -d "$pycache_data/quintet/skills/verification/scripts/__pycache__" ]]
  QUINTET_RT_TESTING=1 QUINTET_RT_FAKE_ADAPTER=1 XDG_DATA_HOME="$pycache_data" XDG_CONFIG_HOME="$pycache_cfg" \
    "$pycache_src/install.sh" --scope project --target "$pycache_rt_proj" --uninstall-runtime --no-tui --no-web \
    > "$tmp/pycache-rt-uninstall"
  [[ ! -e "$pycache_data/quintet/skills/verification/scripts/__pycache__" ]]
  [[ ! -e "$pycache_data/quintet" ]]
}
