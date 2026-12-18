"""Automated Git linked-worktree, branch, and integration assembly helpers (Python 3.8+ stdlib)."""
from contextlib import ExitStack
import importlib.util
import os
import re
import subprocess
import tempfile

from . import policy, state, supervisor

_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def clean_git_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_GRAFT_FILE=os.devnull,
        GIT_NO_LAZY_FETCH="1",
        GIT_ADVICE="0",
        GIT_AUTHOR_NAME=os.environ.get("GIT_AUTHOR_NAME") or "quintet-rt",
        GIT_AUTHOR_EMAIL=os.environ.get("GIT_AUTHOR_EMAIL") or "quintet-rt@local.invalid",
        GIT_COMMITTER_NAME=os.environ.get("GIT_COMMITTER_NAME") or "quintet-rt",
        GIT_COMMITTER_EMAIL=os.environ.get("GIT_COMMITTER_EMAIL") or "quintet-rt@local.invalid",
    )
    if extra:
        env.update(extra)
    return env


def git(cwd, *args, check=True, env_extra=None, binary=False, pass_fds=()):
    r = subprocess.run(
        ["git", "-C", cwd] + list(args),
        env=clean_git_env(env_extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=not binary, errors=None if binary else "surrogateescape",
        pass_fds=state.ADVANCE_FDS.get() + pass_fds,
        timeout=60,
    )
    if check and r.returncode != 0:
        detail = r.stderr.strip() or r.stdout.strip()
        raise RuntimeError("git %s failed in %s: %s" % (" ".join(args), cwd, os.fsdecode(detail)))
    return r.returncode, r.stdout, r.stderr


_PLACEMENT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                               "skills", "verification", "scripts", "worktree-placement.py")
_placement_spec = importlib.util.spec_from_file_location("quintet_worktree_placement", _PLACEMENT_PATH)
if _placement_spec is None or _placement_spec.loader is None:
    raise ImportError("cannot load worktree placement helper from %s" % _PLACEMENT_PATH)
placement_rules = importlib.util.module_from_spec(_placement_spec)
_placement_spec.loader.exec_module(placement_rules)


def project_root(path, *, required=False):
    return placement_rules.project_root(path, git, required=required)


def default_worktree_root(repo):
    """Return the primary checkout's canonical worktree root without creating it."""
    return placement_rules.Placement(repo, git=git).canonical_root


def validate_state_root(project, state_root, *, worktree_root=None):
    placement_rules.validate_state_root(project, os.path.realpath(state_root), git, worktree_root=worktree_root)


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


def create_worktree(repo, wt_root, tid, stream_id, base_sha, branch_name=None):
    placement = placement_rules.Placement(repo, wt_root, git)
    path = placement.path(tid, "stream", stream_id)
    branch = branch_name or placement_rules.stream_branch(tid, stream_id)
    with placement.locked():
        return placement.create(path, base_sha, branch=branch)


def create_integration_worktree(repo, wt_root, path, base_sha, branch_name, operation):
    """Create the branch by compare-and-swap and identify it on resume by its reflog."""
    placement = placement_rules.Placement(repo, wt_root, git)
    ref = "refs/heads/" + branch_name
    marker = "quintet create " + operation
    with placement.locked():
        found = placement.prepare(path, base_sha, branch=branch_name, recover=True, existing_branch=True)
        if not _branch_exists(repo, branch_name):
            git(repo, "update-ref", "--create-reflog", "-m", marker, ref, base_sha, "0" * len(base_sha))
        _, reflog, _ = git(repo, "reflog", "show", "-1", "--format=%H%x09%gs", ref)
        if reflog.strip() != base_sha + "\t" + marker:
            raise RuntimeError("integration branch changed during creation: %s" % branch_name)
        if not found:
            placement.add(path, base_sha, branch=branch_name, existing_branch=True)


