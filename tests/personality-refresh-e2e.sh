#!/usr/bin/env bash
set -Eeuo pipefail
trap 'printf "Personality refresh E2E failed at line %s: %s\n" "$LINENO" "$BASH_COMMAND" >&2' ERR
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT

export HOME="$tmp/home" PI_CODING_AGENT_DIR="$tmp/pi agent" CODEX_HOME="$tmp/codex home"
export XDG_CONFIG_HOME="$HOME/.config" XDG_DATA_HOME="$HOME/.local/share"
export QUINTET_RT_TESTING=1 QUINTET_RT_FAKE_ADAPTER=1
export PI_CALLS="$tmp/pi-calls" PATH="$tmp/bin:$PATH"
mkdir -p "$HOME" "$tmp/bin" "$tmp/prev" "$tmp/project"
cp -a "$root"/{install.sh,AGENTS.md,agents,lib,docs,runtime,skills,workflows} "$tmp/prev/"
printf 'Name: Earlier\n\n# Personality\nEarlier style.\n' > "$tmp/prev/PERSONALITY.md"

cat > "$tmp/bin/pi" <<'PI'
#!/usr/bin/env bash
set -eu
printf '%s\n' "$*" >> "$PI_CALLS"
case "$*" in
  --version) printf 'pi 1.6.1\n' ;;
  'list --no-approve')
    printf 'User packages:\n  npm:@tintinweb/pi-subagents@0.26.3\n    %s\n  npm:pi-web-access@0.48.0\n    %s\n' \
      "$PI_CODING_AGENT_DIR/subagents" "$PI_CODING_AGENT_DIR/web" ;;
  *) exit 1 ;;
esac
PI
chmod +x "$tmp/bin/pi"
mkdir -p "$PI_CODING_AGENT_DIR/subagents" "$PI_CODING_AGENT_DIR/web"
printf '{"name":"@tintinweb/pi-subagents","version":"0.26.3"}\n' > "$PI_CODING_AGENT_DIR/subagents/package.json"
printf '{"name":"pi-web-access","version":"0.48.0"}\n' > "$PI_CODING_AGENT_DIR/web/package.json"
printf '{"packages":["npm:@tintinweb/pi-subagents@0.26.3","npm:pi-web-access@0.48.0"],"defaultModel":"local-model"}\n' > "$PI_CODING_AGENT_DIR/settings.json"

harnesses=(--no-tui --harness pi,claude,codex,antigravity)
project=(--scope project --target "$tmp/project")
agy="$HOME/.gemini/config/plugins/quintet"
global_instructions=("$PI_CODING_AGENT_DIR/AGENTS.md" "$HOME/.claude/CLAUDE.md" "$CODEX_HOME/AGENTS.md" "$agy/rules/AGENTS.md")
project_instructions=("$tmp/project/AGENTS.md" "$tmp/project/CLAUDE.md" "$tmp/project/.agents/rules/AGENTS.md")
"$tmp/prev/install.sh" "${harnesses[@]}" --scope global --workflow v1 --coordinator claude --nora codex > "$tmp/seed-global"
"$tmp/prev/install.sh" "${harnesses[@]}" "${project[@]}" --workflow v2 --coordinator agy --nora codex > "$tmp/seed-project"
grep -Fq '## Runtime' "$HOME/.claude/CLAUDE.md"
grep -Fq '## Runtime' "$tmp/project/.agents/rules/AGENTS.md"
cp "$PI_CALLS" "$tmp/pi-before"

keep_parts() {
  local location="$1"
  shift
  python3 -I -B - "$location" "$@" <<'PY'
from pathlib import Path
import sys

snapshot, *files = sys.argv[1:]
for i, file in enumerate(files):
    data = Path(file).read_bytes()
    start = data.index(b'## Main-agent personality (user configuration)\n')
    start = data.index(b'\n\n<!--', start) if False else data.index(b'take priority.\n\n', start) + len(b'take priority.\n\n')
    end = data.index(b'<!-- QUINTET MANAGED END -->', start)
    Path(f'{snapshot}-{i}-prefix').write_bytes(data[:start])
    Path(f'{snapshot}-{i}-suffix').write_bytes(data[end:])
PY
}

