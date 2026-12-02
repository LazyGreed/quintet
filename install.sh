#!/usr/bin/env bash
# Install Quintet's native agent profiles and skills without replacing user settings.
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
harness="pi"
scope="global"
workflow="v2"
target=""
dry=0
with_web=1
tui_mode=auto
explicit_args=0
harness_set=0
# Heterogeneous runtime choices. h/m/e/a = harness/model/effort/account per role
# (main is the coordinator). Environment seeds them; flags override.
rt_roles=(main felix vera iris nora)
rt_with=0
rt_preview_only=0
rt_uninstall=0
rt_enabled=0
rt_report=''
rt_json_file=''
for _rt_pair in main:COORDINATOR felix:FELIX vera:VERA iris:IRIS nora:NORA; do
  _rt_role="${_rt_pair%%:*}"
  _rt_up="${_rt_pair#*:}"
  _rt_var="QUINTET_$_rt_up"; printf -v "rt_h_$_rt_role" '%s' "${!_rt_var-}"
  _rt_var="QUINTET_${_rt_up}_MODEL"; printf -v "rt_m_$_rt_role" '%s' "${!_rt_var-}"
  _rt_var="QUINTET_${_rt_up}_EFFORT"; printf -v "rt_e_$_rt_role" '%s' "${!_rt_var-}"
  _rt_var="QUINTET_${_rt_up}_ACCOUNT"; printf -v "rt_a_$_rt_role" '%s' "${!_rt_var-}"
done
[[ "${QUINTET_WITH_RUNTIME-}" != 1 ]] || rt_with=1

usage() {
  cat <<'USAGE'
Usage: ./install.sh                       # interactive Pi/Claude Code/Antigravity CLI TUI
       ./install.sh --tui                 # force interactive TUI
       ./install.sh --harness pi|claude|antigravity|codex --scope global|project
                    [--workflow v1|v2] [--target PROJECT_DIR] [--with-web|--no-web]
                    [--dry-run] [--no-tui]
                    [--coordinator H] [--felix H] [--vera H] [--iris H] [--nora H]
                    [--model ROLE=MODEL] [--effort ROLE=LEVEL] [--account ROLE=DIR]
                    [--with-runtime] [--routing-preview] [--uninstall-runtime]

Use arrows and Enter/Space to configure the TUI; preview before installing.
Workflow: v1 sequences coordinator handoffs; v2 (default) uses revision-bound review.
Main-agent personality: PERSONALITY.md beside this repository's AGENTS.md.
Project installs create PROJECT/PERSONALITY.md beside PROJECT/AGENTS.md (never overwrite).
Global: installs in ~/.pi/agent (or PI_CODING_AGENT_DIR), ~/.claude,
~/.gemini/config/plugins/quintet, and/or ${CODEX_HOME:-~/.codex}.
Project: installs in PROJECT/.pi, PROJECT/.claude, or PROJECT/.agents, with
instructions in root AGENTS.md or CLAUDE.md. Codex project agents are
PROJECT/.codex/agents and project skills are in PROJECT/.agents/skills. Global
Codex skills are in ${CODEX_HOME:-~/.codex}/skills. Codex and Pi share PROJECT/AGENTS.md.
The installer preserves Codex config.toml.
Both global and project scopes install the full coordinator contract and personality.
Antigravity installs the quintet plugin (rules/AGENTS.md, worker agents, and skills). A global
install moves an eligible previous plugin tree into ~/.gemini/config/quintet-backups
once the new plugin is written. User rules outside the managed block are carried into
the new file first. Unrecognized entries keep the old plugin in place and are listed.
The installer refuses Antigravity rules over 24000 bytes and checks Codex
AGENTS.md against the default Codex budget of 32768 bytes.
Selecting Pi requires Pi >=1.1.0 and Python 3. The installer validates the pinned
Pi packages and installs absent pins in the Pi agent directory
(PI_CODING_AGENT_DIR or ~/.pi/agent). The effective subagent fallback must be
"none". The installer preserves existing subagents.json files and creates a
strict global default if absent.
Use --no-web to omit web tool grants the installer adds to worker profiles.
Codex uses its own web settings.
--no-web does not skip the Pi package installs. No bundled settings files are copied.
Existing model/provider settings are preserved.
Heterogeneous runtime (optional): run a role on another harness through quintet-rt.
  H is pi|claude|codex|agy (antigravity is accepted for agy). --coordinator names the
  main harness and must be one of --harness (default: the only harness). A role with no
  option uses the coordinator's harness. ROLE is coordinator|felix|vera|iris|nora; LEVEL is
  low|medium|high|xhigh|max; DIR is an absolute account directory (never read or written).
  Environment: QUINTET_COORDINATOR, QUINTET_FELIX/VERA/IRIS/NORA (harness),
  QUINTET_<ROLE>_MODEL/_EFFORT/_ACCOUNT, QUINTET_WITH_RUNTIME=1; flags win.
  A role routes through the runtime when its harness differs from the coordinator's or it
  has a model, effort, or account. Only then (or with --with-runtime) the installer writes
  runtime.json (global: ${XDG_CONFIG_HOME:-~/.config}/quintet; project: PROJECT/.quintet),
  copies the runtime and agent profiles to ${XDG_DATA_HOME:-~/.local/share}/quintet for both
  scopes (launcher: runtime/quintet-rt; a project install writes nothing else under PROJECT,
  so a write-role worker cannot change code the coordinator runs), adds a short routing section
  to the coordinator's instructions, and runs `quintet-rt doctor` (read-only; no model calls).
  A BLOCKED doctor keeps the config, writes .quintet-runtime-blocked beside the runtime, and
  exits 3. All-native choices write nothing. quintet-rt refuses a config path inside a write
  role's cwd, so a project runtime.json cannot serve a write role (Felix) whose cwd is the
  project or a parent; use a cwd outside the project (a separate worktree) or a global install (read-only
  roles are unaffected).
  --routing-preview prints the resolved routing and exits. --uninstall-runtime removes only
  what the installer added for this scope (files changed since are kept; the shared code goes
  with the last scope using it) and restores the backed-up runtime.json; rerun the plain install to refresh coordinator instructions.
USAGE
}
# kind is h|m|e|a; the role name coordinator is main.
rt_set() {
  local kind="$1" role="$2"
  case "$role" in
    coordinator) role=main ;;
    main|felix|vera|iris|nora) ;;
    *) printf 'Invalid role: %s (expected coordinator, felix, vera, iris, or nora)\n' "$role" >&2; exit 2 ;;
  esac
  printf -v "rt_${kind}_${role}" '%s' "$3"
}
rt_set_pair() {
  [[ "$2" == *=* ]] || { printf 'Expected ROLE=VALUE for --%s, got: %s\n' "$1" "$2" >&2; exit 2; }
  case "$1" in model) rt_set m "${2%%=*}" "${2#*=}" ;; effort) rt_set e "${2%%=*}" "${2#*=}" ;; account) rt_set a "${2%%=*}" "${2#*=}" ;; esac
}
while (($#)); do
  case "$1" in
    --harness) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; harness="$2"; harness_set=1; explicit_args=1; shift 2 ;;
    --coordinator) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; rt_set h coordinator "$2"; explicit_args=1; shift 2 ;;
    --felix|--vera|--iris|--nora) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; rt_set h "${1#--}" "$2"; explicit_args=1; shift 2 ;;
    --model|--effort|--account) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; rt_set_pair "${1#--}" "$2"; explicit_args=1; shift 2 ;;
    --with-runtime) rt_with=1; explicit_args=1; shift ;;
    --routing-preview) rt_preview_only=1; explicit_args=1; shift ;;
    --uninstall-runtime) rt_uninstall=1; explicit_args=1; shift ;;
    --scope) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; scope="$2"; explicit_args=1; shift 2 ;;
    --workflow)
      [[ $# -ge 2 ]] || { usage >&2; exit 2; }
      case "$2" in
        v1|v2) workflow="$2" ;;
        *) printf 'Invalid workflow: %s (expected v1 or v2)\n' "$2" >&2; exit 2 ;;
      esac
      explicit_args=1; shift 2 ;;
    --target) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; target="$2"; explicit_args=1; shift 2 ;;
    --with-web) with_web=1; explicit_args=1; shift ;;
    --no-web|--without-web) with_web=0; explicit_args=1; shift ;;
    --dry-run) dry=1; explicit_args=1; shift ;;
    --tui) tui_mode=on; shift ;;
    --no-tui) tui_mode=off; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
# The interface cannot carry runtime-only operations; refuse rather than silently drop them.
if [[ "$tui_mode" == on ]]; then
  for _tui_conflict in "$rt_uninstall:--uninstall-runtime" "$rt_preview_only:--routing-preview"; do
    if [[ "${_tui_conflict%%:*}" == 1 ]]; then
      echo "${_tui_conflict#*:} cannot be combined with --tui; use --no-tui." >&2
      exit 2
    fi
  done
fi
# No-argument terminal invocation opens the TUI. Automation must pass flags.
if [[ "$tui_mode" == on ]] || [[ "$tui_mode" == auto && "$explicit_args" == 0 ]]; then
  if [[ -t 0 && -t 1 ]]; then
    if ((dry)); then echo "TUI already includes a preview; omit --dry-run or use --no-tui for scripted previews." >&2; exit 2; fi
    # A forced TUI uses supplied options as initial selections.
    source "$source_dir/lib/tui.sh"
    quintet_tui
    exit $?
  fi
  if [[ "$tui_mode" == on || "$explicit_args" == 0 ]]; then
    echo 'Interactive install requires a TTY; use --harness ... --scope ... for scripts.' >&2
    exit 2
  fi
fi
[[ "$scope" == global || "$scope" == project ]] || { echo 'Invalid scope' >&2; exit 2; }
# A coordinator choice without --harness selects that harness alone.
if [[ "$harness_set" == 0 && -n "$rt_h_main" ]]; then harness="$rt_h_main"; fi
IFS=',' read -r -a _harness_list <<< "$harness"
for _h in "${_harness_list[@]}"; do
  case "$_h" in
    pi|claude|antigravity|agy|codex) ;;
    *) echo "Invalid harness: $_h" >&2; exit 2 ;;
  esac
done
if [[ "$scope" == global && -n "$target" ]]; then echo '--target only applies to project installs' >&2; exit 2; fi
if [[ "$scope" == project ]]; then
  target="${target:-$PWD}"
  [[ -d "$target" ]] || { echo "Not a directory: $target" >&2; exit 2; }
  target="$(cd -- "$target" && pwd -P)"
fi

has_harness() { [[ ",$harness," == *",$1,"* ]]; }
report() { printf '%s\n' "$*"; }