def integration_candidate(repo, base, entries, operation, timestamp):
    """Build an immutable candidate without touching the integration index or branch."""
    if len(entries) == 1:
        return entries[0]["head"]
    head = base
    env = {key: "%d +0000" % timestamp for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE")}
    env.update(GIT_AUTHOR_NAME="quintet-rt", GIT_AUTHOR_EMAIL="quintet-rt@local.invalid",
               GIT_COMMITTER_NAME="quintet-rt", GIT_COMMITTER_EMAIL="quintet-rt@local.invalid")
    with tempfile.TemporaryDirectory(prefix="qrt-assembly-") as tmp:
        index_env = dict(env, GIT_INDEX_FILE=os.path.join(tmp, "index"))
        for entry in entries:
            tip = entry["head"]
            try:
                git(repo, "-c", "core.sparseCheckout=false", "-c", "core.splitIndex=false",
                    "read-tree", "-i", "-m", base, head, tip, env_extra=index_env)
                _, tree, _ = git(repo, "write-tree", env_extra=index_env)
            except RuntimeError as exc:
                raise RuntimeError("merge failed integrating stream %s: %s" % (entry["id"], exc)) from exc
            _, commit, _ = git(repo, "commit-tree", tree.strip(), "-p", head, "-p", tip, "-m",
                               "Integrate stream %s\n\nQuintet-Operation: %s" % (entry["id"], operation), env_extra=env)
            head = commit.strip()
    return head


def assembly_reflogs(cwd, branch):
    result = []
    for name in ("HEAD", "refs/heads/" + branch):
        _, out, _ = git(cwd, "reflog", "show", "-1", "--format=%H%x09%gs", name)
        result.append(out.strip())
    return result


def apply_integration_candidate(cwd, candidate, operation, from_head, branch, from_reflogs):
    info = checkout_info(cwd)
    if (not info["clean"] or info["head"] != from_head or info["branch"] != branch
            or assembly_reflogs(cwd, branch) != from_reflogs):
        raise RuntimeError("integration changed before applying the candidate: %s" % cwd)
    _, changed, _ = git(cwd, "diff", "--name-only", "-z", "--no-renames", "--no-relative", "--diff-filter=AMT",
                        "HEAD", candidate, "--", binary=True)
    paths = {p for p in changed.rstrip(b"\0").split(b"\0") if p}
    if paths:
        ancestors = set()
        for p in paths:
            idx = p.find(b"/")
            while idx != -1:
                ancestors.add(p[:idx])
                idx = p.find(b"/", idx + 1)
        _, ignored, _ = git(cwd, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
                            binary=True)
        for raw in ignored.rstrip(b"\0").split(b"\0") if ignored else ():
            if not raw:
                continue
            path = raw.rstrip(b"/")
            if path in paths or path in ancestors:
                raise RuntimeError("integration would overwrite ignored path: %s" % os.fsdecode(raw))
            idx = path.find(b"/")
            while idx != -1:
                if path[:idx] in paths:
                    raise RuntimeError("integration would overwrite ignored path: %s" % os.fsdecode(raw))
                idx = path.find(b"/", idx + 1)
    git(cwd, "-c", "core.logAllRefUpdates=true", "reset", "--keep", candidate,
        env_extra={"GIT_REFLOG_ACTION": "quintet assemble " + operation})


def check_stream_worktree(cwd, base, branch=None, *, check_status=False):
    _, common, _ = policy.require_linked_worktree(cwd)
    info = placement_rules.verify_checkout(base["repo"], cwd, git)
    if (os.path.realpath(common) != base["common"] or not info["branch"]
            or info["branch"] == base["branch"] or (branch and info["branch"] != branch)):
        raise ValueError("expected a separate linked worktree on the stream branch in the target repository: %s" % cwd)
    if not is_ancestor(cwd, base["sha"], info["head"]):
        raise ValueError("worktree %s does not descend from BASE %s" % (cwd, base["ref"]))
    return checkout_info(cwd) if check_status else info


def checkout_info(wt_dir, *, check_status=True):
    """Read a worktree's branch and HEAD, with optional porcelain status."""
    real_dir = os.path.realpath(wt_dir)
    rc, top_out, err = git(real_dir, "rev-parse", "--show-toplevel", check=False)
    if rc != 0:
        raise RuntimeError("not a git worktree: %s (%s)" % (real_dir, err.strip()))
    top = os.path.realpath(top_out.strip())
    rc, br_out, _ = git(top, "symbolic-ref", "HEAD", check=False)
    branch = br_out.strip()[len("refs/heads/"):] if rc == 0 and br_out.strip().startswith("refs/heads/") else None
    _, head_out, _ = git(top, "rev-parse", "--verify", "HEAD")
    head = head_out.strip()
    info = {"worktree": top, "branch": branch, "head": head,
            "ref": ("%s@%s" % (branch, head)) if branch else None}
    if check_status:
        _, status, _ = git(top, "-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=all",
                           "--ignore-submodules=none")
        lines = [line for line in status.splitlines() if line.strip()]
        info.update(clean=not lines, status_lines=lines)
    return info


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


def review_trial_path(base, wt_root, tid, sid, attempt):
    placement = placement_rules.Placement(base["repo"], wt_root, git)
    return placement.path(tid, "review", sid, attempt, legacy=True)


def create_review_trial(base, wt_root, path, candidate):
    placement = placement_rules.Placement(base["repo"], wt_root, git)
    with placement.locked():
        return placement.create(path, candidate, recover=True)


def check_review_trial(base, path, candidate):
    _, common, _ = policy.require_linked_worktree(path)
    info = placement_rules.verify_checkout(base["repo"], path, git)
    if (os.path.realpath(common) != base["common"] or info["branch"] is not None
            or (candidate is not None and info["head"] != candidate)):
        raise RuntimeError("review trial does not match prepared commit: %s" % path)
    return info


def remove_worktree(repo, wt_path, expected_ref, integrated_head, check_clean):
    """Remove a clean, integrated checkout and keep its branch."""
    try:
        placement = placement_rules.Placement(repo, git=git)
        with placement.locked(), ExitStack() as cleanup:
            lease = supervisor._worktree_lease(placement.common, wt_path, "worktree-cleanup")
            cleanup.callback(os.close, lease)
            branch, expected = parse_branch_ref(expected_ref)
            if not branch:
                return False, "missing verified stream REF for cleanup: %s" % wt_path
            _, tip, _ = git(repo, "show-ref", "--verify", "--hash", "refs/heads/" + branch)
            if tip.strip() != expected or not is_ancestor(repo, expected, integrated_head):
                return False, "stream branch no longer matches the integrated REF: %s" % expected_ref
            info = placement_rules.verify_checkout(repo, wt_path, git, allow_absent=True)
            if info is None:
                return True, ""
            if info["ref"] != expected_ref:
                return False, "worktree no longer matches the integrated stream REF: %s" % wt_path
            check_clean(info)
            _, others, _ = git(wt_path, "ls-files", "--others", "-z", binary=True)
            if others:
                return False, "worktree contains untracked or ignored files: %s" % wt_path
            if placement_rules.verify_checkout(repo, wt_path, git)["ref"] != expected_ref:
                return False, "worktree moved during cleanup: %s" % wt_path
            rc, _, err = git(repo, "worktree", "remove", "--", wt_path, check=False, pass_fds=(lease,))
            return rc == 0, err.strip()
    except (policy.Blocked, ValueError, RuntimeError, OSError) as exc:
        return False, str(exc)
