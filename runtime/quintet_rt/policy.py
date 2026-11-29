"""Fail-closed sandbox policy: bubblewrap argv, scratch credential home, env allowlist."""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

SCRATCH = "/tmp/qhome"  # where the per-session scratch home appears inside the sandbox
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy")
GIT_POLICY = ("The sandbox only confines writes to the worker cwd and the git common dir; git operations "
              "beyond committing in the stream worktree (branch/ref edits, other worktrees' refs, pushes) "
              "are not enforced by the runtime.")


class Blocked(Exception):
    """Policy or capability refusal (CLI exit 3). There is no unsandboxed fallback or override."""


def inside(path, root):
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def find_bwrap():
    return shutil.which("bwrap") if sys.platform.startswith("linux") else None


def git_common_dir(cwd):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--git-common-dir"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.decode().strip()
    return os.path.realpath(os.path.join(cwd, out)) if r.returncode == 0 and out else None


def sandbox_argv(access, cwd, bwrap, state_root=None, scratch_real=None, git_common=None):
    """bwrap prefix. Everything is read-only except the scratch home and (write access) cwd + git common dir."""
    cwd = os.path.realpath(cwd)
    a = [bwrap, "--die-with-parent", "--unshare-all", "--share-net", "--ro-bind", "/", "/",
         "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    if state_root:
        a += ["--tmpfs", os.path.realpath(state_root)]  # hide other sessions' journals and credentials
    if scratch_real:
        a += ["--bind", scratch_real, SCRATCH]
    if access == "write":
        a += ["--bind", cwd, cwd]
        if git_common and not inside(git_common, cwd):
            a += ["--bind", git_common, git_common]
    else:
        a += ["--ro-bind", cwd, cwd]  # re-expose cwd when it lives under the /tmp tmpfs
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
        if probe_write(bw, "read", d):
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
        fs = "enforced: writes confined to cwd + git common dir" if role_access == "write" else "enforced: read-only filesystem"
    return {"tool_restriction": adapter.tool_restriction(role_access),
            "filesystem_restriction": fs,
            "network_restriction": "none (network shared; provider API access required)",
            "advisory": "prompt header states role, access and the no-delegation rule"}
