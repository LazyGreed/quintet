#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/home" "$tmp/project"
cp "$root/tests/mock-pi.py" "$tmp/bin/pi"
chmod +x "$tmp/bin/pi"
export PATH="$tmp/bin:$PATH" HOME="$tmp/home" PI_CODING_AGENT_DIR="$tmp/home/.pi/agent"
export MOCK_PI_LOG="$tmp/pi-actions" MOCK_PI_CALLS="$tmp/pi-calls" MOCK_PI_VERSION=1.6.1
agent="$PI_CODING_AGENT_DIR"
project="$tmp/project"
mkdir -p "$agent"
printf '{"theme":"dark","packages":[]}\n' > "$agent/settings.json"
printf '# Local rules\nKeep this.\n' > "$agent/AGENTS.md"
printf '# Project rules\nKeep these.\n' > "$project/AGENTS.md"
rule='Remember every time that you communicated with me no matter the situation, you must be extremely concise, sacrifice grammar for the sake of concision, and be empirical. Save it as a skill if you want.'
install() { "$root/install.sh" "$@"; }
reject() {
    if "$@" > "$tmp/rejected.log" 2>&1; then
        echo "Expected failure: $*" >&2
        exit 1
    fi
}
# Dry-run does not call Pi or write files.
install --scope global --dry-run > "$tmp/dry"
grep -Fx 'WORKFLOW v2' "$tmp/dry"
grep -Fq 'npm:@tintinweb/pi-subagents@0.26.3' "$tmp/dry"
grep -Fq 'npm:pi-web-access@0.48.0' "$tmp/dry"
[[ ! -e "$tmp/pi-calls" && ! -d "$agent/agents" ]]
install --scope global > "$tmp/global"
grep -Fx 'DONE' "$tmp/global"
grep -Fx 'Keep this.' "$agent/AGENTS.md"
grep -Fx "$rule" "$agent/AGENTS.md"
grep -Fx '## Workflow v2' "$agent/AGENTS.md"
[[ -x "$agent/skills/verification/scripts/check-graph.sh" ]]
[[ -x "$agent/skills/verification/scripts/check-readonly.sh" ]]
grep -Fq 'tools: read, grep, find, ls, bash, edit, write' "$agent/agents/felix.md"
grep -Fx 'extensions: false' "$agent/agents/iris.md"
grep -Fq 'ext:pi-web-access/web_search' "$agent/agents/nora.md"
python3 - "$agent" <<'PY'
import json
from pathlib import Path
import sys
root = Path(sys.argv[1])
settings = json.loads((root / "settings.json").read_text())
assert settings["theme"] == "dark"
assert set(settings["packages"]) == {"npm:@tintinweb/pi-subagents@0.26.3", "npm:pi-web-access@0.48.0"}
assert json.loads((root / "subagents.json").read_text())["fallbackSubagent"] == "none"
PY
# Rerun produces no writes or additional registrations.
cp "$agent/AGENTS.md" "$tmp/global-before"
install --harness pi --workflow v2 --scope global --no-tui > "$tmp/repeat"
! grep -q '^WRITE\|^INSTALL:' "$tmp/repeat"
cmp "$tmp/global-before" "$agent/AGENTS.md"
[[ "$(wc -l < "$tmp/pi-actions")" -eq 2 ]]
# Project scope preserves user rules, removes old managed identity, and disables web grants on request.
install --scope project --target "$project" --no-web > "$tmp/project-log"
grep -Fx 'Keep these.' "$project/AGENTS.md"
grep -Fx "$rule" "$project/AGENTS.md"
! grep -Fq 'ext:pi-web-access' "$project/.pi/agents/nora.md"
grep -Fx 'extensions: false' "$project/.pi/agents/nora.md"
[[ ! -e "$project/PERSONALITY.md" ]]
! grep -Fq 'Main-agent personality' "$project/AGENTS.md"
# Upgrade a legacy managed block without deleting any user-owned file.
printf 'Name: Custom\nKeep replies concise.\n' > "$project/PERSONALITY.md"
printf '# Project rules\nKeep these.\n<!-- QUINTET MANAGED START -->\n## Main-agent personality (user configuration)\nName: Custom\n<!-- QUINTET MANAGED END -->\n' > "$project/AGENTS.md"
install --scope project --target "$project" > "$tmp/project-update"
! grep -Fq 'Name: Custom' "$project/AGENTS.md"
grep -Fx 'Name: Custom' "$project/PERSONALITY.md"
grep -Fx 'Keep these.' "$project/AGENTS.md"
[[ -f "$project/.pi/skills/verification/references/v2.md" ]]
[[ -f "$project/.pi/skills/verification/references/workflow.md" ]]
[[ ! -d "$project/.pi/skills/alien-science-ideation" && ! -d "$project/.pi/skills/weight-space-network-audit" ]]
[[ "$(grep -Fxc '<!-- QUINTET MANAGED START -->' "$project/AGENTS.md")" -eq 1 ]]
# Reject other harnesses, workflows, malformed markers, and conflicting fallback.
reject install --scope global --harness claude
reject install --scope global --workflow v1
printf '<!-- QUINTET MANAGED START -->\n' > "$project/AGENTS.md"
reject install --scope project --target "$project"
grep -Fq 'Malformed managed' "$tmp/rejected.log"
printf '{"fallbackSubagent":"default"}\n' > "$agent/subagents.json"
reject install --scope global
grep -Fq 'fallbackSubagent' "$tmp/rejected.log"
printf '{"fallbackSubagent":"none"}\n' > "$agent/subagents.json"
# Registration failure must restore the original settings, not install partial profiles.
export PI_CODING_AGENT_DIR="$tmp/fail-agent"
mkdir -p "$PI_CODING_AGENT_DIR"
printf '{"theme":"light","packages":[]}\n' > "$PI_CODING_AGENT_DIR/settings.json"
cp "$PI_CODING_AGENT_DIR/settings.json" "$tmp/original-settings"
export MOCK_PI_INSTALL_FAIL='npm:pi-web-access@0.48.0'
reject install --scope global
cmp "$tmp/original-settings" "$PI_CODING_AGENT_DIR/settings.json"
[[ ! -e "$PI_CODING_AGENT_DIR/AGENTS.md" ]]
unset MOCK_PI_INSTALL_FAIL
export PI_CODING_AGENT_DIR="$agent"
# Linked checkout resolves to primary project; never installs into linked tree.
git init -q "$tmp/primary"
git -C "$tmp/primary" -c user.name=Test -c user.email=test@example.invalid commit --allow-empty -qm base
git -C "$tmp/primary" worktree add -qb feature "$tmp/linked"
install --scope project --target "$tmp/linked" > "$tmp/linked-log"
[[ -f "$tmp/primary/AGENTS.md" && ! -e "$tmp/linked/AGENTS.md" ]]
echo 'install E2E PASS: Pi/V2, pins, rules, scope, linked checkout, idempotence, no-web, legacy upgrade, rejection, rollback'