assert_identity() {
  local source="$1"
  shift
  python3 -I -B - "$source" "$@" <<'PY'
from pathlib import Path
import sys

personality = Path(sys.argv[1]).read_bytes().replace(b'\r\n', b'\n')
if not personality.endswith(b'\n'):
    personality += b'\n'
for name in sys.argv[2:]:
    data = Path(name).read_bytes()
    assert b'take priority.\n\n' + personality + b'<!-- QUINTET MANAGED END -->' in data, name
PY
}

assert_measured() {
  local out="$1" harness="$2" file="$3"
  grep -Fxq "SIZE $harness $(wc -c < "$file") bytes $file" "$out"
}

snapshot() {
  local out="$1"
  shift
  python3 -I -B - "$@" > "$out" <<'PY'
import hashlib
from pathlib import Path
import sys

ignore = {'AGENTS.md', 'CLAUDE.md', 'PERSONALITY.md', 'plugin.json'}
for tree in map(Path, sys.argv[2:]):
    for path in sorted(tree.rglob('*')):
        if sys.argv[1] == 'untouched' and (path.name in ignore or any(
            'quintet-backup-' in part or part == 'quintet-rule-backups' or part == '.quintet-rule-backups'
            for part in path.parts
        )):
            continue
        if path.is_file():
            print(path, hashlib.sha256(path.read_bytes()).hexdigest())
        elif path.is_dir():
            print(path, 'directory')
PY
}

trees=("$HOME" "$PI_CODING_AGENT_DIR" "$CODEX_HOME" "$tmp/project")
for file in "${global_instructions[@]}" "${project_instructions[@]}"; do
  { printf 'Keep initial user bytes.\r\n\n'; cat "$file"; printf '\nKeep trailing bytes without a newline.'; } > "$tmp/surrounded"
  cp "$tmp/surrounded" "$file"
done
python3 -I -B - "$agy/plugin.json" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
path.write_bytes(path.read_bytes().replace(b'  "version":', b'  "extra": {"displayName":"Earlier"},\r\n  "version":'))
PY
cp "$agy/plugin.json" "$tmp/plugin-before"
keep_parts "$tmp/before" "${global_instructions[@]}" "${project_instructions[@]}"
snapshot "$tmp/assets-before" untouched "${trees[@]}"

"$root/install.sh" "${harnesses[@]}" --scope global --refresh-personality > "$tmp/global-refresh"
assert_identity "$root/PERSONALITY.md" "${global_instructions[@]}"
for i in 0 1 2 3; do
  names=(pi claude codex agy)
  assert_measured "$tmp/global-refresh" "${names[i]}" "${global_instructions[i]}"
done
python3 -I -B - "$tmp/plugin-before" "$agy/plugin.json" <<'PY'
from pathlib import Path
import sys

before, after = [Path(file).read_bytes() for file in sys.argv[1:]]
assert after == before.replace(b'"displayName": "Earlier"', b'"displayName": "Denia"', 1)
PY

printf 'Name: Project Override\r\n\r\n# Voice\r\nKeep the project style.' > "$tmp/project/PERSONALITY.md"
cp "$tmp/project/PERSONALITY.md" "$tmp/project-override"
"$root/install.sh" "${harnesses[@]}" "${project[@]}" --refresh-personality > "$tmp/project-refresh"
assert_identity "$tmp/project-override" "${project_instructions[@]}"
cmp "$tmp/project-override" "$tmp/project/PERSONALITY.md"
assert_measured "$tmp/project-refresh" pi "${project_instructions[0]}"
assert_measured "$tmp/project-refresh" codex "${project_instructions[0]}"

