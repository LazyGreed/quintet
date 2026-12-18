"""Runtime configuration, reports, install records, and uninstall."""

import hashlib
import json
import os
import stat
import sys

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
    except (OSError, UnicodeDecodeError):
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
        proj_part = config.validate(doc, "runtime.json")
        cfg = config.merge(proj_part)
    except config.ConfigError as e:
        die("Invalid runtime configuration: %s" % e)
    if scope == "project":
        needed = []
        if doc["main"].get("account"):
            needed.append(("main", doc["main"]["account"]))
        for r, b in (doc.get("agents") or {}).items():
            if b.get("account"):
                needed.append(("agents.%s" % r, b["account"]))
        global_path = config.config_paths(proj)[0]
        gp = None
        if os.path.isfile(global_path):
            try:
                with open(global_path, encoding="utf-8") as f:
                    gp = config.validate(json.load(f), global_path, allow_accounts=True)
            except (OSError, ValueError, config.ConfigError) as e:
                if needed:
                    die("Invalid global runtime configuration %s: %s" % (global_path, e))
        if gp is not None:
            try:
                cfg = config.merge(gp, proj_part)
            except config.ConfigError as e:
                die("Invalid runtime configuration: %s" % e)
        if needed:
            allowed = set()
            if gp is not None:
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
        if any(c in p for c in ("\t", "\n", "\r")):
            die("Unsupported character in path: %r" % p)
        lines.append("file\t%s\t%s" % (sha(p), p))
    if cfg != "-":
        if any(c in cfg or c in backup for c in ("\t", "\n", "\r")):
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

def act_uninstall(a):
    from pathlib import Path

    dry, qroot, cfg, record, manifest = a[0] == "1", a[1], a[2], a[3], a[4]
    m = read_manifest(record)
    if m is None:
        print("NOTHING no runtime install recorded for this scope at %s; nothing to remove" % record)
        return
    # Check parents from the root down before deleting any files or walking runtime caches.
    fm = read_manifest(manifest)
    probes = [p for _, p in (fm["files"] if fm else []) if inside(p, qroot)]
    probes += [os.path.join(qroot, d, "x") for d in ("runtime", "agents", os.path.join("runtime", "quintet_rt"),
               os.path.join("runtime", "quintet_rt", "adapters"))]
    runtime_root = Path(qroot)
    for p in probes:
        try:
            parts = Path(p).relative_to(runtime_root).parts
        except ValueError:
            die("Refusing to uninstall: %s does not match the runtime root %s" % (p, qroot), code=1)
        if ".." in parts:
            die("Refusing to uninstall: %s contains a parent traversal" % p, code=1)
        parent = runtime_root
        for part in parts[:-1]:
            parent /= part
            if parent.is_symlink():
                die("Refusing to uninstall: %s is a symlink" % parent, code=1)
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
                    os.replace(backup, p)
                print("RESTORE %s from %s%s" % (p, backup, tag))
            else:
                drop(p)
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
        drop(record)
        print("KEEP %s (runtime still used by %d other install scope(s))" % (qroot, len(others)))
        return
    kept = 0
    for want, p in (fm["files"] if fm else []):
        if not inside(p, qroot):
            print("KEEP %s (outside the runtime root)" % p)
            kept += 1
        elif os.path.islink(p):
            print("KEEP %s (symlink)" % p)
            kept += 1
        elif not os.path.exists(p):
            continue
        elif not os.path.isfile(p) or sha(p) != want:
            print("KEEP %s (modified since install)" % p)
            kept += 1
        else:
            drop(p)
    marker = os.path.join(qroot, ".quintet-runtime-blocked")
    if os.path.isfile(marker) and not os.path.islink(marker):
        drop(marker)
    bundled_dirs = [os.path.join(qroot, rel) for rel in
                    ("skills", "skills/verification", "skills/verification/scripts",
                     "skills/verification/scripts/__pycache__")]
    bundled_safe = not any(os.path.islink(d) for d in bundled_dirs)
    if not dry:
        walk_roots = [os.path.join(qroot, "runtime")]
        if bundled_safe:
            walk_roots.append(os.path.join(qroot, "skills", "verification", "scripts"))
        for walk_root in walk_roots:
            for root, dirs, files in os.walk(walk_root, topdown=False):
                if os.path.basename(root) == "__pycache__" and not os.path.islink(root):
                    for f in files:
                        if f.endswith(".pyc"):
                            fp = os.path.join(root, f)
                            if not os.path.islink(fp):
                                os.remove(fp)
    if kept == 0 and os.path.isfile(manifest) and not os.path.islink(manifest):
        drop(manifest)
    drop(record)
    if not dry:
        cands = [os.path.join(qroot, "runtime", "quintet_rt", "adapters", "__pycache__"),
                 os.path.join(qroot, "runtime", "quintet_rt", "__pycache__"),
                 os.path.join(qroot, "runtime", "quintet_rt", "adapters"),
                 os.path.join(qroot, "runtime", "quintet_rt"), os.path.join(qroot, "runtime"),
                 os.path.join(qroot, "agents")]
        if bundled_safe:
            cands.extend(reversed(bundled_dirs))
        cands.append(qroot)
        for d in cands:
            try:
                os.rmdir(d)
            except OSError:
                pass

