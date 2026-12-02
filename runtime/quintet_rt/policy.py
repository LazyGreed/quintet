"""Fail-closed sandbox policy: bubblewrap argv, scratch credential home, env allowlist."""
import contextlib
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

try:
    import pwd
except ImportError:  # non-POSIX: the sandbox is Linux-only anyway
    pwd = None

RUN = "/run"  # tmpfs'd inside the sandbox: host unix sockets (docker, dbus, ssh agents...) live under it
CRED_MAX = 1 << 20  # largest credential file accepted for write-back (bytes)
SCRATCH = "/tmp/qhome"  # where the per-session scratch home appears inside the sandbox
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy")
GUARD_VARS = ("QUINTET_WORKER", "QUINTET_SESSION_DIR")  # recursion-guard markers: any non-empty value counts as set
NETWORK_POLICY = ("not enforced: the sandbox shares the host network namespace (bwrap --share-net), so a worker has "
                  "the same network access as the operator, including loopback services and abstract unix sockets; "
                  "only HTTP(S)/ALL_PROXY variables are passed through. Nothing here restricts or audits network use.")
GIT_POLICY = ("Every role can read the repository (git log/diff/status work, even when the repo lives under a hidden "
              "HOME). Felix needs a LINKED worktree (cwd/.git is a file); the main checkout is refused. Felix may write "
              "the stream worktree, the shared objects/ and its own worktrees/<id>/ dir. refs/ and logs/ are a "
              "PRIVATE per-session copy: git commit works, but only the ref of the branch that was checked out at "
              "dispatch (refs/heads/<branch>) is written back to the real repository when the session ends, and any "
              "existing commit is accepted for it (history of that branch can be rewritten). A change to any other ref "
              "is discarded and reported as a policy_violation error (session status failed), and so is a re-aimed or "
              "non-regular HEAD (restored). The logs/ copy (reflogs) is not audited: it is discarded and never written "
              "back, so reflog edits have no effect and are not reported; the real reflog only gets the supervisor's "
              "own entry for the branch write-back. objects/ stays shared read-write: corrupting or planting objects "
              "is not detected. hooks/, config, info/, packed-refs, config.worktree and the worktree's .git pointer, "
              "commondir and gitdir files are read-only. Global git config is not visible (HOME is a scratch dir), so "
              "commits need identity via env or -c. Network: " + NETWORK_POLICY)


class Blocked(Exception):
    """Policy or capability refusal (CLI exit 3). There is no unsandboxed fallback or override."""


def inside(path, root):
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def find_bwrap():
    return shutil.which("bwrap") if sys.platform.startswith("linux") else None


