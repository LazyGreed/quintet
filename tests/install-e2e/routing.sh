#!/usr/bin/env bash

test_runtime_routing() {
  # Help documents every new option and variable.
  "$root/install.sh" --help > "$tmp/rt-help"
  for word in --coordinator --felix --vera --iris --nora --model --effort --account --with-runtime \
      --routing-preview --uninstall-runtime QUINTET_COORDINATOR QUINTET_FELIX QUINTET_WITH_RUNTIME \
      _MODEL _EFFORT _ACCOUNT quintet-rt; do
    grep -Fq -- "$word" "$tmp/rt-help"
  done

  # All-native choices change nothing: same tree as a plain install, no runtime files, no runtime text.
  for h in claude codex antigravity; do
    rt_fresh
    rt_inst --harness "$h" --scope project --target "$rt_proj"
    [[ "$rt_rc" -eq 0 ]]
    assert_absent 'RUNTIME\|ROUTING' "$tmp/rt-out"
    snapshot_tree "$rt_proj" "$tmp/rt-plain"
    rt_fresh
    c="$h"; [[ "$h" != antigravity ]] || c=agy
    rt_inst --harness "$h" --scope project --target "$rt_proj" --coordinator "$c" --felix "$c" --vera "$c" --iris "$c" --nora "$c"
    [[ "$rt_rc" -eq 0 ]]
    snapshot_tree "$rt_proj" "$tmp/rt-explicit"
    diff -u "$tmp/rt-plain" "$tmp/rt-explicit"
    rt_fresh
    QUINTET_COORDINATOR="$c" QUINTET_FELIX="$c" rt_inst --harness "$h" --scope project --target "$rt_proj"
    [[ "$rt_rc" -eq 0 ]]
    snapshot_tree "$rt_proj" "$tmp/rt-env"
    diff -u "$tmp/rt-plain" "$tmp/rt-env"
    [[ ! -e "$rt_proj/.quintet" ]]
    [[ -z "$(find "$HOME" "$rt_proj" \( -name 'runtime.json' -o -name 'quintet-rt' -o -name '.quintet-runtime-*' \) | head -n1)" ]]
    grep -Fq 'RUNTIME all roles native: no runtime files or runtime.json written' "$tmp/rt-out"
    if grep -rIlF -e 'quintet-rt' -e 'QUINTET RUNTIME' "$rt_proj" >/dev/null 2>&1; then
      echo "runtime text leaked into an all-native $h install" >&2; exit 1
    fi
  done
  # Global all-native: nothing under the XDG runtime paths.
  rt_fresh
  rt_inst --harness claude --scope global --coordinator claude --felix claude
  [[ "$rt_rc" -eq 0 && ! -e "$XDG_CONFIG_HOME/quintet" && ! -e "$XDG_DATA_HOME/quintet" ]]
  [[ -z "$(find "$HOME" \( -name 'runtime.json' -o -name 'quintet-rt' \) | head -n1)" ]]

  # Every 4^5 harness combination is accepted and routes natively exactly when it matches the coordinator.
  rt_fresh
  RT_INSTALL="$root/install.sh" RT_PROJ="$rt_proj" python3 -I -B - <<'PY'
import itertools, os, subprocess
from concurrent.futures import ThreadPoolExecutor
install, proj = os.environ['RT_INSTALL'], os.environ['RT_PROJ']
H = ['pi', 'claude', 'codex', 'agy']
FULL = {'pi': 'pi', 'claude': 'claude', 'codex': 'codex', 'agy': 'antigravity'}
ROLES = ['felix', 'vera', 'iris', 'nora']
def run(combo):
    coord, *workers = combo
    argv = ['bash', install, '--no-tui', '--harness', FULL[coord], '--scope', 'project', '--target', proj,
            '--coordinator', coord, '--routing-preview']
    for role, h in zip(ROLES, workers):
        argv += ['--' + role, h]
    p = subprocess.run(argv, capture_output=True, text=True)
    assert p.returncode == 0, (combo, p.stderr)
    rows = {l.split()[1]: l for l in p.stdout.splitlines() if l.startswith('ROUTING ')}
    assert set(rows) == set(ROLES), (combo, p.stdout)
    for role, h in zip(ROLES, workers):
        row = rows[role]
        assert f' harness={h} ' in row, (combo, row)
        want = 'native' if h == coord else 'runtime'
        assert f' route={want} ' in row, (combo, row)
        assert (' access=write ' in row) == (role == 'felix'), (combo, row)
    assert f'COORDINATOR harness={coord} route=host' in p.stdout, (combo, p.stdout)
    return combo
combos = list(itertools.product(H, repeat=5))
assert len(combos) == 1024
with ThreadPoolExecutor(8) as pool:
    assert len(list(pool.map(run, combos))) == 1024
PY
  [[ ! -e "$rt_proj/.quintet" && -z "$(find "$HOME" -name 'runtime.json' | head -n1)" ]]  # preview writes nothing

  # Project install: a heterogeneous config, runtime files, launcher, doctor, and scoped coordinator text.
  rt_fresh
  rt_account="$tmp/rt-account"
  mkdir -p "$rt_account"
  printf 'CANARY-SECRET-TOKEN\n' > "$rt_account/auth.json"
  if [[ "$(id -u)" -ne 0 ]]; then chmod 000 "$rt_account/auth.json"; fi  # an installer that read it would fail
  rt_args=(--harness claude,codex --scope project --target "$rt_proj" --coordinator claude
    --felix codex --model felix=gpt-x --effort felix=high --vera claude --model vera=opus
    --iris pi --account "iris=$rt_account")
  # Without global registration, --scope project --account fails (exit 2) and writes nothing (including dry-run / preview).
  snapshot_tree "$rt_proj" "$tmp/rt-unreg-before"
  for rt_extra in "" "--dry-run" "--routing-preview"; do
    # shellcheck disable=SC2086
    rt_inst "${rt_args[@]}" $rt_extra
    [[ "$rt_rc" -eq 2 ]]
    grep -Fq 'not registered in global config' "$tmp/rt-err"
    snapshot_tree "$rt_proj" "$tmp/rt-unreg-after"
    diff -u "$tmp/rt-unreg-before" "$tmp/rt-unreg-after"
    [[ -z "$(find "$HOME" \( -name 'runtime.json' -o -name 'quintet-rt' \) | head -n1)" ]]
  done
  # Pre-register the account path in the global config allow-list so the project install is authorized.
  mkdir -p "$XDG_CONFIG_HOME/quintet"
  python3 -I -B - "$XDG_CONFIG_HOME/quintet/runtime.json" "$rt_account" <<'PY'
import json, sys
with open(sys.argv[1], "w") as f:
    json.dump({"version": 1, "accounts": [sys.argv[2]]}, f)
PY
  rt_inst "${rt_args[@]}"
  [[ "$rt_rc" -eq 0 ]]
  grep -Fqx 'DONE' "$tmp/rt-out"
  grep -Fq 'ROUTING felix harness=codex model=gpt-x effort=high route=runtime access=write' "$tmp/rt-out"
  grep -Fq 'ROUTING vera harness=claude model=opus route=runtime access=read-only' "$tmp/rt-out"
  grep -Fq "ROUTING iris harness=pi account=$rt_account route=runtime access=read-only" "$tmp/rt-out"
  grep -Fq 'ROUTING nora harness=claude route=native access=read-only' "$tmp/rt-out"
  grep -Fq 'RUNTIME doctor ok' "$tmp/rt-out"
  python3 -I -B - "$rt_proj/.quintet/runtime.json" "$rt_account" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
assert c == {'version': 1, 'main': {'harness': 'claude'}, 'agents': {
    'felix': {'harness': 'codex', 'model': 'gpt-x', 'effort': 'high'},
    'vera': {'harness': 'claude', 'model': 'opus'},
    'iris': {'harness': 'pi', 'account': sys.argv[2]}}}, c
PY
  # Runtime code lives only under the user's data directory; the project gets runtime.json and nothing else,
  # so a write-role worker in the project cannot change code the coordinator runs.
  [[ -x "$XDG_DATA_HOME/quintet/runtime/quintet-rt" && -f "$XDG_DATA_HOME/quintet/runtime/quintet_rt/cli.py" ]]
  rt_helpers=(skills/verification/scripts/check-{graph,ownership,readonly}.sh
              skills/verification/scripts/{check-recovery,worktree-placement}.py)
  for helper in "${rt_helpers[@]}"; do
    [[ -x "$XDG_DATA_HOME/quintet/$helper" && ! -e "$rt_proj/$helper" ]]
    cmp -- "$root/$helper" "$XDG_DATA_HOME/quintet/$helper"
  done
  for role in felix vera iris nora; do [[ -f "$XDG_DATA_HOME/quintet/agents/$role.md" ]]; done
  [[ "$(find "$rt_proj/.quintet" | sort | tr '\n' ' ')" == "$rt_proj/.quintet $rt_proj/.quintet/runtime.json " ]]
  [[ -z "$(find "$rt_proj" \( -name 'quintet-rt' -o -name 'quintet_rt' -o -name '.quintet-runtime-*' \) | head -n1)" ]]
  # The core refuses a project config inside a write role's cwd; the installer says so.
  grep -Fq 'RUNTIME WARN a write role routed through the runtime cannot use the project config' "$tmp/rt-out"
  # The launcher works from the install and agrees with the preview.
  "$XDG_DATA_HOME/quintet/runtime/quintet-rt" --project "$rt_proj" plan felix > "$tmp/rt-plan"
  grep -Fq 'runtime' "$tmp/rt-plan"
  # Only the coordinator harness's instruction file carries the runtime section (once), with no polling.
  [[ "$(rt_runtime_block_count "$rt_proj/CLAUDE.md")" -eq 1 ]]
  grep -Fq '`~/.local/share/quintet/runtime/quintet-rt plan <role>`' "$rt_proj/CLAUDE.md"
  grep -Fq '`dispatch|wait|result`; never poll. Same authority.' "$rt_proj/CLAUDE.md"
  [[ "$(rt_runtime_block_count "$rt_proj/AGENTS.md")" -eq 0 ]]
  assert_absent 'quintet-rt' "$rt_proj/AGENTS.md"
  if grep -rlF 'quintet-rt' "$rt_proj/.claude/agents" "$rt_proj/.codex/agents" 2>/dev/null; then
    echo "worker profiles must not carry runtime instructions" >&2; exit 1
  fi
  # Credentials: the account is a path only. No secret reached the output or the tree.
  if grep -rIlF 'CANARY-SECRET-TOKEN' "$rt_proj" "$tmp/rt-out" "$tmp/rt-err" "$HOME" 2>/dev/null; then
    echo "credential contents leaked" >&2; exit 1
  fi
  [[ -z "$(find "$rt_proj" "$HOME" -name 'auth.json' | head -n1)" ]]
  [[ -z "$(find "$rt_proj/.quintet" "$XDG_DATA_HOME/quintet" -perm /o+w | head -n1)" ]]
  # Idempotent: a rerun changes nothing and adds no backups.
  snapshot_tree "$rt_proj" "$tmp/rt-first"
  snapshot_tree "$HOME" "$tmp/rt-first-home"
  rt_inst "${rt_args[@]}"
  [[ "$rt_rc" -eq 0 ]]
  snapshot_tree "$rt_proj" "$tmp/rt-second"
  snapshot_tree "$HOME" "$tmp/rt-second-home"
  diff -u "$tmp/rt-first" "$tmp/rt-second"
  diff -u "$tmp/rt-first-home" "$tmp/rt-second-home"
  [[ -z "$(find "$rt_proj" -name '*quintet-backup*' | head -n1)" ]]
  chmod 600 "$rt_account/auth.json" 2>/dev/null || true
  # A read-only role routed in project scope has no write-role problem, so no warning.
  rt_fresh
  rt_inst --harness claude --scope project --target "$rt_proj" --vera codex
  [[ "$rt_rc" -eq 0 ]]
  assert_absent 'RUNTIME WARN a write role' "$tmp/rt-out"
  # Global scope has no project config, so no warning even for a write role.
  rt_fresh
  rt_inst --harness claude --scope global --felix codex
  [[ "$rt_rc" -eq 0 ]]
  assert_absent 'RUNTIME WARN a write role' "$tmp/rt-out"
  # Dry-run writes nothing even when a role routes through the runtime.
  rt_fresh
  snapshot_tree "$rt_proj" "$tmp/rt-dry-before"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex --dry-run
  [[ "$rt_rc" -eq 0 ]]
  grep -Fq 'route=runtime' "$tmp/rt-out"
  snapshot_tree "$rt_proj" "$tmp/rt-dry-after"
  diff -u "$tmp/rt-dry-before" "$tmp/rt-dry-after"
  [[ -z "$(find "$HOME" -type f | head -n1)" ]]

  # Global scope: config under XDG config, runtime under XDG data; flags override environment.
  rt_fresh
  QUINTET_FELIX=pi QUINTET_VERA=pi rt_inst --harness claude --scope global --felix codex
  [[ "$rt_rc" -eq 0 ]]
  python3 -I -B - "$XDG_CONFIG_HOME/quintet/runtime.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
assert c['agents'] == {'felix': {'harness': 'codex'}, 'vera': {'harness': 'pi'}}, c
PY
  [[ -x "$XDG_DATA_HOME/quintet/runtime/quintet-rt" && -f "$XDG_DATA_HOME/quintet/agents/felix.md" ]]
  [[ "$(rt_runtime_block_count "$HOME/.claude/CLAUDE.md")" -eq 1 ]]

  # A Codex coordinator gets the section in AGENTS.md (within its budget), preserving user text.
  rt_fresh
  printf '# Mine\nKeep this.\n' > "$rt_proj/AGENTS.md"
  rt_inst --harness codex --scope project --target "$rt_proj" --coordinator codex --vera claude --iris agy
  [[ "$rt_rc" -eq 0 ]]
  [[ "$(rt_runtime_block_count "$rt_proj/AGENTS.md")" -eq 1 ]]
  grep -Fqx 'Keep this.' "$rt_proj/AGENTS.md"
  [[ "$(wc -c < "$rt_proj/AGENTS.md")" -le 32768 ]]
  [[ ! -e "$rt_proj/CLAUDE.md" ]]

  # Explicit runtime request with every role native writes a main-only config; env works too.
  rt_fresh
  rt_inst --harness claude --scope project --target "$rt_proj" --with-runtime
  [[ "$rt_rc" -eq 0 && -f "$rt_proj/.quintet/runtime.json" && -x "$XDG_DATA_HOME/quintet/runtime/quintet-rt" && ! -e "$rt_proj/.quintet/runtime" ]]
  python3 -I -B -c 'import json,sys; c=json.load(open(sys.argv[1])); assert c=={"version":1,"main":{"harness":"claude"}}, c' "$rt_proj/.quintet/runtime.json"
  rt_fresh
  QUINTET_WITH_RUNTIME=1 rt_inst --harness claude --scope project --target "$rt_proj"
  [[ "$rt_rc" -eq 0 && -f "$rt_proj/.quintet/runtime.json" ]]
}

