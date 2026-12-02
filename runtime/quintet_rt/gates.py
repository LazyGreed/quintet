"""Mechanical verification gates, check-graph.sh plan/evidence emitter, and verdict parser (Python 3.8+ stdlib)."""
import os
import re
import stat
import subprocess
import tempfile

from . import worktrees

ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_VERDICT_STATUSES = ("PASS", "FAIL", "NOT RUN", "BLOCKED")


def find_script(name, project=None, quintet_root=None):
    """Locate a verification script across source checkout, project, and installed harness skill directories."""
    candidates = []
    for base in (quintet_root, ROOT_DEFAULT):
        if base:
            candidates.append(os.path.join(os.path.realpath(base), "skills", "verification", "scripts", name))
    if project:
        p = os.path.realpath(project)
        candidates.extend([
            os.path.join(p, "skills", "verification", "scripts", name),
            os.path.join(p, ".agents", "skills", "verification", "scripts", name),
            os.path.join(p, ".claude", "skills", "verification", "scripts", name),
            os.path.join(p, ".pi", "agent", "skills", "verification", "scripts", name),
            os.path.join(p, ".pi", "skills", "verification", "scripts", name),
        ])
    home = os.path.expanduser("~")
    codex_home = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
    pi_dir = os.environ.get("PI_CODING_AGENT_DIR") or os.path.join(home, ".pi", "agent")
    candidates.extend([
        os.path.join(home, ".agents", "skills", "verification", "scripts", name),
        os.path.join(home, ".claude", "skills", "verification", "scripts", name),
        os.path.join(codex_home, "skills", "verification", "scripts", name),
        os.path.join(pi_dir, "skills", "verification", "scripts", name),
        os.path.join(home, ".gemini", "config", "plugins", "quintet", "skills", "verification", "scripts", name),
    ])
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise FileNotFoundError("verification script %s not found in %s" % (name, ", ".join(candidates[:4])))


def normalize_pattern(pattern):
    p = pattern
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or "//" in p or "/./" in ("/%s/" % p) or "/../" in ("/%s/" % p):
        raise ValueError("invalid path pattern: %r" % (pattern,))
    if p.endswith("/"):
        p += "**"
    return p


def _compile_tokens(pattern):
    p = normalize_pattern(pattern)
    tokens = []
    i = 0
    n = len(p)
    while i < n:
        if p[i:i + 3] == "**/" and (i == 0 or p[i - 1] == "/"):
            tokens.append(("P", ""))
            i += 3
        elif p[i:i + 2] == "**":
            tokens.append(("G", ""))
            i += 2
        else:
            ch = p[i]
            if ch == "*":
                tokens.append(("S", ""))
            elif ch == "?":
                tokens.append(("Q", ""))
            else:
                tokens.append(("L", ch))
            i += 1
    return tokens


def glob_to_regex(pattern):
    parts = ["^"]
    for kind, ch in _compile_tokens(pattern):
        if kind == "P":
            parts.append("(.*/)?")
        elif kind == "G":
            parts.append(".*")
        elif kind == "S":
            parts.append("[^/]*")
        elif kind == "Q":
            parts.append("[^/]")
        else:
            parts.append(re.escape(ch))
    parts.append("$")
    return re.compile("".join(parts))


def _move_options(tok, pos, prefix):
    if tok is None:
        return []
    kind, _ = tok
    if kind == "P" and prefix == 1:
        return [(("G", ""), pos, 1), (("L", "/"), pos + 1, 0)]
    if kind in ("G", "S") and prefix == 0:
        return [(tok, pos, 0)]
    if kind == "Q" and prefix == 0:
        return [(("S", ""), pos + 1, 0)]
    if kind == "L" and prefix == 0:
        return [(tok, pos + 1, 0)]
    return []


def patterns_overlap(pat_a, pat_b):
    """Exact product-automaton glob overlap check matching check-graph.sh."""
    ta = _compile_tokens(pat_a)
    tb = _compile_tokens(pat_b)
    disjoint = set()

    def _intersects(i, j, pa, pb):
        key = (i, j, pa, pb)
        if key in disjoint:
            return False
        a = ta[i] if i < len(ta) else None
        b = tb[j] if j < len(tb) else None
        if a is None and b is None:
            return True
        if not pa and a is not None:
            if a[0] in ("P", "G", "S") and _intersects(i + 1, j, 0, pb):
                return True
            if a[0] == "P" and _intersects(i, j, 1, pb):
                return True
        if not pb and b is not None:
            if b[0] in ("P", "G", "S") and _intersects(i, j + 1, pa, 0):
                return True
            if b[0] == "P" and _intersects(i, j, pa, 1):
                return True
        for ac, ai, ap in _move_options(a, i, pa):
            for bc, bi, bp in _move_options(b, j, pb):
                if ai == i and bi == j and ap == pa and bp == pb:
                    continue
                if (ac[0] == "G" or bc[0] == "G" or ac == bc
                        or (ac[0] == "S" and bc != ("L", "/"))
                        or (bc[0] == "S" and ac != ("L", "/"))):
                    if _intersects(ai, bi, ap, bp):
                        return True
        disjoint.add(key)
        return False

    return _intersects(0, 0, 0, 0)