def git_dirs(cwd):
    """(git_dir, common_dir) realpaths for the worktree at cwd, or None when cwd is not in a git repo."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--git-dir", "--git-common-dir"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = r.stdout.decode().split("\n")
    if r.returncode != 0 or len(lines) < 2 or not lines[0] or not lines[1]:
        return None
    return tuple(os.path.realpath(os.path.join(cwd, x)) for x in lines[:2])


def _passwd_home():
    try:
        return pwd.getpwuid(os.getuid()).pw_dir if pwd else None
    except (KeyError, OSError):
        return None


def masked_dirs(home=None):
    """Directories that can hold credentials, hidden behind an empty tmpfs: $HOME, the passwd-database home (they
    differ when HOME is overridden), /root, /run/user/*."""
    out = []
    for h in (home or os.path.expanduser("~"), _passwd_home()):
        h = os.path.realpath(h) if h else ""
        if h not in ("", "/"):
            out.append(h)
    out += [d for d in ["/root"] + sorted(glob.glob("/run/user/*")) if os.path.isdir(d)]
    return [d for i, d in enumerate(out) if d not in out[:i]]


def _real_exe(argv0, path):
    exe = argv0 if os.sep in argv0 else shutil.which(argv0, path=path)
    return os.path.abspath(exe) if exe and os.path.exists(exe) else None


def exposure(argv, extra, masks, path=None):
    """Paths under a masked dir that the harness needs to start, to be re-exposed read-only: the directory it was
    found in, its resolved install tree (the dir above bin/ when that is at least two levels below the mask, so
    ~/.local/bin never drags in all of ~/.local), its #! interpreter likewise, plus adapter-declared extras."""
    found, exes = [], [_real_exe(argv[0], path)]
    if exes[0]:
        try:
            with open(exes[0], "rb") as f:
                first = f.readline(256).decode("utf-8", "replace")
        except OSError:
            first = ""
        if first.startswith("#!"):
            parts = first[2:].split()
            if parts and os.path.basename(parts[0]) == "env":
                parts = [x for x in parts[1:] if not x.startswith("-")]
            if parts:
                exes.append(_real_exe(parts[0], path))
    for e in filter(None, exes):
        real = os.path.realpath(e)
        d = os.path.dirname(real)
        up = os.path.dirname(d)
        deep = any(inside(up, m) and os.path.relpath(up, m).count(os.sep) >= 1 for m in masks)
        found += [os.path.dirname(e), up if os.path.basename(d) == "bin" and deep else d]
    found += [os.path.realpath(os.path.expanduser(x)) for x in extra or ()]
    out = []
    for d in found:
        if os.path.exists(d) and any(inside(d, m) for m in masks) and d not in out:
            out.append(d)
    return out


def _ro_if_exists(*paths):
    a = []
    for p in paths:
        if os.path.exists(p):
            a += ["--ro-bind", p, p]
    return a


def require_linked_worktree(cwd):
    """(gitdir, common, branch) for a Felix cwd, which must be the root of a LINKED git worktree (cwd/.git is a
    file). The main checkout (.git is a directory), a subdirectory and a non-repo are refused: their shared git dir
    cannot be confined per stream. branch is None for a detached HEAD."""
    cwd = os.path.realpath(cwd)
    dotgit = os.path.join(cwd, ".git")
    if not os.path.isfile(dotgit) or os.path.islink(dotgit):
        raise Blocked("write roles need a linked git worktree (`git worktree add`): %s has no .git file (main "
                      "checkout, subdirectory or not a repository)" % cwd)
    dirs = git_dirs(cwd)
    if not dirs or dirs[0] == dirs[1]:
        raise Blocked("write roles need a linked git worktree: %s is not one" % cwd)
    kind = read_head(dirs[0])[0]
    if kind != "f":
        raise Blocked("write roles need a regular HEAD file in the worktree git dir %s (found %s); a link or "
                      "directory there is how a previous worker could aim the supervisor's writes elsewhere"
                      % (dirs[0], {"l": "a symlink", "x": "a non-regular file", "-": "nothing"}[kind]))
    return dirs[0], dirs[1], head_branch(dirs[0])


def read_head(gitdir):
    """The gitdir's HEAD as ("f", bytes), or (kind, None) when it is missing ("-"), a symlink ("l") or anything that
    is not a regular file ("x"). Never follows a link: everything inside a worker-writable gitdir is attacker-chosen
    (a link there would turn a supervisor read or write into a read or write of an arbitrary host file)."""
    path = os.path.join(gitdir, "HEAD")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "-", None
    except OSError:
        return "x", None
    if stat.S_ISLNK(st.st_mode):
        return "l", None
    if not stat.S_ISREG(st.st_mode):
        return "x", None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return "x", None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "x", None
        return "f", os.read(fd, _REF_MAX)
    except OSError:
        return "x", None
    finally:
        os.close(fd)


def head_branch(gitdir):
    """Branch name HEAD points at (refs/heads/<name>), or None when detached/unreadable/not a regular file."""
    kind, data = read_head(gitdir)
    head = data.decode("utf-8", "replace").strip() if kind == "f" else ""
    return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else None


def git_binds(access, cwd, gitdir, common, private=None):
    """Git mounts, to follow the cwd bind. EVERY role gets the common dir read-only (it may sit under a hidden HOME or
    outside the cwd), so git log/diff/status work. Felix (linked worktree only; anything else is Blocked) additionally
    gets rw: objects/ and its own worktrees/<id>/ dir.

    Ref protection (M1). A per-branch bind (only refs/heads/<own> + its reflog rw, the rest of refs/ and logs/ ro) was
    tried under real bwrap and cannot work: `git commit` creates refs/heads/<own>.lock next to the ref and a read-only
    parent dir yields "Unable to create '.../refs/heads/<own>.lock': Read-only file system"; binding the whole
    refs/heads dir rw would again expose every branch. So refs/ and logs/ are bound from PRIVATE per-session copies
    (see private_git): git commit works, nothing reaches the real repo through them, and the supervisor afterwards
    diffs the private refs against the copy it started from. Only refs/heads/<own branch> is written back (via
    `git update-ref`, compare-and-swap); any other change is discarded and reported as a policy_violation. Without
    `private` the refs and logs stay read-only (commits fail, nothing can move). hooks/, config, info/, packed-refs,
    config.worktree and the pointer files that could re-aim git at attacker-chosen config/hooks are forced
    read-only afterwards (later mounts win).

    Known limits, deliberately not enforced (documented in GIT_POLICY):
    * Own-branch write-back accepts ANY existing commit. The supervisor only checks that the new value is a commit
      that exists in the object store and updates refs/heads/<own> compare-and-swap from the value seen at
      dispatch. It does not require a fast-forward, so a worker can rewrite the history of its own branch (reset,
      amend, rebase) and drop commits from it; the old tip stays recoverable from the reflog and the object store.
    * The shared objects/ stays read-write (git commit has to write there, and objects are content-addressed
      and shared by every worktree). A worker can therefore plant, delete or corrupt objects, add
      objects/info/alternates, or fill the disk, and nothing here detects it. Only the refs are audited.

    Everything inside the gitdir bound rw is worker-controlled, links and special files included; supervisor-side
    code must go through read_head / PrivateGit (no-follow) and never open a path there with a plain open()."""
    write, linked = access == "write", gitdir != common
    if write and not linked:
        raise Blocked("write roles need a linked git worktree; %s is not one" % cwd)
    a = []
    if linked or not inside(common, cwd):
        a += ["--ro-bind", common, common]
    if not write:
        return a + _ro_if_exists(*{os.path.join(d, "config.worktree") for d in (gitdir, common)})
    d = os.path.join(common, "objects")
    if os.path.isdir(d):
        a += ["--bind", d, d]
    for n in ("refs", "logs"):
        d = os.path.join(common, n)
        if private and os.path.isdir(d) and private.get(n):
            a += ["--bind", private[n], d]
    a += ["--bind", gitdir, gitdir]
    a += _ro_if_exists(*[os.path.join(common, n) for n in ("hooks", "config", "info", "packed-refs")])
    a += _ro_if_exists(*[os.path.join(gitdir, n) for n in ("commondir", "gitdir")])
    dotgit = os.path.join(cwd, ".git")
    if os.path.isfile(dotgit):
        a += _ro_if_exists(dotgit)
    # config.worktree is read when extensions.worktreeConfig is on: pin it. A missing file is overlaid with
    # /dev/null (bwrap leaves an empty read-only placeholder) so it cannot be created either.
    for cw in sorted({os.path.join(gitdir, "config.worktree"), os.path.join(common, "config.worktree")}):
        if os.path.exists(cw):
            a += ["--ro-bind", cw, cw]
        elif os.path.dirname(cw) == gitdir:
            a += ["--ro-bind", "/dev/null", cw]
    return a


_HEX_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_REF_MAX = 4096


def _read_ref(path):
    """("f", bytes) for a regular ref file, read without following a link (a worker could swap the file for a link
    between the lstat and the read); ("x", None) otherwise."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ("x", None)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ("x", None)
        return ("f", os.read(fd, _REF_MAX))
    except OSError:
        return ("x", None)
    finally:
        os.close(fd)


def _snapshot_refs(root):
    """{relative path: ("f", bytes) | ("l", target) | ("x", None)} for every non-lock entry under a refs tree."""
    out = {}
    for dp, dns, fns in os.walk(root, followlinks=False):
        for n in dns + fns:
            full = os.path.join(dp, n)
            rel = os.path.relpath(full, root)
            if n.endswith(".lock"):
                continue
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("l", os.readlink(full))
            elif stat.S_ISREG(st.st_mode):
                if st.st_size > _REF_MAX:
                    out[rel] = ("x", None)
                else:
                    out[rel] = _read_ref(full)
            elif not stat.S_ISDIR(st.st_mode):
                out[rel] = ("x", None)
    return out


class PrivateGit:
    """Per-session private copies of the shared git refs/ and logs/ (see git_binds) plus the baseline needed to
    audit them afterwards."""

    def __init__(self, common, gitdir, sdir):
        self.common, self.gitdir = common, gitdir
        self.branch = head_branch(gitdir)
        self.root = os.path.join(sdir, "gitpriv")
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root, mode=0o700)
        self.binds = {}
        for n in ("refs", "logs"):
            src = os.path.join(common, n)
            if os.path.isdir(src):
                dst = os.path.join(self.root, n)
                shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns("*.lock"))
                self.binds[n] = dst
        self.before = _snapshot_refs(self.binds["refs"]) if "refs" in self.binds else {}
        self.head_before = self._head()
        if self.head_before[0] != "f":
            raise Blocked("HEAD of %s is not a regular file" % self.gitdir)
        self.old = self._host_ref(self.branch) if self.branch else None

    def _head(self):
        return read_head(self.gitdir)

    def _remove(self, path):
        """Remove whatever the worker left at path WITHOUT following it: a link is unlinked itself, a directory
        is removed as a tree (rmtree never follows links inside it)."""
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(path)
        else:
            os.unlink(path)

    def _restore_head(self, data):
        """Put the dispatch-time HEAD back. Never writes through HEAD: the content goes to a fresh HEAD.qrt.tmp
        (O_EXCL|O_NOFOLLOW, after removing whatever the worker left under that name) and is renamed over HEAD, which
        replaces a planted link, directory or file itself rather than its target."""
        head, tmp = os.path.join(self.gitdir, "HEAD"), os.path.join(self.gitdir, "HEAD.qrt.tmp")
        self._remove(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                st = os.lstat(head)
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(head)  # rename cannot replace a directory with a file
            except FileNotFoundError:
                pass
            os.replace(tmp, head)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_COMMITTER_NAME="quintet-rt", GIT_COMMITTER_EMAIL="quintet-rt@localhost")
        return subprocess.run(["git", "--git-dir", self.common] + list(args), env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

    def _host_ref(self, branch):
        r = self._git("rev-parse", "--verify", "-q", "refs/heads/" + branch)
        return r.stdout.decode().strip() if r.returncode == 0 else ""

    def finish(self):
        """Audit the private refs, write back the own branch, restore a re-aimed HEAD. Returns (violations, notes):
        violations are policy_violation messages (changes discarded); notes are non-violation problems."""
        violations, notes = [], []
        now = _snapshot_refs(self.binds["refs"]) if "refs" in self.binds else {}
        own = ("heads/" + self.branch) if self.branch else None
        for rel in sorted(set(self.before) | set(now)):
            if rel == own or self.before.get(rel) == now.get(rel):
                continue
            what = "deleted" if rel not in now else "created" if rel not in self.before else "modified"
            violations.append("ref refs/%s was %s (only the worktree's own branch may change; change discarded)" % (rel, what))
        kind, data = self._head()
        if (kind, data) != self.head_before:
            before = self.head_before[1]
            if kind != "f":
                msg = "HEAD was replaced by %s (restored)" % {"l": "a symlink", "x": "a non-regular file",
                                                              "-": "nothing (deleted)"}[kind]
            elif before.startswith(b"ref:") or data.startswith(b"ref:"):
                msg = "HEAD was re-aimed away from its dispatch-time target (restored)"
            else:
                msg = None  # detached HEAD moved by commits: the normal case, nothing to restore
            if msg:
                violations.append(msg)
                try:
                    self._restore_head(before)
                except OSError as e:
                    notes.append("could not restore HEAD: %s" % e)
        if own and self.before.get(own) != now.get(own):
            cur = now.get(own)
            new = cur[1].decode("ascii", "replace").strip() if cur and cur[0] == "f" else None
            if new is None or not _HEX_RE.fullmatch(new):
                violations.append("own branch ref refs/%s was deleted or made unreadable (change discarded)" % own)
            elif self._git("cat-file", "-e", new + "^{commit}").returncode != 0:
                violations.append("own branch ref refs/%s points at a non-commit (change discarded)" % own)
            elif new != self._host_ref(self.branch):
                r = self._git("update-ref", "-m", "quintet-rt: felix session", "refs/" + own, new, self.old)
                if r.returncode != 0:
                    notes.append("could not update refs/%s to %s (the branch moved on the host during the session?): %s; "
                                 "the commits are in the object store" % (own, new, r.stderr.decode(errors="replace").strip()))
        return violations, notes

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def resolver_paths():
    """Name-resolution files that live under /run (systemd-resolved, NetworkManager...): re-exposed read-only
    individually so the sockets next to them stay hidden."""
    cands = [os.path.realpath("/etc/resolv.conf")] + [os.path.join(RUN, "systemd", "resolve", n)
                                                      for n in ("stub-resolv.conf", "resolv.conf")]
    out = []
    for c in cands:
        if inside(c, RUN) and os.path.isfile(c) and not os.path.islink(c) and c not in out:
            out.append(c)
    return out


def check_cwd(cwd, home=None):
    """Refuse a cwd that is, or contains, a credential dir: re-exposing it would leak everything. Returns the masks."""
    cwd, masks = os.path.realpath(cwd), masked_dirs(home)
    for m in masks:
        if inside(m, cwd):
            raise Blocked("worker cwd %s contains %s, which holds credentials; use a narrower cwd" % (cwd, m))
    return masks


def sandbox_argv(access, cwd, bwrap, state_root=None, scratch_real=None, git=None, expose=(), home=None, private=None,
                 accounts=()):
    """bwrap prefix. Mount order matters (later wins): ro root, tmpfs over /tmp and /run (host sockets), the
    resolver files, tmpfs over HOME,/root,/run/user/* and the state dir, read-only re-exposure of harness install
    trees, tmpfs over configured account dirs outside the masked home, the cwd (rw only for write access), scratch
    home, git binds."""
    cwd = os.path.realpath(cwd)
    masks = check_cwd(cwd, home)
    acct_masks = []
    for acct in accounts or ():
        if not acct:
            continue
        d = os.path.realpath(acct)
        if d == "/":
            raise Blocked("refusing to mask '/' as an account directory")
        if inside(d, cwd):
            raise Blocked("operator-owned account path %s lies inside the worker cwd %s" % (d, cwd))
        if not inside(d, RUN) and not any(inside(d, m) for m in masks) and os.path.isdir(d) and d not in acct_masks:
            acct_masks.append(d)
    a = [bwrap, "--die-with-parent", "--unshare-all", "--share-net", "--ro-bind", "/", "/",
         "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", RUN]
    for p in resolver_paths():
        a += ["--ro-bind", p, p]
    for m in masks:
        if not inside(m, RUN):  # already hidden by the /run tmpfs
            a += ["--tmpfs", m]
    if state_root:
        a += ["--tmpfs", os.path.realpath(state_root)]  # hide other sessions' journals and credentials
    for d in expose:
        a += ["--ro-bind", d, d]
    for d in acct_masks:
        a += ["--tmpfs", d]
    a += ["--bind" if access == "write" else "--ro-bind", cwd, cwd]  # also re-exposes cwd under a tmpfs
    if scratch_real:
        a += ["--bind", scratch_real, SCRATCH]
    if git:
        a += git_binds(access, cwd, git[0], git[1], private)
    return a + ["--chdir", cwd, "--"]


def probe_write(bwrap, access, target):
    """Try to write inside the sandbox; True if the file got written."""
    argv = sandbox_argv(access, target, bwrap) + ["/bin/sh", "-c", 'echo x > "$0/probe"', target]
    try:
        subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return os.path.exists(os.path.join(target, "probe"))


def check():
    """Write-denial probe. ok only if bwrap works (write allowed for write access) AND a read-only
    role cannot write."""
    if not sys.platform.startswith("linux"):
        return {"ok": False, "bwrap": None, "reason": "sandboxing requires Linux (bubblewrap); platform is " + sys.platform}
    bw = find_bwrap()
    if not bw:
        return {"ok": False, "bwrap": None, "reason": "bwrap (bubblewrap) not found in PATH"}
    d = tempfile.mkdtemp(prefix="qrt-probe-")
    try:
        try:
            ok = probe_write(bw, "read", d)
        except Blocked as e:
            return {"ok": False, "bwrap": bw, "reason": str(e)}
        if ok:
            return {"ok": False, "bwrap": bw, "reason": "read-only write-denial probe unexpectedly succeeded"}
        if not probe_write(bw, "write", d):
            return {"ok": False, "bwrap": bw, "reason": "bwrap unusable: sandbox could not run (positive control failed)"}
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return {"ok": True, "bwrap": bw, "reason": None}


def _sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _account_lock_path(src):
    """Per-account lock path outside the account dir, keyed by its canonical realpath."""
    base = os.environ.get("XDG_STATE_HOME") or ""
    if not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".local", "state")
    locks = os.path.join(base, "quintet", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    key = hashlib.sha256(os.path.realpath(src).encode("utf-8")).hexdigest()[:24]
    return os.path.join(locks, "acct-" + key + ".lock")


@contextlib.contextmanager
def _account_lock(src):
    """Exclusive flock serializing credential reads and write-backs for one account directory."""
    fd = os.open(_account_lock_path(src), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def seed_scratch(sdir, cred, account):
    """Fresh 0700 home holding only the adapter's allowlisted credential files."""
    home = os.path.join(sdir, "home")
    os.makedirs(home, exist_ok=True)
    os.chmod(home, 0o700)
    src = account or (os.path.expanduser(cred.default_dir) if cred.default_dir else "")
    seeded = {}
    for name in cred.files:
        if "/" in name or name in ("", ".", ".."):
            raise Blocked("invalid credential file name %r" % name)
    if src and os.path.isdir(src):
        with _account_lock(src):
            for name in cred.files:
                p = os.path.join(src, name)
                if os.path.isfile(p):
                    with open(p, "rb") as f:
                        data = f.read()
                    fd = os.open(os.path.join(home, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
                    seeded[name] = hashlib.sha256(data).hexdigest()
    return home, src, seeded


def _read_regular(path):
    """Contents of a regular, single-link file of at most CRED_MAX bytes, opened without following symlinks.
    ValueError describes the refusal; FileNotFoundError means absent."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("not a regular file")
    if st.st_nlink != 1:
        raise ValueError("hard-linked file")
    if st.st_size > CRED_MAX:
        raise ValueError("larger than %d bytes" % CRED_MAX)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise ValueError("cannot open without following symlinks: %s" % e)
    with os.fdopen(fd, "rb") as f:
        st2 = os.fstat(f.fileno())
        if not stat.S_ISREG(st2.st_mode) or st2.st_nlink != 1 or (st2.st_dev, st2.st_ino) != (st.st_dev, st.st_ino):
            raise ValueError("file changed while being read")
        data = f.read(CRED_MAX + 1)
    if len(data) > CRED_MAX:
        raise ValueError("larger than %d bytes" % CRED_MAX)
    return data


def writeback(home, src, cred, seeded, refused=None):
    """Copy credentials the harness refreshed back to the source dir. The scratch home is writable by the (untrusted)
    worker, so every file is lstat-checked (regular, one link, size cap), opened with O_NOFOLLOW, parsed when it is
    JSON, and only written when its content changed. Under a per-account flock, compare-and-swap verifies the
    destination has not changed since seeding; if it did, a refresh conflict is recorded and the newer destination is
    kept. The destination is replaced atomically (temp file + rename) and never when it is a symlink or not a regular
    file. Refusals are appended to `refused` as "name: reason"."""
    refused = [] if refused is None else refused
    if not src or not os.path.isdir(src):
        return []
    candidates = []
    for name in cred.files:
        if "/" in name or name in ("", ".", ".."):
            refused.append("%s: invalid credential file name" % name)
            continue
        p = os.path.join(home, name)
        try:
            data = _read_regular(p)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            refused.append("%s: %s" % (name, e))
            continue
        if hashlib.sha256(data).hexdigest() == seeded.get(name):
            continue  # unchanged
        if name.endswith(".json"):
            try:
                json.loads(data.decode("utf-8"))
            except ValueError:
                refused.append("%s: not valid JSON" % name)
                continue
        candidates.append((name, data))
    if not candidates:
        return []
    changed = []
    with _account_lock(src):
        for name, data in candidates:
            dest = os.path.join(src, name)
            try:
                cur = _read_regular(dest)
                cur_sha = hashlib.sha256(cur).hexdigest()
            except FileNotFoundError:
                cur_sha = None
            except ValueError as e:
                msg = ("destination is not a regular file (symlink or special file)"
                       if "not a regular file" in str(e) else "destination %s" % e)
                refused.append("%s: %s" % (name, msg))
                continue
            except OSError as e:
                refused.append("%s: destination unreadable: %s" % (name, e))
                continue
            if cur_sha != seeded.get(name):
                refused.append("%s: refresh conflict (destination changed since seeding)" % name)
                continue
            fd, tmp = tempfile.mkstemp(dir=src, prefix=".%s.qrt-" % name)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, dest)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            changed.append(name)
    return changed


def clean_env(cred, adapter_env, sid=None):
    """Allowlisted ambient env + adapter env; HOME and the harness config dir point at the scratch home."""
    env = {k: os.environ[k] for k in ENV_ALLOW + tuple(cred.api_env) if k in os.environ}
    env.update(adapter_env or {})
    env["HOME"] = SCRATCH
    env[cred.env_var] = SCRATCH
    env["QUINTET_WORKER"] = "1"  # recursion guard (see guard_marker)
    env["QUINTET_SESSION_DIR"] = sid or "1"  # second marker: marks "this process runs inside a quintet-rt session"
    return env


def guard_marker(environ=None):
    """Name of the first recursion-guard variable that is set to ANY non-empty value ("0" and "false" count), else
    None. Workers must never dispatch, resume or cancel sessions."""
    environ = os.environ if environ is None else environ
    for v in GUARD_VARS:
        if environ.get(v):
            return v
    return None


def credential_values(home, cred, env=()):
    """Literal secret strings to redact: string values inside the scratch-home credential files (JSON leaves, or the
    lines/whole content of other files) plus the passed-through provider API key values."""
    out = set()

    def leaves(x):
        if isinstance(x, str):
            out.add(x)
        elif isinstance(x, dict):
            for v in x.values():
                leaves(v)
        elif isinstance(x, list):
            for v in x:
                leaves(v)
    for name in cred.files:
        try:
            raw = _read_regular(os.path.join(home, name)).decode("utf-8", "replace")
        except (OSError, ValueError):
            continue
        try:
            leaves(json.loads(raw))
        except ValueError:
            out.add(raw.strip())
            out.update(l.strip() for l in raw.splitlines())
    for k in cred.api_env:
        if k in env:
            out.add(env[k])
    return {v for v in out if isinstance(v, str) and len(v) >= 8}


def _comps(pattern):
    p = pattern.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return [c for c in p.split("/") if c not in ("", ".")]


def _comp_overlap(x, y):
    gx, gy = any(c in x for c in "*?["), any(c in y for c in "*?[")
    if gx and gy:
        return True  # two globs: assume they can match a common name
    if gx:
        return fnmatch.fnmatchcase(y, x)
    if gy:
        return fnmatch.fnmatchcase(x, y)
    return x == y


def owned_overlap(a, b):
    """Conservative: could two --owned path patterns (literal paths, directories or globs) name a common file? A path
    also covers everything beneath it, and `**` matches any depth."""
    ca, cb = _comps(a), _comps(b)
    for x, y in zip(ca, cb):
        if x == "**" or y == "**":
            return True
        if not _comp_overlap(x, y):
            return False
    return True  # equal up to the shorter one: one is an ancestor directory of (or equal to) the other


def restrictions(role_access, adapter, sandbox_ok):
    """What is actually enforced for a role+harness, by mechanism."""
    fs = "unavailable (sandbox blocked)"
    if sandbox_ok:
        fs = "enforced: writes confined to the linked worktree + git objects/ + its worktrees/<id> dir; refs/logs are a private copy and only the own branch ref is written back; HOME and /run sockets hidden" if role_access == "write" else "enforced: read-only filesystem; HOME and /run sockets hidden"
    return {"tool_restriction": adapter.tool_restriction(role_access),
            "filesystem_restriction": fs,
            "network_restriction": "none (" + NETWORK_POLICY + ")",
            "advisory": "prompt header states role, access and the no-delegation rule"}