test_runtime_uninstall_and_path_checks() {
  # Backups and rollback: an existing runtime.json is backed up and restored by --uninstall-runtime.
  rt_fresh
  mkdir -p "$rt_proj/.quintet"
  printf '{"version": 1, "main": {"harness": "claude"}, "agents": {"nora": {"harness": "codex"}}}\n' > "$rt_proj/.quintet/runtime.json"
  cp "$rt_proj/.quintet/runtime.json" "$tmp/rt-orig-config"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  backup="$(find "$rt_proj/.quintet" -maxdepth 1 -name 'runtime.json.quintet-backup-*' | head -n1)"
  [[ -n "$backup" ]]
  cmp "$backup" "$tmp/rt-orig-config"
  if cmp -s "$rt_proj/.quintet/runtime.json" "$tmp/rt-orig-config"; then echo "config was not replaced" >&2; exit 1; fi
  rt_inst --scope project --target "$rt_proj" --uninstall-runtime
  [[ "$rt_rc" -eq 0 ]]
  cmp "$rt_proj/.quintet/runtime.json" "$tmp/rt-orig-config"
  [[ ! -e "$XDG_DATA_HOME/quintet" ]]
  # The native install is untouched, and a second uninstall is a no-op.
  [[ -f "$rt_proj/CLAUDE.md" && -f "$rt_proj/.claude/agents/felix.md" ]]
  rt_inst --scope project --target "$rt_proj" --uninstall-runtime
  [[ "$rt_rc" -eq 0 ]]
  cmp "$rt_proj/.quintet/runtime.json" "$tmp/rt-orig-config"

  # Reinstall adds the bundled helpers to an earlier runtime layout and records them for uninstall.
  rt_fresh
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_manifest="$XDG_DATA_HOME/quintet/.quintet-runtime-manifest"
  grep -Fv 'skills/verification/scripts/' "$rt_manifest" > "$tmp/rt-old-manifest"
  cp -- "$tmp/rt-old-manifest" "$rt_manifest"
  for helper in "${rt_helpers[@]}"; do rm -- "$XDG_DATA_HOME/quintet/$helper"; done
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  for helper in "${rt_helpers[@]}"; do
    cmp -- "$root/$helper" "$XDG_DATA_HOME/quintet/$helper"
    grep -Fq -- "$XDG_DATA_HOME/quintet/$helper" "$rt_manifest"
  done
  # Uninstall keeps modified and unmanaged files, and a user-edited config.
  rt_user_helper="$XDG_DATA_HOME/quintet/skills/verification/scripts/notes.txt"
  printf 'user helper note\n' > "$rt_user_helper"
  printf '# mine\n' >> "$XDG_DATA_HOME/quintet/runtime/quintet_rt/cli.py"
  printf '\n' >> "$rt_proj/.quintet/runtime.json"
  printf 'user note\n' > "$rt_proj/.quintet/NOTES.txt"
  cp "$XDG_DATA_HOME/quintet/runtime/quintet_rt/cli.py" "$tmp/rt-edited-cli"
  cp "$rt_proj/.quintet/runtime.json" "$tmp/rt-edited-config"
  rt_inst --scope project --target "$rt_proj" --uninstall-runtime
  [[ "$rt_rc" -eq 0 ]]
  cmp "$XDG_DATA_HOME/quintet/runtime/quintet_rt/cli.py" "$tmp/rt-edited-cli"
  cmp "$rt_proj/.quintet/runtime.json" "$tmp/rt-edited-config"
  grep -Fqx 'user note' "$rt_proj/.quintet/NOTES.txt"
  [[ ! -e "$XDG_DATA_HOME/quintet/runtime/quintet-rt" && ! -e "$XDG_DATA_HOME/quintet/agents" ]]
  grep -Fqx 'user helper note' "$rt_user_helper"
  for helper in "${rt_helpers[@]}"; do [[ ! -e "$XDG_DATA_HOME/quintet/$helper" ]]; done
  grep -Fq 'KEEP' "$tmp/rt-out"

  # A BLOCKED doctor does not pass silently: a config error exits 3, keeps the config, writes a marker, and a rerun clears it.
  rt_fresh
  mkdir -p "$XDG_CONFIG_HOME/quintet"
  printf '{not json\n' > "$XDG_CONFIG_HOME/quintet/runtime.json"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 3 ]]
  grep -Fq 'RUNTIME BLOCKED' "$tmp/rt-out"
  grep -Fq 'PARTIAL' "$tmp/rt-out"
  assert_absent '^DONE$' "$tmp/rt-out"
  [[ -f "$rt_proj/.quintet/runtime.json" && -f "$XDG_DATA_HOME/quintet/.quintet-runtime-blocked" && ! -e "$rt_proj/.quintet/.quintet-runtime-blocked" ]]
  rm -f "$XDG_CONFIG_HOME/quintet/runtime.json"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 && ! -e "$XDG_DATA_HOME/quintet/.quintet-runtime-blocked" ]]
  grep -Fqx 'DONE' "$tmp/rt-out"

  # Refuse symlinked targets; nothing is written through them.
  rt_fresh
  mkdir -p "$tmp/rt-elsewhere"
  ln -s "$tmp/rt-elsewhere" "$rt_proj/.quintet"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -ne 0 ]]
  grep -Fq 'Refusing symlinked path' "$tmp/rt-err"
  [[ -z "$(find "$tmp/rt-elsewhere" -mindepth 1 | head -n1)" && ! -e "$XDG_DATA_HOME/quintet" ]]
  # A symlinked data directory is refused too, and nothing is written through it.
  rt_fresh
  mkdir -p "$tmp/rt-elsewhere2" "$XDG_DATA_HOME"
  ln -s "$tmp/rt-elsewhere2" "$XDG_DATA_HOME/quintet"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -ne 0 ]]
  grep -Fq 'Refusing symlinked path' "$tmp/rt-err"
  [[ -z "$(find "$tmp/rt-elsewhere2" -mindepth 1 | head -n1)" && ! -e "$rt_proj/.quintet" ]]
  rt_fresh
  mkdir -p "$rt_proj/.quintet"
  printf 'precious\n' > "$tmp/rt-precious"
  ln -s "$tmp/rt-precious" "$rt_proj/.quintet/runtime.json"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -ne 0 ]]
  grep -Fqx 'precious' "$tmp/rt-precious"
  grep -Fq 'Refusing symlinked path' "$tmp/rt-err"
}

