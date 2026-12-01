#!/usr/bin/env python3
"""Consolidated v2 gate and auto-harvesting helper (Python >= 3.8 stdlib).

Subcommands:
  preflight       Check clean isolated worktrees and screen for write overlap. Optionally emit a plan.
  verify-stream   Run check-ownership.sh (and optional check-readonly.sh / check-graph.sh invalidate)
                  and harvest REF, worktree, BASE, and pre-filled Vera input bindings.
  record-verdict  Parse Vera's bound verdict line and atomically update a v2 evidence file.
"""

import argparse
import fnmatch
import json
import os
from pathlib import Path
import re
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
    r"REF ([^@;\s]+@[0-9a-fA-F]{7,64}); BASE ([0-9a-fA-F]{7,64}); "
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


def _run(cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, env=_clean_git_env(), capture_output=True, text=True)


def _git(repo, *args):
    p = _run(["git", "-C", str(repo), *args])
    if p.returncode != 0:
        raise GateError(f"git {' '.join(args)} in {repo} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def _resolve_base(repo, base_arg):
    if "@" in base_arg:
        branch, sha = base_arg.rsplit("@", 1)
        if not SHA_RE.fullmatch(sha):
            raise GateError(f"invalid base ref SHA in {base_arg!r}", code=2)
        resolved = _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}")
        return resolved, f"{branch}@{resolved}"
    resolved = _git(repo, "rev-parse", "--verify", f"{base_arg}^{{commit}}")
    return resolved, None


def _is_ancestor(repo, anc, desc):
    p = _run(["git", "-C", str(repo), "merge-base", "--is-ancestor", anc, desc])
    return p.returncode == 0


def _check_clean_worktree(worktree):
    wt = Path(worktree)
    if not wt.is_dir():
        raise GateError(f"worktree does not exist: {worktree}")
    real = os.path.realpath(wt)
    top = os.path.realpath(_git(real, "rev-parse", "--show-toplevel"))
    if top != real:
        raise GateError(f"worktree {worktree} is not a git worktree root (toplevel is {top})")
    status = _git(real, "status", "--porcelain=v1", "--untracked-files=all")
    if status:
        raise GateError(f"worktree {real} is not clean:\n{status}")
    br = _run(["git", "-C", real, "symbolic-ref", "--short", "HEAD"])
    if br.returncode != 0 or not br.stdout.strip():
        raise GateError(f"worktree {real} is detached; v2 requires a branch")
    head = _git(real, "rev-parse", "--verify", "HEAD")
    common = os.path.realpath(os.path.join(real, _git(real, "rev-parse", "--git-common-dir")))
    return {"worktree": real, "branch": br.stdout.strip(), "head": head, "common_dir": common}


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


def _parse_kv_records(path):
    p = Path(path)
    if not p.is_file():
        return []
    blocks = []
    cur = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            if cur:
                blocks.append(cur)
                cur = []
        else:
            if ":" not in line:
                raise GateError(f"malformed record line in {path}: {line!r}", code=2)
            k, v = line.split(":", 1)
            cur.append((k.strip(), v.strip()))
    if cur:
        blocks.append(cur)
    return blocks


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


def cmd_verify_stream(args):
    info = _check_clean_worktree(args.worktree)
    wt = info["worktree"]
    base_sha, base_ref = _resolve_base(wt, args.base)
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

    invalidate_out = None
    if args.invalidate:
        if not (args.plan and args.evidence):
            raise GateError("--invalidate requires --plan and --evidence", code=2)
        bref = base_ref
        if not bref:
            raise GateError("--invalidate requires --base BRANCH@SHA", code=2)
        inv = _run([
            "bash", str(GRAPH_CHECKER), "invalidate", "--plan", str(args.plan),
            "--base-ref", bref, "--stream", args.stream, str(args.evidence),
        ])
        if inv.returncode != 0:
            raise GateError(f"graph invalidate failed:\n{inv.stderr or inv.stdout}")
        invalidate_out = inv.stdout.strip()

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
    return {
        "ok": True,
        "id": args.stream,
        "ref": ref,
        "worktree": wt,
        "base": base_sha,
        "commits": [c for c, _ in commits],
        "diff_stat": diff_stat,
        "ownership": own.stdout.strip(),
        "readonly": readonly_out,
        "invalidate": invalidate_out,
        "vera_bindings": vera_bindings,
    }


def cmd_record_verdict(args):
    if args.verdict_file is not None:
        text = sys.stdin.read() if args.verdict_file == "-" else Path(args.verdict_file).read_text(encoding="utf-8")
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
    matches = [m for m in STREAM_VERDICT_RE.findall(text) if m[0] == args.stream]
    if len(matches) != 1:
        raise GateError(f"expected exactly one STREAM {args.stream} verdict line, found {len(matches)}", code=2)
    sid, status, vref, base, va_raw = matches[0]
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

    vs = sub.add_parser("verify-stream", help="run ownership/readonly/invalidate gates and harvest Vera bindings")
    vs.add_argument("--stream", required=True)
    vs.add_argument("--worktree", required=True)
    vs.add_argument("--base", required=True, help="target base SHA or branch@sha")
    vs.add_argument("--write", action="append", default=[], help="owned glob pattern (repeatable)")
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
