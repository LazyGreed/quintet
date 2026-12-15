"""Install Quintet's Pi-native V2 workflow. Standard library only."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
PINS = ("npm:@tintinweb/pi-subagents@0.26.3", "npm:pi-web-access@0.48.0")
BEGIN, END = "<!-- QUINTET MANAGED START -->", "<!-- QUINTET MANAGED END -->"
LEGACY = ("<!-- ALBERT MANAGED START -->", "<!-- ALBERT MANAGED END -->")
MARKER = "Source default is [v2](workflows/v2.md). <!-- QUINTET WORKFLOW -->"
ROLES = {
    "nora": ("Read-only investigation, architecture, research, root-cause analysis.", "cyan"),
    "felix": ("Implement one bounded code change; perform targeted verification.", "green"),
    "vera": ("Independent, read-only consequential-change review.", "purple"),
    "iris": ("User-facing end-to-end and smoke acceptance without source edits.", "orange"),
}
WEB = ", ".join("ext:pi-web-access/" + name for name in (
    "web_enable", "web_search", "fetch_content", "get_search_content", "source_check"))
SKILLS = ("architecture", "domain-modeling", "documentation", "research", "verification",
          "alien-science-ideation", "weight-space-network-audit")
SUBAGENTS = {"maxSubagentDepth": 1, "defaultJoinMode": "group", "disableDefaultAgents": True,
             "packageAgents": False, "fallbackSubagent": "none", "fleetView": False,
             "widgetMode": "all"}


def checked_text(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Not a regular file: {path}")
    return path.read_text(encoding="utf-8") if path.exists() else ""


def split_managed(text):
    """Return prefix, suffix, has managed block; refuse ambiguous markers."""
    lines = text.splitlines(keepends=True)
    marks = [(i, line.rstrip("\r\n")) for i, line in enumerate(lines)
             if line.rstrip("\r\n") in (BEGIN, END, *LEGACY)]
    if not marks:
        return text, "", False
    if len(marks) != 2 or (marks[0][1], marks[1][1]) not in ((BEGIN, END), LEGACY):
        raise ValueError("Malformed managed instruction markers")
    return "".join(lines[:marks[0][0]]), "".join(lines[marks[1][0]+1:]), True


def merge_instructions(original, body):
    before, after, found = split_managed(original)
    if not found and before:
        before += "" if before.endswith("\n\n") else "\n" if before.endswith("\n") else "\n\n"
    return before + BEGIN + "\n" + body.rstrip() + "\n" + END + "\n" + after


def render(personality):
    before, after, _ = split_managed(checked_text(ROOT / "AGENTS.md"))
    instructions = before + after
    if instructions.count(MARKER) != 1:
        raise ValueError("Missing or repeated V2 workflow marker")
    workflow = checked_text(ROOT / "workflows/v2.md")
    instructions = instructions.replace(MARKER, "#" + workflow.rstrip())
    return instructions.rstrip() + (
        "\n\n## Main-agent personality (user configuration)\n\n"
        "This section controls only the coordinator name and communication style. "
        "Role, permissions, approvals, and verification rules above always take priority.\n\n"
    ) + personality.rstrip("\n") + "\n"


def agent(role, with_web):
    desc, color = ROLES[role]
    tools = "read, grep, find, ls"
    if role == "felix":
        tools += ", bash, edit, write"
    if with_web and role != "iris":
        tools += ", " + WEB
    profile = (f"---\nname: {role}\ndescription: {desc}\ntools: {tools}\n"
               f"prompt_mode: append\ncolor: {color}\n")
    if role != "felix":
        profile += f"extensions: {'pi-web-access' if with_web and role != 'iris' else 'false'}\n"
    return profile + "---\n\n" + checked_text(ROOT / "agents" / f"{role}.md")


def check_personality(text):
    first = text.splitlines()[0] if text else ""
    if not first.startswith("Name: ") or not first[6:].strip() or len(first[6:]) > 64:
        raise ValueError("Personality must start with Name: followed by 1–64 printable characters")
    if not first[6:].isprintable() or any(x in text.splitlines() for x in (BEGIN, END, *LEGACY)):
        raise ValueError("Invalid personality name or managed marker")


class Transaction:
    """Back up changed files, restore prior files on failure; leave Pi's package cache alone."""
    def __init__(self, dry):
        self.dry = dry
        self.saved = {}
        self.dirs = []
        self.suffix = f".quintet-backup-{time.time_ns()}-{os.getpid()}"

    def parent(self, path):
        missing = []
        parent = path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir()
            self.dirs.append(directory)

    def protect(self, path):
        if path in self.saved:
            return
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Not a regular destination: {path}")
        backup = None
        if path.exists():
            backup = path.with_name(path.name + self.suffix)
            shutil.copy2(path, backup)
        self.saved[path] = backup

    def put(self, path, data, source_mode=None):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Not a regular destination: {path}")
        if path.exists() and path.read_bytes() == data and (
                source_mode is None or (path.stat().st_mode & 0o777) == source_mode):
            return
        print(f"WRITE {path}", flush=True)
        if self.dry:
            return
        self.parent(path)
        self.protect(path)
        mode = source_mode if source_mode is not None else (path.stat().st_mode & 0o777) if path.exists() else 0o644
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".quintet-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            os.chmod(name, mode)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    def rollback(self):
        failures = []
        for path, backup in reversed(self.saved.items()):
            try:
                if backup is None:
                    path.unlink(missing_ok=True)
                else:
                    os.replace(backup, path)
            except OSError as exc:
                failures.append(str(exc))
        for directory in reversed(self.dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        if failures:
            print("Rollback incomplete: " + "; ".join(failures), file=sys.stderr)
        else:
            print("Restored files changed by this install; Pi package cache may remain.", file=sys.stderr)


def install_packages(tx, pi_dir, target, project):
    if tx.dry:
        print("CHECK Pi >=1.1.0 before install")
        for pin in PINS:
            print(f"INSTALL IF ABSENT: pi install {pin} --no-approve")
        return
    env = dict(os.environ, PI_CODING_AGENT_DIR=str(pi_dir), NO_COLOR="1", FORCE_COLOR="0")
    cwd = target if project else Path.home()

    def pi(*args):
        return subprocess.run(["pi", *args], cwd=cwd, env=env, check=True,
                              stdout=subprocess.PIPE, text=True).stdout

    version = pi("--version")
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match or tuple(map(int, match.groups())) < (1, 1, 0):
        raise ValueError(f"Pi >=1.1.0 required; found {version.strip()!r}")
    settings = pi_dir / "settings.json"
    project_settings = str(target / ".pi/settings.json") if project else ""

    def missing():
        listing = pi("list", "--no-approve")
        return subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "lib/quintet_install/pi.py"),
             str(settings), project_settings, listing, *PINS],
            check=True, text=True, stdout=subprocess.PIPE,
        ).stdout.strip().splitlines()

    absent = missing()
    for pin in PINS:
        if pin not in absent:
            print(f"SKIP PI PACKAGE: {pin} is already registered; unchanged.")
    if absent:
        tx.protect(settings)
        for pin in absent:
            print(f"INSTALL: pi install {pin} --no-approve", flush=True)
            pi("install", pin, "--no-approve")
        if missing():
            raise ValueError("Pi did not register both pinned extensions")