def check_read_diff(wt_dir, read_patterns, old_sha, new_sha):
    """Detect whether git diff old_sha..new_sha intersects any of `read_patterns` (check-graph.sh semantics)."""
    if old_sha == new_sha:
        return {"stale": False, "intersecting": [], "changed": []}
    if not read_patterns:
        return {"stale": False, "intersecting": [], "changed": []}
    regexes = [glob_to_regex(p) for p in read_patterns]
    r = subprocess.run(
        ["git", "-C", wt_dir, "diff", "--name-status", "-z", "-M", "-C", "--find-copies-harder",
         "-l0", "--no-relative", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
         "-O/dev/null", "%s..%s" % (old_sha, new_sha), "--"],
        env=worktrees.clean_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if r.returncode != 0:
        raise RuntimeError("check_read_diff git diff failed: %s" % r.stderr.decode("utf-8", "replace").strip())
    tokens = r.stdout.split(b"\0")
    changed = []
    intersecting = []
    idx = 0
    while idx < len(tokens):
        st = tokens[idx].decode("utf-8", "replace")
        idx += 1
        if not st:
            continue
        count = 2 if st[0] in ("R", "C") else 1
        for _ in range(count):
            if idx >= len(tokens):
                break
            path = tokens[idx].decode("utf-8", "replace")
            idx += 1
            if path:
                changed.append(path)
                if any(rx.match(path) for rx in regexes) and path not in intersecting:
                    intersecting.append(path)
    return {"stale": bool(intersecting), "intersecting": intersecting, "changed": changed}


def _run_gate_cmd(argv):
    env = worktrees.clean_git_env({"TMPDIR": tempfile.gettempdir()})
    r = subprocess.run(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, errors="replace")
    return {"ok": r.returncode == 0, "rc": r.returncode, "stdout": r.stdout.strip(), "stderr": r.stderr.strip()}


def run_check_ownership(script, base_sha, owned, repo=None, head=None, worktree=None, require_changes=False):
    argv = ["bash", script, "--base", base_sha]
    if worktree:
        argv += ["--worktree", worktree]
    else:
        if repo:
            argv += ["--repo", repo]
        if head:
            argv += ["--head", head]
    if require_changes:
        argv.append("--require-changes")
    argv.append("--")
    argv.extend(owned)
    return _run_gate_cmd(argv)


def require_clean_checkout(script, info):
    """Check a worktree against its own commit, including committed gitlinks."""
    cwd, head = info["worktree"], info["head"]
    _, entries, _ = worktrees.git(cwd, "ls-tree", "-r", "-z", head, "--", binary=True)
    for entry in entries.split(b"\0"):
        if not entry.startswith(b"160000 commit "):
            continue
        path = os.fsdecode(entry.split(b"\t", 1)[1])
        directory = os.path.join(cwd, path)
        try:
            mode = os.lstat(directory).st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RuntimeError("unreadable submodule path: %s" % path) from exc
        if stat.S_ISDIR(mode) and os.access(directory, os.R_OK | os.X_OK):
            try:
                with os.scandir(directory) as contents:
                    if next(contents, None) is None:
                        continue
            except OSError:
                pass
        raise RuntimeError("populated or unreadable submodule path: %s" % path)
    result = run_check_ownership(script, head, (".",), worktree=cwd)
    if not result["ok"]:
        raise RuntimeError("worktree failed cleanliness check: %s" % (result["stderr"] or result["stdout"]))
    if not info["clean"]:
        raise RuntimeError("worktree is dirty: %s" % cwd)
    _, gitdir, _ = worktrees.git(cwd, "rev-parse", "--absolute-git-dir")
    if any(os.path.lexists(os.path.join(gitdir.strip(), marker)) for marker in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer",
    )):
        raise RuntimeError("worktree has a Git operation in progress: %s" % cwd)


def run_readonly_snapshot(script, wt_dir, snap_path):
    res = _run_gate_cmd(["bash", script, "snapshot", wt_dir])
    if res["ok"]:
        os.makedirs(os.path.dirname(snap_path), exist_ok=True)
        with open(snap_path, "w", encoding="utf-8") as f:
            f.write(res["stdout"] + ("\n" if res["stdout"] else ""))
    return res


def run_readonly_verify(script, snap_path, wt_dir):
    return _run_gate_cmd(["bash", script, "verify", snap_path, wt_dir])


def emit_plan(streams, path):
    """Write a check-graph.sh plan file from stream dicts."""
    blocks = []
    for s in streams:
        lines = ["id: %s" % s["id"]]
        for w in s.get("write") or ():
            lines.append("write: %s" % normalize_pattern(w))
        for r in s.get("read") or ():
            lines.append("read: %s" % normalize_pattern(r))
        for d in s.get("depends") or ():
            lines.append("depends: %s" % d)
        for rd in s.get("read_depends") or ():
            lines.append("read_depends: %s" % rd)
        blocks.append("\n".join(lines))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(blocks) + ("\n" if blocks else ""))


