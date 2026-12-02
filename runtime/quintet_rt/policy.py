"""Trusted host execution. Workers are local processes with the operator's access.

Engineering guards that stay: linked worktrees for write roles, exclusive --owned claims,
worktree leases, the recursion guard, log redaction, and a small accidental-destruction
cwd check. Git ref compare-and-swap is not reimplemented: restoring other branches after
the fact races concurrent legitimate writers.
"""
import fnmatch
import json
import os
import stat
import subprocess

try:
    import pwd
except ImportError:
    pwd = None

CRED_MAX = 1 << 20  # largest credential file whose contents are loaded for redaction
GUARD_VARS = ("QUINTET_WORKER", "QUINTET_SESSION_DIR")  # recursion-guard markers: any non-empty value counts as set
NETWORK_POLICY = ("not enforced: workers are trusted local processes and share the operator's network, "
                  "including loopback services and abstract unix sockets. Nothing here restricts or audits "
                  "network use.")
GIT_POLICY = ("Workers are trusted local processes. Git ref compare-and-swap is not used: a post-hoc restore "
              "of other branches races concurrent legitimate writers. Felix needs a LINKED worktree (cwd/.git is "
              "a file); the main checkout is refused. Exclusive --owned claims and the worktree lease are the "
              "write isolation. Read roles are not write-leased. Network: " + NETWORK_POLICY)
_REF_MAX = 4096


class Blocked(Exception):
    """Policy or capability refusal (CLI exit 3)."""


def inside(path, root):
    p, r = os.path.realpath(path), os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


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
    is not a regular file ("x"). Never follows a link: a link there would turn a supervisor read into a read of an
    arbitrary host file."""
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


def check_cwd(cwd, home=None):
    """Refuse a worker cwd that is the filesystem root or that contains a home directory.

    This is an accidental-destruction guard, not a mount mask. `home` is an extra directory some callers still pass.
    """
    cwd = os.path.realpath(cwd)
    if cwd == os.path.realpath("/"):
        raise Blocked("worker cwd %s is the filesystem root; use a narrower cwd" % cwd)
    homes = []
    for h in (os.environ.get("HOME"), os.path.expanduser("~"), _passwd_home(), "/root",
              "/run/user/%d" % os.getuid(), home):
        if not h:
            continue
        h = os.path.realpath(h)
        if h and h != os.path.realpath("/") and h not in homes:
            homes.append(h)
    for m in homes:
        if inside(m, cwd):
            raise Blocked("worker cwd %s contains %s; use a narrower cwd" % (cwd, m))


def _read_regular(path):
    """Contents of a regular file of at most CRED_MAX bytes, opened without following symlinks."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("not a regular file")
    if st.st_size > CRED_MAX:
        raise ValueError("larger than %d bytes" % CRED_MAX)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise ValueError("cannot open without following symlinks: %s" % e)
    with os.fdopen(fd, "rb") as f:
        data = f.read(CRED_MAX + 1)
    if len(data) > CRED_MAX:
        raise ValueError("larger than %d bytes" % CRED_MAX)
    return data


def clean_env(cred, adapter_env, sid=None, account=None):
    """The parent environment, plus adapter extras and the recursion-guard markers.

    A bound account selects that directory as the harness config dir. With no account, the host config dir is left
    as inherited (or unset). Nothing here copies credentials or points HOME at a scratch path.
    """
    env = dict(os.environ)
    env.update(adapter_env or {})
    if account and getattr(cred, "env_var", None):
        env[cred.env_var] = account
    env["QUINTET_WORKER"] = "1"
    env["QUINTET_SESSION_DIR"] = sid or "1"
    return env


def guard_marker(environ=None):
    """Name of the first recursion-guard variable that is set to ANY non-empty value ("0" and "false" count), else
    None. Workers must never dispatch, resume or cancel sessions."""
    environ = os.environ if environ is None else environ
    for v in GUARD_VARS:
        if environ.get(v):
            return v
    return None


def credential_dir(cred, env=None, account=None, cwd=None):
    """Resolve the harness config directory relative to the worker's cwd."""
    env = os.environ if env is None else env
    inherited = env.get(cred.env_var) if cred.env_var else None
    root = account or inherited or cred.default_dir
    return os.path.realpath(os.path.join(cwd or os.getcwd(), os.path.expanduser(root))) if root else None


def credential_values(cred, env=None, account=None, cwd=None):
    """Read literal secrets for redaction from the selected account or inherited harness config."""
    env = os.environ if env is None else env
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

    root = credential_dir(cred, env, account, cwd)
    if root:
        for name in getattr(cred, "files", ()) or ():
            if "/" in name or name in ("", ".", ".."):
                continue
            try:
                raw = _read_regular(os.path.join(root, name)).decode("utf-8", "replace")
            except (OSError, ValueError):
                continue
            try:
                leaves(json.loads(raw))
            except ValueError:
                out.add(raw.strip())
                out.update(l.strip() for l in raw.splitlines())
    for k in getattr(cred, "api_env", ()) or ():
        if k in env and env[k]:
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


def binding_problem(adapter, permissions, account):
    if permissions == "bypass" and adapter.capabilities().get("bypass_supported") is False:
        return "adapter %s does not support permission bypass" % adapter.name
    if account and not adapter.credential_spec().env_var:
        return "adapter %s does not support account directory selection" % adapter.name
    return None


def restrictions(role_access, adapter, permissions="role"):
    """What is actually enforced for a role+harness. There is no mount and no network filter."""
    if role_access == "write":
        fs = ("none: the process has the host filesystem; dispatch still requires a linked worktree, "
              "exclusive --owned claims, and a cwd that is not the filesystem root and does not contain "
              "a home directory or runtime.json")
    else:
        fs = "none: read-only role runs on the host filesystem; cwd must not be the filesystem root or contain a home directory"
    return {"tool_restriction": adapter.tool_restriction(role_access, permissions),
            "filesystem_restriction": fs,
            "network_restriction": "none (" + NETWORK_POLICY + ")",
            "advisory": "prompt header states role, access and the no-delegation rule"}
