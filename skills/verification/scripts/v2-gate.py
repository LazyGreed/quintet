#!/usr/bin/env python3
"""Consolidated v2 gate and auto-harvesting helper (Python >= 3.8 stdlib).

Subcommands:
  preflight       Check clean isolated worktrees and screen for write overlap. Optionally emit a plan.
  verify-stream   Check a committed stream and emit Vera's review bindings.
                  With --landing, recheck those bindings against Vera's PASS and current Git state.
  record-verdict  Parse Vera's bound verdict line and atomically update a v2 evidence file.
"""

import argparse
import fnmatch
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

SCRIPTS_DIR = Path(__file__).resolve().parent
OWNERSHIP_CHECKER = SCRIPTS_DIR / "check-ownership.sh"
READONLY_CHECKER = SCRIPTS_DIR / "check-readonly.sh"
GRAPH_CHECKER = SCRIPTS_DIR / "check-graph.sh"

SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
STREAM_VERDICT_RE = re.compile(
    r"^\s*(?:[-*] )?`?STREAM ([\w-]+); VERDICT (PASS|FAIL|NOT RUN|BLOCKED); "
    r"REF ([^;\s]+@[0-9a-fA-F]{7,64}); BASE ([0-9a-fA-F]{7,64}); "
    r"VERIFIED_AGAINST ([^;\n`]+)(?:;|`?$)",
    re.MULTILINE,
)
JOIN_VERDICT_RE = re.compile(
    r"^\s*(?:[-*] )?`?JOIN; VERDICT (PASS|FAIL|NOT RUN|BLOCKED); "
    r"INTEGRATION_REF ([^@;\s]+@[0-9a-fA-F]{7,64}); BASE ([0-9a-fA-F]{7,64}); "
    r"INPUT_REFS ([^;\n`]+)(?:;|`?$)",
    re.MULTILINE,
)


class GateError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def _clean_git_env():
    drop = {
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
        "GIT_REPLACE_REF_BASE", "GIT_CONFIG", "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
        "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_EXTERNAL_DIFF",
    }
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_ADVICE="0")
    return env


def _run(cmd, cwd=None, *, text=True):
    return subprocess.run(cmd, cwd=cwd, env=_clean_git_env(), capture_output=True, text=text,
                          errors="surrogateescape" if text else None)