test_runtime_lifecycle_and_inputs() {
  # Both scopes share one copy of the code: removing one scope keeps it, the last removal deletes it.
  rt_fresh
  rt_inst --harness claude --scope global --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_inst --harness claude --scope project --target "$rt_proj" --vera codex
  [[ "$rt_rc" -eq 0 ]]
  rt_inst --scope project --target "$rt_proj" --uninstall-runtime
  [[ "$rt_rc" -eq 0 && -x "$XDG_DATA_HOME/quintet/runtime/quintet-rt" && -f "$XDG_CONFIG_HOME/quintet/runtime.json" && ! -e "$rt_proj/.quintet" ]]
  grep -Fq 'still used by 1 other install scope' "$tmp/rt-out"
  rt_inst --scope global --uninstall-runtime
  [[ "$rt_rc" -eq 0 && ! -e "$XDG_DATA_HOME/quintet" && ! -e "$XDG_CONFIG_HOME/quintet" ]]
  # Antigravity as a worker harness.
  rt_fresh
  rt_inst --harness claude --scope project --target "$rt_proj" --vera agy
  [[ "$rt_rc" -eq 0 ]]
  grep -Fq 'ROUTING vera harness=agy route=runtime' "$tmp/rt-out"

  # Invalid input fails with status 2 before anything is written.
  rt_fresh
  snapshot_tree "$rt_proj" "$tmp/rt-bad-before"
  while IFS='|' read -r label args; do
    # shellcheck disable=SC2086
    rt_inst --harness claude --scope project --target "$rt_proj" $args
    if [[ "$rt_rc" -ne 2 ]]; then printf 'expected status 2 for %s, got %s\n' "$label" "$rt_rc" >&2; exit 1; fi
    snapshot_tree "$rt_proj" "$tmp/rt-bad-after"
    diff -u "$tmp/rt-bad-before" "$tmp/rt-bad-after"
    [[ -z "$(find "$HOME" \( -name 'runtime.json' -o -name 'quintet-rt' \) | head -n1)" ]]
  done <<'CASES'
unknown harness|--felix bogus
bad effort|--felix codex --effort felix=ultra
relative account|--felix codex --account felix=rel/dir
dotdot account|--felix codex --account felix=/a/../b
unknown role|--model bogus=x
missing equals|--effort felix
coordinator outside harness|--coordinator pi
CASES
  # Invalid environment values fail the same way.
  QUINTET_FELIX=bogus rt_inst --harness claude --scope project --target "$rt_proj"
  [[ "$rt_rc" -eq 2 ]]
  QUINTET_FELIX_EFFORT=ultra rt_inst --harness claude --scope project --target "$rt_proj"
  [[ "$rt_rc" -eq 2 ]]
  # Free-form values reject control characters and unbounded lengths before anything is written.
  rt_fresh
  snapshot_tree "$rt_proj" "$tmp/rt-ctl-before"
  rt_ctl_cases=(
    "model newline|model|$(printf 'gpt\nx')"
    "model injected count|model|$(printf 'x\nRUNTIME_ROLES 0')"
    "model CR|model|$(printf 'gpt\rx')"
    "model tab|model|$(printf 'gpt\tx')"
    "model DEL|model|$(printf 'gpt\177x')"
    "effort newline|effort|$(printf 'high\nx')"
    "effort tab|effort|$(printf 'high\tx')"
    "account newline|account|$(printf '/tmp/a\nb')"
    "account CR|account|$(printf '/tmp/a\rb')"
    "account tab|account|$(printf '/tmp/a\tb')"
    "model too long|model|$(printf 'm%.0s' $(seq 1 129))"
    "account too long|account|/$(printf 'a%.0s' $(seq 1 4100))"
    "account relative|account|rel/dir"
  )
  for rt_c in "${rt_ctl_cases[@]}"; do
    rt_label="${rt_c%%|*}"; rt_rest="${rt_c#*|}"; rt_kind="${rt_rest%%|*}"; rt_val="${rt_rest#*|}"
    rt_inst --harness claude --scope project --target "$rt_proj" --felix codex "--$rt_kind" "felix=$rt_val"
    if [[ "$rt_rc" -ne 2 ]]; then printf 'expected status 2 for flag %s, got %s\n' "$rt_label" "$rt_rc" >&2; exit 1; fi
    rt_var="QUINTET_FELIX_$(printf '%s' "$rt_kind" | tr '[:lower:]' '[:upper:]')"
    env "$rt_var=$rt_val" QUINTET_FELIX=codex "$root/install.sh" --no-tui --no-web --harness claude --scope project --target "$rt_proj" \
      > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
    if [[ "$rt_rc" -ne 2 ]]; then printf 'expected status 2 for env %s, got %s\n' "$rt_label" "$rt_rc" >&2; exit 1; fi
    snapshot_tree "$rt_proj" "$tmp/rt-ctl-after"
    diff -u "$tmp/rt-ctl-before" "$tmp/rt-ctl-after"
    [[ -z "$(find "$HOME" \( -name 'runtime.json' -o -name 'quintet-rt' \) | head -n1)" ]]
  done
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex --model "felix=$(printf 'x\ty')"
  grep -Fq 'control characters are not allowed' "$tmp/rt-err"
  # A value in the allowed shape still installs (when the project account is globally allow-listed) and the count is derived from the build output.
  mkdir -p "$XDG_CONFIG_HOME/quintet"
  python3 -I -B - "$XDG_CONFIG_HOME/quintet/runtime.json" "$tmp" <<'PY'
import json, sys
with open(sys.argv[1], "w") as f:
    json.dump({"version": 1, "accounts": [sys.argv[2]]}, f)
PY
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex --model 'felix=gpt-5.1-high' --account "felix=$tmp"
  [[ "$rt_rc" -eq 0 ]]
  grep -Fq 'ROUTING felix harness=codex model=gpt-5.1-high account='"$tmp"' route=runtime' "$tmp/rt-out"

  # Without HOME or an absolute XDG path the runtime paths cannot be derived: fail with status 2
  # and write nothing (a root-relative path such as /.local/share must never be used).
  rt_fresh
  for rt_envs in "-u HOME -u XDG_DATA_HOME -u XDG_CONFIG_HOME" "HOME= XDG_DATA_HOME= XDG_CONFIG_HOME=" \
      "HOME=relative XDG_DATA_HOME=rel XDG_CONFIG_HOME=rel"; do
    for rt_args_x in "--scope global --uninstall-runtime" "--scope project --target $rt_proj --uninstall-runtime" \
        "--harness claude --scope project --target $rt_proj --felix codex" "--harness claude --scope project --target $rt_proj --felix codex --routing-preview"; do
      # shellcheck disable=SC2086
      env $rt_envs PI_CODING_AGENT_DIR="$HOME/.pi/agent" "$root/install.sh" --no-tui --no-web $rt_args_x > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
      if [[ "$rt_rc" -ne 2 ]]; then printf 'expected status 2 without HOME (%s | %s), got %s\n' "$rt_envs" "$rt_args_x" "$rt_rc" >&2; cat "$tmp/rt-err" >&2; exit 1; fi
      grep -Fq 'Cannot locate the user' "$tmp/rt-err"
    done
  done
  [[ ! -e "$rt_proj/.quintet" && -z "$(find "$HOME" -type f | head -n1)" ]]
  # An absolute XDG_DATA_HOME is enough for a project scope without HOME.
  env -u HOME XDG_DATA_HOME="$XDG_DATA_HOME" PI_CODING_AGENT_DIR="$HOME/.pi/agent" "$root/install.sh" --no-tui --no-web --scope project --target "$rt_proj" --uninstall-runtime > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
  [[ "$rt_rc" -eq 0 ]] && grep -Fq 'nothing to remove' "$tmp/rt-out"

  # --uninstall-runtime refuses when a directory inside the install root is a symlink that leaves it.
  rt_fresh
  rt_inst --harness claude --scope global --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_sym_data="$(rt_data)"
  rt_outside="$tmp/rt-outside-$rt_case"
  mkdir -p "$rt_outside"
  cp -a "$rt_sym_data/runtime/." "$rt_outside/"
  mv "$rt_sym_data/runtime" "$rt_sym_data/runtime.real"
  ln -s "$rt_outside" "$rt_sym_data/runtime"
  snapshot_tree "$rt_outside" "$tmp/rt-sym-out-before"
  snapshot_tree "$XDG_DATA_HOME" "$tmp/rt-sym-data-before"
  rt_inst --scope global --uninstall-runtime
  [[ "$rt_rc" -eq 1 ]]
  grep -Fq 'Refusing to uninstall' "$tmp/rt-err"
  snapshot_tree "$rt_outside" "$tmp/rt-sym-out-after"
  snapshot_tree "$XDG_DATA_HOME" "$tmp/rt-sym-data-after"
  diff -u "$tmp/rt-sym-out-before" "$tmp/rt-sym-out-after"
  diff -u "$tmp/rt-sym-data-before" "$tmp/rt-sym-data-after"
  [[ -f "$rt_outside/quintet-rt" && -f "$XDG_CONFIG_HOME/quintet/runtime.json" && -f "$rt_sym_data/.quintet-runtime-scope.global" ]]
  # A nested directory redirected outside the root is refused too, also on a dry run.
  rm "$rt_sym_data/runtime"; mv "$rt_sym_data/runtime.real" "$rt_sym_data/runtime"
  mkdir "$tmp/rt-outside2-$rt_case"
  mv "$rt_sym_data/runtime/quintet_rt" "$tmp/rt-outside2-$rt_case/quintet_rt"
  ln -s "$tmp/rt-outside2-$rt_case/quintet_rt" "$rt_sym_data/runtime/quintet_rt"
  rt_inst --scope global --uninstall-runtime --dry-run
  [[ "$rt_rc" -eq 1 ]]
  grep -Fq 'Refusing to uninstall' "$tmp/rt-err"
  [[ -f "$tmp/rt-outside2-$rt_case/quintet_rt/config.py" ]]
  # Restore the layout and uninstall cleanly.
  rm "$rt_sym_data/runtime/quintet_rt"; mv "$tmp/rt-outside2-$rt_case/quintet_rt" "$rt_sym_data/runtime/quintet_rt"
  rt_inst --scope global --uninstall-runtime
  [[ "$rt_rc" -eq 0 && ! -e "$XDG_DATA_HOME/quintet" ]]

  # A symlink inside the root must also leave identical unmanaged helper copies untouched.
  rt_fresh
  rt_inst --harness claude --scope global --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_sym_data="$(rt_data)"
  rt_scripts="$rt_sym_data/skills/verification/scripts"
  rt_unmanaged="$rt_sym_data/unmanaged-scripts"
  mkdir "$rt_unmanaged"
  cp -- "$rt_scripts/check-graph.sh" "$rt_unmanaged/check-graph.sh"
  mv -- "$rt_scripts" "$tmp/rt-original-scripts"
  ln -s -- "$rt_unmanaged" "$rt_scripts"
  snapshot_tree "$rt_sym_data" "$tmp/rt-sym-in-before"
  rt_inst --scope global --uninstall-runtime
  snapshot_tree "$rt_sym_data" "$tmp/rt-sym-in-after"
  diff -u "$tmp/rt-sym-in-before" "$tmp/rt-sym-in-after"
  [[ "$rt_rc" -eq 1 && -f "$XDG_CONFIG_HOME/quintet/runtime.json" ]]
  grep -Fq "Refusing to uninstall: $rt_scripts is a symlink" "$tmp/rt-err"

  # Flags win over the environment.
  QUINTET_FELIX=codex rt_inst --harness claude --scope project --target "$rt_proj" --felix claude
  [[ "$rt_rc" -eq 0 && ! -e "$rt_proj/.quintet" ]]
}

