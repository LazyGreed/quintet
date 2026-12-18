#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/home"
cp "$root/tests/mock-pi.py" "$tmp/bin/pi"
chmod +x "$tmp/bin/pi"
export PATH="$tmp/bin:$PATH" HOME="$tmp/home" PI_CODING_AGENT_DIR="$tmp/home/.pi/agent"
export MOCK_PI_LOG="$tmp/pi-actions" MOCK_PI_CALLS="$tmp/pi-calls" MOCK_PI_VERSION=1.6.1
agent="$PI_CODING_AGENT_DIR"
mkdir -p "$agent"
printf '{"theme":"dark","packages":[]}\n' > "$agent/settings.json"
printf '# Local rules\nKeep this.\n' > "$agent/AGENTS.md"
install() { "$root/install.sh" "$@"; }
reject() {
    if "$@" > "$tmp/rejected.log" 2>&1; then
        echo "Expected failure: $*" >&2
        exit 1
    fi
}
# Dry-run does not call Pi or write files.
install --dry-run > "$tmp/dry"
grep -Fx 'WORKFLOW v2' "$tmp/dry"
grep -Fq 'npm:@tintinweb/pi-subagents' "$tmp/dry"
grep -Fq 'npm:pi-web-access' "$tmp/dry"
[[ ! -e "$tmp/pi-calls" && ! -d "$agent/agents" ]]
install > "$tmp/global"
grep -Fx 'DONE' "$tmp/global"
grep -Fx 'Keep this.' "$agent/AGENTS.md"
! grep -Fq 'sacrifice grammar' "$agent/AGENTS.md"
grep -Fx '## Workflow v2' "$agent/AGENTS.md"
[[ -x "$agent/skills/verification/scripts/check-graph.sh" ]]
[[ -x "$agent/skills/verification/scripts/check-readonly.sh" ]]
[[ -f "$agent/skills/verification/references/v2.md" ]]
[[ -f "$agent/skills/verification/references/workflow.md" ]]
[[ -f "$agent/skills/weight-space-network-audit/SKILL.md" ]]
[[ ! -d "$agent/skills/alien-science-ideation" ]]
grep -Fq 'tools: read, grep, find, ls, bash, edit, write' "$agent/agents/felix.md"
grep -Fx 'extensions: false' "$agent/agents/iris.md"
grep -Fq 'ext:pi-web-access/web_search' "$agent/agents/nora.md"
[[ ! -e "$agent/PERSONALITY.md" ]]
! grep -Fq 'Main-agent personality' "$agent/AGENTS.md"
[[ -z "$(find "$agent" -name '*.quintet-backup-*')" ]]
python3 - "$agent" "$root" <<'PY'
import json
from pathlib import Path
import sys
root = Path(sys.argv[1])
settings = json.loads((root / "settings.json").read_text())
assert settings["theme"] == "dark"
defaults = json.loads(Path(sys.argv[2], "config/settings.json").read_text())
assert settings == {**defaults, "theme": "dark"}
assert json.loads((root / "subagents.json").read_text()) == json.loads(Path(sys.argv[2], "config/subagents.json").read_text())
assert json.loads((root / "mcp.json").read_text()) == json.loads(Path(sys.argv[2], "config/mcp.json").read_text())
assert json.loads((root / "subagents.json").read_text())["fallbackSubagent"] == "none"
PY
# Rerun produces no writes or additional registrations.
cp "$agent/AGENTS.md" "$tmp/global-before"
install --harness pi --workflow v2 --no-tui > "$tmp/repeat"
! grep -q '^WRITE\|^INSTALL:' "$tmp/repeat"
cmp "$tmp/global-before" "$agent/AGENTS.md"
[[ "$(wc -l < "$tmp/pi-actions")" -eq 5 ]]
[[ -z "$(find "$agent" -name '*.quintet-backup-*')" ]]
# --no-web disables web grants on global install; normal install re-enables them.
install --no-web > "$tmp/no-web"
! grep -Fq 'ext:pi-web-access' "$agent/agents/nora.md"
grep -Fx 'extensions: false' "$agent/agents/nora.md"
[[ -z "$(find "$agent" -name '*.quintet-backup-*')" ]]
install > "$tmp/re-web"
grep -Fq 'ext:pi-web-access/web_search' "$agent/agents/nora.md"
! grep -Fx 'extensions: false' "$agent/agents/nora.md"
[[ -z "$(find "$agent" -name '*.quintet-backup-*')" ]]
# Upgrade a legacy managed block without deleting any user-owned file.
printf 'Name: Custom\nKeep replies concise.\n' > "$agent/PERSONALITY.md"
printf '# Local rules\nKeep this.\n<!-- QUINTET MANAGED START -->\n## Main-agent personality (user configuration)\nName: Custom\n<!-- QUINTET MANAGED END -->\n' > "$agent/AGENTS.md"
install > "$tmp/legacy-block-update"
! grep -Fq 'Name: Custom' "$agent/AGENTS.md"
! grep -Fq 'sacrifice grammar' "$agent/AGENTS.md"
grep -Fx 'Name: Custom' "$agent/PERSONALITY.md"
grep -Fx 'Keep this.' "$agent/AGENTS.md"
[[ "$(grep -Fxc '<!-- QUINTET MANAGED START -->' "$agent/AGENTS.md")" -eq 1 ]]
[[ -z "$(find "$agent" -name '*.quintet-backup-*')" ]]
# Upgrade merges managed keys into subagents.json and mcp.json while preserving custom keys.
printf '{"fallbackSubagent":"default","custom":42}\n' > "$agent/subagents.json"
printf '{"mcpServers":{"chrome-devtools":{"enabled":false},"other":{"command":"custom"}}}\n' > "$agent/mcp.json"
install > "$tmp/config-upgrade"
[[ -z "$(find "$agent" -name '*.quintet-backup-*')" ]]
python3 - "$agent" "$root" <<'PY_CONFIG'
import json
from pathlib import Path
import sys
agent, root = map(Path, sys.argv[1:])
assert json.loads((agent / "subagents.json").read_text()) == {**json.loads((root / "config/subagents.json").read_text()), "custom": 42}
mcp = json.loads((agent / "mcp.json").read_text())
assert mcp["mcpServers"]["other"] == {"command":"custom"}
assert mcp["mcpServers"]["chrome-devtools"] == json.loads((root / "config/mcp.json").read_text())["mcpServers"]["chrome-devtools"]
PY_CONFIG
# Reject removed scope/target flags, other harnesses, workflows, and malformed markers.
reject install --scope project
reject install --scope global
reject install --target "$tmp"
reject install --harness claude
reject install --workflow v1
cp "$agent/AGENTS.md" "$tmp/agents-valid"
printf '<!-- QUINTET MANAGED START -->\n' > "$agent/AGENTS.md"
reject install
grep -Fq 'Malformed managed' "$tmp/rejected.log"
mv "$tmp/agents-valid" "$agent/AGENTS.md"
# Migrate the two previously managed pins; preserve unrelated package/settings.
export PI_CODING_AGENT_DIR="$tmp/legacy-agent"
mkdir -p "$PI_CODING_AGENT_DIR"
pi seed npm:@tintinweb/pi-subagents@0.26.3 npm:pi-web-access@0.48.0 npm:unrelated
install > "$tmp/legacy-config"
[[ -z "$(find "$PI_CODING_AGENT_DIR" -name '*.quintet-backup-*')" ]]
python3 - "$PI_CODING_AGENT_DIR" "$root" <<'PY_LEGACY'
import json
from pathlib import Path
import sys
agent, root = map(Path, sys.argv[1:])
default = json.loads((root / "config/settings.json").read_text())
assert json.loads((agent / "settings.json").read_text()) == {**default, "packages": default["packages"] + ["npm:unrelated"]}
PY_LEGACY
export PI_CODING_AGENT_DIR="$agent"
# Registration failure must restore the original settings, not install partial profiles.
export PI_CODING_AGENT_DIR="$tmp/fail-agent"
mkdir -p "$PI_CODING_AGENT_DIR"
printf '{"theme":"light","packages":[]}\n' > "$PI_CODING_AGENT_DIR/settings.json"
cp "$PI_CODING_AGENT_DIR/settings.json" "$tmp/original-settings"
export MOCK_PI_INSTALL_FAIL='npm:pi-web-access'
reject install
cmp "$tmp/original-settings" "$PI_CODING_AGENT_DIR/settings.json"
[[ ! -e "$PI_CODING_AGENT_DIR/AGENTS.md" && ! -e "$PI_CODING_AGENT_DIR/subagents.json" && ! -e "$PI_CODING_AGENT_DIR/mcp.json" ]]
unset MOCK_PI_INSTALL_FAIL
export PI_CODING_AGENT_DIR="$agent"
echo 'install E2E PASS: Pi/V2, global-only, five packages, defaults, rules, idempotence, no-web, legacy upgrade, backup cleanup, rejection, rollback'