def _git(repo, *args):
    p = _run(["git", "-C", str(repo), *args])
    if p.returncode != 0:
        raise GateError(f"git {' '.join(args)} in {repo} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def _resolve_sha(repo, sha):
    sha = sha.lower()
    resolved = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{sha}^{{commit}}")
    if not resolved.startswith(sha):
        raise GateError(f"{sha} does not resolve to its commit")
    return resolved


def _parse_bound_ref(repo, ref):
    branch, sep, sha = ref.rpartition("@")
    if not sep or not SHA_RE.fullmatch(sha):
        raise GateError(f"invalid branch@SHA: {ref!r}", code=2)
    check_branch = _run(["git", "check-ref-format", f"refs/heads/{branch}"], cwd=repo)
    if check_branch.returncode:
        raise GateError(f"invalid branch in ref: {ref!r}", code=2)
    return branch, _resolve_sha(repo, sha)


def _check_target_tip(repo, branch, sha):
    tip = _git(repo, "show-ref", "--verify", "--hash", f"refs/heads/{branch}")
    if sha != tip:
        raise GateError(f"base ref stale: expected {branch}@{sha} got {branch}@{tip}")


def _resolve_base(repo, base_arg):
    if "@" not in base_arg:
        return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{base_arg}^{{commit}}"), None
    branch, sha = _parse_bound_ref(repo, base_arg)
    _check_target_tip(repo, branch, sha)
    return sha, f"{branch}@{sha}"


def _is_ancestor(repo, anc, desc):
    p = _run(["git", "-C", str(repo), "merge-base", "--is-ancestor", anc, desc])
    return p.returncode == 0


def _worktree_ref(worktree):
    br = _run(["git", "-C", worktree, "symbolic-ref", "HEAD"])
    branch_ref = br.stdout.strip()
    if br.returncode != 0 or not branch_ref.startswith("refs/heads/"):
        raise GateError(f"worktree {worktree} has no local branch")
    return branch_ref[len("refs/heads/"):], _git(worktree, "rev-parse", "--verify", "HEAD")


def _check_head_gitlinks(worktree, head):
    tree = _run(["git", "-C", worktree, "ls-tree", "-r", "-z", head, "--"], text=False)
    if tree.returncode or tree.stderr:
        raise GateError(f"worktree {worktree} committed tree unreadable:\n{os.fsdecode(tree.stderr)}")
    # A staged gitlink deletion can hide a populated directory from an index scan.
    for entry in tree.stdout.split(b"\0"):
        if not entry.startswith(b"160000 commit "):
            continue
        path = Path(worktree) / os.fsdecode(entry.split(b"\t", 1)[1])
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            raise GateError(f"unreadable submodule path: {path}") from error
        try:
            if stat.S_ISDIR(mode) and os.access(path, os.R_OK | os.X_OK):
                with os.scandir(path) as entries:
                    if next(entries, None) is None:
                        continue
        except OSError as error:
            raise GateError(f"unreadable submodule path: {path}") from error
        raise GateError(f"populated or unreadable submodule path is unsupported: {path}")


def _check_clean_worktree(worktree):
    wt = Path(worktree)
    if not wt.is_dir():
        raise GateError(f"worktree does not exist: {worktree}")
    real = os.path.realpath(wt)
    top = os.path.realpath(_git(real, "rev-parse", "--show-toplevel"))
    if top != real:
        raise GateError(f"worktree {worktree} is not a git worktree root (toplevel is {top})")
    branch, head = _worktree_ref(real)
    _check_head_gitlinks(real, head)
    # A literal dot cannot match a repository-relative path. Use the ownership
    # scanner to reject every change and incomplete worktree scans.
    scan = _run(["bash", str(OWNERSHIP_CHECKER), "--base", head, "--worktree", real, "--", "."])
    if scan.returncode != 0:
        raise GateError(f"worktree {real} is not clean:\n{scan.stderr or scan.stdout}")
    status = _git(real, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "status",
                  "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")
    if status:
        raise GateError(f"worktree {real} is not clean:\n{status}")
    common = os.path.realpath(os.path.join(real, _git(real, "rev-parse", "--git-common-dir")))
    return {"worktree": real, "branch": branch, "head": head, "common_dir": common}


def _comps(pattern):
    p = pattern.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    if p.endswith("/") and p != "/":
        p += "**"
    return [c for c in p.split("/") if c not in ("", ".")]


def _comp_overlap(x, y):
    gx, gy = any(c in x for c in "*?["), any(c in y for c in "*?[")
    if not gx and not gy:
        return x == y
    if gx and not gy:
        return fnmatch.fnmatchcase(y, x)
    if gy and not gx:
        return fnmatch.fnmatchcase(x, y)
    return True


def globs_overlap(a, b):
    ca, cb = _comps(a), _comps(b)
    if not ca or not cb:
        return True
    memo = {}

    def match(i, j):
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(ca) and j == len(cb):
            ans = True
        elif i < len(ca) and ca[i] == "**":
            ans = match(i + 1, j) or (j < len(cb) and match(i, j + 1))
        elif j < len(cb) and cb[j] == "**":
            ans = match(i, j + 1) or (i < len(ca) and match(i + 1, j))
        elif i < len(ca) and j < len(cb) and _comp_overlap(ca[i], cb[j]):
            ans = match(i + 1, j + 1)
        else:
            ans = False
        memo[key] = ans
        return ans

    return match(0, 0)


def _split_csv(text):
    return [item.strip() for item in text.split(",") if item.strip()]


def _parse_brief(path):
    text = Path(path).read_text(encoding="utf-8")
    stream_id, checkout, writes, reads, deps, rdeps = None, None, [], [], [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("WORKFLOW:"):
            # Allow one-line header: WORKFLOW: v2  STREAM foo  CHECKOUT /path (branch)
            m_id = re.search(r"\bSTREAM[: ]\s*([^\s;]+)", line)
            m_co = re.search(r"\bCHECKOUT[: ]\s*(.+)$", line)
            if m_id:
                stream_id = m_id.group(1).strip()
            if m_co:
                checkout = re.sub(r"\s*\([^)]*\)\s*$", "", m_co.group(1)).strip()
        elif line.startswith("STREAM:"):
            stream_id = line.split(":", 1)[1].strip()
        elif line.startswith("CHECKOUT:"):
            co = line.split(":", 1)[1].strip()
            checkout = re.sub(r"\s*\([^)]*\)\s*$", "", co).strip()
        elif line.startswith("WRITE OWNERSHIP:"):
            writes.extend(_split_csv(line.split(":", 1)[1]))
        elif line.startswith("READS:"):
            val = line.split(":", 1)[1].strip()
            if val.lower() not in ("none", "-"):
                reads.extend(_split_csv(val))
        elif line.startswith("DEPENDENCIES:"):
            val = line.split(":", 1)[1].strip()
            if val.lower() not in ("none", "-"):
                deps.extend(_split_csv(val))
        elif line.startswith("READ_DEPENDENCIES:"):
            val = line.split(":", 1)[1].strip()
            if val.lower() not in ("none", "-"):
                rdeps.extend(_split_csv(val))
    if not stream_id or not checkout:
        raise GateError(f"brief {path} must define STREAM and CHECKOUT", code=2)
    return {"id": stream_id, "worktree": checkout, "write": writes, "read": reads,
            "depends": deps, "read_depends": rdeps}


def _parse_stream_spec(raw):
    raw = raw.strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except ValueError as e:
            raise GateError(f"invalid JSON stream spec: {e}", code=2)
        if not isinstance(obj, dict) or not obj.get("id") or not obj.get("worktree"):
            raise GateError("JSON stream spec requires 'id' and 'worktree'", code=2)
        return {
            "id": str(obj["id"]).strip(),
            "worktree": str(obj["worktree"]).strip(),
            "write": list(obj.get("write") or ()),
            "read": list(obj.get("read") or ()),
            "depends": list(obj.get("depends") or ()),
            "read_depends": list(obj.get("read_depends") or ()),
        }
    parts = raw.split(":", 2)
    if len(parts) != 3 or not parts[0].strip() or not parts[1].strip():
        raise GateError(f"invalid --stream spec {raw!r}; expected ID:WORKTREE:WRITE1,WRITE2 or JSON", code=2)
    return {
        "id": parts[0].strip(),
        "worktree": parts[1].strip(),
        "write": _split_csv(parts[2]),
        "read": [],
        "depends": [],
        "read_depends": [],
    }


def _atomic_write(path, content):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse_kv_lines(lines, path, whitespace=None):
    blocks = []
    cur = []
    for line in lines:
        if not line.strip(whitespace):
            if cur:
                blocks.append(cur)
                cur = []
        else:
            if ":" not in line:
                raise GateError(f"malformed record line in {path}: {line!r}", code=2)
            k, v = line.split(":", 1)
            cur.append((k.strip(whitespace), v.strip(whitespace)))
    if cur:
        blocks.append(cur)
    return blocks


def _parse_kv_records(path):
    p = Path(path)
    if not p.is_file():
        return []
    return _parse_kv_lines(p.read_text(encoding="utf-8").splitlines(), path)


def _format_kv_records(blocks):
    return "\n\n".join("\n".join(f"{k}: {v}" for k, v in blk) for blk in blocks) + ("\n" if blocks else "")


def cmd_preflight(args):
    specs = [_parse_stream_spec(s) for s in (args.stream or [])]
    specs.extend(_parse_brief(b) for b in (args.brief or []))
    if not specs:
        raise GateError("preflight requires at least one --stream or --brief", code=2)
    seen_ids, seen_wts, seen_branches, commons = set(), set(), set(), set()
    checked = []
    base_sha = None
    for sp in specs:
        sid = sp["id"]
        if sid in seen_ids:
            raise GateError(f"duplicate stream id: {sid}")
        seen_ids.add(sid)
        if not sp["write"] or not all(_comps(g) for g in sp["write"]):
            raise GateError(f"stream {sid} must declare non-empty write ownership globs")
        info = _check_clean_worktree(sp["worktree"])
        if info["worktree"] in seen_wts:
            raise GateError(f"streams share worktree {info['worktree']}")
        seen_wts.add(info["worktree"])
        if info["branch"] in seen_branches:
            raise GateError(f"streams share branch {info['branch']}")
        seen_branches.add(info["branch"])
        commons.add(info["common_dir"])
        if len(commons) > 1:
            raise GateError(f"streams span multiple git repositories: {sorted(commons)}")
        if args.base:
            bsha, _ = _resolve_base(info["worktree"], args.base)
            if base_sha is not None and bsha != base_sha:
                raise GateError(f"inconsistent base resolution across worktrees: {base_sha} vs {bsha}")
            base_sha = bsha
            if not _is_ancestor(info["worktree"], base_sha, info["head"]):
                raise GateError(f"stream {sid} HEAD {info['head']} does not descend from BASE {base_sha}")
        checked.append({**sp, **info, "ref": f"{info['branch']}@{info['head']}"})

    for i in range(len(checked)):
        for j in range(i + 1, len(checked)):
            a, b = checked[i], checked[j]
            for ga in a["write"]:
                for gb in b["write"]:
                    if globs_overlap(ga, gb):
                        raise GateError(
                            f"write overlap between {a['id']} ({ga!r}) and {b['id']} ({gb!r})"
                        )

    if args.plan:
        blocks = []
        for c in checked:
            blk = [("id", c["id"])]
            for w in c["write"]:
                blk.append(("write", w))
            for r in c["read"]:
                blk.append(("read", r))
            for d in c["depends"]:
                blk.append(("depends", d))
            for rd in c["read_depends"]:
                blk.append(("read_depends", rd))
            blocks.append(blk)
        _atomic_write(args.plan, _format_kv_records(blocks))

    return {
        "ok": True,
        "base": base_sha,
        "common_dir": next(iter(commons)),
        "streams": checked,
        "plan": str(args.plan) if args.plan else None,
    }


def _writes_from_plan(plan_path, stream_id):
    for blk in _parse_kv_records(plan_path):
        vals = [v for k, v in blk if k == "id"]
        if vals == [stream_id]:
            return [v for k, v in blk if k == "write"]
    raise GateError(f"stream {stream_id!r} not found in plan {plan_path}", code=2)


def _read_verdict_file(path):
    try:
        return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise GateError(f"cannot read verdict file {path!r}: {error}", code=2) from error


def _stream_verdict(text, sid):
    matches = [m for m in STREAM_VERDICT_RE.findall(text) if m[0] == sid]
    if len(matches) != 1:
        raise GateError(f"expected exactly one STREAM {sid} verdict line, found {len(matches)}", code=2)
    return matches[0]


def _check_landing_verdict(args, wt, observed, base_sha):
    _, status, vref, base, upstreams = _stream_verdict(_read_verdict_file(args.verdict_file), args.stream)
    if status != "PASS":
        raise GateError(f"stream {args.stream} verdict is {status}; landing requires PASS")
    if _parse_bound_ref(wt, vref) != observed:
        raise GateError(f"stream {args.stream} verdict REF mismatch: expected {args.expected_ref} got {vref}")
    if _resolve_sha(wt, base) != base_sha:
        raise GateError(f"stream {args.stream} verdict BASE mismatch: expected {base_sha} got {base}")
    if upstreams.strip().lower() != "none":
        raise GateError(f"stream {args.stream} landing requires VERIFIED_AGAINST none")


def _invalidate_stream(args, info, base_ref):
    if not (args.plan and args.evidence):
        raise GateError("--invalidate requires --plan and --evidence", code=2)
    if not base_ref:
        raise GateError("--invalidate requires --base BRANCH@SHA", code=2)

    sid = args.stream
    wt = info["worktree"]
    observed = (info["branch"], info["head"])
    try:
        if not args.evidence.is_file():
            raise GateError(f"cannot read evidence file: {args.evidence}", code=2)
        if args.plan.samefile(args.evidence):
            raise GateError("plan and evidence must be separate files", code=2)
        source = os.fsdecode(args.evidence.read_bytes())
        if "\0" in source:
            raise GateError(f"NUL byte in evidence file: {args.evidence}", code=2)
        # Match the graph checker's LF-delimited records and C-locale whitespace.
        blocks = _parse_kv_lines(source.split("\n"), args.evidence, " \t\n\r\v\f")
        matches = [block for block in blocks if ("id", sid) in block]
        if len(matches) != 1:
            raise GateError(f"expected exactly one evidence record for stream {sid}, found {len(matches)}", code=2)
        record = matches[0]
        bindings = {}
        for key in ("id", "worktree", "ref"):
            values = [value for field, value in record if field == key]
            if len(values) != 1 or not values[0]:
                raise GateError(f"stream {sid} evidence requires exactly one {key} field", code=2)
            bindings[key] = values[0]
        if os.path.realpath(bindings["worktree"]) != wt:
            raise GateError(f"stream {sid} evidence worktree mismatch: expected {wt} got {bindings['worktree']}")
        if _parse_bound_ref(wt, bindings["ref"]) != observed:
            raise GateError(f"stream {sid} evidence REF mismatch: expected {'@'.join(observed)} got {bindings['ref']}")

        with tempfile.TemporaryDirectory(prefix="quintet-v2-evidence.") as scratch:
            # Keep the graph tied to the checked directory if the caller's alias changes.
            checkout = Path(scratch) / "worktree"
            checkout.symlink_to(wt, target_is_directory=True)
            frozen = {"worktree": str(checkout), "ref": "@".join(observed)}
            record[:] = [(key, frozen.get(key, value)) for key, value in record]
            snapshot = Path(scratch) / "evidence"
            snapshot.write_bytes(os.fsencode(_format_kv_records(blocks)))
            inv = _run([
                "bash", str(GRAPH_CHECKER), "invalidate", "--plan", str(args.plan),
                "--base-ref", base_ref, "--stream", sid, str(snapshot),
            ])
    except OSError as error:
        raise GateError(f"cannot snapshot evidence file {args.evidence}: {error}", code=2) from error
    if inv.returncode != 0:
        raise GateError(f"graph invalidate failed:\n{inv.stderr or inv.stdout}")
    return inv.stdout.strip()


def cmd_verify_stream(args):
    if args.landing and not (args.expected_ref and args.verdict_file):
        raise GateError("--landing requires --base TARGET@SHA, --expected-ref and --verdict-file", code=2)
    if args.verdict_file is not None and not args.landing:
        raise GateError("--verdict-file requires --landing", code=2)
    if args.expected_ref is not None:
        if "@" not in args.base:
            raise GateError("--expected-ref requires --base TARGET@SHA", code=2)
        if args.plan or args.evidence or args.invalidate or args.upstream or args.allow_empty:
            raise GateError("--expected-ref is for a single, nonempty stream with no graph inputs", code=2)

    info = _check_clean_worktree(args.worktree)
    wt = info["worktree"]
    base_sha, base_ref = _resolve_base(wt, args.base)
    if args.expected_ref is not None:
        observed = _parse_bound_ref(wt, args.expected_ref)
        if observed != (info["branch"], info["head"]):
            raise GateError(f"stream {args.stream} worktree REF mismatch: expected {args.expected_ref} "
                            f"got {info['branch']}@{info['head']}")
        if args.landing:
            _check_landing_verdict(args, wt, observed, base_sha)
    if not _is_ancestor(wt, base_sha, info["head"]):
        raise GateError(f"stream {args.stream} HEAD {info['head']} does not descend from BASE {base_sha}")
    writes = list(args.write or ())
    if not writes and args.plan:
        writes = _writes_from_plan(args.plan, args.stream)
    if not writes:
        raise GateError("verify-stream requires --write or --plan with write patterns", code=2)

    # Check linear history and per-commit ownership just like check-graph.sh.
    hist_raw = _git(wt, "rev-list", "--parents", "--topo-order", f"{base_sha}..{info['head']}", "--")
    commits = []
    cur = info["head"]
    for row in hist_raw.splitlines() if hist_raw else ():
        parts = row.split()
        if len(parts) != 2 or parts[0] != cur:
            raise GateError(f"stream {args.stream} requires linear commits above BASE without merges")
        commits.append((parts[0], parts[1]))
        cur = parts[1]
    if cur != base_sha:
        raise GateError(f"stream {args.stream} history does not reach BASE {base_sha}")

    own_cmd = ["bash", str(OWNERSHIP_CHECKER), "--repo", wt, "--base", base_sha, "--head", info["head"]]
    if not args.allow_empty:
        own_cmd.append("--require-changes")
    own_cmd += ["--", *writes]
    own = _run(own_cmd)
    if own.returncode != 0:
        raise GateError(f"ownership check failed for {args.stream}:\n{own.stderr or own.stdout}")
    for commit, parent in commits:
        if parent != base_sha or commit != info["head"]:
            sub = _run(["bash", str(OWNERSHIP_CHECKER), "--repo", wt, "--base", parent, "--head", commit, "--", *writes])
            if sub.returncode != 0:
                raise GateError(f"ownership check failed at commit {commit}:\n{sub.stderr or sub.stdout}")

    readonly_out = None
    if args.readonly_snapshot or args.readonly_repo:
        if not (args.readonly_snapshot and args.readonly_repo):
            raise GateError("--readonly-snapshot and --readonly-repo must be given together", code=2)
        ro = _run(["bash", str(READONLY_CHECKER), "verify", str(args.readonly_snapshot), str(args.readonly_repo)])
        if ro.returncode != 0:
            raise GateError(f"readonly check failed:\n{ro.stderr or ro.stdout}")
        readonly_out = ro.stdout.strip()

    invalidate_out = _invalidate_stream(args, info, base_ref) if args.invalidate else None

    ref = f"{info['branch']}@{info['head']}"
    diff_stat = _git(wt, "diff", "--stat", f"{base_sha}..{info['head']}")
    va = ", ".join(args.upstream) if args.upstream else "none"
    vera_bindings = "\n".join([
        f"WORKFLOW: v2  STREAM {args.stream}  CHECKOUT {wt} ({info['branch']})",
        f"REF: {ref}",
        f"BASE: {base_sha}",
        f"VERIFIED_AGAINST: {va}",
        f"WRITE OWNERSHIP: {', '.join(writes)}",
        f"OWNERSHIP: {own.stdout.strip().splitlines()[0] if own.stdout.strip() else 'OWNERSHIP PASS'}",
    ])
    if base_ref is not None:
        branch, head = _worktree_ref(wt)
        if (branch, head) != (info["branch"], info["head"]):
            raise GateError(f"stream {args.stream} worktree REF changed during checks: expected {ref} got {branch}@{head}")
        _check_target_tip(wt, base_ref.rpartition("@")[0], base_sha)
    return {
        "ok": True,
        "id": args.stream,
        "ref": ref,
        "worktree": wt,
        "base": base_sha,
        "base_ref": base_ref,
        "landing": args.landing,
        "commits": [c for c, _ in commits],
        "diff_stat": diff_stat,
        "ownership": own.stdout.strip(),
        "readonly": readonly_out,
        "invalidate": invalidate_out,
        "vera_bindings": vera_bindings,
    }


def cmd_record_verdict(args):
    if args.verdict_file is not None:
        text = _read_verdict_file(args.verdict_file)
    elif args.verdict_text is not None:
        text = args.verdict_text
    else:
        raise GateError("record-verdict requires --verdict-file or --verdict-text", code=2)

    blocks = _parse_kv_records(args.evidence)
    if args.combined:
        matches = JOIN_VERDICT_RE.findall(text)
        if len(matches) != 1:
            raise GateError(f"expected exactly one JOIN verdict line, found {len(matches)}", code=2)
        status, iref, base, raw_inputs = matches[0]
        inputs = _split_csv(raw_inputs)
        if not inputs or any("=" not in x or "@" not in x for x in inputs):
            raise GateError(f"malformed INPUT_REFS in JOIN verdict: {raw_inputs!r}", code=2)
        rec = [("status", status), ("integration_ref", iref), ("verdict_base", base)]
        rec.extend(("input_ref", item) for item in inputs)
        out_blocks = [b for b in blocks if not any(k == "integration_ref" for k, _ in b)]
        out_blocks.append(rec)
        _atomic_write(args.evidence, _format_kv_records(out_blocks))
        return {"ok": True, "combined": True, "status": status, "integration_ref": iref, "verdict_base": base,
                "input_refs": inputs}

    if not args.stream:
        raise GateError("record-verdict requires --stream unless --combined is set", code=2)
    sid, status, vref, base, va_raw = _stream_verdict(text, args.stream)
    existing = next((b for b in blocks if any(k == "id" and v == sid for k, v in b)), [])
    wt = args.worktree or next((v for k, v in existing if k == "worktree"), None)
    if not wt:
        raise GateError(f"stream {sid} has no --worktree and no prior worktree in {args.evidence}", code=2)
    ref = args.ref or next((v for k, v in existing if k == "ref"), None)
    if not ref:
        raise GateError(f"stream {sid} has no --ref and no prior ref in {args.evidence}", code=2)
    rec = [
        ("id", sid),
        ("ref", ref),
        ("worktree", wt),
        ("status", status),
        ("verdict_ref", vref),
        ("verdict_base", base),
    ]
    if va_raw.strip().lower() != "none":
        va_items = _split_csv(va_raw)
        if not va_items or any("=" not in x or "@" not in x for x in va_items):
            raise GateError(f"malformed VERIFIED_AGAINST in verdict: {va_raw!r}", code=2)
        rec.extend(("verified_against", item) for item in va_items)

    out_blocks = []
    replaced = False
    for b in blocks:
        if any(k == "id" and v == sid for k, v in b):
            out_blocks.append(rec)
            replaced = True
        else:
            out_blocks.append(b)
    if not replaced:
        out_blocks.append(rec)
    _atomic_write(args.evidence, _format_kv_records(out_blocks))
    return {"ok": True, "id": sid, "status": status, "ref": ref, "verdict_ref": vref, "verdict_base": base,
            "worktree": wt}


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = p.add_subparsers(dest="command", required=True)

    pf = sub.add_parser(
        "preflight",
        help="check clean isolated worktrees and screen for write overlap",
        description="For independent streams, emit the plan with --plan and require a whole-plan "
                    "check-graph.sh ready pass before dispatch.",
    )
    pf.add_argument("--base", help="target base ref or SHA")
    pf.add_argument("--stream", action="append", help="ID:WORKTREE:WRITE1,WRITE2 or JSON object")
    pf.add_argument("--brief", action="append", help="worker brief file containing STREAM/CHECKOUT/WRITE OWNERSHIP")
    pf.add_argument("--plan", type=Path, help="optional output path for a check-graph.sh plan file")

    vs = sub.add_parser("verify-stream", help="check a stream before review or revalidate it with --landing")
    vs.add_argument("--stream", required=True)
    vs.add_argument("--worktree", required=True)
    vs.add_argument("--base", required=True, help="current local target branch@SHA (bare SHA for inspection)")
    vs.add_argument("--write", action="append", default=[], help="owned glob pattern (repeatable)")
    vs.add_argument("--landing", action="store_true", help="require a bound Vera PASS before single-stream landing")
    vs.add_argument("--expected-ref", help="recheck the stream branch@SHA recorded by the first check (required with --landing)")
    vs.add_argument("--verdict-file", help="Vera's verdict file or - for stdin (required with --landing)")
    vs.add_argument("--plan", type=Path)
    vs.add_argument("--evidence", type=Path)
    vs.add_argument("--invalidate", action="store_true", help="also run check-graph.sh invalidate")
    vs.add_argument("--readonly-snapshot", type=Path)
    vs.add_argument("--readonly-repo", type=Path)
    vs.add_argument("--upstream", action="append", default=[], help="ID=BRANCH@SHA for Vera VERIFIED_AGAINST")
    vs.add_argument("--allow-empty", action="store_true")

    rv = sub.add_parser("record-verdict", help="parse Vera's bound verdict and update evidence atomically")
    rv.add_argument("--evidence", required=True, type=Path)
    rv.add_argument("--stream")
    rv.add_argument("--combined", action="store_true")
    rv.add_argument("--verdict-file")
    rv.add_argument("--verdict-text")
    rv.add_argument("--worktree")
    rv.add_argument("--ref", help="observed stream BRANCH@SHA, required unless already recorded in evidence")
    return p


def main():
    args = build_parser().parse_args()
    handlers = {
        "preflight": cmd_preflight,
        "verify-stream": cmd_verify_stream,
        "record-verdict": cmd_record_verdict,
    }
    try:
        res = handlers[args.command](args)
    except GateError as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return e.code
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
