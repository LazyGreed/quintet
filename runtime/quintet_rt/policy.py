"""Fail-closed sandbox policy: bubblewrap argv, scratch credential home, env allowlist."""
import glob
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

SCRATCH = "/tmp/qhome"  # where the per-session scratch home appears inside the sandbox
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy")
GIT_POLICY = ("Felix may write the stream worktree plus the shared git objects/, refs/, logs/ and its own "
              "worktrees/<id>/ dir; hooks/, config, info/, packed-refs and the worktree's .git pointer, commondir and "
              "gitdir files are read-only. Refs of OTHER branches and worktrees stay writable (objects/refs are shared): "
              "that is verified by the gates, not enforced by the sandbox. Global git config is not visible (HOME is a "
              "scratch dir), so commits need identity via env or -c.")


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


def masked_dirs(home=None):
    """Directories that can hold credentials, hidden behind an empty tmpfs: the real HOME, /root, /run/user/*."""
    home = os.path.realpath(home or os.path.expanduser("~"))
    out = [home] if home not in ("/", "") else []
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


def git_binds(cwd, gitdir, common):
    """Narrow write access for felix. Linked worktree: rw objects/refs/logs and worktrees/<id>, with the pointer
    files that could re-aim git at attacker-chosen config/hooks forced read-only. Plain checkout (git dir is the
    common dir): the dir is rw for HEAD/index, with hooks, config, info and packed-refs forced read-only."""
    a = []
    if gitdir == common:
        if not inside(common, cwd):
            a += ["--bind", common, common]
        return a + _ro_if_exists(*[os.path.join(common, n) for n in ("hooks", "config", "info", "packed-refs",
                                                                     "config.worktree")])
    for n in ("objects", "refs", "logs"):
        d = os.path.join(common, n)
        if os.path.isdir(d):
            a += ["--bind", d, d]
    a += ["--bind", gitdir, gitdir]
    a += _ro_if_exists(*[os.path.join(gitdir, n) for n in ("commondir", "gitdir", "config.worktree")])
    dotgit = os.path.join(cwd, ".git")
    if os.path.isfile(dotgit):
        a += _ro_if_exists(dotgit)
    return a


def check_cwd(cwd, home=None):
    """Refuse a cwd that is, or contains, a credential dir: re-exposing it would leak everything. Returns the masks."""
    cwd, masks = os.path.realpath(cwd), masked_dirs(home)
    for m in masks:
        if inside(m, cwd):
            raise Blocked("worker cwd %s contains %s, which holds credentials; use a narrower cwd" % (cwd, m))
    return masks


def sandbox_argv(access, cwd, bwrap, state_root=None, scratch_real=None, git=None, expose=(), home=None):
    """bwrap prefix. Mount order matters (later wins): ro root, tmpfs over HOME,/root,/run/user/* and the state dir,
    read-only re-exposure of harness install trees, the cwd (rw only for write access), scratch home, git binds."""
    cwd = os.path.realpath(cwd)
    masks = check_cwd(cwd, home)
    a = [bwrap, "--die-with-parent", "--unshare-all", "--share-net", "--ro-bind", "/", "/",
         "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for m in masks:
        a += ["--tmpfs", m]
    if state_root:
        a += ["--tmpfs", os.path.realpath(state_root)]  # hide other sessions' journals and credentials
    for d in expose:
        a += ["--ro-bind", d, d]
    a += ["--bind" if access == "write" else "--ro-bind", cwd, cwd]  # also re-exposes cwd under a tmpfs
    if scratch_real:
        a += ["--bind", scratch_real, SCRATCH]
    if access == "write" and git:
        a += git_binds(cwd, git[0], git[1])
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
        p = os.path.join(src, name) if src else ""
        if p and os.path.isfile(p):
            with open(p, "rb") as f:
                data = f.read()
            fd = os.open(os.path.join(home, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            seeded[name] = _sha(os.path.join(home, name))
    return home, src, seeded


def writeback(home, src, cred, seeded):
    """Copy credentials back to the source dir only if they changed during the session."""
    if not src or not os.path.isdir(src):
        return []
    changed = []
    for name in cred.files:
        p = os.path.join(home, name)
        if os.path.isfile(p) and _sha(p) != seeded.get(name):
            tmp = os.path.join(src, ".%s.qrt-tmp" % name)
            with open(p, "rb") as f:
                data = f.read()
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, os.path.join(src, name))
            changed.append(name)
    return changed


def clean_env(cred, adapter_env):
    """Allowlisted ambient env + adapter env; HOME and the harness config dir point at the scratch home."""
    env = {k: os.environ[k] for k in ENV_ALLOW + tuple(cred.api_env) if k in os.environ}
    env.update(adapter_env or {})
    env["HOME"] = SCRATCH
    env[cred.env_var] = SCRATCH
    env["QUINTET_WORKER"] = "1"  # recursion guard
    return env


def restrictions(role_access, adapter, sandbox_ok):
    """What is actually enforced for a role+harness, by mechanism."""
    fs = "unavailable (sandbox blocked)"
    if sandbox_ok:
        fs = "enforced: writes confined to cwd + git objects/refs/logs/worktree dir; HOME hidden" if role_access == "write" else "enforced: read-only filesystem; HOME hidden"
    return {"tool_restriction": adapter.tool_restriction(role_access),
            "filesystem_restriction": fs,
            "network_restriction": "none (network shared; provider API access required)",
            "advisory": "prompt header states role, access and the no-delegation rule"}