rt_stat() { python3 -I -B -c 'import os,sys
for p in sys.argv[1:]:
    s = os.stat(p); print(p, oct(s.st_mode & 0o777), s.st_ino, s.st_mtime_ns)' "$@"; }

test_runtime_environment_and_file_preservation() {
  # S3R2-CASE native-no-home
  # A native-only install never reads HOME or the XDG directories: with HOME unset, empty, or relative the
  # project tree is byte-identical to the install made under a normal HOME, for every harness.
  for h in claude codex antigravity; do
    rt_fresh
    rt_inst --harness "$h" --scope project --target "$rt_proj"
    [[ "$rt_rc" -eq 0 ]]
    snapshot_tree "$rt_proj" "$tmp/nh-ref-$h"
    for rt_nh in "-u HOME" "HOME=" "HOME=relative/home"; do
      rt_fresh
      # shellcheck disable=SC2086
      env -u XDG_DATA_HOME -u XDG_CONFIG_HOME $rt_nh PI_CODING_AGENT_DIR="$tmp/nh-pi" "$root/install.sh" --no-tui --no-web \
        --harness "$h" --scope project --target "$rt_proj" > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
      if [[ "$rt_rc" -ne 0 ]]; then printf 'native-only %s install failed without a usable HOME (%s): %s\n' "$h" "$rt_nh" "$rt_rc" >&2; cat "$tmp/rt-err" >&2; exit 1; fi
      snapshot_tree "$rt_proj" "$tmp/nh-now"
      diff -u "$tmp/nh-ref-$h" "$tmp/nh-now"
      [[ -z "$(find "$HOME" -type f | head -n1)" && ! -e "$rt_proj/.quintet" ]]
    done
  done
  # Explicit all-native choices need no HOME either, but a real runtime request still does (status 2, nothing written).
  rt_fresh
  env -u HOME -u XDG_DATA_HOME -u XDG_CONFIG_HOME PI_CODING_AGENT_DIR="$tmp/nh-pi" "$root/install.sh" --no-tui --no-web \
    --harness claude --scope project --target "$rt_proj" --coordinator claude --felix claude > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
  [[ "$rt_rc" -eq 0 ]]
  for rt_nh in "-u HOME" "HOME=relative/home"; do
    rt_fresh
    # shellcheck disable=SC2086
    env -u XDG_DATA_HOME -u XDG_CONFIG_HOME $rt_nh PI_CODING_AGENT_DIR="$tmp/nh-pi" "$root/install.sh" --no-tui --no-web \
      --harness claude --scope project --target "$rt_proj" --with-runtime > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
    [[ "$rt_rc" -eq 2 ]]
    grep -Fq 'Cannot locate the user' "$tmp/rt-err"
    [[ ! -e "$rt_proj/.quintet" && ! -e "$rt_proj/CLAUDE.md" ]]
  done

  # S3R2-CASE control-chars
  # Control characters in HOME or XDG paths never reach the report, the instruction text, or the filesystem.
  rt_nl=$'\n'
  rt_cc() {  # ENV... -- installer args; expects status 2 and a control-character message
    local envs=()
    while [[ "$1" != -- ]]; do envs+=("$1"); shift; done
    shift
    env "${envs[@]}" PI_CODING_AGENT_DIR="$tmp/nh-pi" "$root/install.sh" --no-tui --no-web "$@" > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
    if [[ "$rt_rc" -ne 2 ]]; then printf 'expected status 2 for control characters (%s | %s), got %s\n' "${envs[*]}" "$*" "$rt_rc" >&2; cat "$tmp/rt-err" >&2; exit 1; fi
    grep -Fq 'control characters' "$tmp/rt-err"
    if grep -rqF INJECTED "$tmp/rt-out" "$rt_proj" 2>/dev/null; then echo "control character reached output or project" >&2; exit 1; fi
    [[ -z "$(find "$rt_proj" -type f | head -n1)" && -z "$(find "$tmp" -maxdepth 1 \( -name 'bad-data*' -o -name 'bad-home*' -o -name 'bad-cfg*' \) | head -n1)" ]]
  }
  rt_fresh; rt_cc "XDG_DATA_HOME=$tmp/bad-data${rt_nl}INJECTED" -- --harness claude --scope project --target "$rt_proj" --felix codex
  rt_fresh; rt_cc "XDG_DATA_HOME=$tmp/bad-data"$'\t'"tab" -- --harness claude --scope project --target "$rt_proj" --felix codex --routing-preview
  rt_fresh; rt_cc "XDG_DATA_HOME=$tmp/bad-data${rt_nl}INJECTED" -- --scope project --target "$rt_proj" --uninstall-runtime
  rt_fresh; rt_cc -u XDG_DATA_HOME "HOME=$tmp/bad-home${rt_nl}INJECTED" -- --harness claude --scope project --target "$rt_proj" --felix codex
  rt_fresh; rt_cc "XDG_CONFIG_HOME=$tmp/bad-cfg${rt_nl}INJECTED" -- --harness claude --scope global --felix codex
  rt_fresh; rt_cc "XDG_CONFIG_HOME=$tmp/bad-cfg${rt_nl}INJECTED" -- --scope global --uninstall-runtime

  # S3R2-CASE tui-conflicts
  # The interactive installer cannot honor runtime-only operations; refuse the combination up front.
  rt_fresh
  for rt_flag in --uninstall-runtime --routing-preview; do
    rt_inst --tui --scope project --target "$rt_proj" "$rt_flag"
    [[ "$rt_rc" -eq 2 ]]
    grep -Fq 'cannot be combined with --tui' "$tmp/rt-err"
    grep -Fq -- "$rt_flag" "$tmp/rt-err"
  done
  [[ -z "$(find "$rt_proj" "$HOME" -type f | head -n1)" ]]

  # S3R2-CASE backups
  # An "ours" runtime.json replaced on reinstall needs no backup; a user-edited one keeps the recorded original.
  rt_quintet_backups() { find "$@" -name '*quintet-backup-*' | sort; }
  rt_fresh
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex --vera codex
  [[ "$rt_rc" -eq 0 ]]
  grep -Fq '"vera"' "$rt_proj/.quintet/runtime.json"
  if [[ -n "$(rt_quintet_backups "$rt_proj" "$XDG_DATA_HOME")" ]]; then rt_quintet_backups "$rt_proj" "$XDG_DATA_HOME" >&2; echo "unrecorded backup left behind" >&2; exit 1; fi
  rt_inst --scope project --target "$rt_proj" --uninstall-runtime
  [[ "$rt_rc" -eq 0 && ! -e "$rt_proj/.quintet" && ! -e "$XDG_DATA_HOME/quintet" ]]
  # With a pre-existing user config: one backup, the original; reinstall adds none; uninstall restores it and removes it.
  rt_fresh
  mkdir -p "$rt_proj/.quintet"
  printf '{"version": 1, "main": {"harness": "claude"}, "agents": {"nora": {"harness": "codex"}}}\n' > "$rt_proj/.quintet/runtime.json"
  cp "$rt_proj/.quintet/runtime.json" "$tmp/rt-orig-config"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex --vera codex
  [[ "$rt_rc" -eq 0 ]]
  [[ "$(rt_quintet_backups "$rt_proj" | wc -l)" -eq 1 && -z "$(rt_quintet_backups "$XDG_DATA_HOME")" ]]
  cmp "$(rt_quintet_backups "$rt_proj")" "$tmp/rt-orig-config"
  rt_inst --scope project --target "$rt_proj" --uninstall-runtime
  [[ "$rt_rc" -eq 0 ]]
  cmp "$rt_proj/.quintet/runtime.json" "$tmp/rt-orig-config"
  [[ -z "$(rt_quintet_backups "$rt_proj")" && ! -e "$XDG_DATA_HOME/quintet" ]]
  # The user edits the installed config, then reinstalls with new routing: the edit is saved in a reported backup and the
  # original stays recorded, so uninstall restores the original and nothing recorded is orphaned.
  rt_fresh
  mkdir -p "$rt_proj/.quintet"
  cp "$tmp/rt-orig-config" "$rt_proj/.quintet/runtime.json"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_first_backup="$(rt_quintet_backups "$rt_proj")"
  [[ -f "$rt_first_backup" ]]
  printf 'edited by user\n' >> "$rt_proj/.quintet/runtime.json"
  cp "$rt_proj/.quintet/runtime.json" "$tmp/rt-user-edit"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex --vera codex
  [[ "$rt_rc" -eq 0 ]]
  grep -Fq 'BACKUP existing runtime.json' "$tmp/rt-out"
  [[ -f "$rt_first_backup" ]]
  rt_edit_backup="$(rt_quintet_backups "$rt_proj" | grep -vxF "$rt_first_backup")"
  cmp "$rt_edit_backup" "$tmp/rt-user-edit"
  rt_inst --scope project --target "$rt_proj" --uninstall-runtime
  [[ "$rt_rc" -eq 0 ]]
  cmp "$rt_proj/.quintet/runtime.json" "$tmp/rt-orig-config"
  [[ ! -e "$rt_first_backup" ]]
  cmp "$rt_edit_backup" "$tmp/rt-user-edit"
  [[ ! -e "$XDG_DATA_HOME/quintet" ]]

  # S3R2-CASE modes
  # Identical content and an acceptable mode: not rewritten, not chmod'ed (a stricter user mode stays).
  rt_fresh
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_files=("$XDG_DATA_HOME/quintet/runtime/quintet_rt/cli.py" "$XDG_DATA_HOME/quintet/runtime/quintet-rt" \
    "$XDG_DATA_HOME/quintet/agents/felix.md" "$rt_proj/.quintet/runtime.json" "$XDG_DATA_HOME/quintet/.quintet-runtime-manifest")
  chmod 600 "${rt_files[0]}" "${rt_files[2]}" "${rt_files[3]}" "${rt_files[4]}"
  chmod 700 "${rt_files[1]}"
  rt_stat "${rt_files[@]}" > "$tmp/rt-stat-before"
  sleep 1
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  rt_stat "${rt_files[@]}" > "$tmp/rt-stat-after"
  diff -u "$tmp/rt-stat-before" "$tmp/rt-stat-after"
  # A file that lost a bit the runtime needs is repaired, without chmod(1) (it follows symlinks).
  rt_chmod_log="$tmp/rt-chmod-log"
  mkdir -p "$tmp/rt-no-chmod"
  cat > "$tmp/rt-no-chmod/chmod" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >> "${RT_CHMOD_LOG:?}"
PATH=${PATH#*:}
exec chmod "$@"
EOF
  chmod +x "$tmp/rt-no-chmod/chmod"
  : > "$rt_chmod_log"
  chmod 440 "${rt_files[1]}"
  PATH="$tmp/rt-no-chmod:$PATH" RT_CHMOD_LOG="$rt_chmod_log" rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 && -x "${rt_files[1]}" ]]
  [[ -n "$(find "${rt_files[1]}" -prune -perm 540 -print)" ]]
  assert_absent "${rt_files[1]}" "$rt_chmod_log"
  : > "$rt_chmod_log"
  chmod 000 "${rt_files[0]}"
  PATH="$tmp/rt-no-chmod:$PATH" RT_CHMOD_LOG="$rt_chmod_log" rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 && -r "${rt_files[0]}" ]]
  python3 -I -B -c 'import os,sys; raise SystemExit(0 if (os.stat(sys.argv[1]).st_mode & 0o777) == 0o400 else 1)' "${rt_files[0]}"
  assert_absent "${rt_files[0]}" "$rt_chmod_log"
  # A symlink is still refused, and the target mode is not changed by a following chmod.
  rt_fresh
  rt_secret="$tmp/rt-mode-secret"
  printf 'secret\n' > "$rt_secret"
  chmod 000 "$rt_secret"
  mkdir -p "$rt_proj/.quintet"
  ln -s "$rt_secret" "$rt_proj/.quintet/runtime.json"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -ne 0 ]]
  grep -Fq 'Refusing symlinked path' "$tmp/rt-err"
  python3 -I -B -c 'import os,sys; raise SystemExit(0 if (os.stat(sys.argv[1]).st_mode & 0o777) == 0 else 1)' "$rt_secret"
  chmod 600 "$rt_secret"
  # An unreadable runtime.json is a short error from cfg-state, not a traceback.
  rt_fresh
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -eq 0 ]]
  chmod 000 "$rt_proj/.quintet/runtime.json"
  rt_inst --harness claude --scope project --target "$rt_proj" --felix codex
  [[ "$rt_rc" -ne 0 ]]
  grep -Fq "Cannot read $rt_proj/.quintet/runtime.json" "$tmp/rt-err"
  assert_absent 'Traceback' "$tmp/rt-err"
  python3 -I -B -c 'import os,sys; raise SystemExit(0 if (os.stat(sys.argv[1]).st_mode & 0o777) == 0 else 1)' "$rt_proj/.quintet/runtime.json"
  chmod 600 "$rt_proj/.quintet/runtime.json"
  # Trailing slashes on HOME and the XDG roots must not make rt_nolink walk into an ancestor symlink.
  rt_fresh
  rt_zone="$tmp/rt-slash-$rt_case"
  mkdir -p "$rt_zone/real/data" "$rt_zone/real/cfg" "$rt_zone/real/home" "$rt_zone/elsewhere"
  ln -s real "$rt_zone/via"
  ln -s "$rt_zone/elsewhere" "$rt_zone/real/data/quintet"
  env HOME="$rt_zone/via/home/" XDG_DATA_HOME="$rt_zone/real/data/" XDG_CONFIG_HOME="$rt_zone/via/cfg///" \
    PI_CODING_AGENT_DIR="$rt_zone/real/home/.pi/agent" \
    "$root/install.sh" --no-tui --no-web --harness claude --scope project --target "$rt_proj" --felix codex \
    > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
  [[ "$rt_rc" -ne 0 ]]
  grep -Fq 'Refusing symlinked path' "$tmp/rt-err"
  [[ -z "$(find "$rt_zone/elsewhere" -mindepth 1 -print -quit)" ]]
  rm "$rt_zone/real/data/quintet"
  env HOME="$rt_zone/via/home/" XDG_DATA_HOME="$rt_zone/via/data//" XDG_CONFIG_HOME="$rt_zone/via/cfg/" \
    PI_CODING_AGENT_DIR="$rt_zone/real/home/.pi/agent" \
    "$root/install.sh" --no-tui --no-web --harness claude --scope project --target "$rt_proj" --felix codex \
    > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
  [[ "$rt_rc" -eq 0 ]]
  [[ -x "$rt_zone/real/data/quintet/runtime/quintet-rt" ]]
  assert_absent 'Refusing symlinked path' "$tmp/rt-err"
  rt_fresh
  env -u XDG_DATA_HOME -u XDG_CONFIG_HOME HOME="$rt_zone/via/home/" \
    PI_CODING_AGENT_DIR="$rt_zone/real/home/.pi/agent" \
    "$root/install.sh" --no-tui --no-web --harness claude --scope global --felix codex \
    > "$tmp/rt-out" 2> "$tmp/rt-err" && rt_rc=0 || rt_rc=$?
  [[ "$rt_rc" -eq 0 ]]
  [[ -x "$rt_zone/real/home/.local/share/quintet/runtime/quintet-rt" ]]
  [[ -f "$rt_zone/real/home/.config/quintet/runtime.json" ]]
  assert_absent 'Refusing symlinked path' "$tmp/rt-err"
  # An old manifest can match the installed files. Preserve the entire legacy tree anyway.
  rt_fresh
  rt_proj="$(cd -- "$rt_proj" && pwd -P)"
  rt_legacy="$rt_proj/.quintet"
  mkdir -p "$rt_legacy/runtime" "$rt_legacy/agents"
  printf 'old-runtime\n' > "$rt_legacy/runtime/quintet-rt"
  printf 'old-agent\n' > "$rt_legacy/agents/felix.md"
  printf 'user note\n' > "$rt_legacy/agents/NOTES.txt"
  printf '{"version":1,"main":{"harness":"claude"},"agents":{"nora":{"harness":"claude","permissions":"bypass"}}}\n' \
    > "$rt_legacy/runtime.json"
  chmod 400 "$rt_legacy/runtime.json"
  python3 -I -B - "$rt_legacy" <<'PY'
