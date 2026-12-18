#!/usr/bin/env python3
"""Place and verify Quintet linked Git worktrees (Python 3.8+ stdlib)."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _quintet_common import clean_git_env  # noqa: E402


TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
STREAM_ID = re.compile(r"[A-Za-z0-9_.-]{1,80}")
EXCLUDE_LINE = b"/.wt/"


def run_git(cwd, *args, check=True, binary=False):
    env = clean_git_env(drop_all_git=True)
    result = subprocess.run(["git", "-C", cwd, *args], env=env, capture_output=True)
    if check and result.returncode:
        raise RuntimeError("git %s failed in %s: %s" % (
            " ".join(args), cwd, os.fsdecode(result.stderr or result.stdout).strip()))
    if binary:
        return result.returncode, result.stdout, result.stderr
    return result.returncode, os.fsdecode(result.stdout), os.fsdecode(result.stderr)


def _line(value):
    return value[:-1] if value.endswith("\n") else value


def _inside(path, parent):
    return os.path.commonpath((path, parent)) == parent


def _location(path, git):
    try:
        rc, top, _ = git(path, "rev-parse", "--show-toplevel", check=False, binary=True)
    except FileNotFoundError:
        return None
    if rc:
        return None
    _, git_dir, _ = git(path, "rev-parse", "--absolute-git-dir", binary=True)
    _, common, _ = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", binary=True)
    return tuple(os.path.realpath(_line(os.fsdecode(item))) for item in (top, git_dir, common))


def _linked_metadata(path, git_dir):
    dotgit = os.path.join(path, ".git")
    backlink = os.path.join(git_dir, "gitdir")
    for file in (dotgit, backlink, os.path.join(git_dir, "HEAD")):
        if not stat.S_ISREG(os.lstat(file).st_mode):
            raise RuntimeError("linked worktree metadata must be a regular file: %s" % file)
    with open(backlink, "rb") as handle:
        linked = _line(os.fsdecode(handle.read()))
    if not linked or os.path.realpath(os.path.join(git_dir, linked)) != dotgit:
        raise RuntimeError("linked worktree metadata points to a different checkout: %s" % path)


def _registrations(repo, git):
    _, raw, _ = git(repo, "worktree", "list", "--porcelain", "-z", binary=True)
    for record in raw.rstrip(b"\0").split(b"\0\0"):
        fields = dict(os.fsdecode(item).partition(" ")[::2] for item in record.split(b"\0"))
        if "worktree" in fields:
            fields["worktree"] = os.path.realpath(fields["worktree"])
            yield fields


def project_root(path, git=run_git, *, required=False):
    """Resolve a worktree or subdirectory to its primary checkout."""
    path = os.path.realpath(path)
    if not os.path.isdir(path):
        raise ValueError("project is not a directory: %s" % path)
    info = _location(path, git)
    if info is None:
        if required:
            raise ValueError("project needs a non-bare Git checkout: %s" % path)
        return path
    top, git_dir, common = info
    if git_dir == common:
        return top
    registrations = list(_registrations(top, git))
    registration = next((item for item in registrations if item["worktree"] == top), None)
    if not registration or "prunable" in registration:
        raise ValueError("linked checkout is unregistered or stale: %s" % top)
    _linked_metadata(top, git_dir)
    primary = registrations[0]
    root = primary.get("worktree")
    if root and "bare" not in primary:
        if _location(root, git) == (root, common, common):
            return root
        if root == common:
            # Git lists the metadata directory for a primary initialized with --separate-git-dir.
            for parent in Path(top).parents:
                ancestor = str(parent)
                if (parent / ".git").is_file() and _location(ancestor, git) == (ancestor, common, common):
                    return ancestor
    raise ValueError("cannot locate the primary checkout from %s; pass its path explicitly (--project or --repo)" % top)


def validate_state_root(project, state_root, git=run_git, *, worktree_root=None):
    project = project_root(project, git)
    if _location(project, git) is None:
        return
    for root in (os.path.join(project, ".wt"), worktree_root):
        if root and (_inside(state_root, root) or _inside(root, state_root)):
            raise ValueError("runtime state and worktree roots must be disjoint: %s and %s" % (state_root, root))
    for item in _registrations(project, git):
        path = item["worktree"]
        if path != project and _inside(state_root, path):
            raise ValueError("runtime state must be outside linked worktrees: %s" % path)


def task_id(value):
    if not isinstance(value, str) or not TASK_ID.fullmatch(value):
        raise ValueError("invalid task id %r" % (value,))
    return value


def stream_id(value, *, legacy=False):
    if isinstance(value, str):
        if legacy and re.fullmatch(r"[A-Za-z0-9_.-]+", value) and value not in (".", ".."):
            return value
        if STREAM_ID.fullmatch(value) and value.lower() not in (".", "..", ".git", "_integration", "integration", ".review"):
            return value
    raise ValueError("invalid stream id %r" % (value,))


def _ref_part(value):
    if value.startswith(".") or value.endswith((".", ".lock")) or ".." in value:
        return "%" + value.encode("ascii").hex()
    return value


def stream_branch(task, stream):
    return "wt/%s/%s" % (_ref_part(task_id(task)), _ref_part(stream_id(stream)))


def integration_branch(task):
    return "integration/" + _ref_part(task_id(task))


def _absolute(path):
    if not isinstance(path, (str, os.PathLike)) or not os.fspath(path) or ".." in Path(path).parts:
        raise ValueError("invalid worktree path: %r" % (path,))
    return os.path.abspath(path)


def _directories(path):
    """Check existing path components without resolving links. Return the deepest directory."""
    dest = Path(path)
    deepest = dest.anchor
    for part in (*reversed(dest.parents), dest):
        try:
            mode = part.lstat().st_mode
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(mode):
            raise ValueError("worktree path component is a symlink or is not a directory: %s" % part)
        deepest = str(part)
    return deepest


def _checkout(repo, common, path, registration, git):
    if not registration or "prunable" in registration or "bare" in registration or _directories(path) != path:
        raise RuntimeError("missing or stale linked worktree registration: %s" % path)
    info = _location(path, git)
    if not info or info[0] != path or info[1] == common or info[2] != common:
        raise RuntimeError("invalid linked worktree in %s: %s" % (repo, path))
    _linked_metadata(path, info[1])
    _, sha, _ = git(path, "rev-parse", "--verify", "HEAD^{commit}")
    rc, branch_ref, _ = git(path, "symbolic-ref", "-q", "HEAD", check=False)
    ref = _line(branch_ref) if rc == 0 else None
    branch = ref[len("refs/heads/"):] if ref and ref.startswith("refs/heads/") else None
    sha = _line(sha)
    if (sha != registration.get("HEAD") or ref != registration.get("branch")
            or (branch is None and "detached" not in registration)):
        raise RuntimeError("linked worktree HEAD or branch disagrees with its Git registration: %s" % path)
    return {"worktree": path, "branch": branch, "head": sha,
            "ref": "%s@%s" % (branch, sha) if branch else None}


def registration_at(repo, path, git=run_git):
    return next((item for item in _registrations(repo, git) if item["worktree"] == path), None)


def verify_checkout(repo, path, git=run_git, *, allow_absent=False):
    path = _absolute(path)
    _, _, common = _location(repo, git)
    registration = registration_at(repo, path, git)
    if allow_absent and registration is None and _directories(path) != path:
        return None
    return _checkout(repo, common, path, registration, git)


class Placement:
    def __init__(self, repo, root=None, git=run_git):
        self.git = git
        self.repo = project_root(repo, git, required=True)
        _, _, self.common = _location(self.repo, git)
        self.canonical_root = os.path.join(self.repo, ".wt")
        self.root = self.canonical_root if root is None else _absolute(root)

    def path(self, task, kind, stream=None, attempt=None, *, legacy=False):
        parent = os.path.join(self.root, task_id(task))
        if kind == "integration":
            return os.path.join(parent, "_integration")
        stream = stream_id(stream, legacy=legacy)
        if kind == "stream":
            return os.path.join(parent, stream)
        if kind != "review" or type(attempt) is not int or attempt < 1:
            raise ValueError("review requires a positive integer attempt")
        return os.path.join(parent, ".review", "%s-%d" % (stream, attempt))

    @contextmanager
    def locked(self):
        lock = os.path.join(self.common, "quintet-worktrees.lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("worktree lock is not a regular file: %s" % lock)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def validate_root(self, registrations=None):
        closest = _directories(self.root)
        if registrations is None:
            registrations = list(_registrations(self.repo, self.git))
        for item in registrations:
            other = item["worktree"]
            if other != self.repo and _inside(self.root, other):
                raise ValueError("worktree root is inside a linked checkout or stale registration: %s" % other)
        containing = _location(closest, self.git)
        if (self.root != self.canonical_root and (_inside(self.root, self.repo) or containing)
                or self.root == self.canonical_root and containing and containing[0] != self.repo
                or _inside(self.root, self.common)):
            raise ValueError("worktree root must be %s or outside existing Git checkouts and metadata: %s" % (
                self.canonical_root, self.root))

    def check_commit(self, commit):
        if self.root != self.canonical_root:
            return
        _, indexed, _ = self.git(self.repo, "ls-files", "-z", "--", ".wt", binary=True)
        if indexed:
            raise ValueError("canonical worktree root .wt is tracked in the primary index")
        rc, _, _ = self.git(self.repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
        for revision in (("HEAD", commit) if rc == 0 else (commit,)):
            _, tracked, _ = self.git(self.repo, "ls-tree", "--full-tree", "-z", revision, "--", ".wt", binary=True)
            if tracked:
                raise ValueError("canonical worktree root .wt is tracked in %s" % revision)

    def _exclude(self, path):
        if self.root != self.canonical_root:
            return
        info = os.path.join(self.common, "info")
        _directories(info)
        os.makedirs(info, exist_ok=True)
        exclude = os.path.join(info, "exclude")
        data, mode = b"", None
        if os.path.lexists(exclude):
            mode = os.lstat(exclude).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("Git info/exclude is not a regular file: %s" % exclude)
            with open(exclude, "rb") as handle:
                data = handle.read()
        if EXCLUDE_LINE not in data.splitlines():
            with tempfile.NamedTemporaryFile(dir=info, prefix="quintet-exclude-", delete=False) as handle:
                temp = handle.name
                try:
                    if mode is not None:
                        os.fchmod(handle.fileno(), stat.S_IMODE(mode))
                    handle.write(data + (b"\n" if data and not data.endswith(b"\n") else b"") + EXCLUDE_LINE + b"\n")
                    handle.flush()
                    os.replace(temp, exclude)
                finally:
                    if os.path.exists(temp):
                        os.unlink(temp)
        for directory in (self.root, path):
            relative = os.path.relpath(directory, self.repo) + "/"
            rc, _, err = self.git(self.repo, "check-ignore", "--no-index", "-q", "--", relative, check=False)
            if rc:
                raise ValueError("canonical worktree path is not effectively ignored: %s%s" % (
                    directory, " (%s)" % err.strip() if err.strip() else ""))

    def check_branch(self, branch):
        if (not isinstance(branch, str) or branch.startswith("-")
                or self.git(self.repo, "check-ref-format", "refs/heads/" + branch, check=False)[0]):
            raise ValueError("invalid worktree branch: %r" % branch)

    def check_new_branch(self, branch):
        self.check_branch(branch)
        self._require_available_branch(branch)

    def _require_available_branch(self, branch):
        ref = "refs/heads/" + branch
        _, refs, _ = self.git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads")
        if any(ref == old or ref.startswith(old + "/") or old.startswith(ref + "/") for old in refs.splitlines()):
            raise RuntimeError("worktree branch conflicts with an existing branch: %s" % branch)

    def task_reservation(self, task):
        directory = os.path.join(self.common, "quintet-worktree-tasks")
        _directories(directory)
        return os.path.join(directory, task_id(task))

    def check_task(self, task, binding, authorized_paths, *, existing_task=False):
        """Detect other tasks, including worktrees created before reservations existed."""
        reservation = self.task_reservation(task)
        if os.path.lexists(reservation):
            if not stat.S_ISREG(os.lstat(reservation).st_mode):
                raise ValueError("invalid task worktree reservation: %s" % reservation)
            with open(reservation, encoding="utf-8") as handle:
                current = json.load(handle)
            if current == binding or (existing_task and current.get("state") == binding["state"]):
                return True
            raise ValueError("worktree task namespace is already reserved: %s" % task)
        parent = os.path.join(self.root, task)
        authorized = set(authorized_paths)
        for item in _registrations(self.repo, self.git):
            path = item["worktree"]
            if _inside(path, parent) and path not in authorized:
                raise ValueError("worktree task namespace already contains a registration: %s" % path)
        if _directories(parent) == parent:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if entry.path not in authorized:
                        raise ValueError("worktree task namespace already contains a path: %s" % entry.path)
        return False

    def reserve_task(self, task, binding):
        reservation = self.task_reservation(task)
        parent = os.path.dirname(reservation)
        os.makedirs(parent, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent) as handle:
            json.dump(binding, handle)
            handle.flush()
            os.link(handle.name, reservation)

    def prepare(self, path, commit, *, branch=None, recover=False, existing_branch=False):
        """Check a destination before a Git mutation. Caller holds the common lock."""
        if _absolute(path) != path or not _inside(path, self.root) or path == self.root:
            raise ValueError("worktree destination is outside its bound root: %s" % path)
        registrations = list(_registrations(self.repo, self.git))
        self.validate_root(registrations)
        closest = _directories(path)
        containing = _location(closest, self.git)
        if closest != path and containing and containing[0] != self.repo:
            raise ValueError("worktree destination is inside another Git checkout: %s" % containing[0])
        self.check_commit(commit)
        if branch is not None:
            self.check_branch(branch)
        matched = None
        for item in registrations:
            other = item["worktree"]
            if other == path:
                matched = item
            elif ((other != self.repo and _inside(path, other)) or _inside(other, path)
                  or (branch and item.get("branch") == "refs/heads/" + branch)):
                raise RuntimeError("worktree destination or branch overlaps a registered worktree: %s" % other)
        if matched:
            if not recover:
                raise RuntimeError("worktree destination is already registered (possibly stale): %s" % path)
            info = _checkout(self.repo, self.common, path, matched, self.git)
            if info["branch"] != branch or info["head"] != commit:
                raise RuntimeError("registered worktree does not match the prepared branch and commit: %s" % path)
            self._exclude(path)
            return info
        if closest == path:
            raise RuntimeError("worktree destination already exists: %s" % path)
        if branch and not existing_branch:
            self._require_available_branch(branch)
        self._exclude(path)
        return None

    def create(self, path, commit, *, branch=None, recover=False, existing_branch=False):
        """Add a checkout after preparing the destination under the common lock."""
        found = self.prepare(path, commit, branch=branch, recover=recover, existing_branch=existing_branch)
        return found or self.add(path, commit, branch=branch, existing_branch=existing_branch)

    def add(self, path, commit, *, branch=None, existing_branch=False):
        """Add a checkout whose destination was checked under the current lock."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        options = (["--detach"] if branch is None else [] if existing_branch else ["-b", branch])
        target = branch if existing_branch else commit
        self.git(self.repo, "worktree", "add", *options, "--", path, target)
        info = verify_checkout(self.repo, path, self.git)
        if info["branch"] != branch or info["head"] != commit:
            raise RuntimeError("created worktree does not match the requested branch and commit: %s" % path)
        return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.getcwd(), help="project checkout or subdirectory")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("project", help="print the primary project directory")
    create = commands.add_parser("create")
    create.add_argument("kind", choices=("stream", "integration", "review"))
    create.add_argument("--root", help="explicit external worktree root (default: primary checkout/.wt)")
    create.add_argument("--task", required=True)
    create.add_argument("--stream")
    create.add_argument("--attempt", type=int)
    verify = commands.add_parser("verify")
    verify.add_argument("--path", required=True)
    for command in (create, verify):
        command.add_argument("--commit", required=True, help="pinned commit SHA")
        command.add_argument("--branch", help="branch name (omit for a detached review checkout)")
    args = parser.parse_args()
    try:
        if args.command == "project":
            print(project_root(args.repo))
            return
        if not re.fullmatch(r"[a-fA-F0-9]{7,64}", args.commit):
            raise ValueError("--commit must be a pinned commit SHA")
        repo = project_root(args.repo, required=True)
        _, raw, _ = run_git(repo, "rev-parse", "--verify", "--end-of-options", args.commit.lower() + "^{commit}")
        commit = _line(raw)
        if args.command == "verify":
            info = verify_checkout(repo, args.path)
            if info["head"] != commit or info["branch"] != args.branch:
                raise RuntimeError("worktree does not match the requested branch and commit: %s" % args.path)
        else:
            placement = Placement(repo, args.root)
            path = placement.path(args.task, args.kind, args.stream, args.attempt)
            branch = args.branch
            if args.kind == "stream":
                branch = branch or stream_branch(args.task, args.stream)
            elif args.kind == "integration":
                branch = branch or integration_branch(args.task)
            elif branch is not None:
                raise ValueError("review worktrees are detached")
            with placement.locked():
                info = placement.create(path, commit, branch=branch)
        print(json.dumps(info, sort_keys=True))
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, "%s\n" % exc)


if __name__ == "__main__":
    main()