def main():
    parser = argparse.ArgumentParser(description="Install Quintet for Pi (V2 only).")
    parser.add_argument("--scope", choices=("global", "project"))
    parser.add_argument("--target", type=Path)
    parser.add_argument("--harness", choices=("pi",), default="pi", help=argparse.SUPPRESS)
    parser.add_argument("--workflow", choices=("v2",), default="v2", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-web", dest="web", action="store_false")
    parser.add_argument("--with-web", dest="web", action="store_true")
    parser.add_argument("--no-tui", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--tui", action="store_true", help="Choose scope interactively.")
    parser.set_defaults(web=True)
    args = parser.parse_args()
    interactive = args.tui or (len(sys.argv) == 1 and not args.no_tui)
    if interactive and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("Interactive install requires a TTY; pass --scope for scripts.")
    if interactive:
        answer = input("Pi / V2 install scope: [g]lobal or [p]roject? [g] ").strip().lower()
        if answer not in ("", "g", "global", "p", "project"):
            parser.error("Invalid scope")
        args.scope = "project" if answer in ("p", "project") else "global"
    scope = args.scope or "global"
    project = scope == "project"
    if args.target and not project:
        parser.error("--target requires --scope project")
    target = (args.target or Path.cwd()).resolve()
    if project and not target.is_dir():
        parser.error(f"Not a directory: {target}")
    if project and shutil.which("git"):
        target = Path(subprocess.run(
            [sys.executable, "-B", str(ROOT / "skills/verification/scripts/worktree-placement.py"),
             "--repo", str(target), "project"], text=True, stdout=subprocess.PIPE, check=True
        ).stdout.strip())
    pi_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", str(Path.home() / ".pi/agent"))).expanduser().resolve()
    root = target / ".pi" if project else pi_dir
    instructions = target / "AGENTS.md" if project else pi_dir / "AGENTS.md"
    personality_path = target / "PERSONALITY.md" if project else ROOT / "PERSONALITY.md"
    personality = checked_text(personality_path) if personality_path.exists() or personality_path.is_symlink() else checked_text(ROOT / "PERSONALITY.md")
    check_personality(personality)
    files = {}
    modes = {}
    if project and not personality_path.exists():
        files[personality_path] = personality.encode()
    files[instructions] = merge_instructions(checked_text(instructions), render(personality)).encode()
    for role in ROLES:
        files[root / "agents" / f"{role}.md"] = agent(role, args.web).encode()
    for skill in SKILLS:
        for source in sorted((ROOT / "skills" / skill).rglob("*")):
            if source.is_file():
                rel = source.relative_to(ROOT / "skills")
                data = source.read_bytes()
                if str(rel) == "verification/SKILL.md":
                    data = data.replace(b"](../../docs/", b"](references/")
                destination = root / "skills" / rel
                files[destination] = data
                if source.stat().st_mode & 0o111:
                    modes[destination] = source.stat().st_mode & 0o777
    references = root / "skills/verification/references"
    for name in ("workflows/v2.md", "docs/workflow.md", "docs/read-only-verification.md", "docs/peer-messaging.md"):
        data = (ROOT / name).read_bytes().replace(b"](../workflows/", b"](")
        data = data.replace(b"](../skills/", b"](../../")
        files[references / Path(name).name] = data
    subagents = pi_dir / "subagents.json"
    if not subagents.exists():
        files[subagents] = (json.dumps(SUBAGENTS, indent=2) + "\n").encode()
    else:
        checked_text(subagents)
    # Refuse invalid file destinations before package or instruction writes.
    for path in files:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Not a regular destination: {path}")
    if interactive and not args.dry_run:
        print(f"Install into {root} and register the two pinned Pi extensions.")
        if input("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
            print("CANCELLED")
            return
    tx = Transaction(args.dry_run)
    print("WORKFLOW v2")
    try:
        install_packages(tx, pi_dir, target, project)
        for path, data in files.items():
            tx.put(path, data, modes.get(path))
    except (OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt):
        if not tx.dry:
            tx.rollback()
        raise
    settings_backup = tx.saved.get(pi_dir / "settings.json")
    if settings_backup is not None:
        settings_backup.unlink(missing_ok=True)
    print("DONE")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt) as error:
        print(f"BLOCKED: {error}", file=sys.stderr)
        sys.exit(1)