# Writes from this invocation. A failed install undoes only these, so a partial
# tree is not left behind and files that already existed are restored.
rb_op=()
rb_a=()
rb_b=()
rollback_armed=1
instruction_refused=0
agy_rule_max_bytes=24000
codex_agents_max_bytes=32768
rule_backup_saved=''
pi_packages=('npm:@tintinweb/pi-subagents@0.26.3' 'npm:pi-web-access@0.48.0')
pi_agent_dir=''
pi_settings_backup=''
note_rollback() {
  rb_op+=("$1")
  rb_a+=("$2")
  rb_b+=("${3-}")
}
note_missing_dirs() {
  local dir="$1" parent i
  local -a missing=()
  parent="$dir"
  while [[ "$parent" != "/" && "$parent" != "." && ! -e "$parent" && ! -L "$parent" ]]; do
    missing+=("$parent")
    parent="$(dirname -- "$parent")"
  done
  for ((i=${#missing[@]}-1; i>=0; i--)); do
    note_rollback create_dir "${missing[i]}"
  done
}
mkparent() {
  local dir
  ((dry)) && return 0
  dir="$(dirname -- "$1")"
  note_missing_dirs "$dir"
  if ! mkdir -p -- "$dir"; then
    printf 'Cannot create install directory: %s\n' "$dir" >&2
    return 1
  fi
}
rollback_this_run() {
  local i status=0
  ((${#rb_op[@]})) || return 0
  for ((i=${#rb_op[@]}-1; i>=0; i--)); do
    case "${rb_op[i]}" in
      create_file)
        rm -f -- "${rb_a[i]}" || status=1
        ;;
      create_dir)
        if [[ -d "${rb_a[i]}" ]] && ! rmdir -- "${rb_a[i]}" 2>/dev/null; then
          status=1
        fi
        ;;
      replace)
        # cp -p keeps a symlink in place; mv would replace the link with a regular file.
        cp -p -- "${rb_b[i]}" "${rb_a[i]}" && rm -f -- "${rb_b[i]}" || status=1
        ;;
      move)
        rename_only "${rb_b[i]}" "${rb_a[i]}" || status=1
        ;;
      *)
        status=1
        ;;
    esac
  done
  if ((status)); then
    printf 'Install failed and rollback could not restore every file from this run.\n' >&2
  else
    printf 'Install failed; undid writes from this run.\n' >&2
  fi
}
abort_install() {
  local status="${1:-1}"
  trap - ERR
  set +e
  [[ -z "$rt_json_file" ]] || rm -f -- "$rt_json_file"
  if ((rollback_armed)); then
    rollback_this_run
  fi
  if ((${#rt_transient[@]})); then rm -f -- "${rt_transient[@]}"; fi
  exit "$status"
}

# Never let mv silently switch to copying and unlinking a source across filesystems.
rename_only() {
  if LC_ALL=C mv --help 2>/dev/null | grep -F -- '--no-copy' >/dev/null; then
    mv --no-copy -- "$1" "$2"
  elif command -v python3 >/dev/null; then
    python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "$1" "$2"
  elif command -v perl >/dev/null; then
    perl -e 'rename($ARGV[0], $ARGV[1]) or die "rename: $!\n";' -- "$1" "$2"
  else
    printf 'No rename-only archive command available.\n' >&2
    return 1
  fi
}

save_antigravity_rule() {
  local action="$1" rule="$2" backup_root="$3" dir saved
  if ((dry)); then
    report "$action RULE '$rule' under '$backup_root' (dry run)"
    return 0
  fi
  # An install and a legacy carry can both write the same rule in one invocation.
  if [[ -L "$backup_root" || -L "${rule%/*}" ]]; then
    printf 'Cannot create a safe rule backup for %s under %s\n' "$rule" "$backup_root" >&2
    return 1
  fi
  note_missing_dirs "$backup_root"
  if ! mkdir -p -- "$backup_root" || ! dir="$(mktemp -d "$backup_root/rule.XXXXXXXX")"; then
    printf 'Cannot create a safe rule backup for %s under %s\n' "$rule" "$backup_root" >&2
    return 1
  fi
  note_rollback create_dir "$dir"
  saved="$dir/${rule##*/}"
  rule_backup_saved="$saved"
  if [[ "$action" == BACKUP ]] && cp -p -- "$rule" "$saved"; then
    note_rollback create_file "$saved"
  elif [[ "$action" == RELOCATE ]] && rename_only "$rule" "$saved"; then
    note_rollback move "$rule" "$saved"
  else
    rmdir -- "$dir" 2>/dev/null || true
    return 1
  fi
  report "$action RULE '$rule' -> '$saved'"
}

# Never overwrite an existing nonidentical file silently.
put_last_backup=''
put() {
  local src="$1" dst="$2" rule_backups="${3:-}" replaced_from='' backup stamp
  put_last_backup=''
  if [[ -f "$dst" ]] && cmp -s "$src" "$dst"; then return 0; fi
  report "WRITE $dst"
  if [[ -n "$rule_backups" && -e "$dst" ]]; then
    save_antigravity_rule BACKUP "$dst" "$rule_backups" || return 1
    replaced_from="$rule_backup_saved"
  fi
  ((dry)) && return 0
  mkparent "$dst" || return 1
  if [[ -z "$rule_backups" && -e "$dst" ]]; then
    # put runs under ||, so a failing date would otherwise leave an empty stamp.
    stamp="$(date +%Y%m%d%H%M%S)" || return 1
    backup="$dst.quintet-backup-${stamp}-$$"
    cp -p -- "$dst" "$backup" || return 1
    replaced_from="$backup"
    put_last_backup="$backup"
  fi
  if [[ -n "$replaced_from" ]]; then
    note_rollback replace "$dst" "$replaced_from"
  elif [[ ! -e "$dst" && ! -L "$dst" ]]; then
    note_rollback create_file "$dst"
  fi
  cp -- "$src" "$dst" || return 1
}

# ---- Heterogeneous runtime (optional) --------------------------------------
# Python does validation, the routing preview, manifests and uninstall. It never
# reads credential files; an account is only recorded as a directory path.
RT_PY="$(cat <<'PY'
import hashlib, json, os, sys

def die(msg, code=2):
    sys.stderr.write(msg + "\n")
    sys.exit(code)

def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def norm(h):
    return "agy" if h == "antigravity" else h

def read_manifest(path):
    if os.path.islink(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().split("\n")
    except OSError:
        return None
    if lines[0] != "quintet-runtime-manifest\t1":
        return None
    m = {"files": [], "config": None}
    for ln in lines[1:]:
        p = ln.split("\t")
        if p[0] == "file" and len(p) == 3:
            m["files"].append((p[1], p[2]))
        elif p[0] == "config" and len(p) == 4:
            m["config"] = (p[1], p[2], p[3])
    return m

def fmt(b):
    s = " harness=" + b["harness"]
    for k in ("model", "effort", "account"):
        if b.get(k):
            s += " %s=%s" % (k, b[k])
    return s

def act_build(a):
    src, coord, out, scope, proj = a[0], norm(a[1]), a[2], a[3], a[4]
    v = a[5:]
    sys.path.insert(0, os.path.join(src, "runtime"))
    try:
        from quintet_rt import config
    except ImportError as e:
        die("Cannot load the runtime config module from %s/runtime: %s" % (src, e))
    roles = ("main", "felix", "vera", "iris", "nora")
    vals = {r: dict(zip("hmea", v[i * 4:i * 4 + 4])) for i, r in enumerate(roles)}
    for r in roles:
        for k, x in vals[r].items():
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in x):
                die("Invalid runtime value for %s: control characters are not allowed" % r)
    def binding(r, default):
        b = {"harness": norm(vals[r]["h"]) or default}
        for key, k in (("model", "m"), ("effort", "e"), ("account", "a")):
            if vals[r][k]:
                b[key] = vals[r][k]
        return b
    doc = {"version": 1, "main": binding("main", coord)}
    agents = {r: binding(r, coord) for r in roles[1:] if any(vals[r].values())}
    if agents:
        doc["agents"] = agents
    try:
        cfg = config.merge(config.validate(doc, "runtime.json"))
    except config.ConfigError as e:
        die("Invalid runtime configuration: %s" % e)
    if scope == "project":
        needed = []
        if doc["main"].get("account"):
            needed.append(("main", doc["main"]["account"]))
        for r, b in (doc.get("agents") or {}).items():
            if b.get("account"):
                needed.append(("agents.%s" % r, b["account"]))
        if needed:
            global_path = config.config_paths(proj)[0]
            allowed = set()
            if os.path.isfile(global_path):
                try:
                    with open(global_path, encoding="utf-8") as f:
                        gp = config.validate(json.load(f), global_path, allow_accounts=True)
                except (OSError, ValueError, config.ConfigError) as e:
                    die("Invalid global runtime configuration %s: %s" % (global_path, e))
                allowed.update(gp.get("accounts") or ())
                if gp.get("main") and gp["main"].get("account"):
                    allowed.add(gp["main"]["account"])
                for gb in (gp.get("agents") or {}).values():
                    if gb.get("account"):
                        allowed.add(gb["account"])
            for role_key, acct in needed:
                if acct not in allowed:
                    die("Project account %r for %s is not registered in global config %s; register it in global "
                        "'accounts' or global bindings (or install with --scope global)."
                        % (acct, role_key, global_path))
    print("COORDINATOR" + fmt(cfg["main"]) + " route=host")
    used = []
    n = 0
    for r in roles[1:]:
        b = cfg["agents"][r]
        route = config.route(cfg, r)
        access = "write" if config.ACCESS[r] == "write" else "read-only"
        if route == "native":
            note = "native subagent; limits come from the harness profile"
        else:
            n += 1
            if b["harness"] not in used:
                used.append(b["harness"])
            note = ("quintet-rt: trusted host execution; write roles use a linked worktree and --owned claims"
                    if access == "write"
                    else "quintet-rt: trusted host execution; read role") + "; see quintet-rt doctor"
        print("ROUTING %s%s route=%s access=%s note=%s" % (r, fmt(b), route, access, note))
    print("RUNTIME_ROLES %d" % n)
    print("RUNTIME_HARNESSES %s" % ",".join(used))
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.write("\n")

def act_cfg_state(a):
    manifest, cfg = a
    if not os.path.lexists(cfg):
        print("absent -")
        return
    m = read_manifest(manifest)
    c = m and m["config"]
    if c and c[1] == cfg and os.path.isfile(cfg) and not os.path.islink(cfg):
        # "edited": our file, changed since we wrote it; the recorded backup is still the original.
        try:
            digest = sha(cfg)
        except OSError as e:
            die("Cannot read %s: %s" % (cfg, e.strerror or e))
        print(("ours " if digest == c[0] else "edited ") + (c[2] or "-"))
    else:
        print("foreign -")

def act_manifest(a):
    out, cfg, backup = a[0], a[1], a[2]
    files = a[3:]
    lines = ["quintet-runtime-manifest\t1"]
    for p in files:
        if "\t" in p or "\n" in p:
            die("Unsupported character in path: %r" % p)
        lines.append("file\t%s\t%s" % (sha(p), p))
    if cfg != "-":
        if "\t" in cfg or "\t" in backup or "\n" in cfg or "\n" in backup:
            die("Unsupported character in path")
        lines.append("config\t%s\t%s\t%s" % (sha(cfg), cfg, "" if backup == "-" else backup))
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

def inside(path, root):
    path, root = os.path.abspath(path), os.path.abspath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)

def act_scope_id(a):
    if a[0] == "global":
        print("global")
    else:
        print("p-" + hashlib.sha256(os.path.realpath(a[1]).encode()).hexdigest()[:16])

def escapes(path, root):
    # True when a directory component between root and path is a symlink that resolves
    # outside root (a lexical check would still call the path inside the root).
    real_root = os.path.realpath(root)
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    cur = os.path.abspath(root)
    for part in rel.split(os.sep)[:-1]:
        cur = os.path.join(cur, part)
        if os.path.islink(cur) and not inside(os.path.realpath(cur), real_root):
            return cur
    return None

def act_uninstall(a):
    dry, qroot, cfg, record, manifest = a[0] == "1", a[1], a[2], a[3], a[4]
    m = read_manifest(record)
    if m is None:
        print("NOTHING no runtime install recorded for this scope at %s; nothing to remove" % record)
        return
    # Refuse before removing anything when the install tree was redirected outside its root.
    fm = read_manifest(manifest)
    probes = [p for _, p in (fm["files"] if fm else []) if inside(p, qroot)]
    probes += [os.path.join(qroot, d, "x") for d in ("runtime", "agents", os.path.join("runtime", "quintet_rt"),
               os.path.join("runtime", "quintet_rt", "adapters"))]
    for p in probes:
        bad = escapes(p, qroot)
        if bad:
            sys.stderr.write("Refusing to uninstall: %s is a symlink to %s, outside the runtime root %s\n"
                             % (bad, os.path.realpath(bad), qroot))
            sys.exit(1)
    tag = " (dry run)" if dry else ""
    def drop(p):
        if not dry:
            os.remove(p)
        print("REMOVE %s%s" % (p, tag))
    c = m["config"]
    if c:
        want, p, backup = c
        if p != cfg:
            print("KEEP %s (not this scope's runtime.json)" % p)
        elif os.path.islink(p):
            print("KEEP %s (symlink)" % p)
        elif not os.path.exists(p):
            pass
        elif not os.path.isfile(p) or sha(p) != want:
            print("KEEP %s (modified since install)" % p)
        else:
            ok = (backup and not os.path.islink(backup) and os.path.isfile(backup)
                  and os.path.dirname(backup) == os.path.dirname(p)
                  and os.path.basename(backup).startswith(os.path.basename(p) + ".quintet-backup-"))
            if ok:
                if not dry:
                    tmp = "%s.quintet-tmp-%d" % (p, os.getpid())
                    with open(backup, "rb") as s, open(tmp, "wb") as d:
                        d.write(s.read())
                    os.replace(tmp, p)
                    os.remove(backup)
                print("RESTORE %s from %s%s" % (p, backup, tag))
            else:
                drop(p)
    drop(record)
    if not dry:
        for d in (os.path.dirname(cfg),):
            if os.path.basename(d) in ("quintet", ".quintet"):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
    # The runtime code is shared by every scope; remove it with the last scope that uses it.
    try:
        others = [f for f in os.listdir(qroot)
                  if f.startswith(".quintet-runtime-scope.") and os.path.join(qroot, f) != record]
    except OSError:
        others = []
    if others:
        print("KEEP %s (runtime still used by %d other install scope(s))" % (qroot, len(others)))
        return
    for want, p in (fm["files"] if fm else []):
        if not inside(p, qroot):
            print("KEEP %s (outside the runtime root)" % p)
        elif os.path.islink(p):
            print("KEEP %s (symlink)" % p)
        elif not os.path.exists(p):
            continue
        elif not os.path.isfile(p) or sha(p) != want:
            print("KEEP %s (modified since install)" % p)
        else:
            drop(p)
    marker = os.path.join(qroot, ".quintet-runtime-blocked")
    if os.path.isfile(marker) and not os.path.islink(marker):
        drop(marker)
    if not dry:
        for root, dirs, files in os.walk(os.path.join(qroot, "runtime"), topdown=False):
            if os.path.basename(root) == "__pycache__":
                for f in files:
                    if f.endswith(".pyc"):
                        os.remove(os.path.join(root, f))
        if os.path.exists(manifest):
            os.remove(manifest)
        cands = [os.path.join(qroot, "runtime", "quintet_rt", "adapters", "__pycache__"),
                 os.path.join(qroot, "runtime", "quintet_rt", "__pycache__"),
                 os.path.join(qroot, "runtime", "quintet_rt", "adapters"),
                 os.path.join(qroot, "runtime", "quintet_rt"), os.path.join(qroot, "runtime"),
                 os.path.join(qroot, "agents"), qroot]
        for d in cands:
            if os.path.basename(d) in ("quintet", "runtime", "quintet_rt", "adapters", "agents", "__pycache__"):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
    print("REMOVE %s%s" % (manifest, tag))

def act_doctor(a):
    path, used, status = a[0], [h for h in a[1].split(",") if h], a[2]
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
    except (OSError, ValueError):
        print("RUNTIME BLOCKED: doctor produced no usable report (exit %s)" % status)
        sys.exit(3)
    for w in r.get("warnings", []):
        print("RUNTIME WARN %s" % w)
    blocked = None
    if r.get("config", {}).get("error"):
        blocked = "config error: %s" % r["config"]["error"]
    elif status not in ("0", "3"):
        blocked = "doctor exited %s" % status
    for h in used:
        ad = r["adapters"].get(h, {})
        if not ad.get("installed"):
            print("RUNTIME WARN adapter %s not installed: %s" % (h, ad.get("reason")))
        elif ad.get("probe_error"):
            print("RUNTIME WARN adapter %s probe failed: %s" % (h, ad["probe_error"]))
        else:
            print("RUNTIME adapter %s installed probe=%s" % (h, json.dumps(ad.get("probe"), sort_keys=True)[:200]))
    for row in r.get("matrix", []):
        if row.get("route") == "runtime" and row.get("tool_restriction") is not None:
            print("RUNTIME role %s/%s tool=%s fs=%s net=%s" % (row["role"], row["harness"], row.get("tool_restriction"),
                                                              row.get("filesystem_restriction"), row.get("network_restriction")))
    if blocked:
        print("RUNTIME BLOCKED: %s" % blocked)
        sys.exit(3)
    print("RUNTIME doctor ok; dispatch_ready=%s" % r.get("dispatch_ready"))

ACTIONS = {"build": act_build, "cfg-state": act_cfg_state, "manifest": act_manifest,
           "uninstall": act_uninstall, "doctor": act_doctor, "scope-id": act_scope_id}
if len(sys.argv) < 2 or sys.argv[1] not in ACTIONS:
    die("unknown action")
ACTIONS[sys.argv[1]](sys.argv[2:])
PY
)"
rt_py() { python3 -I -B -c "$RT_PY" "$@"; }

rt_norm() { if [[ "$1" == antigravity ]]; then printf agy; else printf '%s' "$1"; fi; }
rt_coord=''
rt_qroot=''; rt_qstop=''; rt_cfg=''; rt_cfgstop=''; rt_used=''; rt_blocked=0
# Drop trailing slashes so a path and its stop directory still compare equal. Keep "/".
rt_trim_slashes() {
  local p="$1"
  while [[ "$p" == */ && "$p" != / ]]; do p="${p%/}"; done
  printf '%s' "$p"
}
# Runtime code, agent profiles, and records live only under the user's data directory,
# for both scopes: a project directory is writable by a write-role worker, which must
# not be able to change code the coordinator later runs. A project install writes only
# PROJECT/.quintet/runtime.json.
# Only runtime operations call this: a native-only install never reads HOME or the XDG
# variables for the runtime, so a missing or relative HOME cannot break it. Paths are
# rejected when they hold control characters (a newline could otherwise inject lines into
# the instruction text or the records). Returns 2 on any problem; callers exit.
rt_paths() {
  local data cfgh home="${HOME-}"
  if [[ "$home" == /* ]]; then home="$(rt_trim_slashes "$home")"; fi
  data="${XDG_DATA_HOME-}"
  if [[ "$data" != /* ]]; then
    if [[ "$home" != /* ]]; then
      echo 'Cannot locate the user data directory: set HOME or XDG_DATA_HOME to an absolute path.' >&2
      return 2
    fi
    data="$home/.local/share"
  else
    data="$(rt_trim_slashes "$data")"
  fi
  rt_qroot="$data/quintet"; rt_qstop="$data"
  if [[ "$scope" == global ]]; then
    cfgh="${XDG_CONFIG_HOME-}"
    if [[ "$cfgh" != /* ]]; then
      if [[ "$home" != /* ]]; then
        echo 'Cannot locate the user config directory: set HOME or XDG_CONFIG_HOME to an absolute path.' >&2
        return 2
      fi
      cfgh="$home/.config"
    else
      cfgh="$(rt_trim_slashes "$cfgh")"
    fi
    rt_cfg="$cfgh/quintet/runtime.json"; rt_cfgstop="$cfgh"
  else
    rt_cfg="$target/.quintet/runtime.json"; rt_cfgstop="$target"
  fi
  if [[ "$rt_qroot$rt_cfg" =~ [[:cntrl:]] ]]; then
    echo 'Invalid runtime path: control characters are not allowed in HOME, XDG_DATA_HOME, XDG_CONFIG_HOME, or the project path.' >&2
    return 2
  fi
}
# One record per install scope (global, or one per project); the shared code is removed
# with the last record.
rt_scope_record() {
  local id
  if [[ "$scope" == global ]]; then id=global; else id="$(rt_py scope-id project "$target")" || return 1; fi
  printf '%s' "$rt_qroot/.quintet-runtime-scope.$id"
}
# The launcher as the coordinator is told to run it; ~ keeps the section short.
rt_launcher_display() {
  local p="$rt_qroot/runtime/quintet-rt" home="${HOME-}"
  [[ -n "$rt_qroot" ]] || return 0
  if [[ -n "$home" && "$home" != / && "$p" == "$home"/* ]]; then printf '~/%s' "${p#"$home"/}"; else printf '%s' "$p"; fi
}
# The instruction file the coordinator harness reads; only it gets the runtime section.
rt_coordinator_file() {
  case "$rt_coord:$scope" in
    pi:global) printf '%s' "$pi_agent_dir/AGENTS.md" ;;
    pi:project|codex:project) printf '%s' "$target/AGENTS.md" ;;
    claude:global) printf '%s' "$HOME/.claude/CLAUDE.md" ;;
    claude:project) printf '%s' "$target/CLAUDE.md" ;;
    codex:global) printf '%s' "${CODEX_HOME:-$HOME/.codex}/AGENTS.md" ;;
    agy:global) printf '%s' "$HOME/.gemini/config/plugins/quintet/rules/AGENTS.md" ;;
    agy:project) printf '%s' "$target/.agents/rules/AGENTS.md" ;;
    *) return 1 ;;
  esac
}
# Refuse a symlink at path or at any parent below stop. Trailing slashes are not part of the path:
# otherwise stop "/a/b/" never matches dirname's "/a/b", and the walk continues to "/".
rt_nolink() {
  local p stop
  p="$(rt_trim_slashes "$1")"
  stop="$(rt_trim_slashes "$2")"
  while [[ -n "$p" && "$p" != "$stop" && "$p" != / && "$p" != . ]]; do
    if [[ -L "$p" ]]; then printf 'Refusing symlinked path: %s\n' "$p" >&2; return 1; fi
    p="$(rt_trim_slashes "$(dirname -- "$p")")"
  done
}
# Add owner bits (octal) without following a symlink. chmod(1) follows a link swapped in after the -L check.
rt_chmod_add() {
  local dst="$1" add="$2"
  if ! command -v python3 >/dev/null; then
    printf 'Cannot change the mode of %s without following a symlink: Python 3 is not available.\n' "$dst" >&2
    return 1
  fi
  python3 -I -B - "$dst" "$add" <<'PY'
import errno, os, stat, sys
path, add = sys.argv[1], int(sys.argv[2], 8)
fd = None
err = None
flags = os.O_NOFOLLOW
for extra in (os.O_RDONLY, getattr(os, "O_PATH", 0)):
    if extra == 0:
        continue
    try:
        fd = os.open(path, flags | extra)
        break
    except OSError as e:
        err = e
        if e.errno != errno.EACCES:
            break
if fd is None:
    sys.stderr.write("Cannot change the mode of %s without following a symlink: %s\n" % (path, err.strerror if err else "open failed"))
    sys.exit(1)
try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        sys.stderr.write("Cannot change the mode of %s without following a symlink: not a regular file\n" % path)
        sys.exit(1)
    mode = stat.S_IMODE(st.st_mode) | add
    try:
        os.fchmod(fd, mode)
    except OSError:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        libc.fchmodat.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint, ctypes.c_int]
        libc.fchmodat.restype = ctypes.c_int
        if libc.fchmodat(fd, b"", mode, 0x1000) != 0:
            sys.stderr.write("Cannot change the mode of %s without following a symlink: %s\n" % (path, os.strerror(ctypes.get_errno())))
            sys.exit(1)
finally:
    os.close(fd)
PY
}
# Like put, for files the runtime reads: atomic replace, explicit mode, backup of any
# differing file, no symlinks. A fourth argument "transient" is for files Quintet itself
# wrote earlier: the previous copy is kept only until the install finishes (for rollback),
# so no unrecorded backup is left beside it.
rt_transient=()
rt_put_atomic() {
  local src="$1" dst="$2" mode="$3" keep="${4:-backup}" tmp stamp backup need
  put_last_backup=''
  if [[ -L "$dst" ]]; then printf 'Refusing symlinked path: %s\n' "$dst" >&2; return 1; fi
  # An owner-unreadable file of ours cannot be compared or backed up; make it readable first.
  # chmod(1) would follow a symlink that replaced dst after the test above.
  if ((!dry)) && [[ -f "$dst" && ! -r "$dst" ]]; then rt_chmod_add "$dst" 400 || return 1; fi
  if [[ -f "$dst" ]] && cmp -s "$src" "$dst"; then
    # Same content: do not rewrite it, and do not override a stricter mode the user chose.
    # Only restore an owner bit the runtime cannot work without (read, and execute for programs).
    if ((!dry)); then
      need=$((8#$mode & 8#500))
      if ((need)) && [[ -z "$(find "$dst" -prune -perm "-$(printf '%o' "$need")")" ]]; then
        rt_chmod_add "$dst" "$(printf '%o' "$need")" || return 1
      fi
    fi
    return 0
  fi
  if [[ -e "$dst" && ! -f "$dst" ]]; then printf 'Not a regular file: %s\n' "$dst" >&2; return 1; fi
  report "WRITE $dst"
  ((dry)) && return 0
  mkparent "$dst" || return 1
  if [[ -e "$dst" && "$keep" == transient ]]; then
    backup="$(mktemp)" || return 1
    rt_transient+=("$backup")
    cp -p -- "$dst" "$backup" || return 1
    note_rollback replace "$dst" "$backup"
  elif [[ -e "$dst" ]]; then
    stamp="$(date +%Y%m%d%H%M%S)" || return 1
    backup="$dst.quintet-backup-${stamp}-$$"
    cp -p -- "$dst" "$backup" || return 1
    put_last_backup="$backup"
    note_rollback replace "$dst" "$backup"
  else
    note_rollback create_file "$dst"
  fi
  tmp="$(mktemp "$dst.quintet-tmp.XXXXXX")" || return 1
  if ! { cp -- "$src" "$tmp" && chmod "$mode" -- "$tmp" && mv -f -- "$tmp" "$dst"; }; then
    rm -f -- "$tmp"
    return 1
  fi
}

# Free-form runtime values come from flags, the environment, or the TUI. Reject control
# characters (newline, CR, tab, DEL, ...) and unbounded lengths here, before any value is
# written to a report, manifest, or config. NUL cannot reach bash variables at all.
rt_validate_values() {
  local r k var v name kind max
  for r in "${rt_roles[@]}"; do
    for k in h m e a; do
      var="rt_${k}_$r"; v="${!var}"
      [[ -n "$v" ]] || continue
      name="$r"; [[ "$r" != main ]] || name=coordinator
      case "$k" in
        h) kind=harness; max=32 ;;
        m) kind=model; max=128 ;;
        e) kind=effort; max=32 ;;
        a) kind=account; max=4096 ;;
      esac
      if [[ "$v" =~ [[:cntrl:]] ]]; then
        printf 'Invalid %s for %s: control characters are not allowed.\n' "$kind" "$name" >&2; exit 2
      fi
      if ((${#v} > max)); then
        printf 'Invalid %s for %s: longer than %d characters.\n' "$kind" "$name" "$max" >&2; exit 2
      fi
      if [[ "$k" == a && "$v" != /* ]]; then
        printf 'Invalid account for %s: expected an absolute directory path.\n' "$name" >&2; exit 2
      fi
    done
  done
}

# Validate options, build the routing, and decide whether the runtime is installed.
rt_resolve() {
  local r k var h coord uniq='' count=0 in_list=0 opts=0 args=() rc=0
  rt_validate_values
  rt_cfg_given=0
  for r in "${rt_roles[@]}"; do
    for k in h m e a; do
      var="rt_${k}_$r"
      [[ -n "${!var}" ]] || continue
      rt_cfg_given=1
      if [[ "$r" != main || "$k" != h ]]; then opts=1; fi
    done
  done
  if ((!(rt_with || rt_preview_only || opts))); then
    # A bare --coordinator only has to name an installed harness.
    if [[ -n "$rt_h_main" ]]; then
      coord="$(rt_norm "$rt_h_main")"
      case "$coord" in pi|claude|codex|agy) ;; *) echo "Invalid harness for coordinator: $rt_h_main (use pi, claude, codex, or agy)" >&2; exit 2 ;; esac
      IFS=',' read -r -a _rt_hl <<< "$harness"
      for h in "${_rt_hl[@]}"; do [[ "$(rt_norm "$h")" != "$coord" ]] || in_list=1; done
      ((in_list)) || { echo "The coordinator harness $coord is not among the installed harnesses ($harness)." >&2; exit 2; }
    fi
    return 0
  fi
  command -v python3 >/dev/null || { echo 'Python 3 is required for the heterogeneous runtime options.' >&2; exit 2; }
  [[ -f "$source_dir/runtime/quintet-rt" ]] || { echo "The runtime is missing from $source_dir/runtime." >&2; exit 2; }
  IFS=',' read -r -a _rt_hl <<< "$harness"
  for h in "${_rt_hl[@]}"; do
    h="$(rt_norm "$h")"
    [[ ",$uniq," == *",$h,"* ]] && continue
    uniq="${uniq:+$uniq,}$h"; count=$((count+1))
  done
  coord="$(rt_norm "$rt_h_main")"
  if [[ -z "$coord" ]]; then
    ((count == 1)) || { echo 'Several harnesses are selected; name the coordinator with --coordinator.' >&2; exit 2; }
    coord="$uniq"
  fi
  [[ ",$uniq," == *",$coord,"* ]] || { echo "The coordinator harness $coord is not among the installed harnesses ($harness)." >&2; exit 2; }
  for r in "${rt_roles[@]}"; do
    for k in h m e a; do var="rt_${k}_$r"; args+=("${!var}"); done
  done
  rt_json_file="$(mktemp)" || exit 1
  rt_report="$(rt_py build "$source_dir" "$coord" "$rt_json_file" "$scope" "${target:-$PWD}" "${args[@]}")" || rc=$?
  if ((rc)); then rm -f -- "$rt_json_file"; rt_json_file=''; exit "$rc"; fi
  rt_coord="$coord"
  rt_used="$(printf '%s\n' "$rt_report" | sed -n 's/^RUNTIME_HARNESSES //p')"
  # The count line is anchored and numeric; any other shape means the build output is untrusted.
  if [[ ! "$rt_report" =~ (^|$'\n')RUNTIME_ROLES\ ([0-9]+)($'\n'|$) ]]; then
    echo 'The runtime build produced no valid role count.' >&2; rm -f -- "$rt_json_file"; rt_json_file=''; exit 2
  fi
  if ((10#${BASH_REMATCH[2]} > 0)) || ((rt_with)); then rt_enabled=1; fi
  if ((rt_enabled)); then rt_paths || { rm -f -- "$rt_json_file"; rt_json_file=''; exit 2; }; fi
  rt_report="$(printf '%s\n' "$rt_report" | grep -v '^RUNTIME_')"
  # The core refuses a config path inside a write role's cwd (configs are operator-owned),
  # so a project runtime.json cannot serve a write role whose cwd is the project or a parent.
  if [[ "$scope" == project ]] && printf '%s\n' "$rt_report" | grep -q ' route=runtime access=write '; then
    rt_report="$rt_report"$'\n'"RUNTIME WARN a write role routed through the runtime cannot use the project config $rt_cfg while its cwd contains it (the project or a parent): quintet-rt refuses to dispatch. Use a cwd outside the project (such as a separate worktree) or a global install."
  fi
  if ((rt_preview_only)); then
    printf '%s\n' "$rt_report"
    if ((rt_enabled)); then printf 'RUNTIME runtime.json: %s\n' "$rt_cfg"; else printf 'RUNTIME all roles native: no runtime files or runtime.json written\n'; fi
    rm -f -- "$rt_json_file"; rt_json_file=''
    exit 0
  fi
}

install_runtime() {
  local f dst mode role st state prior_backup='-' backup='-' ours=0 write_cfg=1 keep_record=0 manifest record tmp
  local -a rels=() dsts=()
  manifest="$rt_qroot/.quintet-runtime-manifest"
  record="$(rt_scope_record)" || return 1
  while IFS= read -r f; do rels+=("$f"); done < <(cd "$source_dir/runtime" && find quintet-rt quintet_rt -type f -not -name '*.pyc' -not -path '*/__pycache__/*' | LC_ALL=C sort)
  rt_nolink "$rt_qroot" "$rt_qstop" || return 1
  rt_nolink "$rt_cfg" "$rt_cfgstop" || return 1
  for f in "${rels[@]}"; do rt_nolink "$rt_qroot/runtime/$f" "$rt_qstop" || return 1; done
  for role in nora felix vera iris; do rt_nolink "$rt_qroot/agents/$role.md" "$rt_qstop" || return 1; done
  report "RUNTIME install to $rt_qroot"
  for f in "${rels[@]}"; do
    dst="$rt_qroot/runtime/$f"; mode=644
    [[ "$f" != quintet-rt ]] || mode=755
    rt_put_atomic "$source_dir/runtime/$f" "$dst" "$mode" || return 1
    dsts+=("$dst")
  done
  for role in nora felix vera iris; do
    dst="$rt_qroot/agents/$role.md"
    rt_put_atomic "$source_dir/agents/$role.md" "$dst" 644 || return 1
    dsts+=("$dst")
  done
  st="$(rt_py cfg-state "$record" "$rt_cfg")" || return 1
  state="${st%% *}"; prior_backup="${st#* }"
  if [[ "$state" != absent && "$rt_cfg_given" == 0 ]]; then write_cfg=0; fi
  if ((write_cfg)); then
    # Our own earlier output needs no backup; anything else is saved before it is replaced.
    rt_put_atomic "$rt_json_file" "$rt_cfg" 644 "$( [[ "$state" == ours ]] && printf transient || printf backup)" || return 1
    case "$state" in
      absent) ours=1; backup='-' ;;
      ours) ours=1; backup="$prior_backup" ;;
      # The user changed our file: the recorded original stays the restore point, and the
      # saved copy of their edit is reported. With no recorded original, restore that copy.
      edited)
        ours=1
        if [[ "$prior_backup" != - ]]; then backup="$prior_backup"
        elif [[ -n "$put_last_backup" ]]; then backup="$put_last_backup"; fi ;;
      *) if [[ -n "$put_last_backup" ]]; then ours=1; backup="$put_last_backup"; fi ;;
    esac
    if [[ -n "$put_last_backup" && ( "$state" == foreign || "$state" == edited ) ]]; then
      report "BACKUP existing runtime.json -> $put_last_backup"
    fi
  else
    report "KEEP $rt_cfg (existing runtime.json unchanged)"
    case "$state" in
      ours) ours=1; backup="$prior_backup" ;;
      # Leave the record as it is: re-recording would adopt the user's edit as our output.
      edited) keep_record=1 ;;
    esac
  fi
  ((dry)) && return 0
  tmp="$(mktemp)" || return 1
  if ! rt_py manifest "$tmp" - - "${dsts[@]}"; then
    rm -f -- "$tmp"; return 1
  fi
  rt_put_atomic "$tmp" "$manifest" 644 transient || { rm -f -- "$tmp"; return 1; }
  if ((keep_record)); then rm -f -- "$tmp"; return 0; fi
  if ! rt_py manifest "$tmp" "$( ((ours)) && printf '%s' "$rt_cfg" || printf -- '-')" "$backup"; then
    rm -f -- "$tmp"; return 1
  fi
  rt_put_atomic "$tmp" "$record" 644 transient || { rm -f -- "$tmp"; return 1; }
  rm -f -- "$tmp"
}

# Read-only doctor of the installed copy. A blocked doctor marks the install and exits 3.
rt_run_doctor() {
  local json status=0 summary marker="$rt_qroot/.quintet-runtime-blocked" launcher="$rt_qroot/runtime/quintet-rt" reason
  json="$(mktemp)" || return 1
  PYTHONDONTWRITEBYTECODE=1 python3 -B "$launcher" --project "${target:-$PWD}" doctor --json > "$json" 2>/dev/null || status=$?
  summary="$(rt_py doctor "$json" "$rt_used" "$status")" || rt_blocked=1
  rm -f -- "$json"
  printf '%s\n' "$summary"
  if ((rt_blocked)); then
    reason="$(printf '%s\n' "$summary" | sed -n 's/^RUNTIME BLOCKED: //p' | head -n 1)"
    if [[ -L "$marker" ]]; then rm -f -- "$marker"; fi
    printf 'blocked: %s\n' "${reason:-doctor failed}" > "$marker.tmp.$$" && mv -f -- "$marker.tmp.$$" "$marker"
  else
    rm -f -- "$marker"
  fi
}

rt_uninstall_run() {
  local opts=0 r k var record
  for r in "${rt_roles[@]}"; do for k in h m e a; do var="rt_${k}_$r"; [[ -z "${!var}" ]] || opts=1; done; done
  if ((opts || rt_with || rt_preview_only)); then
    echo '--uninstall-runtime cannot be combined with runtime options.' >&2; exit 2
  fi
  command -v python3 >/dev/null || { echo 'Python 3 is required to uninstall the runtime.' >&2; exit 2; }
  rt_nolink "$rt_qroot" "$rt_qstop" || exit 1
  rt_nolink "$rt_cfg" "$rt_cfgstop" || exit 1
  record="$(rt_scope_record)" || exit 1
  rt_py uninstall "$dry" "$rt_qroot" "$rt_cfg" "$record" "$rt_qroot/.quintet-runtime-manifest"
}

# Personality belongs to the main agent; specialist roles are unchanged.
personality_file=''
project_personality=''
coordinator_name=''
coordinator_json_name=''
# Skills shipped to every harness; the migration guard uses the same list as install_skills.
installable_skills=(architecture domain-modeling documentation research verification alien-science-ideation weight-space-network-audit)
resolve_personality() {
  personality_file="$source_dir/PERSONALITY.md"
  if [[ "$scope" == project ]]; then
    project_personality="$target/PERSONALITY.md"
    if [[ -f "$project_personality" ]]; then
      personality_file="$project_personality"
    elif [[ -e "$project_personality" || -L "$project_personality" ]]; then
      echo "Not a regular personality file: $project_personality" >&2
      return 1
    fi
  fi
  local first_line=''
  IFS= read -r first_line < "$personality_file" || true
  if [[ "$first_line" != 'Name: '* ]]; then
    echo "Personality must start with 'Name: Your Name': $personality_file" >&2
    return 1
  fi
  # Read accepts CRLF files; the carriage return is not part of the name.
  first_line="${first_line%$'\r'}"
  coordinator_name="${first_line#Name: }"
  if [[ -z "${coordinator_name//[[:space:]]/}" || ${#coordinator_name} -gt 64 || "$coordinator_name" == *[[:cntrl:]]* ]]; then
    echo "Invalid coordinator name (1-64 printable characters): $personality_file" >&2
    return 1
  fi
  coordinator_json_name="${coordinator_name//\\/\\\\}"
  coordinator_json_name="${coordinator_json_name//\"/\\\"}"
  # Managed markers must not come from user-controlled personality text.
  if ! awk '{
    sub(/\r$/, "")
    if ($0 == "<!-- QUINTET MANAGED START -->" || $0 == "<!-- QUINTET MANAGED END -->" ||
        $0 == "<!-- ALBERT MANAGED START -->" || $0 == "<!-- ALBERT MANAGED END -->") exit 1
  }' "$personality_file"; then
    echo "Reserved managed marker in personality: $personality_file" >&2
    return 1
  fi
}
install_personality() {
  [[ "$scope" == project && ! -f "$project_personality" ]] || return 0
  report "WRITE $project_personality"
  ((dry)) && return 0
  # Create the user-editable project override once. Never overwrite user edits.
  note_rollback create_file "$project_personality"
  cp -- "$source_dir/PERSONALITY.md" "$project_personality" || return 1
  personality_file="$project_personality"
}
render_coordinator() {
  local marker='Source default is [v2](workflows/v2.md). <!-- QUINTET WORKFLOW -->'
  local with_rt="$1" refs="$2"
  # Skip any managed block and its trailing separator in a self-installed checkout.
  # The runtime section is kept only for the coordinator file of a heterogeneous install.
  if ! managed_outside_text "$source_dir/AGENTS.md" |
    QUINTET_LAUNCHER="$(rt_launcher_display)" awk -v keep="$with_rt" '
      $0 == "<!-- QUINTET RUNTIME START -->" { if (inb) bad = 1; inb = 1; next }
      $0 == "<!-- QUINTET RUNTIME END -->" {
        if (!inb) bad = 1
        inb = 0; if (keep != 1) after = 1; next
      }
      inb && keep != 1 { next }
      inb { while ((i = index($0, "<launcher>")) > 0) $0 = substr($0, 1, i - 1) ENVIRON["QUINTET_LAUNCHER"] substr($0, i + 10) }
      after { after = 0; if ($0 == "") next }
      { print }
      END { if (inb || bad) exit 1 }
    ' |
    awk -v marker="$marker" -v refs="$refs" '
      NR == FNR { policy = policy (FNR == 1 ? "#" : "") $0 "\n"; next }
      $0 == marker {
        markers++
        if (refs != "") { blanks = 0; next }
        while (blanks > 0) { print ""; blanks-- }
        printf "%s", policy; next
      }
      $0 == "<!-- QUINTET ROUTED WORKFLOW START -->" { in_routed = 1; blocks++; next }
      $0 == "<!-- QUINTET ROUTED WORKFLOW END -->" { in_routed = 0; after_routed = 1; next }
      in_routed && refs == "" { next }
      after_routed { after_routed = 0; if (refs == "" && $0 == "") next }
      in_routed {
        sub(/workflows\/v2\.md/, refs "/v2.md")
        sub(/docs\/workflow\.md/, refs "/workflow.md")
      }
      $0 == "" { blanks++; next }
      { while (blanks > 0) { print ""; blanks-- } print }
      END { if (markers != 1 || blocks != 1 || in_routed) exit 1 }
    ' "$source_dir/workflows/$workflow.md" -; then
    echo "Cannot render workflow $workflow from $source_dir/AGENTS.md" >&2
    return 1
  fi
  printf '\n## Main-agent personality (user configuration)\n\n'
  printf 'This section controls only the coordinator name and communication style. Role, permissions, approvals, and verification rules above always take priority.\n\n'
  # awk adds the final newline if absent, and normalizes CRLF to LF.
  # Use this one renderer for both comparison and writing.
  awk '{ sub(/\r$/, ""); print }' "$personality_file"
}

render_instructions() {
  local with_rt=0 refs=''
  if ((rt_enabled)) && [[ "$1" == "$(rt_coordinator_file)" ]]; then
    with_rt=1
    if [[ "$workflow" == v2 ]]; then
      case "$rt_coord:$scope" in
        pi:project) refs=.pi/ ;;
        claude:project) refs=.claude/ ;;
        codex:project) refs=.agents/ ;;
        agy:*) refs=../ ;;
      esac
      refs+=skills/verification/references
    fi
  fi
  render_coordinator "$with_rt" "$refs"
}

role_description() {
  case "$1" in
    nora) printf '%s' 'Read-only investigation, architecture, research, root-cause analysis.' ;;
    felix) printf '%s' 'Implement one bounded code change; perform targeted verification.' ;;
    vera) printf '%s' 'Independent, read-only consequential-change review.' ;;
    iris) printf '%s' 'User-facing end-to-end and smoke acceptance without source edits.' ;;
    *) return 1 ;;
  esac
}

# Generate compact, harness-native subagent frontmatter from a single canonical body.
install_role() {
  local tool="$1" role="$2" dst="$3" tools desc color
  desc="$(role_description "$role")" || return 1
  # Pi badges (widget, FleetView, notifications) tell parallel workers apart at a glance.
  case "$role" in nora) color=cyan ;; felix) color=green ;; vera) color=purple ;; iris) color=orange ;; esac
  if [[ "$tool" == pi ]]; then
    case "$role" in
      felix) tools='read, grep, find, ls, bash, edit, write' ;;
      *) tools='read, grep, find, ls' ;;
    esac
  elif [[ "$tool" == antigravity || "$tool" == agy ]]; then
    case "$role" in
      felix) tools='read_file, edit_file, write_file, run_command, manage_task' ;;
      *) tools='read_file' ;;
    esac
    if ((with_web)) && [[ "$role" != iris ]]; then tools+=', search_web'; fi
  else
    case "$role" in
      felix) tools='Read, Grep, Glob, Bash, Edit, Write' ;;
      *) tools='Read, Grep, Glob' ;;
    esac
  fi
  # Expose research tools to the named specialists; Iris remains minimal.
  # Pi extension tools require explicit ext: selectors in tintinweb/pi-subagents.
  if ((with_web)) && [[ "$role" != iris ]]; then
    if [[ "$tool" == pi ]]; then
      tools="$tools, ext:pi-web-access/web_enable, ext:pi-web-access/web_search, ext:pi-web-access/fetch_content, ext:pi-web-access/get_search_content, ext:pi-web-access/source_check"
    elif [[ "$tool" == claude ]]; then
      tools="$tools, WebSearch, WebFetch"
    fi
  fi
  local temp
  temp="$(mktemp)"
  {
    if [[ "$tool" == antigravity || "$tool" == agy ]]; then
      printf -- '---\nname: %s\ndescription: %s\n' "$role" "$desc"
      printf 'subagent: true\nmainAgent: false\n'
      printf 'tools: [%s]\n' "$tools"
      printf -- '---\n\n'
    else
      printf -- '---\nname: %s\ndescription: %s\ntools: %s\n' "$role" "$desc" "$tools"
      if [[ "$tool" == pi ]]; then
        printf 'prompt_mode: append\ncolor: %s\n' "$color"
        if [[ "$role" != felix ]]; then
          if ((with_web)) && [[ "$role" != iris ]]; then
            printf 'extensions: pi-web-access\n'
          else
            printf 'extensions: false\n'
          fi
        fi
      fi
      if [[ "$tool" == claude && "$role" != felix ]]; then
        printf 'disallowedTools: Bash, Write, Edit, NotebookEdit\n'
      fi
      printf -- '---\n\n'
    fi
    cat -- "$source_dir/agents/$role.md"
  } > "$temp" || { rm -f -- "$temp"; return 1; }
  local status=0
  put "$temp" "$dst" || status=$?
  rm -f -- "$temp" || true
  return "$status"
}

# One definition of the managed block and of the user text around it, shared by the
# install merge and the legacy migration.
managed_begin='<!-- QUINTET MANAGED START -->'
managed_end='<!-- QUINTET MANAGED END -->'
old_managed_begin='<!-- ALBERT MANAGED START -->'
old_managed_end='<!-- ALBERT MANAGED END -->'
carry_begin='<!-- QUINTET LEGACY CARRY START -->'
carry_end='<!-- QUINTET LEGACY CARRY END -->'

# Print the user's text only if the managed markers form one ordered pair, or are absent.
managed_outside_text() {
  local src="$1"
  [[ -e "$src" ]] || return 0
  if ! grep -Fqx -e "$managed_begin" -e "$managed_end" -e "$old_managed_begin" -e "$old_managed_end" -- "$src"; then
    cat -- "$src"
  elif ! awk -v b="$managed_begin" -v e="$managed_end" -v ob="$old_managed_begin" -v oe="$old_managed_end" '
    function is_begin() { return $0 == b || $0 == ob }
    function is_end() { return $0 == e || $0 == oe }
    is_begin() { if (state) { bad=1; exit }; state=1; next }
    is_end() { if (state != 1) { bad=1; exit }; state=2; next }
    state != 1 { print }
    END { if (bad || state != 2) exit 1 }
  ' "$src"; then
    echo "Malformed managed markers: $src" >&2
    return 1
  fi
}

# Append text between the managed markers of a file, or nothing when it has none.
# The same extraction feeds both the comparison and the shrink check below.
managed_block_text() {
  local src="$1"
  awk -v b="$managed_begin" -v e="$managed_end" '$0==b {inside=1; next} $0==e {exit} inside {print}' "$src"
}

# Do not add another separator if the existing text already ends with a blank line.
append_block() {
  local dst="$1" body="$2" begin="$3" end="$4"
  if [[ -s "$dst" ]] && [[ "$(tail -c 2 -- "$dst" | od -An -tx1 | tr -d ' \n')" != '0a0a' ]]; then
    printf '\n' >> "$dst" || return 1
  fi
  printf '%s\n' "$begin" >> "$dst" || return 1
  cat -- "$body" >> "$dst" || return 1
  printf '%s\n' "$end" >> "$dst"
}

# Byte cap for a coordinator file this invocation would publish. 0 means no cap.
# Pi and Claude stay uncapped. Pi and Codex share one project AGENTS.md, so that
# file takes the Codex cap when Codex is selected.
instruction_byte_limit() {
  local dst="$1" codex_agents agy_rule
  if has_harness codex; then
    if [[ "$scope" == global ]]; then
      codex_agents="${CODEX_HOME:-$HOME/.codex}/AGENTS.md"
    else
      codex_agents="$target/AGENTS.md"
    fi
    if [[ "$dst" == "$codex_agents" ]]; then
      printf '%s' "$codex_agents_max_bytes"
      return 0
    fi
  fi
  if has_harness antigravity || has_harness agy; then
    if [[ "$scope" == global ]]; then
      agy_rule="$HOME/.gemini/config/plugins/quintet/rules/AGENTS.md"
    else
      agy_rule="$target/.agents/rules/AGENTS.md"
    fi
    if [[ "$dst" == "$agy_rule" ]]; then
      printf '%s' "$agy_rule_max_bytes"
      return 0
    fi
  fi
  printf '%s' 0
}

refuse_oversized() {
  local rendered="$1" dst="$2" limit bytes qualification=''
  limit="$(instruction_byte_limit "$dst")" || return 1
  [[ "$limit" -gt 0 ]] || return 0
  if ! bytes="$(wc -c < "$rendered" | tr -d '[:space:]')" || [[ ! "$bytes" =~ ^[0-9]+$ ]]; then
    printf 'Cannot measure the rendered instructions for %s\n' "$dst" >&2
    instruction_refused=1
    return 1
  fi
  (( bytes <= limit )) && return 0
  if (( limit == codex_agents_max_bytes )); then qualification=' with the default Codex budget'; fi
  instruction_refused=1
  printf 'Cannot publish %s: %s bytes exceeds %s. The harness cannot load this file whole%s.\n' \
    "$dst" "$bytes" "$limit" "$qualification" >&2
  if ((rt_enabled)) && [[ "$dst" == "$(rt_coordinator_file)" ]]; then
    printf 'The runtime routing section does not fit; shorten the personality or use a shorter data path (XDG_DATA_HOME).\n' >&2
  fi
  return 1
}

# Preserve the installed bytes when the managed block already matches.
render_instruction_update() {
  local dst="$1" rendered="$2" temp="$3"
  if [[ -f "$dst" ]] && grep -Fqx -- "$managed_begin" "$dst" && grep -Fqx -- "$managed_end" "$dst" &&
    managed_block_text "$dst" | cmp -s "$rendered" -; then
    cp -- "$dst" "$temp"
    return
  fi
  if [[ -f "$dst" ]]; then
    managed_outside_text "$dst" > "$temp" || return 1
  fi
  append_block "$temp" "$rendered" "$managed_begin" "$managed_end"
}

install_instructions() {
  local dst="$1" rule_backups="${2:-}" rendered temp result=0
  rendered="$(mktemp)" || return 1
  if ! temp="$(mktemp)"; then rm -f -- "$rendered"; return 1; fi
  if ! render_instructions "$dst" > "$rendered" ||
    ! render_instruction_update "$dst" "$rendered" "$temp" ||
    ! refuse_oversized "$temp" "$dst" ||
    ! put "$temp" "$dst" "$rule_backups"; then
    result=1
  fi
  rm -f -- "$temp" "$rendered"
  return "$result"
}

# There is one legacy rules source. Replace its carry block in place; a fenced
# example is user text, not an installer-owned block.
write_carried_rules() {
  local dst="$1" outside="$2" carried="$3" result
  if cmp -s "$outside" "$carried"; then cat -- "$outside" > "$dst"; return; fi
  if awk -v b="$carry_begin" -v e="$carry_end" '
    function fence_line(line, token, ch, suffix) {
      if (!match(line, /^ ? ? ?(```+|~~~+)/)) return 0
      token=substr(line, 1, RLENGTH); suffix=substr(line, RLENGTH+1)
      sub(/^ +/, "", token); ch=substr(token, 1, 1)
      if (fence) {
        if (ch == fence && length(token) >= width && suffix ~ /^[[:space:]]*$/) fence=""
      } else {
        if (ch == "`" && suffix ~ /`/) return 0
        fence=ch; width=length(token)
      }
      return 1
    }
    FILENAME == ARGV[1] { if ($0 == b || $0 == e) { bad=1; exit }; text=text $0 "\n"; next }
    state != 1 && (fence_line($0) || fence) { print; next }
    $0 == b { if (state) { bad=1; exit }; state=1; print b; printf "%s", text; print e; next }
    $0 == e { if (state != 1) { bad=1; exit }; state=2; next }
    state != 1 { print }
    END { if (bad || state == 1 || (!state && fence)) exit 2; if (!state) exit 3 }
  ' "$carried" "$outside" > "$dst"; then
    return 0
  else
    result=$?
    [[ "$result" -eq 3 ]] || return 1
  fi
  if grep -q '[^[:space:]]' "$carried"; then
    append_block "$dst" "$carried" "$carry_begin" "$carry_end"
  fi
}

# The caller reports the planned carry during preview without publishing it.
merge_carried_instructions() {
  local dst="$1" carried="$2" rule_backups="$3" rendered outside temp current="$1" result=0
  rendered="$(mktemp)" || return 2
  if ! outside="$(mktemp)"; then rm -f -- "$rendered"; return 2; fi
  if ! temp="$(mktemp)"; then rm -f -- "$rendered" "$outside"; return 2; fi
  if ((dry)); then current="$temp"; fi
  if ! render_instructions "$dst" > "$rendered" ||
    { ((dry)) && ! render_instruction_update "$dst" "$rendered" "$temp"; } ||
    ! managed_outside_text "$current" > "$outside" ||
    ! write_carried_rules "$temp" "$outside" "$carried" ||
    ! append_block "$temp" "$rendered" "$managed_begin" "$managed_end" ||
    ! refuse_oversized "$temp" "$dst"; then
    result=1
  elif ((!dry)); then
    put "$temp" "$dst" "$rule_backups" || result=1
  fi
  rm -f -- "$temp" "$outside" "$rendered"
  return "$result"
}

has_old_rule_backup_name() {
  [[ "$2" =~ ^"$1.albert-backup-"[0-9]{14}-[0-9]+$ ]]
}

check_antigravity_rule_backups() {
  local rule="$1" rules_dir="${1%/*}" path candidate
  for path in "${rules_dir%/*}" "$rules_dir"; do
    if [[ -L "$path" || ( -e "$path" && ( ! -d "$path" || ! -r "$path" || ! -x "$path" ) ) ]]; then
      report "KEEP RULE '$path': unsafe or inaccessible path. Inspect it and move old rule backups outside rule discovery before retrying."
      return 1
    fi
  done
  for candidate in "$rule".albert-backup-*; do
    if has_old_rule_backup_name "$rule" "$candidate" &&
      [[ -L "$candidate" || ! -f "$candidate" || ! -r "$candidate" ]]; then
      report "KEEP RULE '$candidate': not a readable regular file without symlinks. Move this entry outside rule discovery manually before retrying."
      return 1
    fi
  done
}

relocate_antigravity_rule_backups() {
  local rule="$1" backup_root="$2" candidate
  check_antigravity_rule_backups "$rule" || return 1
  for candidate in "$rule".albert-backup-*; do
    has_old_rule_backup_name "$rule" "$candidate" || continue
    if [[ ! -w "${rule%/*}" || -L "$backup_root" ||
          ( -e "$backup_root" && ( ! -d "$backup_root" || ! -w "$backup_root" || ! -x "$backup_root" ) ) ||
          ( ! -e "$backup_root" && ! -w "${backup_root%/*}" ) ]] ||
      ! save_antigravity_rule RELOCATE "$candidate" "$backup_root"; then
      report "KEEP RULE '$candidate': cannot move safely to '$backup_root'. Fix the paths or move it outside rule discovery manually before retrying."
      return 1
    fi
  done
}

put_relinked_markdown() {
  local src="$1" dst="$2" scratch rendered status=0
  shift 2
  scratch="$(mktemp -d)" || return 1
  rendered="$scratch/${src##*/}"
  if ! sed "$@" "$src" > "$rendered" || ! put "$rendered" "$dst"; then
    status=1
  fi
  rm -f -- "$rendered"
  rmdir -- "$scratch"
  return "$status"
}

install_skills() {
  local root="$1" skill file rel references="$1/skills/verification/references"
  local upstream='https://github.com/LazyGreed/quintet/blob/main'
  for skill in "${installable_skills[@]}"; do
    while IFS= read -r -d '' file; do
      rel="${file#"$source_dir"/skills/}"
      if [[ "$rel" == verification/SKILL.md ]]; then
        put_relinked_markdown "$file" "$root/skills/$rel" \
          -e 's|](\.\./\.\./docs/|](references/|g' || return 1
      else
        put "$file" "$root/skills/$rel" || return 1
      fi
    done < <(find "$source_dir/skills/$skill" -type f -print0 | sort -z)
  done
  # Keep workflow and harness references with the installed checkers.
  for rel in workflows/v1.md workflows/v2.md docs/read-only-verification.md docs/peer-messaging.md; do
    put "$source_dir/$rel" "$references/${rel##*/}" || return 1
  done
  put_relinked_markdown "$source_dir/docs/workflow.md" "$references/workflow.md" \
    -e 's|](\.\./workflows/|](|g' \
    -e 's|](\.\./skills/|](../../|g' \
    -e "s|](\.\./AGENTS\.md)|]($upstream/AGENTS.md)|g" \
    -e "s|](\.\./README\.md#|]($upstream/README.md#|g"
}

# Older installs wrote the Antigravity coordinator to plugins/albert.
# A third-party plugin can use that directory, so the directory name alone cannot
# identify one. Require all four Quintet worker agents and generated text that names Quintet.
legacy_antigravity_plugin() {
  local legacy="$HOME/.gemini/config/plugins/albert" agent workers=0
  [[ -d "$legacy" ]] || return 1
  for agent in nora felix vera iris; do
    if [[ -f "$legacy/agents/$agent.md" ]]; then workers=$((workers + 1)); fi
  done
  [[ "$workers" -eq 4 ]] || return 1
  grep -Fqs -- 'Quintet' "$legacy/agents/albert.md" "$legacy/plugin.json" || return 1
  printf '%s' "$legacy"
}

# A path plus each ancestor, so a directory-only entry is recognised as generated.
_generated_path() {
  local path="$1"
  printf '%s\n' "$path"
  while [[ "$path" == */* ]]; do
    path="${path%/*}"
    printf '%s\n' "$path"
  done
}

# Managed paths from legacy Antigravity installs. Other paths are treated as user content.
generated_antigravity_paths() {
  local role skill file rel
  {
    _generated_path plugin.json
    _generated_path rules/AGENTS.md
    # plugins/albert installs include agents/albert.md, so recognize it during migration.
    for role in albert nora felix vera iris; do _generated_path "agents/$role.md"; done
    for skill in "${installable_skills[@]}"; do
      while IFS= read -r -d '' file; do
        rel="${file#"$source_dir"/skills/}"
        _generated_path "skills/$rel"
      done < <(find "$source_dir/skills/$skill" -type f -print0)
    done
  } | sort -u
}

# Archive plugins/albert only after the replacement tree is complete. Generated files
# may also contain user edits, so preserve the entire legacy tree outside plugin discovery.
migrate_legacy_antigravity_plugin() {
  local root="$1" rule_backups="$2" legacy="$3" rel entry list extras=() extra_count=0 total=0 carried carry_status=0
  local backup_root="$HOME/.gemini/config/quintet-backups" backup_dir
  local legacy_rule="$legacy/rules/AGENTS.md" rule="$root/rules/AGENTS.md"
  check_antigravity_rule_backups "$legacy_rule" || return 1
  # Require a complete, non-empty walk before claiming the tree as ours.
  list="$(mktemp)" || return 1
  if ! find "$legacy" -mindepth 1 -print0 > "$list"; then
    rm -f -- "$list"
    report "KEEP '$legacy': the legacy plugin directory could not be enumerated."
    relocate_antigravity_rule_backups "$legacy_rule" "$rule_backups"
    return
  fi
  while IFS= read -r -d '' entry; do
    total=$((total + 1))
    rel="${entry#"$legacy"/}"
    # Preserve any symlink inside the legacy tree rather than unlinking it automatically.
    if [[ -L "$entry" ]] || { ! grep -Fqx -- "$rel" <(generated_antigravity_paths) &&
      ! has_old_rule_backup_name "$legacy_rule" "$entry"; }; then
      extras+=("$rel")
      extra_count=$((extra_count + 1))
    fi
  done < "$list"
  rm -f -- "$list"
  if [[ "$total" -eq 0 ]]; then
    report "KEEP '$legacy': the legacy plugin directory listed no entries."
    return 0
  fi
  if [[ "$extra_count" -eq 0 ]]; then
    # Carry user text out of the managed block before the old tree goes away.
    carried="$(mktemp)" || return 1
    if ! managed_outside_text "$legacy_rule" | awk '{ print }' > "$carried"; then
      rm -f -- "$carried"
      report "KEEP '$legacy': '$legacy_rule' has managed markers that cannot be merged safely."
      relocate_antigravity_rule_backups "$legacy_rule" "$rule_backups"
      return
    fi
    if grep -q '[^[:space:]]' "$carried" ||
      { [[ -f "$rule" ]] && grep -Fqx -e "$carry_begin" -e "$carry_end" -- "$rule"; }; then
      merge_carried_instructions "$rule" "$carried" "$rule_backups" || carry_status=$?
      if (( carry_status )); then
        rm -f -- "$carried"
        if (( instruction_refused || carry_status == 2 )); then return 1; fi
        report "KEEP '$legacy': '$legacy_rule' could not be merged into '$rule'."
        if ((dry)); then return 1; fi
        relocate_antigravity_rule_backups "$legacy_rule" "$rule_backups"
        return
      elif ((dry)); then
        report "CARRY '$legacy_rule' -> '$rule' (dry run; your text outside the managed block would be preserved)"
        report "BACKUP RULE '$rule' under '$rule_backups' (dry run; if carrying rules changes the file)"
      else
        report "CARRY '$legacy_rule' -> '$rule' (your text outside the managed block was preserved)"
      fi
    fi
    rm -f -- "$carried"
    if ((dry)); then
      report "ARCHIVE '$legacy' under '$backup_root' (dry run; preserve the intact legacy plugin)"
      return 0
    elif [[ -L "$backup_root" ]] || ! mkdir -p -- "$backup_root" || ! backup_dir="$(mktemp -d "$backup_root/albert.XXXXXXXX")"; then
      report "KEEP '$legacy': could not create an archive directory under '$backup_root'."
    elif rename_only "$legacy" "$backup_dir/albert"; then
      report "ARCHIVE '$legacy' -> '$backup_dir/albert'"
      return 0
    elif rmdir -- "$backup_dir" 2>/dev/null; then
      report "KEEP '$legacy': could not move the legacy plugin into '$backup_root'."
    else
      report "KEEP '$legacy': the archive move failed and '$backup_dir' could not be removed."
    fi
    relocate_antigravity_rule_backups "$legacy_rule" "$rule_backups"
    return
  fi
  report "KEEP '$legacy': legacy Antigravity plugin kept because it holds entries this installer does not write."
  for entry in "${extras[@]}"; do
    report "  EXTRA '$legacy/$entry'"
  done
  report "  Inspect those entries before moving '$legacy' outside plugin discovery."
  relocate_antigravity_rule_backups "$legacy_rule" "$rule_backups"
}

install_one() {
  local tool="$1" root instruction role rule_backups legacy=''
  if [[ "$tool" == antigravity || "$tool" == agy ]]; then
    if [[ "$scope" == global ]]; then
      root="$HOME/.gemini/config/plugins/quintet"
      rule_backups="$HOME/.gemini/config/quintet-rule-backups"
      if legacy="$(legacy_antigravity_plugin)"; then
        check_antigravity_rule_backups "$legacy/rules/AGENTS.md" || return 1
      fi
    else
      root="$target/.agents"
      rule_backups="$target/.quintet-rule-backups"
    fi
    instruction="$root/rules/AGENTS.md"
    relocate_antigravity_rule_backups "$instruction" "$rule_backups" || return 1
    if [[ "$scope" == global ]]; then
      local manifest="$root/plugin.json"
      local temp_manifest; temp_manifest="$(mktemp)" || return 1
      if ! cat > "$temp_manifest" <<EOF
{
  "name": "quintet",
  "displayName": "$coordinator_json_name",
  "version": "1.0.0",
  "description": "Quintet coordinator with Nora, Felix, Vera, and Iris workers.",
  "suggestedPrompts": [
    "Coordinate implementation and verification for this feature",
    "Investigate root cause and delegate fix to Felix",
    "Run independent review with Vera and smoke test with Iris"
  ]
}
EOF
      then
        rm -f -- "$temp_manifest"
        return 1
      fi
      put "$temp_manifest" "$manifest" || { rm -f -- "$temp_manifest"; return 1; }
      rm -f -- "$temp_manifest"
    fi
    install_instructions "$instruction" "$rule_backups" || return 1
    for role in nora felix vera iris; do
      install_role "$tool" "$role" "$root/agents/$role.md" || return 1
    done
    install_skills "$root" || return 1
    # A successful archive is the last filesystem operation of the install.
    if [[ -n "$legacy" ]]; then
      migrate_legacy_antigravity_plugin "$root" "$rule_backups" "$legacy" || return 1
    fi
    return 0
  fi
  if [[ "$scope" == global ]]; then
    if [[ "$tool" == pi ]]; then root="$pi_agent_dir"; else root="$HOME/.claude"; fi
    if [[ "$tool" == pi ]]; then instruction="$root/AGENTS.md"; else instruction="$root/CLAUDE.md"; fi
  else
    root="$target/.$tool"
    if [[ "$tool" == pi ]]; then instruction="$target/AGENTS.md"; else instruction="$target/CLAUDE.md"; fi
  fi
  install_instructions "$instruction" || return 1
  for role in nora felix vera iris; do
    install_role "$tool" "$role" "$root/agents/$role.md" || return 1
  done
  install_skills "$root" || return 1
  if [[ "$tool" == pi ]]; then install_pi_subagents_config || return 1; fi
}

# Pi installs global package registrations from either scope. Inspect project settings
# separately since an untrusted project is omitted from `pi list --no-approve`.
pi_in_scope() {
  (cd -- "${target:-$HOME}" && NO_COLOR=1 FORCE_COLOR=0 PI_CODING_AGENT_DIR="$pi_agent_dir" pi "$@" --no-approve)
}

pi_missing_packages() {
  local listing project_settings=''
  if ! listing="$(pi_in_scope list)"; then
    echo 'Cannot inspect Pi packages (`pi list --no-approve`).' >&2
    return 1
  fi
  if [[ "$scope" == project ]]; then project_settings="$target/.pi/settings.json"; fi
  python3 - "$pi_agent_dir/settings.json" "$project_settings" "$listing" "${pi_packages[@]}" <<'PY'
import json
import os
from pathlib import Path
import re
import sys

user_settings, project_settings, listing, *pins = sys.argv[1:]
# Match JavaScript String.trim() in Pi and pi-subagents.
js_whitespace = '\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
resolved = {}
source = None
for line in listing.splitlines():
    if line.startswith('    ') and source is not None:
        resolved[source] = Path(line[4:])
    elif line.startswith('  '):
        source = re.sub(r' \(filtered\)$', '', line[2:])
    else:
        source = None


def read_json(path):
    with path.open(encoding='utf-8-sig') as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f'expected a JSON object in {path}')
    return data


def parse_npm_spec(spec):
    spec = spec.strip(js_whitespace)
    match = re.fullmatch(r'(@?[^@]+(?:/[^@]+)?)(?:@(.+))?', spec)
    return match.groups() if match else (spec, None)


def reject_json_constant(value):
    raise ValueError(f'{value} is not a JSON value')


def check_subagent_fallback():
    paths = [Path(user_settings).with_name('subagents.json')]
    if project_settings:
        paths.append(Path(project_settings).with_name('subagents.json'))
    effective, source = 'none', paths[0]  # The installer creates this default when absent.
    for path in paths:
        try:
            config = json.loads(path.read_text(encoding='utf-8'), parse_constant=reject_json_constant)
        except FileNotFoundError:
            if path.is_symlink():
                raise ValueError(f'cannot read Pi subagent settings from {path}. Repair the link before retrying.')
            continue
        except (OSError, ValueError) as error:
            raise ValueError(f'cannot read Pi subagent settings from {path}. Repair the file before retrying. {error}') from error
        value = config.get('fallbackSubagent') if isinstance(config, dict) else None
        if isinstance(value, str):
            value = value.strip(js_whitespace).lower()
        if value is False:
            effective, source = 'none', path
        elif isinstance(value, str) and value:
            effective, source = value, path
        elif path == paths[0]:
            effective, source = None, path
    if effective != 'none':
        raise ValueError(f'set "fallbackSubagent": "none" in {source} before retrying. Pi must reject unresolved worker names.')


def registrations(filename, user):
    if not filename:
        return
    path = Path(filename)
    try:
        packages = read_json(path).get('packages', [])
    except FileNotFoundError:
        return
    if not isinstance(packages, list):
        raise ValueError(f'expected an array of packages in {path}')
    for entry in packages:
        source = entry.get('source') if isinstance(entry, dict) else entry
        if not isinstance(source, str) or not source or '\n' in source or '\r' in source:
            raise ValueError(f'invalid package source in {path}')
        npm_name, npm_version = parse_npm_spec(source[4:]) if source.startswith('npm:') else (None, None)
        installed = resolved.get(source) if user else None
        if npm_name and not user:
            installed = path.parent / 'npm' / 'node_modules' / npm_name
        elif npm_name is None and not installed and not re.match(r'^(git:|https?://|ssh://)', source):
            installed = path.parent / os.path.expanduser(source)
        manifest = None
        if installed is not None:
            module_dir = installed.parent if installed.is_file() else installed
            manifest_path = module_dir / 'package.json'
            try:
                manifest = read_json(manifest_path)
            except (FileNotFoundError, NotADirectoryError):
                pass
        alias = parse_npm_spec(npm_version[4:])[0] if npm_version and npm_version.startswith('npm:') else None
        yield path, source, entry, npm_name, alias, manifest


try:
    entries = [*registrations(user_settings, True), *registrations(project_settings, False)]
    missing = []
    for pin in pins:
        name, version = pin[4:].rsplit('@', 1)
        short_name = name.rsplit('/', 1)[-1]
        matches = []
        for path, source, entry, npm_name, alias, manifest in entries:
            basename = re.split(r'[@#]', Path(source.rstrip('/')).name, maxsplit=1)[0]
            alternate = npm_name is None and basename in (short_name, f'{short_name}.git')
            if name in (npm_name, alias, (manifest or {}).get('name')) or alternate:
                matches.append((path, source, entry, manifest))
        if not matches:
            missing.append(pin)
        elif len(matches) > 1:
            locations = ', '.join(f'{source} in {path}' for path, source, _, _ in matches)
            raise ValueError(f'ambiguous registrations for {pin}: {locations}')
        else:
            path, source, entry, manifest = matches[0]
            if source != pin or isinstance(entry, dict) and set(entry) != {'source'}:
                raise ValueError(f'{source} in {path} needs an unfiltered exact {pin} registration')
            if not manifest or (manifest.get('name'), manifest.get('version')) != (name, version):
                actual = f"{manifest.get('name')}@{manifest.get('version')}" if manifest else 'missing package manifest'
                raise ValueError(f'{pin} in {path} resolves to {actual}. Repair that installation before retrying.')
except (OSError, ValueError) as error:
    sys.exit(f'Cannot inspect Pi packages: {error}')

try:
    check_subagent_fallback()
except ValueError as error:
    sys.exit(f'Cannot verify strict Pi subagent fallback: {error}')
print('\n'.join(missing))
PY
}

protect_pi_settings() {
  local settings="$pi_agent_dir/settings.json"
  if [[ -L "$settings" || ( -e "$settings" && ! -f "$settings" ) ]]; then
    printf 'Cannot safely register Pi packages in %s\n' "$settings" >&2
    return 1
  fi
  if [[ -f "$settings" ]]; then
    pi_settings_backup="$(mktemp)" || return 1
    if ! cp -p -- "$settings" "$pi_settings_backup"; then
      rm -f -- "$pi_settings_backup"
      return 1
    fi
    note_rollback replace "$settings" "$pi_settings_backup"
  else
    note_rollback create_file "$settings"
  fi
}

install_pi_runtime() {
  local spec missing version
  pi_agent_dir="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
  if [[ "$pi_agent_dir" == '~/'* ]]; then pi_agent_dir="$HOME/${pi_agent_dir:2}"; fi
  if [[ "$pi_agent_dir" != /* ]]; then pi_agent_dir="$PWD/$pi_agent_dir"; fi
  if ((dry)); then
    report 'CHECK Pi >=1.1.0 before install'
    for spec in "${pi_packages[@]}"; do report "INSTALL IF ABSENT: pi install $spec --no-approve"; done
    return 0
  fi
  command -v pi >/dev/null || { echo 'Pi missing. Install Pi >=1.1.0 first.' >&2; return 1; }
  command -v python3 >/dev/null || { echo 'Python 3 is required to inspect Pi packages.' >&2; return 1; }
  version="$(pi --version 2>/dev/null)" || { echo 'Cannot check Pi version.' >&2; return 1; }
  if [[ ! "$version" =~ ([0-9]+)\.([0-9]+)\.([0-9]+) ]]; then
    printf 'Cannot parse Pi version: %s\n' "$version" >&2; return 1
  fi
  if (( 10#${BASH_REMATCH[1]} < 1 || (10#${BASH_REMATCH[1]} == 1 && 10#${BASH_REMATCH[2]} < 1) )); then
    printf 'Pi >=1.1.0 required (found %s).\n' "$version" >&2; return 1
  fi
  missing="$(pi_missing_packages)" || return 1
  for spec in "${pi_packages[@]}"; do
    if ! grep -Fxq -- "$spec" <<< "$missing"; then
      report "SKIP PI PACKAGE: $spec is already registered; unchanged."
    fi
  done
  [[ -n "$missing" ]] || return 0
  protect_pi_settings || return 1
  while IFS= read -r spec; do
    report "INSTALL: pi install $spec --no-approve"
    pi_in_scope install "$spec" || return 1
  done <<< "$missing"
  missing="$(pi_missing_packages)" || return 1
  if [[ -n "$missing" ]]; then
    printf 'Pi did not register required packages:\n%s\n' "$missing" >&2
    return 1
  fi
}
install_pi_subagents_config() {
  local dst="$pi_agent_dir/subagents.json" temp
  if [[ -e "$dst" || -L "$dst" ]]; then
    [[ -f "$dst" ]] || { printf 'Not a regular Pi subagent config: %s\n' "$dst" >&2; return 1; }
    return 0
  fi
  temp="$(mktemp)" || return 1
  cat > "$temp" <<'EOF'
{
  "maxSubagentDepth": 1,
  "defaultJoinMode": "group",
  "disableDefaultAgents": true,
  "packageAgents": false,
  "fallbackSubagent": "none",
  "fleetView": false,
  "widgetMode": "all"
}
EOF
  put "$temp" "$dst" || { rm -f -- "$temp"; return 1; }
  rm -f -- "$temp"
}

# Codex agents are standalone TOML. A literal body cannot contain '''.
codex_agents_embeddable() {
  local role body status
  for role in nora felix vera iris; do
    body="$source_dir/agents/$role.md"
    if ! cat -- "$body" >/dev/null; then
      printf 'Cannot read agent body: %s\n' "$body" >&2
      return 1
    fi
    status=0
    grep -Fq "'''" -- "$body" || status=$?
    if (( status > 1 )); then
      printf 'Cannot read agent body: %s\n' "$body" >&2
      return 1
    fi
    if (( status == 0 )); then
      printf 'Cannot install Codex agent %s: agent body contains a TOML literal delimiter.\n' "$role" >&2
      return 1
    fi
  done
}

toml_basic_string() {
  local value="$1" escaped
  escaped="${value//\\/\\\\}"
  escaped="${escaped//\"/\\\"}"
  printf '"%s"' "$escaped"
}

install_codex_role() {
  local role="$1" dst="$2" desc body temp status=0
  desc="$(role_description "$role")" || return 1
  body="$source_dir/agents/$role.md"
  temp="$(mktemp)" || return 1
  {
    printf 'name = %s\n' "$(toml_basic_string "$role")" || status=1
    printf 'description = %s\n' "$(toml_basic_string "$desc")" || status=1
    printf "developer_instructions = '''\n" || status=1
    cat -- "$body" || status=1
    printf "'''\n" || status=1
    if [[ "$role" != felix ]]; then
      printf '\n[features]\nshell_tool = false\nrequest_permissions_tool = false\n' || status=1
    fi
  } > "$temp" || status=1
  if (( status != 0 )); then
    rm -f -- "$temp"
    return 1
  fi
  put "$temp" "$dst" || status=$?
  rm -f -- "$temp"
  return "$status"
}

install_codex() {
  local root instruction skills_root role
  if [[ "$scope" == global ]]; then
    root="${CODEX_HOME:-$HOME/.codex}"
    instruction="$root/AGENTS.md"
    skills_root="$root"
  else
    root="$target/.codex"
    instruction="$target/AGENTS.md"
    skills_root="$target/.agents"
  fi
  codex_agents_embeddable || return 1
  install_instructions "$instruction" || return 1
  for role in nora felix vera iris; do
    install_codex_role "$role" "$root/agents/$role.toml" || return 1
  done
  install_skills "$skills_root"
}

# Project installs before the runtime moved under XDG data kept a code copy in
# PROJECT/.quintet/runtime and profiles in PROJECT/.quintet/agents. The manifest
# at PROJECT/.quintet/.quintet-runtime-manifest is that layout's marker. Remove a
# directory only when every file in it is listed there and still matches. Never
# follow a symlink, and never touch runtime.json, AGENTS.md, or any other file.
rt_retire_obsolete_project_runtime() {
  local root marker dir decision
  [[ "$scope" == project && -n "$target" ]] || return 0
  root="$target/.quintet"
  [[ -d "$root" && ! -L "$root" ]] || return 0
  marker="$root/.quintet-runtime-manifest"
  for dir in runtime agents; do
    [[ -e "$root/$dir" || -L "$root/$dir" ]] || continue
    decision=LEAVE
    if [[ ! -L "$root/$dir" && -d "$root/$dir" ]] && command -v python3 >/dev/null; then
      decision="$(python3 -I -B - "$root" "$dir" "$marker" "$dry" <<'PY'
import hashlib, os, sys
root, dirname, marker, dry = sys.argv[1:]
base = os.path.join(root, dirname)

def finish(kind):
    print(kind)
    sys.exit(0)

if os.path.islink(base) or not os.path.isdir(base):
    finish("LEAVE")
if os.path.islink(marker) or not os.path.isfile(marker):
    finish("LEAVE")
try:
    with open(marker, encoding="utf-8") as handle:
        lines = handle.read().split("\n")
except OSError:
    finish("LEAVE")
if not lines or lines[0] != "quintet-runtime-manifest\t1":
    finish("LEAVE")
listed = {}
for line in lines[1:]:
    if not line:
        continue
    parts = line.split("\t")
    if parts[0] == "file" and len(parts) == 3:
        listed[parts[2]] = parts[1]

def digest(path):
    hashed = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hashed.update(chunk)
    return hashed.hexdigest()

found = []
for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
    if os.path.islink(dirpath):
        finish("LEAVE")
    for name in dirnames:
        if os.path.islink(os.path.join(dirpath, name)):
            finish("LEAVE")
    for name in filenames:
        if name in ("runtime.json", "AGENTS.md"):
            finish("LEAVE")
        path = os.path.join(dirpath, name)
        if os.path.islink(path) or not os.path.isfile(path):
            finish("LEAVE")
        try:
            got = digest(path)
        except OSError:
            finish("LEAVE")
        if listed.get(path) != got:
            finish("LEAVE")
        found.append(path)
if not found or dry == "1":
    finish("LEAVE")
for path in found:
    if os.path.islink(path) or not os.path.isfile(path):
        finish("LEAVE")
    try:
        os.remove(path)
    except OSError:
        finish("LEAVE")
for dirpath, dirnames, filenames in os.walk(base, topdown=False, followlinks=False):
    if os.path.islink(dirpath):
        finish("LEAVE")
    try:
        os.rmdir(dirpath)
    except OSError:
        finish("LEAVE")
finish("REMOVED")
PY
)" || decision=LEAVE
    fi
    if [[ "$decision" == REMOVED ]]; then
      report "NOTICE removed obsolete project runtime directory: $root/$dir"
    else
      report "NOTICE leaving obsolete project runtime directory in place: $root/$dir"
    fi
  done
}

if ((rt_uninstall)); then rt_paths || exit 2; rt_uninstall_run; exit $?; fi
rt_resolve
trap 'abort_install $?' ERR
resolve_personality || abort_install $?
report "WORKFLOW $workflow"
if [[ -n "$rt_report" ]]; then
  printf '%s\n' "$rt_report"
  ((rt_enabled)) || report 'RUNTIME all roles native: no runtime files or runtime.json written'
fi
if ((rt_enabled)); then install_runtime || abort_install $?; fi
if has_harness pi; then install_pi_runtime || abort_install $?; fi
install_personality || abort_install $?
if has_harness pi; then install_one pi || abort_install $?; fi
if has_harness claude; then install_one claude || abort_install $?; fi
if has_harness codex; then install_codex || abort_install $?; fi
# Antigravity can archive a legacy plugin after completing all install writes.
if has_harness antigravity || has_harness agy; then install_one antigravity || abort_install $?; fi
# Summary lines are not part of the tree. Do not undo a finished install if one fails.
rollback_armed=0
if [[ -n "$pi_settings_backup" ]]; then rm -f -- "$pi_settings_backup"; fi
if ((${#rt_transient[@]})); then rm -f -- "${rt_transient[@]}"; fi
[[ -z "$rt_json_file" ]] || rm -f -- "$rt_json_file"
if ((rt_enabled)); then
  if ((dry)); then report 'RUNTIME doctor skipped (dry run)'; else rt_run_doctor; fi
fi

rt_retire_obsolete_project_runtime
if ((with_web)) && { has_harness pi || has_harness claude || has_harness antigravity || has_harness agy; }; then
  report 'WEB: added worker tool grants for Nora/Felix/Vera. Runtime access depends on the harness and provider configuration.'
fi
report 'MODELS: choose per-agent model/effort; model and provider settings unchanged.'
if ((rt_blocked)); then
  report 'PARTIAL: files installed but the runtime is BLOCKED (see RUNTIME lines); roles routed through it cannot be dispatched yet.'
  echo "Runtime BLOCKED. Fix the cause and rerun the installer, or run: $(rt_launcher_display) doctor" >&2
  exit 3
fi
report 'DONE'