def emit_evidence(streams, integration, path):
    """Write a check-graph.sh evidence file from stream state dicts and optional integration dict."""
    blocks = []
    for s in streams:
        status = s.get("evidence_status")
        if not status:
            continue
        lines = ["id: %s" % s["id"]]
        if s.get("ref"):
            lines.append("ref: %s" % s["ref"])
        if s.get("worktree"):
            lines.append("worktree: %s" % s["worktree"])
        lines.append("status: %s" % status)
        if s.get("verdict_ref"):
            lines.append("verdict_ref: %s" % s["verdict_ref"])
        if s.get("verdict_base"):
            lines.append("verdict_base: %s" % s["verdict_base"])
        for dep_id, dep_ref in sorted((s.get("verified_against") or {}).items()):
            if dep_ref:
                lines.append("verified_against: %s=%s" % (dep_id, dep_ref))
        blocks.append("\n".join(lines))
    if integration and integration.get("status") and integration.get("integration_ref"):
        lines = [
            "status: %s" % integration["status"],
            "integration_ref: %s" % integration["integration_ref"],
            "verdict_base: %s" % integration["verdict_base"],
        ]
        for dep_id, dep_ref in sorted((integration.get("input_refs") or {}).items()):
            if dep_ref:
                lines.append("input_ref: %s=%s" % (dep_id, dep_ref))
        blocks.append("\n".join(lines))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(blocks) + ("\n" if blocks else ""))


def run_check_graph(script, subcmd, plan_path, base_ref, evidence_path, repo,
                    stream_id=None, integration_ref=None, integration_wt=None):
    argv = ["bash", script, subcmd, "--plan", plan_path, "--base-ref", base_ref, "--repo", repo]
    if stream_id:
        argv += ["--stream", stream_id]
    if integration_ref:
        argv += ["--integration-ref", integration_ref]
    if integration_wt:
        argv += ["--integration-worktree", integration_wt]
    argv.append(evidence_path)
    return _run_gate_cmd(argv)


def _parse_kv_line(text, prefix_rx):
    for raw in reversed((text or "").splitlines()):
        line = raw.strip()
        if not prefix_rx.match(line):
            continue
        fields = {}
        for part in line.split(";"):
            part = part.strip()
            if not part:
                continue
            if " " in part:
                k, v = part.split(None, 1)
                k = k.upper()
                if k in fields:
                    return None
                fields[k] = v.strip()
        return fields
    return None


def _parse_input_map(raw):
    if not raw or raw.lower() == "none":
        return {}
    out = {}
    for item in raw.split(","):
        item = item.strip()
        if not item or "=" not in item:
            return None
        k, v = item.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k or k in out or not all(worktrees.parse_branch_ref(v)):
            return None
        out[k] = v
    return out


def parse_stream_verdict(text, expected_stream=None):
    """Parse Vera's structured STREAM verdict line strictly. Returns dict or None if missing/malformed."""
    fields = _parse_kv_line(text, re.compile(r"^STREAM\s+\S+\s*;", re.I))
    if not fields:
        return None
    sid = fields.get("STREAM")
    verdict = fields.get("VERDICT")
    ref = fields.get("REF")
    base = fields.get("BASE")
    va_raw = fields.get("VERIFIED_AGAINST")
    if not va_raw or (expected_stream and sid != expected_stream):
        return None
    if verdict not in _VERDICT_STATUSES:
        return None
    b, sha = worktrees.parse_branch_ref(ref)
    if not b or not sha:
        return None
    if not base or not re.fullmatch(r"[0-9a-fA-F]{7,64}", base):
        return None
    va = _parse_input_map(va_raw)
    if va is None:
        return None
    return {
        "stream": sid,
        "status": verdict,
        "verdict_ref": ref,
        "verdict_base": base,
        "verified_against": va,
    }


def parse_join_verdict(text):
    """Parse structured JOIN verdict line strictly. Returns dict or None if missing/malformed."""
    fields = _parse_kv_line(text, re.compile(r"^JOIN\s*;", re.I))
    if not fields:
        return None
    verdict = fields.get("VERDICT")
    iref = fields.get("INTEGRATION_REF")
    base = fields.get("BASE")
    ir_raw = fields.get("INPUT_REFS")
    if not ir_raw or verdict not in _VERDICT_STATUSES:
        return None
    b, sha = worktrees.parse_branch_ref(iref)
    if not b or not sha:
        return None
    if not base or not re.fullmatch(r"[0-9a-fA-F]{7,64}", base):
        return None
    inputs = _parse_input_map(ir_raw)
    if inputs is None:
        return None
    return {
        "status": verdict,
        "integration_ref": iref,
        "verdict_base": base,
        "input_refs": inputs,
    }