def act_doctor(a):
    path, used, status = a[0], [h for h in a[1].split(",") if h], a[2]
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
    except (OSError, ValueError):
        print("RUNTIME BLOCKED: doctor produced no usable report (exit %s)" % status)
        sys.exit(3)
    if not isinstance(r, dict):
        print("RUNTIME BLOCKED: doctor produced no usable report (exit %s)" % status)
        sys.exit(3)
    warnings = r.get("warnings")
    if isinstance(warnings, list):
        for w in warnings:
            print("RUNTIME WARN %s" % w)
    blocked = None
    cfg_section = r.get("config")
    if isinstance(cfg_section, dict) and cfg_section.get("error"):
        blocked = "config error: %s" % cfg_section["error"]
    elif status not in ("0", "3"):
        blocked = "doctor exited %s" % status
    adapters = r.get("adapters")
    if not isinstance(adapters, dict):
        adapters = {}
    for h in used:
        ad = adapters.get(h)
        if not isinstance(ad, dict):
            ad = {}
        if not ad.get("installed"):
            print("RUNTIME WARN adapter %s not installed: %s" % (h, ad.get("reason")))
        elif ad.get("probe_error"):
            print("RUNTIME WARN adapter %s probe failed: %s" % (h, ad["probe_error"]))
        else:
            print("RUNTIME adapter %s installed probe=%s" % (h, json.dumps(ad.get("probe"), sort_keys=True)[:200]))
    matrix = r.get("matrix")
    if isinstance(matrix, list):
        for row in matrix:
            if not isinstance(row, dict):
                continue
            if row.get("route") == "runtime" and row.get("tool_restriction") is not None:
                print("RUNTIME role %s/%s tool=%s fs=%s net=%s" % (
                    row.get("role"), row.get("harness"), row.get("tool_restriction"),
                    row.get("filesystem_restriction"), row.get("network_restriction")))
    if blocked:
        print("RUNTIME BLOCKED: %s" % blocked)
        sys.exit(3)
    print("RUNTIME doctor ok; dispatch_ready=%s" % r.get("dispatch_ready"))


def act_chmod_add(args):
    path, bits = args
    add = int(bits, 8)

    def mode_with_added_bits(st):
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a regular file")
        return stat.S_IMODE(st.st_mode) | add

    def chmod_unreadable():
        if sys.platform == "linux" and hasattr(os, "O_PATH"):
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            try:
                mode = mode_with_added_bits(os.fstat(fd))
                # procfs refers to the inode held open by fd even if path is replaced.
                os.chmod(f"/proc/self/fd/{fd}", mode)
            finally:
                os.close(fd)
        elif os.chmod in os.supports_follow_symlinks:
            os.chmod(path, mode_with_added_bits(os.lstat(path)), follow_symlinks=False)
        else:
            raise NotImplementedError("no safe chmod method for unreadable files on this platform")

    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except PermissionError:
            chmod_unreadable()
        else:
            try:
                os.fchmod(fd, mode_with_added_bits(os.fstat(fd)))
            finally:
                os.close(fd)
    except (OSError, ValueError, NotImplementedError) as e:
        print("Cannot change the mode of %s without following a symlink: %s" % (path, e), file=sys.stderr)
        sys.exit(1)


ACTIONS = {"build": act_build, "cfg-state": act_cfg_state, "manifest": act_manifest,
           "uninstall": act_uninstall, "doctor": act_doctor, "scope-id": act_scope_id, "chmod-add": act_chmod_add}
if len(sys.argv) < 2 or sys.argv[1] not in ACTIONS:
    die("unknown action")
ACTIONS[sys.argv[1]](sys.argv[2:])