import hashlib, sys
from pathlib import Path

root = Path(sys.argv[1])
with (root / ".quintet-runtime-manifest").open("w", encoding="utf-8") as manifest:
    manifest.write("quintet-runtime-manifest\t1\n")
    for rel in ("runtime/quintet-rt", "agents/felix.md"):
        path = root / rel
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest.write(f"file\t{digest}\t{path}\n")
PY
  printf '# Keep me\n' > "$rt_proj/AGENTS.md"
  snapshot_tree "$rt_legacy" "$tmp/rt-legacy-before"
  rt_inst --harness claude --scope project --target "$rt_proj" --with-runtime
  [[ "$rt_rc" -eq 0 ]]
  grep -Fxq "NOTICE leaving obsolete project runtime directory in place: $rt_legacy/runtime" "$tmp/rt-out"
  snapshot_tree "$rt_legacy" "$tmp/rt-legacy-after"
  diff -u "$tmp/rt-legacy-before" "$tmp/rt-legacy-after"
  [[ -n "$(find "$rt_legacy/runtime.json" -prune -perm 400 -print)" ]]
  grep -Fqx '# Keep me' "$rt_proj/AGENTS.md"
  # S3R2-END
}

test_runtime_linked_checkout_install() {
  # Project scope resolves a linked checkout and its subdirectories to the primary directory.
  rt_fresh
  git -C "$rt_proj" init -q -b main
  mkdir -p "$rt_proj/src"
  printf 'baseline\n' > "$rt_proj/src/example"
  git -C "$rt_proj" add src/example
  git -C "$rt_proj" -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm baseline
  fixture_sha="$(git -C "$rt_proj" rev-parse HEAD)"
  python3 -B "$root/skills/verification/scripts/worktree-placement.py" --repo "$rt_proj" \
    create stream --task install-check --stream worker --commit "$fixture_sha" > "$tmp/rt-worktree"
  fixture_worker="$rt_proj/.wt/install-check/worker"
  snapshot_tree "$fixture_worker" "$tmp/rt-worker-before"
  rt_inst --harness claude --scope project --target "$fixture_worker/src" --with-runtime --felix codex
  [[ "$rt_rc" -eq 0 ]]
  [[ -f "$rt_proj/.quintet/runtime.json" && -f "$rt_proj/CLAUDE.md" ]]
  grep -Fq "Use a separate linked checkout under $rt_proj/.wt" "$tmp/rt-out"
  (cd "$fixture_worker/src" && "$XDG_DATA_HOME/quintet/runtime/quintet-rt" plan felix) > "$tmp/rt-worker-plan"
  grep -Fq '"route": "runtime"' "$tmp/rt-worker-plan"
  snapshot_tree "$fixture_worker" "$tmp/rt-worker-after"
  diff -u "$tmp/rt-worker-before" "$tmp/rt-worker-after"
}
