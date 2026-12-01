"""Automated Git linked-worktree, branch, and integration assembly helpers (Python 3.8+ stdlib)."""
import os
import re
import subprocess
import tempfile

from . import policy, state

_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def clean_git_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ADVICE="0",
        GIT_AUTHOR_NAME=os.environ.get("GIT_AUTHOR_NAME") or "quintet-rt",
        GIT_AUTHOR_EMAIL=os.environ.get("GIT_AUTHOR_EMAIL") or "quintet-rt@local.invalid",
        GIT_COMMITTER_NAME=os.environ.get("GIT_COMMITTER_NAME") or "quintet-rt",
        GIT_COMMITTER_EMAIL=os.environ.get("GIT_COMMITTER_EMAIL") or "quintet-rt@local.invalid",
    )
    if extra:
        env.update(extra)
    return env


def git(cwd, *args, check=True, env_extra=None):
    r = subprocess.run(
        ["git", "-C", cwd] + list(args),
        env=clean_git_env(env_extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    if check and r.returncode != 0:
        raise RuntimeError("git %s failed in %s: %s" % (" ".join(args), cwd, r.stderr.strip() or r.stdout.strip()))
    return r.returncode, r.stdout, r.stderr


def default_worktree_root(repo):
    """Return a worktree root outside both `repo` and `state_dir`."""
    real = os.path.realpath(repo)
    parent = os.path.dirname(real)
    cand = os.path.join(parent, ".quintet-worktrees")
    try:
        os.makedirs(cand, mode=0o755, exist_ok=True)
        if os.access(cand, os.W_OK):
            return os.path.realpath(cand)
    except OSError:
        pass
    fb = os.path.join(tempfile.gettempdir(), "quintet-wt-" + state.digest(real))
    os.makedirs(fb, mode=0o755, exist_ok=True)
    return os.path.realpath(fb)


def parse_branch_ref(ref_str):
    if "@" not in (ref_str or ""):
        return None, None
    branch, sha = ref_str.rsplit("@", 1)
    if not branch or not _HEX_RE.match(sha):
        return None, None
    return branch, sha


def pin_base(repo, base_ref=None):
    """Resolve and pin BASE as branch@sha on `repo`."""
    real_repo = os.path.realpath(repo)
    _, common_raw, _ = git(real_repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = os.path.realpath(common_raw.strip())
    if base_ref:
        branch, sha_hint = parse_branch_ref(base_ref)
        if branch:
            rc, tip_out, _ = git(real_repo, "show-ref", "--verify", "--hash", "refs/heads/" + branch, check=False)
            if rc != 0:
                raise ValueError("base branch not found: %s" % branch)
            tip = tip_out.strip()
            rc, res_out, _ = git(real_repo, "rev-parse", "--verify", "%s^{commit}" % sha_hint.lower(), check=False)
            if rc != 0 or not res_out.strip().startswith(sha_hint.lower()) or res_out.strip() != tip:
                raise ValueError("base ref stale or invalid: %s (current tip %s@%s)" % (base_ref, branch, tip))
            sha = tip
        else:
            branch = base_ref
            rc, tip_out, _ = git(real_repo, "show-ref", "--verify", "--hash", "refs/heads/" + branch, check=False)
            if rc != 0:
                raise ValueError("base branch not found: %s" % branch)
            sha = tip_out.strip()
    else:
        rc, sym_out, _ = git(real_repo, "symbolic-ref", "--short", "HEAD", check=False)
        if rc != 0 or not sym_out.strip():
            raise ValueError("repository %s is detached; pass explicit --base <branch|branch@sha>" % real_repo)
        branch = sym_out.strip()
        _, sha_out, _ = git(real_repo, "rev-parse", "--verify", "HEAD")
        sha = sha_out.strip()
    return {"repo": real_repo, "common": common, "branch": branch, "sha": sha, "ref": "%s@%s" % (branch, sha)}


def _branch_exists(repo, branch):
    rc, _, _ = git(repo, "show-ref", "--verify", "--quiet", "refs/heads/" + branch, check=False)
    return rc == 0


def _sanitize_branch_part(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-.") or "stream"


def create_worktree(repo, wt_root, tid, stream_id, base_sha, branch_name=None):
    """Create a linked worktree and branch from pinned base_sha. Returns {worktree, branch}."""
    real_repo = os.path.realpath(repo)
    wt_dir = os.path.realpath(os.path.join(wt_root, tid, _sanitize_branch_part(stream_id)))
    os.makedirs(os.path.dirname(wt_dir), exist_ok=True)
    if branch_name is None:
        cand = "wt/" + _sanitize_branch_part(stream_id)
        branch_name = cand if not _branch_exists(real_repo, cand) else "wt/%s-%s" % (
            _sanitize_branch_part(tid), _sanitize_branch_part(stream_id)
        )
    git(real_repo, "worktree", "add", "-b", branch_name, wt_dir, base_sha)
    return {"worktree": os.path.realpath(wt_dir), "branch": branch_name}


def create_integration_worktree(repo, wt_root, tid, base_sha, branch_name):
    """Create a fresh, dedicated linked worktree for integration landing."""
    wt_dir = os.path.join(wt_root, tid, "_integration")
    os.makedirs(os.path.dirname(wt_dir), exist_ok=True)
    git(repo, "worktree", "add", "-b", branch_name, wt_dir, base_sha)
    return checkout_info(wt_dir)


def check_stream_worktree(cwd, base, branch=None):
    _, common, _ = policy.require_linked_worktree(cwd)
    info = checkout_info(cwd)
    if (os.path.realpath(common) != base["common"] or not info["branch"]
            or info["branch"] == base["branch"] or (branch and info["branch"] != branch)):
        raise ValueError("expected a separate linked worktree on the stream branch in the target repository: %s" % cwd)
    if not is_ancestor(cwd, base["sha"], info["head"]):
        raise ValueError("worktree %s does not descend from BASE %s" % (cwd, base["ref"]))
    return info


def checkout_info(wt_dir):
    """Inspect a worktree: top path, current branch, HEAD sha, ref=branch@sha, clean bool."""
    real_dir = os.path.realpath(wt_dir)
    rc, top_out, err = git(real_dir, "rev-parse", "--show-toplevel", check=False)
    if rc != 0:
        raise RuntimeError("not a git worktree: %s (%s)" % (real_dir, err.strip()))
    top = os.path.realpath(top_out.strip())
    rc, br_out, _ = git(top, "symbolic-ref", "HEAD", check=False)
    branch = br_out.strip()[len("refs/heads/"):] if rc == 0 and br_out.strip().startswith("refs/heads/") else None
    _, head_out, _ = git(top, "rev-parse", "--verify", "HEAD")
    head = head_out.strip()
    _, st_out, _ = git(top, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    lines = [ln for ln in st_out.splitlines() if ln.strip()]
    return {
        "worktree": top,
        "branch": branch,
        "head": head,
        "ref": ("%s@%s" % (branch, head)) if branch else None,
        "clean": len(lines) == 0,
        "status_lines": lines,
    }


def is_ancestor(repo, old_sha, new_sha):
    rc, _, _ = git(repo, "merge-base", "--is-ancestor", old_sha, new_sha, check=False)
    return rc == 0


def diff_stat(repo, base_sha, head_sha):
    rc, out, _ = git(repo, "diff", "--stat", "%s..%s" % (base_sha, head_sha), check=False)
    return out.strip() if rc == 0 else ""


def _tree_patch(repo, base_sha, head):
    _, out, _ = git(repo, "-c", "core.quotePath=true", "diff", "--raw", "--no-abbrev", "--no-renames",
                    "--no-relative", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
                    base_sha, head, "--")
    return set(out.splitlines())


def check_integration_assembly(repo, base_sha, head, tips):
    """Require only reviewed histories and merges containing exactly their patches."""
    checked = {base_sha: set()}
    for tip in tips:
        if not is_ancestor(repo, tip, head):
            raise RuntimeError("assembly is missing reviewed input %s" % tip)
        checked[tip] = _tree_patch(repo, base_sha, tip)

    excluded = ["^" + parent for parent in checked]
    _, history, _ = git(repo, "rev-list", "--parents", "--reverse", "--topo-order", head, *excluded, "--")
    for line in history.splitlines():
        commit, *parents = line.split()
        if len(parents) < 2 or any(parent not in checked for parent in parents):
            raise RuntimeError("assembly contains unreviewed ancestry at %s" % commit)
        expected = set().union(*(checked[parent] for parent in parents))
        if _tree_patch(repo, base_sha, commit) != expected:
            raise RuntimeError("assembly tree differs from reviewed patches at %s" % commit)
        checked[commit] = expected
    if head not in checked or not is_ancestor(repo, base_sha, head):
        raise RuntimeError("assembly does not descend from pinned inputs")


def merge_streams(int_wt, base_sha, stream_entries, expected_head):
    """Assemble verified stream tips in the dedicated worktree at its recorded head.

    Fast-forward a single stream. For multiple streams, try an octopus merge before serial merges.
    """
    info = checkout_info(int_wt)
    if not info["clean"] or info["head"] != expected_head:
        return {"ok": False, "error": "assembly checkout changed: %s" % int_wt, "conflicts": []}
    if not stream_entries:
        return {"ok": False, "error": "no streams to merge", "conflicts": []}

    if info["head"] != base_sha:
        git(int_wt, "reset", "--keep", base_sha)

    if len(stream_entries) == 1:
        tip = stream_entries[0]["head"]
        rc, _, err = git(int_wt, "merge", "--ff-only", "--no-overwrite-ignore", tip, check=False)
        if rc == 0:
            after = checkout_info(int_wt)
            return {"ok": True, "head": after["head"], "ref": after["ref"], "branch": after["branch"], "conflicts": []}
        return {"ok": False, "error": "fast-forward failed: %s" % err.strip(), "conflicts": []}

    heads = [s["head"] for s in stream_entries]
    msg = "Integrate streams: %s" % ", ".join(s["id"] for s in stream_entries)
    rc, _, _ = git(int_wt, "merge", "--no-ff", "--no-overwrite-ignore", "-m", msg, *heads, check=False)
    if rc == 0:
        after = checkout_info(int_wt)
        return {"ok": True, "head": after["head"], "ref": after["ref"], "branch": after["branch"], "conflicts": []}

    # Abort octopus attempt and try serial --no-ff merges.
    git(int_wt, "merge", "--abort", check=False)
    git(int_wt, "reset", "--keep", base_sha)
    for s in stream_entries:
        rc, out, err = git(int_wt, "merge", "--no-ff", "--no-overwrite-ignore", "-m",
                           "Integrate stream %s" % s["id"], s["head"], check=False)
        if rc != 0:
            _, cf_out, _ = git(int_wt, "diff", "--name-only", "--diff-filter=U", check=False)
            conflicts = [c.strip() for c in cf_out.splitlines() if c.strip()]
            git(int_wt, "merge", "--abort", check=False)
            git(int_wt, "reset", "--keep", base_sha)
            return {
                "ok": False,
                "error": "merge conflict integrating stream %s: %s" % (s["id"], err.strip() or out.strip()),
                "stream": s["id"],
                "conflicts": conflicts,
            }
    after = checkout_info(int_wt)
    return {"ok": True, "head": after["head"], "ref": after["ref"], "branch": after["branch"], "conflicts": []}


def create_review_trial(repo, wt_root, tid, sid, attempt, base_sha, entries):
    path = os.path.join(wt_root, tid, ".review", "%s-%d" % (sid, attempt))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    git(repo, "worktree", "add", "--detach", path, base_sha)
    result = merge_streams(path, base_sha, entries, expected_head=base_sha)
    if not result["ok"]:
        raise RuntimeError(result["error"])
    return path


def remove_worktree(repo, wt_path, branch=None, force=False):
    """Remove a linked worktree (and optionally delete its branch) cleanly."""
    real_repo = os.path.realpath(repo)
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(wt_path)
    rc, _, err = git(real_repo, *args, check=False)
    if rc != 0:
        return False, err.strip()
    if branch:
        git(real_repo, "branch", "-D" if force else "-d", branch, check=False)
    return True, ""