snapshot "$tmp/before-migrate" all "${trees[@]}"
"$root/install.sh" "${harnesses[@]}" "${project[@]}" --migrate-personality --dry-run > "$tmp/migration-preview"
grep -Fq "BACKUP personality '$tmp/project/PERSONALITY.md' (dry run)" "$tmp/migration-preview"
snapshot "$tmp/after-preview" all "${trees[@]}"
cmp "$tmp/before-migrate" "$tmp/after-preview"

# Fail after several writes through the real installer transaction.
export REAL_CP="$(command -v cp)" FAIL_DST="${project_instructions[2]}"
mkdir "$tmp/fail-copy"
cat > "$tmp/fail-copy/cp" <<'CP'
#!/usr/bin/env bash
if [[ "$1" == -p && "$2" == -- && "$3" == */new-* && "$4" == "${FAIL_DST%/*}"/.quintet-tmp.* ]]; then
  printf 'partial write\n' > "$4"
  exit 1
fi
exec "$REAL_CP" "$@"
CP
chmod +x "$tmp/fail-copy/cp"
if PATH="$tmp/fail-copy:$PATH" "$root/install.sh" "${harnesses[@]}" "${project[@]}" \
    --migrate-personality > "$tmp/migration-failed" 2>&1; then
  exit 1
fi
grep -Fq 'Install failed; undid writes from this run.' "$tmp/migration-failed"
snapshot "$tmp/after-failure" all "${trees[@]}"
cmp "$tmp/before-migrate" "$tmp/after-failure"

"$root/install.sh" "${harnesses[@]}" "${project[@]}" --migrate-personality > "$tmp/migration"
cmp "$root/PERSONALITY.md" "$tmp/project/PERSONALITY.md"
backups=("$tmp/project"/PERSONALITY.md.quintet-backup-*)
[[ ${#backups[@]} -eq 1 ]]
cmp "$tmp/project-override" "${backups[0]}"
grep -F -- "-> '${backups[0]}'" "$tmp/migration"
assert_identity "$root/PERSONALITY.md" "${project_instructions[@]}"
keep_parts "$tmp/after" "${global_instructions[@]}" "${project_instructions[@]}"
for i in 0 1 2 3 4 5 6; do
  cmp "$tmp/before-$i-prefix" "$tmp/after-$i-prefix"
  cmp "$tmp/before-$i-suffix" "$tmp/after-$i-suffix"
done
snapshot "$tmp/assets-after" untouched "${trees[@]}"
cmp "$tmp/assets-before" "$tmp/assets-after"
cmp "$tmp/pi-before" "$PI_CALLS"
"$root/install.sh" "${harnesses[@]}" "${project[@]}" --migrate-personality > "$tmp/migration-repeat"
if grep -Eq '^(WRITE|BACKUP) ' "$tmp/migration-repeat"; then exit 1; fi

# Preflight rejects a late overflow before migrating the override or touching other harnesses.
cp "$tmp/project-override" "$tmp/project/PERSONALITY.md"
python3 -I -B -c 'print("x" * 24000)' >> "${project_instructions[2]}"
snapshot "$tmp/overflow-before" all "${trees[@]}"
for mode in --dry-run --no-tui; do
  if "$root/install.sh" "${harnesses[@]}" "${project[@]}" --migrate-personality "$mode" > "$tmp/overflow" 2>&1; then exit 1; fi
  grep -Fq 'exceeds 24000.' "$tmp/overflow"
  if grep -Eq '^WRITE ' "$tmp/overflow"; then exit 1; fi
  snapshot "$tmp/overflow-after" all "${trees[@]}"
  cmp "$tmp/overflow-before" "$tmp/overflow-after"
done

# Codex and Pi share AGENTS.md, but Codex enforces its byte budget.
python3 -I -B -c 'print("Name: Big\n\n" + "x" * 32768)' > "$tmp/project/PERSONALITY.md"
if "$root/install.sh" --harness pi,codex "${project[@]}" --refresh-personality > "$tmp/overflow" 2>&1; then exit 1; fi
grep -Fq 'exceeds 32768.' "$tmp/overflow"

printf '%s\n' 'personality refresh E2E PASS'
