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
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bootstrap import ensure_pi
DEFAULT_SETTINGS = json.loads((ROOT / "config/settings.json").read_text())
DEFAULT_SUBAGENTS = json.loads((ROOT / "config/subagents.json").read_text())
DEFAULT_MCP = json.loads((ROOT / "config/mcp.json").read_text())
PACKAGES = tuple(DEFAULT_SETTINGS["packages"])
# These exact pins were previously managed by Quintet. Other user pins are
# left alone and conflicts are rejected instead of silently replacing them.
LEGACY_PINS = {"npm:@tintinweb/pi-subagents@0.26.3", "npm:pi-web-access@0.48.0"}
BEGIN, END = "<!-- QUINTET MANAGED START -->", "<!-- QUINTET MANAGED END -->"
LEGACY = ("<!-- ALBERT MANAGED START -->", "<!-- ALBERT MANAGED END -->")
MARKER = "Source default is [v2](skills/verification/references/v2.md). <!-- QUINTET WORKFLOW -->"
ROLES = {
    "nora": ("Read-only investigation, architecture, research, root-cause analysis.", "cyan"),
    "felix": ("Implement one bounded code change; perform targeted verification.", "green"),
    "vera": ("Independent, read-only consequential-change review.", "purple"),
    "iris": ("User-facing end-to-end and smoke acceptance without source edits.", "orange"),
}
WEB = ", ".join("ext:pi-web-access/" + name for name in (
    "web_enable", "web_search", "fetch_content", "get_search_content", "source_check"))
SKILLS = ("architecture", "domain-modeling", "documentation", "research", "verification", "weight-space-network-audit")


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


def render():
    before, after, _ = split_managed(checked_text(ROOT / "AGENTS.md"))
    instructions = before + after
    if instructions.count(MARKER) != 1:
        raise ValueError("Missing or repeated V2 workflow marker")
    workflow = checked_text(ROOT / "skills/verification/references/v2.md")
    instructions = instructions.replace(MARKER, "#" + workflow.rstrip())
    return instructions.rstrip() + "\n"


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


def json_object(path):
    text = checked_text(path)
    value = json.loads(text) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def package_source(entry):
    return entry.get("source") if isinstance(entry, dict) else entry


def configured_settings(path, final=False):
    existing = json_object(path)
    packages = existing.get("packages", [])
    tools = existing.get("defaultTools", [])
    if not isinstance(packages, list) or any(not isinstance(package_source(p), str) for p in packages):
        raise ValueError(f"Expected package sources in {path}")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise ValueError(f"Expected defaultTools string array in {path}")
    # Drop only previous Quintet registrations, then let Pi install their
    # unpinned replacements. Never discard a user's filtered registrations.
    packages = [p for p in packages if not (
        package_source(p) in LEGACY_PINS and (isinstance(p, str) or set(p) == {"source"}))]
    if final:
        packages = list(PACKAGES) + [p for p in packages if package_source(p) not in PACKAGES]
    # Keep the user's other tool selections but always enable codemode.
    tools = [t for t in tools if t not in ("codemode", "+codemode", "-codemode")] + ["+codemode"]
    # Preserve plain codemode selections' replacement semantics. A lone plain
    # codemode is a different tool selection from the inherited defaults.
    if "codemode" in existing.get("defaultTools", []):
        tools.insert(0, "codemode")
        tools.remove("+codemode")
    return {**DEFAULT_SETTINGS, **existing, "defaultTools": tools, "packages": packages,
            "hideThinkingBlock": True, "quietStartup": True}


def configured_mcp(path):
    existing = json_object(path)
    servers = existing.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"Expected mcpServers object in {path}")
    # Explicitly replace this managed server (including any disabled flag).
    return {**existing, "mcpServers": {**servers, **DEFAULT_MCP["mcpServers"]}}


