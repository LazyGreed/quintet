#!/usr/bin/env python3
"""V2 multi-project workspace registry (ADR 0009 Wave A1, Python >= 3.8 stdlib).

Subcommands:
  add <repo> [--id <pid>] [--branch <default_branch>] [--json]
  list [--json]
  remove <pid> [--json]
  resolve <pid_or_path> [--json]
  status [--json]
"""

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence
import unicodedata


PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
DEFAULT_REGISTRY_PATH = "~/.config/quintet/workspaces.json"
REGISTRY_ENV_VAR = "QUINTET_WORKSPACES_FILE"
REGISTRY_VERSION = 1

_GIT_ENV_DROP = frozenset({
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_EXTERNAL_DIFF",
})


class WorkspaceError(Exception):
    """Domain error raised on fail-closed validation or git/registry failures."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    env.update(
        LC_ALL="C",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ADVICE="0",
    )
    return env


def _run_git(
    repo: str,
    *args: str,
    check: bool = True,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", repo, *args],
        env=_clean_git_env(),
        capture_output=True,
        text=not binary,
        errors=None if binary else "surrogateescape",
    )
    if check and proc.returncode != 0:
        err = proc.stderr if not binary else os.fsdecode(proc.stderr)
        out = proc.stdout if not binary else os.fsdecode(proc.stdout)
        detail = (err or out).strip()
        raise WorkspaceError(f"git {' '.join(args)} in {repo} failed: {detail}")
    return proc


def _has_control_chars(value: str) -> bool:
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or unicodedata.category(ch) == "Cc":
            return True
    return False


def validate_no_control_chars(value: str, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise WorkspaceError(f"{label} must be a non-empty string", code=2)
    if _has_control_chars(value):
        raise WorkspaceError(f"{label} contains forbidden control characters: {value!r}", code=2)
    return value


def validate_project_id(project_id: str) -> str:
    validate_no_control_chars(project_id, "project_id")
    if project_id in (".", "..") or not PROJECT_ID_RE.fullmatch(project_id):
        raise WorkspaceError(
            f"invalid project_id {project_id!r}: must match ^[A-Za-z0-9._-]+$ and not be '.' or '..'",
            code=2,
        )
    return project_id


def validate_branch_name(branch: str, repo: Optional[str] = None) -> str:
    validate_no_control_chars(branch, "default_branch")
    if repo is not None:
        proc = _run_git(repo, "check-ref-format", f"refs/heads/{branch}", check=False)
        if proc.returncode != 0:
            raise WorkspaceError(f"invalid default_branch {branch!r}", code=2)
    return branch


def _paths_overlap(path_a: str, path_b: str) -> bool:
    try:
        common = os.path.commonpath([path_a, path_b])
    except ValueError:
        return False
    return common == path_a or common == path_b


def _is_inside(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def _detect_default_branch(repo_root: str) -> str:
    origin_head = _run_git(
        repo_root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False
    )
    if origin_head.returncode == 0:
        ref = origin_head.stdout.strip()
        if ref.startswith("origin/"):
            ref = ref[len("origin/"):]
        if ref and not _has_control_chars(ref):
            return ref

    head_sym = _run_git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if head_sym.returncode == 0:
        ref = head_sym.stdout.strip()
        if ref and not _has_control_chars(ref):
            return ref

    return "main"


def _resolve_git_identity(path: str) -> tuple:
    """Resolve (repo_root, common_dir) via realpath and clean git env."""
    validate_no_control_chars(path, "repo path")
    expanded = os.path.expanduser(path)
    if not os.path.exists(expanded):
        raise WorkspaceError(f"path does not exist: {path}", code=2)
    target_dir = expanded if os.path.isdir(expanded) else os.path.dirname(os.path.abspath(expanded))
    if not os.path.isdir(target_dir):
        raise WorkspaceError(f"path is not a directory: {path}", code=2)

    inside = _run_git(target_dir, "rev-parse", "--is-inside-work-tree", check=False)
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise WorkspaceError(f"not a git working tree: {path}", code=2)

    top_proc = _run_git(target_dir, "rev-parse", "--show-toplevel")
    repo_root = os.path.realpath(top_proc.stdout.strip())
    validate_no_control_chars(repo_root, "repo_root")

    common_proc = _run_git(repo_root, "rev-parse", "--git-common-dir")
    raw_common = common_proc.stdout.strip()
    common_dir = os.path.realpath(
        raw_common if os.path.isabs(raw_common) else os.path.join(repo_root, raw_common)
    )
    validate_no_control_chars(common_dir, "common_dir")
    return repo_root, common_dir


@dataclass(frozen=True)
class ProjectRef:
    project_id: str
    repo_root: str
    common_dir: str
    default_branch: str

    def __post_init__(self) -> None:
        validate_project_id(self.project_id)
        validate_no_control_chars(self.repo_root, "repo_root")
        validate_no_control_chars(self.common_dir, "common_dir")
        validate_no_control_chars(self.default_branch, "default_branch")
        if not os.path.isabs(self.repo_root):
            raise WorkspaceError(f"repo_root must be absolute: {self.repo_root!r}", code=2)
        if not os.path.isabs(self.common_dir):
            raise WorkspaceError(f"common_dir must be absolute: {self.common_dir!r}", code=2)

    def to_dict(self) -> Dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "ProjectRef":
        if not isinstance(data, dict):
            raise WorkspaceError("invalid project entry: expected JSON object", code=2)
        required = ("project_id", "repo_root", "common_dir", "default_branch")
        missing = [k for k in required if k not in data]
        if missing:
            raise WorkspaceError(f"project entry missing required fields: {', '.join(missing)}", code=2)
        return cls(
            project_id=data["project_id"],
            repo_root=data["repo_root"],
            common_dir=data["common_dir"],
            default_branch=data["default_branch"],
        )


def resolve_registry_path(cli_path: Optional[str] = None) -> Path:
    raw = cli_path if cli_path is not None else os.environ.get(REGISTRY_ENV_VAR, DEFAULT_REGISTRY_PATH)
    validate_no_control_chars(raw, "registry path")
    return Path(os.path.expanduser(raw))


class WorkspaceRegistry:
    """Persistent, fail-closed registry of V2 ProjectRef entries."""

    def __init__(self, path: Path, projects: Optional[Sequence[ProjectRef]] = None) -> None:
        self.path = path
        self._projects: Dict[str, ProjectRef] = {}
        for ref in projects or ():
            self._validate_addition(ref)
            self._projects[ref.project_id] = ref

    @classmethod
    def load(cls, path: Path) -> "WorkspaceRegistry":
        if not path.exists():
            return cls(path)
        if not path.is_file():
            raise WorkspaceError(f"registry path is not a regular file: {path}", code=2)
        try:
            raw_text = path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except (OSError, UnicodeError, ValueError) as exc:
            raise WorkspaceError(f"failed to load registry {path}: {exc}", code=2) from exc

        if not isinstance(payload, dict):
            raise WorkspaceError(f"invalid registry format in {path}: expected JSON object", code=2)
        version = payload.get("version", REGISTRY_VERSION)
        if version != REGISTRY_VERSION:
            raise WorkspaceError(f"unsupported registry version {version!r} in {path}", code=2)
        entries = payload.get("projects")
        if not isinstance(entries, list):
            raise WorkspaceError(f"invalid registry format in {path}: 'projects' must be a list", code=2)
        refs = [ProjectRef.from_dict(item) for item in entries]
        return cls(path, refs)

    def _validate_addition(self, candidate: ProjectRef) -> None:
        if candidate.project_id in self._projects:
            raise WorkspaceError(f"duplicate project_id: {candidate.project_id}", code=2)
        for existing in self._projects.values():
            if existing.common_dir == candidate.common_dir:
                raise WorkspaceError(
                    f"duplicate common_dir {candidate.common_dir!r}: "
                    f"already registered under project_id {existing.project_id!r}",
                    code=2,
                )
            if _paths_overlap(existing.repo_root, candidate.repo_root):
                raise WorkspaceError(
                    f"nested or overlapping git root: {candidate.repo_root!r} overlaps with "
                    f"{existing.project_id!r} ({existing.repo_root!r})",
                    code=2,
                )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": REGISTRY_VERSION,
            "projects": [ref.to_dict() for ref in self.list()],
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.path.parent),
                prefix=f".{self.path.name}.tmp-",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def add(
        self,
        repo_path: str,
        project_id: Optional[str] = None,
        default_branch: Optional[str] = None,
    ) -> ProjectRef:
        repo_root, common_dir = _resolve_git_identity(repo_path)
        pid = project_id if project_id is not None else os.path.basename(repo_root)
        validate_project_id(pid)
        branch = (
            validate_branch_name(default_branch, repo_root)
            if default_branch is not None
            else _detect_default_branch(repo_root)
        )
        ref = ProjectRef(
            project_id=pid,
            repo_root=repo_root,
            common_dir=common_dir,
            default_branch=branch,
        )
        self._validate_addition(ref)
        self._projects[ref.project_id] = ref
        self.save()
        return ref

    def list(self) -> List[ProjectRef]:
        return [self._projects[k] for k in sorted(self._projects)]

    def remove(self, project_id: str) -> ProjectRef:
        validate_project_id(project_id)
        if project_id not in self._projects:
            raise WorkspaceError(f"unknown project_id: {project_id}", code=1)
        removed = self._projects.pop(project_id)
        self.save()
        return removed

    def resolve(self, pid_or_path: str) -> ProjectRef:
        validate_no_control_chars(pid_or_path, "pid_or_path")
        if pid_or_path in self._projects:
            return self._projects[pid_or_path]

        expanded = os.path.expanduser(pid_or_path)
        if os.path.exists(expanded):
            real = os.path.realpath(expanded)
            for ref in self.list():
                if _is_inside(real, ref.repo_root):
                    return ref
            try:
                _, common_dir = _resolve_git_identity(real)
            except WorkspaceError:
                common_dir = None
            if common_dir is not None:
                for ref in self.list():
                    if ref.common_dir == common_dir:
                        return ref

        raise WorkspaceError(f"could not resolve project from {pid_or_path!r}", code=1)


def _count_active_wt_worktrees(repo_root: str) -> int:
    wt_root = os.path.realpath(os.path.join(repo_root, ".wt"))
    proc = _run_git(repo_root, "worktree", "list", "--porcelain", "-z", check=False, binary=True)
    if proc.returncode != 0:
        return 0
    count = 0
    raw = proc.stdout.rstrip(b"\0")
    if not raw:
        return 0
    for record in raw.split(b"\0\0"):
        fields: Dict[str, str] = {}
        for item in record.split(b"\0"):
            text = os.fsdecode(item)
            key, _, val = text.partition(" ")
            fields[key] = val
        wt_path = fields.get("worktree")
        if not wt_path or "prunable" in fields or "bare" in fields:
            continue
        wt_real = os.path.realpath(wt_path)
        if wt_real != wt_root and _is_inside(wt_real, wt_root) and os.path.isdir(wt_real):
            count += 1
    return count


def inspect_project_status(ref: ProjectRef) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "project_id": ref.project_id,
        "repo_root": ref.repo_root,
        "common_dir": ref.common_dir,
        "default_branch": ref.default_branch,
    }
    if not os.path.isdir(ref.repo_root):
        base.update(
            branch=None,
            head=None,
            clean=False,
            active_worktrees=0,
            error=f"repo_root does not exist: {ref.repo_root}",
        )
        return base

    branch_proc = _run_git(ref.repo_root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    branch: Optional[str] = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None

    head_proc = _run_git(ref.repo_root, "rev-parse", "--verify", "HEAD", check=False)
    head: Optional[str] = head_proc.stdout.strip() if head_proc.returncode == 0 else None

    status_proc = _run_git(ref.repo_root, "status", "--porcelain", check=False)
    clean = status_proc.returncode == 0 and status_proc.stdout.strip() == ""

    wt_count = _count_active_wt_worktrees(ref.repo_root)
    base.update(
        branch=branch,
        head=head,
        clean=clean,
        active_worktrees=wt_count,
    )
    return base


def _cmd_add(args: argparse.Namespace, registry: WorkspaceRegistry) -> Dict[str, Any]:
    ref = registry.add(args.repo, project_id=args.id, default_branch=args.branch)
    return {"ok": True, "project": ref.to_dict(), "registry": str(registry.path)}


def _cmd_list(_args: argparse.Namespace, registry: WorkspaceRegistry) -> Dict[str, Any]:
    return {
        "ok": True,
        "projects": [ref.to_dict() for ref in registry.list()],
        "registry": str(registry.path),
    }


def _cmd_remove(args: argparse.Namespace, registry: WorkspaceRegistry) -> Dict[str, Any]:
    ref = registry.remove(args.pid)
    return {"ok": True, "removed": ref.to_dict(), "registry": str(registry.path)}


def _cmd_resolve(args: argparse.Namespace, registry: WorkspaceRegistry) -> Dict[str, Any]:
    ref = registry.resolve(args.pid_or_path)
    return {"ok": True, "project": ref.to_dict(), "registry": str(registry.path)}


def _cmd_status(_args: argparse.Namespace, registry: WorkspaceRegistry) -> Dict[str, Any]:
    statuses = [inspect_project_status(ref) for ref in registry.list()]
    return {"ok": True, "projects": statuses, "registry": str(registry.path)}


def _format_text(command: str, result: Dict[str, Any]) -> str:
    if command == "add":
        p = result["project"]
        return f"added {p['project_id']} -> {p['repo_root']} (default: {p['default_branch']})"
    if command == "remove":
        p = result["removed"]
        return f"removed {p['project_id']} ({p['repo_root']})"
    if command == "resolve":
        p = result["project"]
        return f"{p['project_id']}\t{p['repo_root']}\t{p['common_dir']}\t{p['default_branch']}"
    if command == "list":
        projects = result["projects"]
        if not projects:
            return "(no registered projects)"
        return "\n".join(
            f"{p['project_id']}\t{p['repo_root']}\t{p['default_branch']}" for p in projects
        )
    if command == "status":
        projects = result["projects"]
        if not projects:
            return "(no registered projects)"
        lines = []
        for p in projects:
            br = p["branch"] or "DETACHED"
            hd = (p["head"] or "NONE")[:12]
            state = "clean" if p["clean"] else "dirty"
            wt = p["active_worktrees"]
            line = f"{p['project_id']}\t{br}@{hd}\t{state}\twt={wt}"
            if p.get("error"):
                line += f"\terror={p['error']}"
            lines.append(line)
        return "\n".join(lines)
    return json.dumps(result)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--registry",
        default=argparse.SUPPRESS,
        help=f"workspace registry JSON path (default: ${REGISTRY_ENV_VAR} or {DEFAULT_REGISTRY_PATH})",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit machine-readable JSON output",
    )

    parser = argparse.ArgumentParser(
        description="V2 multi-project workspace registry (ADR 0009).",
        allow_abbrev=False,
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", parents=[common], help="register a git repository")
    p_add.add_argument("repo", help="path to git repository")
    p_add.add_argument("--id", dest="id", default=None, help="explicit project_id")
    p_add.add_argument("--branch", dest="branch", default=None, help="explicit default branch")

    sub.add_parser("list", parents=[common], help="list registered repositories")

    p_remove = sub.add_parser("remove", parents=[common], help="remove a registered repository")
    p_remove.add_argument("pid", help="project_id to remove")

    p_resolve = sub.add_parser("resolve", parents=[common], help="resolve project by id or path")
    p_resolve.add_argument("pid_or_path", help="project_id or filesystem path")

    sub.add_parser("status", parents=[common], help="report git status across registered repositories")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    cli_registry = getattr(args, "registry", None)

    handlers = {
        "add": _cmd_add,
        "list": _cmd_list,
        "remove": _cmd_remove,
        "resolve": _cmd_resolve,
        "status": _cmd_status,
    }
    try:
        reg_path = resolve_registry_path(cli_registry)
        registry = WorkspaceRegistry.load(reg_path)
        result = handlers[args.command](args, registry)
    except WorkspaceError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return exc.code

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_text(args.command, result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
