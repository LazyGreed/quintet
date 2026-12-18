#!/usr/bin/env python3
"""Consolidated v2 gate and auto-harvesting helper (Python >= 3.8 stdlib).

Subcommands:
  preflight       Check clean isolated worktrees and screen for write overlap. Optionally emit a plan.
  verify-stream   Check a committed stream and emit Vera's review bindings.
                  With --landing, recheck those bindings against Vera's PASS and current Git state.
  record-verdict  Parse Vera's bound verdict line and atomically update a v2 evidence file.
  join-federated  Verify multi-repo JOIN verdicts/contracts and land target branches in topological order.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _quintet_common import (  # noqa: E402
    atomic_write_text as _atomic_write,
    clean_git_env as _clean_git_env,
    has_control_chars as _has_control_chars,
    split_glob_components,
)

SCRIPTS_DIR = Path(__file__).resolve().parent
OWNERSHIP_CHECKER = SCRIPTS_DIR / "check-ownership.sh"
READONLY_CHECKER = SCRIPTS_DIR / "check-readonly.sh"
GRAPH_CHECKER = SCRIPTS_DIR / "check-graph.sh"
CONTRACT_CHECKER = SCRIPTS_DIR / "v2-contract.py"
RECOVERY_CHECKER = SCRIPTS_DIR / "check-recovery.py"

SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
STREAM_VERDICT_RE = re.compile(
    r"^\s*(?:[-*] )?`?STREAM ([\w.-]+); VERDICT (PASS|FAIL|NOT RUN|BLOCKED); "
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
    def __init__(self, message, code=1, payload=None):
        super().__init__(message)
        self.code = code
        self.payload = payload


def _run(cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, env=_clean_git_env(), capture_output=True, text=True,
                          errors="surrogateescape")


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


def _check_clean_worktree(worktree, *, scan=True):
    wt = Path(worktree)
    if not wt.is_dir():
        raise GateError(f"worktree does not exist: {worktree}")
    real = os.path.realpath(wt)
    top = os.path.realpath(_git(real, "rev-parse", "--show-toplevel"))
    if top != real:
        raise GateError(f"worktree {worktree} is not a git worktree root (toplevel is {top})")
    branch, head = _worktree_ref(real)
    if scan:
        result = _run(["bash", str(OWNERSHIP_CHECKER), "--base", head, "--worktree", real, "--clean", "--", "."])
        if result.returncode != 0:
            raise GateError(f"worktree {real} is not clean:\n{result.stderr or result.stdout}")
    common = os.path.realpath(os.path.join(real, _git(real, "rev-parse", "--git-common-dir")))
    return {"worktree": real, "branch": branch, "head": head, "common_dir": common}


def _validate_glob(pattern, label="glob"):
    if not isinstance(pattern, str) or not pattern.strip():
        raise GateError(f"{label} must be non-empty: {pattern!r}", code=2)
    if _has_control_chars(pattern):
        raise GateError(f"{label} contains control characters: {pattern!r}", code=2)
    norm = pattern.replace("\\", "/").strip()
    if norm.startswith("/"):
        raise GateError(f"{label} must be relative (leading '/'): {pattern!r}", code=2)
    if any(part == ".." for part in norm.split("/")):
        raise GateError(f"{label} must not contain '..': {pattern!r}", code=2)
    comps = list(split_glob_components(pattern))
    if not comps:
        raise GateError(f"{label} resolves to empty path: {pattern!r}", code=2)
    return comps


def _comps(pattern):
    return list(split_glob_components(pattern))


def _tokenize_seg(seg):
    tokens = []
    for ch in seg:
        if ch == "*":
            if not tokens or tokens[-1][0] != "S":
                tokens.append(("S", None))
        elif ch == "?":
            tokens.append(("Q", None))
        else:
            tokens.append(("L", ch))
    return tokens


def _char_tokens_overlap(t1, t2):
    k1, v1 = t1
    k2, v2 = t2
    if k1 in ("S", "Q") or k2 in ("S", "Q"):
        return True
    return v1 == v2


def _comp_overlap(x, y):
    gx, gy = any(c in x for c in "*?"), any(c in y for c in "*?")
    if not gx and not gy:
        return x == y
    ta, tb = _tokenize_seg(x), _tokenize_seg(y)
    memo = {}

    def match(i, j):
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(ta) and j == len(tb):
            ans = True
        elif i < len(ta) and ta[i][0] == "S" and match(i + 1, j):
            ans = True
        elif j < len(tb) and tb[j][0] == "S" and match(i, j + 1):
            ans = True
        elif i < len(ta) and j < len(tb) and _char_tokens_overlap(ta[i], tb[j]):
            if ta[i][0] == "S" and tb[j][0] == "S":
                ans = False
            else:
                ni = i if ta[i][0] == "S" else i + 1
                nj = j if tb[j][0] == "S" else j + 1
                ans = match(ni, nj)
        else:
            ans = False
        memo[key] = ans
        return ans

    return match(0, 0)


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
    stream_id, checkout = None, None
    project, repo, base = None, None, None
    writes, reads, deps, rdeps = [], [], [], []
    contract_deps, contract_exports = [], []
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
        elif line.startswith("PROJECT:"):
            val = line.split(":", 1)[1].strip()
            if val:
                project = val
        elif line.startswith("REPO:"):
            val = line.split(":", 1)[1].strip()
            if val:
                repo = val
        elif line.startswith("BASE:"):
            val = line.split(":", 1)[1].strip()
            if val:
                base = val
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
        elif line.startswith("CONTRACT_DEPENDS:"):
            val = line.split(":", 1)[1].strip()
            if val.lower() not in ("none", "-"):
                contract_deps.extend(_split_csv(val))
        elif line.startswith("CONTRACT_EXPORTS:"):
            val = line.split(":", 1)[1].strip()
            if val.lower() not in ("none", "-"):
                contract_exports.extend(_split_csv(val))
    if not stream_id or not checkout:
        raise GateError(f"brief {path} must define STREAM and CHECKOUT", code=2)
    return {
        "id": stream_id,
        "worktree": checkout,
        "project": project,
        "repo": repo,
        "base": base,
        "write": writes,
        "read": reads,
        "depends": deps,
        "read_depends": rdeps,
        "contract_depends": contract_deps,
        "contract_exports": contract_exports,
    }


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
            "project": str(obj["project"]).strip() if obj.get("project") else None,
            "repo": str(obj["repo"]).strip() if obj.get("repo") else None,
            "base": str(obj["base"]).strip() if obj.get("base") else None,
            "write": list(obj.get("write") or ()),
            "read": list(obj.get("read") or ()),
            "depends": list(obj.get("depends") or ()),
            "read_depends": list(obj.get("read_depends") or ()),
            "contract_depends": list(obj.get("contract_depends") or ()),
            "contract_exports": list(obj.get("contract_exports") or ()),
        }
    parts = raw.split(":", 2)
    if len(parts) != 3 or not parts[0].strip() or not parts[1].strip():
        raise GateError(f"invalid --stream spec {raw!r}; expected ID:WORKTREE:WRITE1,WRITE2 or JSON", code=2)
    return {
        "id": parts[0].strip(),
        "worktree": parts[1].strip(),
        "project": None,
        "repo": None,
        "base": None,
        "write": _split_csv(parts[2]),
        "read": [],
        "depends": [],
        "read_depends": [],
        "contract_depends": [],
        "contract_exports": [],
    }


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
    seen_ids, seen_wts, seen_branches = set(), set(), set()
    project_commons = {}
    base_sha_by_project = {}
    checked = []
    for sp in specs:
        sid = sp["id"]
        if sid in seen_ids:
            raise GateError(f"duplicate stream id: {sid}")
        seen_ids.add(sid)
        if not sp["write"]:
            raise GateError(f"stream {sid} must declare non-empty write ownership globs")
        for g in sp["write"]:
            _validate_glob(g, label=f"stream {sid} write glob")
        for g in sp.get("read") or ():
            _validate_glob(g, label=f"stream {sid} read glob")
        project = sp.get("project") or args.project
        repo = sp.get("repo") or args.repo
        scope_project = project or "default"
        stream_base = sp.get("base")
        contract_deps = list(sp.get("contract_depends") or ()) + list(args.contract_depends or ())
        contract_exports = list(sp.get("contract_exports") or ()) + list(args.contract_exports or ())
        for g in contract_exports:
            _validate_glob(g, label=f"stream {sid} contract_exports glob")

        info = _check_clean_worktree(sp["worktree"])
        if info["worktree"] in seen_wts:
            raise GateError(f"streams share worktree {info['worktree']}")
        seen_wts.add(info["worktree"])
        branch_key = (info["common_dir"], info["branch"])
        if branch_key in seen_branches:
            raise GateError(f"streams share branch {info['branch']}")
        seen_branches.add(branch_key)

        p_commons = project_commons.setdefault(scope_project, set())
        p_commons.add(info["common_dir"])
        if len(p_commons) > 1:
            raise GateError(
                f"streams in project {scope_project!r} span multiple git repositories: {sorted(p_commons)}"
            )

        base_arg = stream_base or args.base
        if base_arg:
            bsha, _ = _resolve_base(info["worktree"], base_arg)
            prev_base = base_sha_by_project.get(scope_project)
            if prev_base is not None and bsha != prev_base:
                raise GateError(
                    f"inconsistent base resolution across worktrees in project {scope_project!r}: "
                    f"{prev_base} vs {bsha}"
                )
            base_sha_by_project[scope_project] = bsha
            if not _is_ancestor(info["worktree"], bsha, info["head"]):
                raise GateError(f"stream {sid} HEAD {info['head']} does not descend from BASE {bsha}")

        entry = {
            **sp,
            **info,
            "project": project,
            "repo": repo,
            "base": stream_base,
            "contract_depends": contract_deps,
            "contract_exports": contract_exports,
            "ref": f"{info['branch']}@{info['head']}",
            "_scope_project": scope_project,
        }
        checked.append(entry)

    for i in range(len(checked)):
        for j in range(i + 1, len(checked)):
            a, b = checked[i], checked[j]
            if a["_scope_project"] != b["_scope_project"]:
                continue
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
            if c.get("project"):
                blk.append(("project", c["project"]))
            if c.get("repo"):
                blk.append(("repo", c["repo"]))
            if c.get("base"):
                blk.append(("base", c["base"]))
            for w in c["write"]:
                blk.append(("write", w))
            for r in c["read"]:
                blk.append(("read", r))
            for d in c["depends"]:
                blk.append(("depends", d))
            for rd in c["read_depends"]:
                blk.append(("read_depends", rd))
            for cd in c["contract_depends"]:
                blk.append(("contract_depends", cd))
            for ce in c["contract_exports"]:
                blk.append(("contract_exports", ce))
            blocks.append(blk)
        _atomic_write(args.plan, _format_kv_records(blocks))

    public_streams = [{k: v for k, v in c.items() if not k.startswith("_")} for c in checked]
    all_commons = {c for cs in project_commons.values() for c in cs}
    res = {
        "ok": True,
        "base": next(iter(base_sha_by_project.values())) if len(base_sha_by_project) == 1 else None,
        "common_dir": next(iter(all_commons)) if len(all_commons) == 1 else None,
        "streams": public_streams,
        "plan": str(args.plan) if args.plan else None,
    }
    if len(project_commons) > 1 or any(c.get("project") for c in checked):
        res["common_dirs"] = {p: next(iter(cs)) for p, cs in sorted(project_commons.items())}
        if base_sha_by_project:
            res["bases"] = dict(sorted(base_sha_by_project.items()))
    return res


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


def _compute_contract_digest(
    worktree,
    exports,
    *,
    allow_empty=False,
    manifest_out=None,
    stream=None,
    project=None,
    ref=None,
    raw_bytes=False,
    fail_code=1,
):
    export_args = []
    for g in exports:
        _validate_glob(g, label="export glob")
        export_args.extend(["--export", g])
    if manifest_out is not None:
        cmd = [
            sys.executable, str(CONTRACT_CHECKER), "emit-manifest",
            "--worktree", str(worktree),
            "--stream", str(stream),
            "--project", str(project or "default"),
            "--ref", str(ref),
            "--out", str(manifest_out),
            *export_args,
        ]
    else:
        cmd = [
            sys.executable, str(CONTRACT_CHECKER), "digest",
            "--worktree", str(worktree),
            "--json",
            *export_args,
        ]
    if allow_empty:
        cmd.append("--allow-empty")
    if raw_bytes:
        cmd.append("--raw-bytes")
    proc = _run(cmd)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise GateError(f"contract digest failed: {detail}", code=fail_code)
    try:
        data = json.loads(proc.stdout)
    except ValueError as e:
        raise GateError(f"invalid JSON from v2-contract.py: {e}", code=fail_code) from e
    digest = data.get("contract_digest")
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        raise GateError(f"invalid contract_digest from v2-contract.py: {digest!r}", code=fail_code)
    return digest


def cmd_verify_stream(args):
    if args.contract_manifest and not args.export:
        raise GateError("--contract-manifest requires --export", code=2)
    if args.landing and not (args.expected_ref and args.verdict_file):
        raise GateError("--landing requires --base TARGET@SHA, --expected-ref and --verdict-file", code=2)
    if args.verdict_file is not None and not args.landing:
        raise GateError("--verdict-file requires --landing", code=2)
    if args.expected_ref is not None:
        if "@" not in args.base:
            raise GateError("--expected-ref requires --base TARGET@SHA", code=2)
        if args.plan or args.evidence or args.invalidate or args.upstream or args.allow_empty:
            raise GateError("--expected-ref is for a single, nonempty stream with no graph inputs", code=2)

    info = _check_clean_worktree(args.worktree, scan=not args.invalidate)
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
    for g in writes:
        _validate_glob(g, label=f"stream {args.stream} write glob")

    own_cmd = ["bash", str(OWNERSHIP_CHECKER), "--repo", wt, "--base", base_sha,
               "--head", info["head"], "--commits"]
    if not args.allow_empty:
        own_cmd.append("--require-changes")
    own = _run([*own_cmd, "--", *writes])
    if own.returncode != 0:
        detail = own.stderr or own.stdout
        marker = detail.partition("\n")[0]
        if marker == "ownership-range: merge":
            raise GateError(f"stream {args.stream} requires linear commits above BASE without merges")
        if marker.startswith("ownership-range: commit "):
            raise GateError(f"ownership check failed at commit {marker.split()[-1]}:\n{detail}")
        raise GateError(f"ownership check failed for {args.stream}:\n{detail}")
    commit_output, _, ownership = ("\n" + own.stdout).partition("\nNET ")
    if not ownership.startswith("OWNERSHIP PASS:"):
        raise GateError("ownership checker did not report a net patch result")
    commits = [line.split()[1] for line in commit_output.splitlines() if line.startswith("COMMIT ")]
    ownership = ownership.rstrip("\n")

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
    contract_digest = None
    if args.export:
        contract_digest = _compute_contract_digest(
            wt,
            args.export,
            allow_empty=args.allow_empty,
            manifest_out=args.contract_manifest,
            stream=args.stream,
            project=args.project or "default",
            ref=ref,
            raw_bytes=bool(getattr(args, "raw_bytes", False)),
            fail_code=1,
        )

    diff_stat = _git(wt, "diff", "--stat", f"{base_sha}..{info['head']}")
    va = ", ".join(args.upstream) if args.upstream else "none"
    binding_lines = [
        f"WORKFLOW: v2  STREAM {args.stream}  CHECKOUT {wt} ({info['branch']})",
        f"REF: {ref}",
        f"BASE: {base_sha}",
        f"VERIFIED_AGAINST: {va}",
        f"WRITE OWNERSHIP: {', '.join(writes)}",
        f"OWNERSHIP: {ownership.splitlines()[0]}",
    ]
    if args.project:
        binding_lines.append(f"PROJECT: {args.project}")
    if contract_digest is not None:
        binding_lines.append(f"CONTRACT_DIGEST {contract_digest}")
    vera_bindings = "\n".join(binding_lines)
    branch, head = _worktree_ref(wt)
    if (branch, head) != (info["branch"], info["head"]):
        raise GateError(f"stream {args.stream} worktree REF changed during checks: expected {ref} got {branch}@{head}")
    if base_ref is not None:
        _check_target_tip(wt, base_ref.rpartition("@")[0], base_sha)
    elif _resolve_base(wt, args.base)[0] != base_sha:
        raise GateError(f"base ref changed during checks: {args.base}")
    res = {
        "ok": True,
        "id": args.stream,
        "ref": ref,
        "worktree": wt,
        "base": base_sha,
        "base_ref": base_ref,
        "landing": args.landing,
        "commits": commits,
        "diff_stat": diff_stat,
        "ownership": ownership,
        "readonly": readonly_out,
        "invalidate": invalidate_out,
        "vera_bindings": vera_bindings,
    }
    if args.project:
        res["project"] = args.project
    if contract_digest is not None:
        res["contract_digest"] = contract_digest
    if args.contract_manifest:
        res["contract_manifest"] = str(args.contract_manifest)
    return res


def cmd_record_verdict(args):
    if args.verdict_file is not None:
        text = _read_verdict_file(args.verdict_file)
    elif args.verdict_text is not None:
        text = args.verdict_text
    else:
        raise GateError("record-verdict requires --verdict-file or --verdict-text", code=2)

    if args.contract_digest and not SHA256_RE.fullmatch(args.contract_digest.lower()):
        raise GateError(f"invalid --contract-digest: {args.contract_digest!r}", code=2)

    blocks = _parse_kv_records(args.evidence)
    if args.combined:
        matches = JOIN_VERDICT_RE.findall(text)
        if len(matches) != 1:
            raise GateError(f"expected exactly one JOIN verdict line, found {len(matches)}", code=2)
        status, iref, base, raw_inputs = matches[0]
        inputs = _split_csv(raw_inputs)
        if not inputs or any("=" not in x or "@" not in x for x in inputs):
            raise GateError(f"malformed INPUT_REFS in JOIN verdict: {raw_inputs!r}", code=2)
        rec = []
        if args.project:
            rec.append(("project", args.project))
        rec.extend([("status", status), ("integration_ref", iref), ("verdict_base", base)])
        rec.extend(("input_ref", item) for item in inputs)
        if args.project:
            out_blocks = [
                b for b in blocks
                if not (any(k == "integration_ref" for k, _ in b) and ("project", args.project) in b)
            ]
        else:
            out_blocks = [b for b in blocks if not any(k == "integration_ref" for k, _ in b)]
        out_blocks.append(rec)
        _atomic_write(args.evidence, _format_kv_records(out_blocks))
        res = {"ok": True, "combined": True, "status": status, "integration_ref": iref, "verdict_base": base,
               "input_refs": inputs}
        if args.project:
            res["project"] = args.project
        return res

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
    project = args.project or next((v for k, v in existing if k == "project"), None)
    contract_digest = (
        args.contract_digest.lower()
        if args.contract_digest
        else next((v for k, v in existing if k == "contract_digest"), None)
    )
    rec = [("id", sid)]
    if project:
        rec.append(("project", project))
    rec.extend([
        ("ref", ref),
        ("worktree", wt),
        ("status", status),
        ("verdict_ref", vref),
        ("verdict_base", base),
    ])
    if contract_digest:
        rec.append(("contract_digest", contract_digest))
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
    res = {"ok": True, "id": sid, "status": status, "ref": ref, "verdict_ref": vref, "verdict_base": base,
           "worktree": wt}
    if project:
        res["project"] = project
    if contract_digest:
        res["contract_digest"] = contract_digest
    return res


def _check_clean_repo_root(repo_path):
    rp = Path(repo_path)
    if not rp.is_dir():
        raise GateError(f"repo does not exist: {repo_path}")
    real = os.path.realpath(rp)
    top = os.path.realpath(_git(real, "rev-parse", "--show-toplevel"))
    if top != real:
        raise GateError(f"repo {repo_path} is not a git repository root (toplevel is {top})")
    head = _git(real, "rev-parse", "--verify", "HEAD")
    br = _run(["git", "-C", real, "symbolic-ref", "HEAD"])
    branch_ref = br.stdout.strip()
    checked_out_branch = (
        branch_ref[len("refs/heads/"):] if br.returncode == 0 and branch_ref.startswith("refs/heads/") else None
    )
    clean_res = _run(["bash", str(OWNERSHIP_CHECKER), "--base", head, "--worktree", real, "--clean", "--", "."])
    if clean_res.returncode != 0:
        raise GateError(f"repo {real} is not clean:\n{clean_res.stderr or clean_res.stdout}")
    common = os.path.realpath(os.path.join(real, _git(real, "rev-parse", "--git-common-dir")))
    return {"repo": real, "checked_out_branch": checked_out_branch, "head": head, "common_dir": common}


def _parse_federated_plan(plan_path):
    p = Path(plan_path)
    if not p.is_file():
        raise GateError(f"plan file not found: {plan_path}", code=2)
    blocks = _parse_kv_records(p)
    if not blocks:
        raise GateError(f"plan file is empty: {plan_path}", code=2)

    projects = {}
    streams = {}
    for blk in blocks:
        fields = {}
        for k, v in blk:
            fields.setdefault(k, []).append(v)

        proj_vals = fields.get("project") or []
        if len(proj_vals) != 1 or not proj_vals[0]:
            raise GateError(f"federated plan record missing unique 'project' field: {blk!r}", code=2)
        pid = proj_vals[0]

        repo_vals = fields.get("repo") or []
        base_vals = fields.get("base") or []
        if len(repo_vals) > 1:
            raise GateError(f"project {pid!r} record has duplicate 'repo' fields", code=2)
        if len(base_vals) > 1:
            raise GateError(f"project {pid!r} record has duplicate 'base' fields", code=2)

        proj = projects.setdefault(pid, {"project": pid, "repo": None, "base": None, "streams": []})
        if repo_vals:
            repo_real = os.path.realpath(repo_vals[0])
            if proj["repo"] is not None and proj["repo"] != repo_real:
                raise GateError(
                    f"inconsistent repo for project {pid!r}: {proj['repo']} vs {repo_real}", code=2
                )
            proj["repo"] = repo_real
        if base_vals:
            if proj["base"] is not None and proj["base"] != base_vals[0]:
                raise GateError(
                    f"inconsistent base for project {pid!r}: {proj['base']} vs {base_vals[0]}", code=2
                )
            proj["base"] = base_vals[0]

        id_vals = fields.get("id") or []
        if len(id_vals) > 1:
            raise GateError(f"plan record has duplicate 'id' fields: {id_vals!r}", code=2)
        if id_vals:
            sid = id_vals[0]
            if sid in streams:
                raise GateError(f"duplicate stream id in plan: {sid!r}", code=2)
            stream_writes = list(fields.get("write") or ())
            for g in stream_writes:
                _validate_glob(g, label=f"stream {sid} write glob")
            stream_exports = list(fields.get("contract_exports") or ())
            for g in stream_exports:
                _validate_glob(g, label=f"stream {sid} contract_exports glob")
            hm_vals = fields.get("hash_mode") or []
            if len(hm_vals) > 1 or (hm_vals and hm_vals[0] not in ("semantic", "raw")):
                raise GateError(f"invalid hash_mode for stream {sid!r}: {hm_vals!r}", code=2)
            streams[sid] = {
                "id": sid,
                "project": pid,
                "write": stream_writes,
                "contract_depends": list(fields.get("contract_depends") or ()),
                "contract_exports": stream_exports,
                "hash_mode": hm_vals[0] if hm_vals else "semantic",
            }
            proj["streams"].append(sid)

    for pid, proj in projects.items():
        if not proj["repo"]:
            raise GateError(f"project {pid!r} missing required 'repo' field in plan", code=2)
        if not proj["base"] or "@" not in proj["base"]:
            raise GateError(f"project {pid!r} missing required 'base' (branch@sha) field in plan", code=2)

    return projects, streams


def _parse_federated_evidence(ev_path, projects, streams):
    p = Path(ev_path)
    if not p.is_file():
        raise GateError(f"evidence file not found: {ev_path}", code=2)
    blocks = _parse_kv_records(p)

    stream_ev = {}
    join_ev = {}
    for blk in blocks:
        fields = {}
        for k, v in blk:
            fields.setdefault(k, []).append(v)

        if "id" in fields:
            sid = fields["id"][0]
            if sid in stream_ev:
                raise GateError(f"duplicate stream evidence record: {sid!r}", code=2)
            proj = fields["project"][0] if fields.get("project") else (
                streams[sid]["project"] if sid in streams else None
            )
            stream_ev[sid] = {
                "id": sid,
                "project": proj,
                "ref": fields["ref"][0] if fields.get("ref") else None,
                "worktree": fields["worktree"][0] if fields.get("worktree") else None,
                "status": fields["status"][0] if fields.get("status") else None,
                "verdict_ref": fields["verdict_ref"][0] if fields.get("verdict_ref") else None,
                "verdict_base": fields["verdict_base"][0] if fields.get("verdict_base") else None,
                "contract_digest": list(fields.get("contract_digest") or ()),
                "verified_contracts": list(
                    fields.get("verified_contracts") or fields.get("verified_contract") or ()
                ),
            }
        elif "integration_ref" in fields:
            proj = fields["project"][0] if fields.get("project") else None
            inputs = list(fields.get("input_ref") or ())
            if not proj:
                inferred = {
                    streams[item.split("=", 1)[0]]["project"]
                    for item in inputs
                    if "=" in item and item.split("=", 1)[0] in streams
                }
                if len(inferred) == 1:
                    proj = next(iter(inferred))
                elif len(projects) == 1:
                    proj = next(iter(projects))
                else:
                    raise GateError("JOIN evidence record missing 'project' field", code=2)
            if proj in join_ev:
                raise GateError(f"duplicate JOIN evidence record for project {proj!r}", code=2)
            join_ev[proj] = {
                "project": proj,
                "status": fields["status"][0] if fields.get("status") else None,
                "integration_ref": fields["integration_ref"][0],
                "verdict_base": fields["verdict_base"][0] if fields.get("verdict_base") else None,
                "input_ref": inputs,
                "contract_digest": list(fields.get("contract_digest") or ()),
                "verified_contracts": list(
                    fields.get("verified_contracts") or fields.get("verified_contract") or ()
                ),
                "integration_worktree": (
                    fields["integration_worktree"][0] if fields.get("integration_worktree") else None
                ),
            }
        else:
            raise GateError(f"evidence record missing 'id' or 'integration_ref': {blk!r}", code=2)

    return stream_ev, join_ev


def _build_project_topo(projects, streams):
    adj = {pid: set() for pid in projects}
    indeg = {pid: 0 for pid in projects}
    contract_edges = []

    for sid, st in sorted(streams.items()):
        down_proj = st["project"]
        for dep in st["contract_depends"]:
            up_sid = None
            if dep in streams:
                up_sid = dep
            elif ":" in dep:
                dep_proj, dep_stream = dep.split(":", 1)
                if dep_stream in streams and streams[dep_stream]["project"] == dep_proj:
                    up_sid = dep_stream
            if up_sid is None:
                raise GateError(
                    f"unknown contract_depends target {dep!r} referenced by stream {sid!r}", code=2
                )
            up_proj = streams[up_sid]["project"]
            if up_proj == down_proj:
                raise GateError(
                    f"project-level dependency cycle: {up_proj!r} depends on itself ({up_sid} -> {sid})",
                    code=2,
                )
            if down_proj not in adj[up_proj]:
                adj[up_proj].add(down_proj)
                indeg[down_proj] += 1
            contract_edges.append((up_sid, up_proj, sid, down_proj))

    ready = sorted(pid for pid, deg in indeg.items() if deg == 0)
    topo = []
    while ready:
        u = ready.pop(0)
        topo.append(u)
        for v in sorted(adj[u]):
            indeg[v] -= 1
            if indeg[v] == 0:
                ready.append(v)
                ready.sort()

    if len(topo) != len(projects):
        cycle_nodes = sorted(pid for pid, deg in indeg.items() if deg > 0)
        raise GateError(
            f"project-level dependency cycle involving: {', '.join(cycle_nodes)}", code=2
        )

    return topo, contract_edges


def _extract_expected_digests(up_sid, up_proj, down_sid, down_proj, stream_ev, join_ev):
    digests = []
    down_digests = []

    def _collect(entries, target, *, allow_bare):
        for raw in entries:
            if "=" in raw:
                key, val = raw.split("=", 1)
                if key.strip() == up_sid:
                    target.append(val.strip().lower())
            elif allow_bare:
                target.append(raw.strip().lower())

    up_ev = stream_ev.get(up_sid)
    if up_ev:
        _collect(up_ev.get("contract_digest") or (), digests, allow_bare=True)

    up_join = join_ev.get(up_proj)
    if up_join:
        _collect(up_join.get("contract_digest") or (), digests, allow_bare=(len(digests) == 0))

    down_ev = stream_ev.get(down_sid)
    if down_ev:
        _collect(down_ev.get("verified_contracts") or (), down_digests, allow_bare=False)

    down_join = join_ev.get(down_proj)
    if down_join:
        _collect(down_join.get("verified_contracts") or (), down_digests, allow_bare=False)

    if not down_digests:
        raise GateError(
            f"missing verified_contracts for upstream stream {up_sid!r} (edge {up_sid} -> {down_sid})",
            code=1,
        )
    digests.extend(down_digests)

    for d in digests:
        if not SHA256_RE.fullmatch(d):
            raise GateError(f"invalid recorded contract_digest {d!r} for upstream stream {up_sid!r}", code=1)
    unique = set(digests)
    if len(unique) > 1:
        raise GateError(
            f"conflicting recorded contract_digest values for {up_sid!r}: {sorted(unique)}", code=1
        )
    return next(iter(unique))


def _live_contract_digest(up_sid, up_proj, exports, projects, stream_ev, join_ev, *, raw_bytes=False):
    up_ev = stream_ev.get(up_sid)
    if up_ev and up_ev.get("worktree"):
        wt = up_ev["worktree"]
        if not Path(wt).is_dir():
            raise GateError(f"upstream worktree does not exist for {up_sid!r}: {wt}", code=1)
        return _compute_contract_digest(wt, exports, raw_bytes=raw_bytes, fail_code=1)

    up_join = join_ev.get(up_proj)
    if up_join and up_join.get("integration_worktree"):
        wt = up_join["integration_worktree"]
        if not Path(wt).is_dir():
            raise GateError(f"integration worktree does not exist for {up_proj!r}: {wt}", code=1)
        return _compute_contract_digest(wt, exports, raw_bytes=raw_bytes, fail_code=1)

    repo = projects[up_proj]["repo"]
    _, int_sha = _parse_bound_ref(repo, up_join["integration_ref"])
    with tempfile.TemporaryDirectory(prefix="quintet-v2-fed-digest.") as scratch:
        wt_tmp = str(Path(scratch) / "wt")
        add_proc = _run(["git", "-C", repo, "worktree", "add", "--detach", "-q", wt_tmp, int_sha])
        if add_proc.returncode != 0:
            raise GateError(
                f"failed to inspect upstream commit {int_sha} in {repo}: "
                f"{add_proc.stderr.strip() or add_proc.stdout.strip()}",
                code=1,
            )
        try:
            return _compute_contract_digest(wt_tmp, exports, raw_bytes=raw_bytes, fail_code=1)
        finally:
            _run(["git", "-C", repo, "worktree", "remove", "--force", wt_tmp])


def _record_federation_event(ledger, project, ref, status, detail="", base_sha=None, run_id=None):
    cmd = [
        sys.executable, str(RECOVERY_CHECKER),
        "--ledger", str(ledger),
        "federation-record",
        "--project", project,
        "--ref", ref,
        "--status", status,
        "--detail", detail,
    ]
    if base_sha:
        cmd.extend(["--base-sha", base_sha])
    if run_id:
        cmd.extend(["--run-id", run_id])
    proc = _run(cmd)
    if proc.returncode != 0:
        raise GateError(
            f"check-recovery.py federation-record failed: {proc.stderr.strip() or proc.stdout.strip()}",
            code=1,
        )
    return json.loads(proc.stdout)


def _fetch_federation_plan(ledger, run_id=None):
    cmd = [
        sys.executable, str(RECOVERY_CHECKER),
        "--ledger", str(ledger),
        "federation-plan",
    ]
    if run_id:
        cmd.extend(["--run-id", run_id])
    proc = _run(cmd)
    if proc.returncode != 0:
        raise GateError(
            f"check-recovery.py federation-plan failed: {proc.stderr.strip() or proc.stdout.strip()}",
            code=1,
        )
    return json.loads(proc.stdout)


def _build_local_compensation_plan(landed, failed_item):
    compensation = []
    for idx, item in enumerate(reversed(landed), start=1):
        base_val = item.get("base_sha")
        if not base_val and item.get("base_ref"):
            _, _, base_val = item["base_ref"].rpartition("@")
        compensation.append({
            "order": idx,
            "action": "revert",
            "project": item["project"],
            "ref": item["ref"],
            "base": base_val,
            "reason": f"compensate partial federation failure ({failed_item['project']})",
        })
    return {
        "landed": landed,
        "failed": [failed_item],
        "reverted": [],
        "compensation": compensation,
    }


def _find_worktree_for_branch(repo_real, branch):
    proc = _run(["git", "-C", repo_real, "worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return None
    target_ref = f"refs/heads/{branch}"
    cur_wt = None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            cur_wt = os.path.realpath(line[len("worktree "):].strip())
        elif line.startswith("branch ") and line[len("branch "):].strip() == target_ref:
            return cur_wt
        elif not line.strip():
            cur_wt = None
    return None


def _verify_project_phase1(pid, proj, jev, streams, stream_ev, repo_real, base_sha, int_branch, int_sha):
    """Enforce Phase 1 stream PASS, ancestry, input_ref, and ownership checks for a project."""
    join_inputs = {}
    for raw_in in jev.get("input_ref") or ():
        if "=" not in raw_in:
            raise GateError(f"project {pid!r} malformed JOIN input_ref: {raw_in!r}", code=1)
        in_sid, in_ref = raw_in.split("=", 1)
        in_sid = in_sid.strip()
        in_ref = in_ref.strip()
        if not in_sid or in_sid in join_inputs:
            raise GateError(f"project {pid!r} invalid or duplicate JOIN input_ref: {raw_in!r}", code=1)
        join_inputs[in_sid] = _parse_bound_ref(repo_real, in_ref)

    if jev.get("integration_worktree"):
        iwt_info = _check_clean_worktree(jev["integration_worktree"])
        if (iwt_info["branch"], iwt_info["head"]) != (int_branch, int_sha):
            raise GateError(
                f"project {pid!r} integration_worktree ref mismatch: expected {int_branch}@{int_sha} "
                f"got {iwt_info['branch']}@{iwt_info['head']}",
                code=1,
            )

    all_writes = []
    all_have_writes = bool(proj["streams"])
    for sid in proj["streams"]:
        sev = stream_ev.get(sid)
        if not sev:
            raise GateError(
                f"project {pid!r} missing stream evidence for planned stream {sid!r}", code=1
            )
        if sev.get("status") != "PASS":
            raise GateError(
                f"project {pid!r} stream {sid!r} verdict is {sev.get('status')!r}; federated join requires PASS",
                code=1,
            )
        if not sev.get("ref") or not sev.get("verdict_ref") or not sev.get("verdict_base"):
            raise GateError(
                f"project {pid!r} stream {sid!r} evidence missing ref, verdict_ref, or verdict_base",
                code=1,
            )
        s_branch, s_sha = _parse_bound_ref(repo_real, sev["ref"])
        v_branch, v_sha = _parse_bound_ref(repo_real, sev["verdict_ref"])
        if (v_branch, v_sha) != (s_branch, s_sha):
            raise GateError(
                f"project {pid!r} stream {sid!r} verdict_ref mismatch: expected {s_branch}@{s_sha} "
                f"got {sev['verdict_ref']}",
                code=1,
            )
        sv_base = _resolve_sha(repo_real, sev["verdict_base"])
        if sv_base != base_sha:
            raise GateError(
                f"project {pid!r} stream {sid!r} verdict_base mismatch: expected {base_sha} got {sv_base}",
                code=1,
            )
        if sev.get("worktree"):
            wt_path = sev["worktree"]
            if not Path(wt_path).is_dir():
                raise GateError(
                    f"project {pid!r} stream {sid!r} worktree does not exist: {wt_path}", code=1
                )
            wt_branch, wt_head = _worktree_ref(os.path.realpath(wt_path))
            if (wt_branch, wt_head) != (s_branch, s_sha):
                raise GateError(
                    f"project {pid!r} stream {sid!r} worktree ref stale: expected {s_branch}@{s_sha} "
                    f"got {wt_branch}@{wt_head}",
                    code=1,
                )
        if not _is_ancestor(repo_real, base_sha, s_sha):
            raise GateError(
                f"project {pid!r} stream {sid!r} commit {s_sha} does not descend from base {base_sha}",
                code=1,
            )
        if not _is_ancestor(repo_real, s_sha, int_sha):
            raise GateError(
                f"project {pid!r} stream {sid!r} commit {s_sha} is not in integration history {int_sha}",
                code=1,
            )
        if sid not in join_inputs:
            raise GateError(
                f"project {pid!r} JOIN evidence missing input_ref for planned stream {sid!r}", code=1
            )
        if join_inputs[sid] != (s_branch, s_sha):
            raise GateError(
                f"project {pid!r} JOIN input_ref mismatch for stream {sid!r}: "
                f"expected {s_branch}@{s_sha} got {'@'.join(join_inputs[sid])}",
                code=1,
            )

        writes = streams[sid].get("write") or []
        if writes:
            all_writes.extend(writes)
            own = _run([
                "bash", str(OWNERSHIP_CHECKER), "--repo", repo_real,
                "--base", base_sha, "--head", s_sha, "--commits", "--", *writes,
            ])
            if own.returncode != 0:
                detail = own.stderr.strip() or own.stdout.strip()
                raise GateError(
                    f"project {pid!r} stream {sid!r} ownership check failed:\n{detail}", code=1
                )
        else:
            all_have_writes = False

    if all_have_writes and all_writes:
        int_own = _run([
            "bash", str(OWNERSHIP_CHECKER), "--repo", repo_real,
            "--base", base_sha, "--head", int_sha, "--", *all_writes,
        ])
        if int_own.returncode != 0:
            detail = int_own.stderr.strip() or int_own.stdout.strip()
            raise GateError(
                f"project {pid!r} integration commit {int_sha} touches paths outside planned ownership:\n{detail}",
                code=1,
            )


def cmd_join_federated(args):
    projects, streams = _parse_federated_plan(args.plan)
    stream_ev, join_ev = _parse_federated_evidence(args.evidence, projects, streams)
    topo, contract_edges = _build_project_topo(projects, streams)
    cli_raw_bytes = bool(getattr(args, "raw_bytes", False))

    # Phase 1: verify JOIN PASS for every project and live contract digests for every contract_depends edge.
    for pid in topo:
        jev = join_ev.get(pid)
        if not jev:
            raise GateError(f"missing JOIN verdict in evidence for project {pid!r}", code=1)
        if jev["status"] != "PASS":
            raise GateError(
                f"project {pid!r} JOIN verdict is {jev['status']!r}; federated join requires PASS", code=1
            )
        if not jev.get("verdict_base"):
            raise GateError(f"project {pid!r} JOIN verdict missing verdict_base", code=1)

    contracts_verified = []
    digest_cache = {}
    for up_sid, up_proj, down_sid, down_proj in contract_edges:
        exports = streams[up_sid]["contract_exports"]
        if not exports:
            raise GateError(
                f"upstream stream {up_sid!r} in project {up_proj!r} has no contract_exports for edge "
                f"{up_sid} -> {down_sid}",
                code=1,
            )
        expected = _extract_expected_digests(up_sid, up_proj, down_sid, down_proj, stream_ev, join_ev)
        use_raw = cli_raw_bytes or streams[up_sid].get("hash_mode") == "raw"
        if up_sid not in digest_cache:
            digest_cache[up_sid] = _live_contract_digest(
                up_sid, up_proj, exports, projects, stream_ev, join_ev, raw_bytes=use_raw
            )
        actual = digest_cache[up_sid]
        if actual != expected:
            raise GateError(
                f"contract digest drift on edge {up_sid} ({up_proj}) -> {down_sid} ({down_proj}): "
                f"expected {expected} got {actual}",
                code=1,
            )
        contracts_verified.append({
            "upstream_stream": up_sid,
            "upstream_project": up_proj,
            "downstream_stream": down_sid,
            "downstream_project": down_proj,
            "contract_digest": actual,
        })

    # Pre-flight check on ALL participating repos and Phase 1 stream/ownership checks BEFORE any write.
    landing_plan = []
    for pid in topo:
        proj = projects[pid]
        jev = join_ev[pid]
        repo_info = _check_clean_repo_root(proj["repo"])
        repo_real = repo_info["repo"]
        target_branch, base_sha = _parse_bound_ref(repo_real, proj["base"])
        _check_target_tip(repo_real, target_branch, base_sha)
        verdict_base_sha = _resolve_sha(repo_real, jev["verdict_base"])
        if verdict_base_sha != base_sha:
            raise GateError(
                f"project {pid!r} JOIN verdict_base mismatch: expected {base_sha} got {verdict_base_sha}",
                code=1,
            )
        int_branch, int_sha = _parse_bound_ref(repo_real, jev["integration_ref"])
        if int_branch == target_branch:
            raise GateError(
                f"project {pid!r} integration_ref branch must differ from target branch {target_branch!r}",
                code=1,
            )
        ref_chk = _run(["git", "-C", repo_real, "show-ref", "--verify", "--hash", f"refs/heads/{int_branch}"])
        if ref_chk.returncode != 0:
            raise GateError(
                f"project {pid!r} integration_ref branch does not exist: refs/heads/{int_branch}",
                code=1,
            )
        if ref_chk.stdout.strip() != int_sha:
            raise GateError(
                f"project {pid!r} integration_ref stale: expected {int_branch}@{int_sha} "
                f"got {int_branch}@{ref_chk.stdout.strip()}",
                code=1,
            )
        if repo_info["checked_out_branch"] != target_branch:
            linked_wt = _find_worktree_for_branch(repo_real, target_branch)
            if linked_wt is not None and linked_wt != repo_real:
                raise GateError(
                    f"project {pid!r} target branch {target_branch!r} is checked out in linked worktree {linked_wt}",
                    code=1,
                )
        if not _is_ancestor(repo_real, base_sha, int_sha):
            raise GateError(
                f"project {pid!r} integration_ref {int_branch}@{int_sha} is not fast-forwardable "
                f"above base {target_branch}@{base_sha}",
                code=1,
            )
        _verify_project_phase1(pid, proj, jev, streams, stream_ev, repo_real, base_sha, int_branch, int_sha)
        landing_plan.append({
            "project": pid,
            "repo": repo_real,
            "checked_out_branch": repo_info["checked_out_branch"],
            "target_branch": target_branch,
            "base_sha": base_sha,
            "base_ref": f"{target_branch}@{base_sha}",
            "integration_ref": f"{int_branch}@{int_sha}",
            "integration_sha": int_sha,
        })

    run_id = getattr(args, "run_id", None) or uuid.uuid4().hex[:16]
    if args.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "run_id": run_id,
            "order": topo,
            "projects": landing_plan,
            "contracts_verified": contracts_verified,
            "landed": [],
        }

    # Phase 2: land in topological order (upstream -> downstream).
    landed = []
    for item in landing_plan:
        pid = item["project"]
        repo_real = item["repo"]
        target_branch = item["target_branch"]
        base_sha = item["base_sha"]
        int_sha = item["integration_sha"]
        landed_ref = f"{target_branch}@{int_sha}"
        try:
            _check_target_tip(repo_real, target_branch, base_sha)
            if item["checked_out_branch"] == target_branch:
                proc = _run(["git", "-C", repo_real, "merge", "--ff-only", int_sha])
            else:
                proc = _run([
                    "git", "-C", repo_real, "update-ref",
                    f"refs/heads/{target_branch}", int_sha, base_sha,
                ])
            if proc.returncode != 0:
                raise GateError(proc.stderr.strip() or proc.stdout.strip() or "git fast-forward failed", code=1)
        except GateError as exc:
            err_msg = str(exc)
            failed_item = {
                "project": pid,
                "repo": repo_real,
                "ref": landed_ref,
                "base_sha": base_sha,
                "base_ref": item["base_ref"],
                "status": "failed",
                "detail": err_msg,
            }
            if args.ledger:
                _record_federation_event(
                    args.ledger, pid, landed_ref, "failed", err_msg, base_sha=base_sha, run_id=run_id
                )
                comp_plan = _fetch_federation_plan(args.ledger, run_id=run_id)
            else:
                comp_plan = _build_local_compensation_plan(landed, failed_item)
            raise GateError(
                f"federated landing failed at project {pid!r}: {err_msg}",
                code=1,
                payload={
                    "run_id": run_id,
                    "failed_project": pid,
                    "landed": landed,
                    "compensation_plan": comp_plan,
                },
            ) from exc

        landed_entry = {
            "project": pid,
            "repo": repo_real,
            "branch": target_branch,
            "base_sha": base_sha,
            "base_ref": item["base_ref"],
            "ref": landed_ref,
            "status": "landed",
        }
        landed.append(landed_entry)
        if args.ledger:
            _record_federation_event(
                args.ledger, pid, landed_ref, "landed", f"fast-forwarded from {base_sha}",
                base_sha=base_sha, run_id=run_id,
            )

    return {
        "ok": True,
        "dry_run": False,
        "run_id": run_id,
        "order": topo,
        "projects": landing_plan,
        "contracts_verified": contracts_verified,
        "landed": landed,
    }


def _format_federated_text(res):
    mode = "DRY-RUN PASS" if res.get("dry_run") else "PASS"
    lines = [f"FEDERATED JOIN {mode} order={','.join(res['order'])}"]
    if res.get("dry_run"):
        for item in res.get("projects") or []:
            lines.append(f"  READY {item['project']} {item['base_ref']} -> {item['integration_ref']}")
    else:
        for item in res.get("landed") or []:
            lines.append(f"  LANDED {item['project']} {item['ref']} ({item['repo']})")
    return "\n".join(lines)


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
    pf.add_argument("--project", help="default project identifier for streams without PROJECT:")
    pf.add_argument("--repo", help="default repository path for streams without REPO:")
    pf.add_argument("--contract-depends", action="append", default=[],
                    help="upstream contract stream ID (repeatable)")
    pf.add_argument("--contract-exports", action="append", default=[],
                    help="exported contract glob pattern (repeatable)")
    pf.add_argument("--stream", action="append", help="ID:WORKTREE:WRITE1,WRITE2 or JSON object")
    pf.add_argument("--brief", action="append", help="worker brief file containing STREAM/CHECKOUT/WRITE OWNERSHIP")
    pf.add_argument("--plan", type=Path, help="optional output path for a check-graph.sh plan file")

    vs = sub.add_parser("verify-stream", help="check a stream before review or revalidate it with --landing")
    vs.add_argument("--stream", required=True)
    vs.add_argument("--worktree", required=True)
    vs.add_argument("--base", required=True, help="current local target branch@SHA (bare SHA for inspection)")
    vs.add_argument("--write", action="append", default=[], help="owned glob pattern (repeatable)")
    vs.add_argument("--project", help="project identifier for multi-repo contract bindings")
    vs.add_argument("--export", action="append", default=[], help="exported contract glob pattern (repeatable)")
    vs.add_argument("--contract-manifest", type=Path, help="output path for JSON contract manifest")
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
    vs.add_argument("--raw-bytes", action="store_true",
                    help="hash raw file bytes instead of semantic normalization for contract digests")

    rv = sub.add_parser("record-verdict", help="parse Vera's bound verdict and update evidence atomically")
    rv.add_argument("--evidence", required=True, type=Path)
    rv.add_argument("--stream")
    rv.add_argument("--project", help="optional project identifier for multi-repo evidence")
    rv.add_argument("--contract-digest", help="optional sha256 contract digest for multi-repo evidence")
    rv.add_argument("--combined", action="store_true")
    rv.add_argument("--verdict-file")
    rv.add_argument("--verdict-text")
    rv.add_argument("--worktree")
    rv.add_argument("--ref", help="observed stream BRANCH@SHA, required unless already recorded in evidence")

    jf = sub.add_parser(
        "join-federated",
        help="two-phase V2 federated join verification and topologically ordered landing",
    )
    jf.add_argument("--plan", required=True, type=Path, help="multi-repo plan file")
    jf.add_argument("--evidence", required=True, type=Path, help="multi-repo evidence file")
    jf.add_argument("--ledger", type=Path, default=None, help="optional check-recovery.py SQLite ledger")
    jf.add_argument("--run-id", default=None, help="optional federation run identifier for ledger scoping")
    jf.add_argument("--raw-bytes", action="store_true",
                    help="hash raw file bytes instead of semantic normalization for live contract digests")
    jf.add_argument("--dry-run", action="store_true", help="verify and pre-flight without mutating any repo")
    jf.add_argument("--json", action="store_true", help="emit JSON output")
    return p


def main():
    args = build_parser().parse_args()
    handlers = {
        "preflight": cmd_preflight,
        "verify-stream": cmd_verify_stream,
        "record-verdict": cmd_record_verdict,
        "join-federated": cmd_join_federated,
    }
    try:
        res = handlers[args.command](args)
    except GateError as e:
        payload = {"ok": False, "error": str(e)}
        if e.payload:
            payload.update(e.payload)
        indent = 2 if getattr(args, "json", False) else None
        print(json.dumps(payload, indent=indent), file=sys.stderr)
        return e.code
    if args.command == "join-federated" and not args.json:
        print(_format_federated_text(res))
    else:
        print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