def load_models_payload(models_url=None, models_json=None):
    if models_url and models_json:
        raise ValueError("Specify at most one of --models-url or --models-json")
    if models_url:
        req = urllib.request.Request(
            models_url,
            headers={"Accept": "application/json", "User-Agent": "quintet-installer/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
        except (urllib.error.URLError, OSError) as exc:
            raise ValueError(f"Failed to fetch models bundle from {models_url}: {exc}") from exc
    elif models_json == "-":
        raw = sys.stdin.read()
    else:
        raw = checked_text(Path(models_json).expanduser().resolve())
        if not raw:
            raise ValueError(f"Models JSON file is empty or missing: {models_json}")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid models JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Expected models JSON root to be an object")
    return payload


def configured_models(path, payload):
    existing = json_object(path)
    providers = existing.get("providers", {})
    if not isinstance(providers, dict):
        raise ValueError(f"Expected providers object in {path}")
    if "providers" in payload:
        incoming = payload["providers"]
        if not isinstance(incoming, dict):
            raise ValueError("Expected providers object in models payload")
    elif "baseUrl" in payload and "models" in payload:
        incoming = {"zako": payload}
    else:
        incoming = payload
    merged = {
        "$schema": existing.get("$schema") or payload.get("$schema") or "https://pi.dev/schemas/models.schema.json",
        **existing,
        "providers": {**providers, **incoming},
    }
    return merged


def install_packages(tx, pi_dir):
    settings = pi_dir / "settings.json"
    subagents = pi_dir / "subagents.json"
    mcp = pi_dir / "mcp.json"
    # Validate all three config objects before bootstrap or package changes.
    initial = configured_settings(settings)
    workers = {**json_object(subagents), **DEFAULT_SUBAGENTS}
    servers = configured_mcp(mcp)
    if tx.dry:
        print("CHECK Pi >=1.1.0 with native MCP; install Pi and Node.js if missing")
        for package in PACKAGES:
            print(f"INSTALL IF ABSENT: pi install {package} --no-approve")
        tx.put(settings, json_bytes(configured_settings(settings, final=True)))
        tx.put(subagents, json_bytes(workers))
        tx.put(mcp, json_bytes(servers))
        return
    ensure_pi(pi_dir)
    env = dict(os.environ, PI_CODING_AGENT_DIR=str(pi_dir), NO_COLOR="1", FORCE_COLOR="0")
    cwd = Path.home()

    def pi(*args):
        return subprocess.run(["pi", *args], cwd=cwd, env=env, check=True,
                              stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
                              start_new_session=True).stdout

    version = pi("--version")
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match or tuple(map(int, match.groups())) < (1, 1, 0):
        raise ValueError(f"Pi >=1.1.0 required; found {version.strip()!r}")
    if "pi mcp list" not in pi("mcp", "--help"):
        raise ValueError("Pi build lacks native MCP support. Update Pi and rerun.")
    # Bootstrap may create settings. Read them again before merging.
    initial = configured_settings(settings)
    workers = {**json_object(subagents), **DEFAULT_SUBAGENTS}
    servers = configured_mcp(mcp)
    tx.put(settings, json_bytes(initial))
    tx.put(subagents, json_bytes(workers))

    def missing():
        listing = pi("list", "--no-approve")
        return subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "lib/quintet_install/pi.py"),
             str(settings), listing, *PACKAGES],
            check=True, text=True, stdout=subprocess.PIPE,
        ).stdout.strip().splitlines()

    absent = missing()
    for package in PACKAGES:
        if package not in absent:
            print(f"SKIP PI PACKAGE: {package} is already registered; unchanged.")
    if absent:
        tx.protect(settings)
        for package in absent:
            print(f"INSTALL: pi install {package} --no-approve", flush=True)
            pi("install", package, "--no-approve")
        if missing():
            raise ValueError("Pi did not register all five required extensions")
    tx.put(settings, json_bytes(configured_settings(settings, final=True)))
    tx.put(mcp, json_bytes(servers))


def main():
    parser = argparse.ArgumentParser(description="Install Quintet for Pi (V2 only), unattended.")
    parser.add_argument("--harness", choices=("pi",), default="pi", help=argparse.SUPPRESS)
    parser.add_argument("--workflow", choices=("v2",), default="v2", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-web", dest="web", action="store_false")
    parser.add_argument("--with-web", dest="web", action="store_true")
    parser.add_argument("--no-tui", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--models-url", help="URL to fetch Pi models.json provider config to merge into ~/.pi/agent/models.json.")
    parser.add_argument("--models-json", help="Path to Pi models.json provider config (or '-' for stdin) to merge into ~/.pi/agent/models.json.")
    parser.set_defaults(web=True)
    args = parser.parse_args()
    pi_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", str(Path.home() / ".pi/agent"))).expanduser().resolve()
    root = pi_dir
    instructions = pi_dir / "AGENTS.md"
    files = {instructions: merge_instructions(checked_text(instructions), render()).encode()}
    modes = {}
    for role in ROLES:
        files[root / "agents" / f"{role}.md"] = agent(role, args.web).encode()
    if args.models_url or args.models_json:
        models_payload = load_models_payload(args.models_url, args.models_json)
        models_path = pi_dir / "models.json"
        files[models_path] = json_bytes(configured_models(models_path, models_payload))
        modes[models_path] = 0o600
    for skill in SKILLS:
        for source in sorted((ROOT / "skills" / skill).rglob("*")):
            if source.is_file():
                rel = source.relative_to(ROOT / "skills")
                data = source.read_bytes()
                destination = root / "skills" / rel
                files[destination] = data
                if source.stat().st_mode & 0o111:
                    modes[destination] = source.stat().st_mode & 0o777
    # Refuse invalid file destinations before package or instruction writes.
    for path in files:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Not a regular destination: {path}")
    tx = Transaction(args.dry_run)
    print("WORKFLOW v2")
    try:
        install_packages(tx, pi_dir)
        for path, data in files.items():
            tx.put(path, data, modes.get(path))
    except (OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt):
        if not tx.dry:
            tx.rollback()
        raise
    for backup in tx.saved.values():
        if backup is not None:
            backup.unlink(missing_ok=True)
    print("DONE")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt) as error:
        print(f"BLOCKED: {error}", file=sys.stderr)
        sys.exit(1)
