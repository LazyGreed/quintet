"""Stage personality-only changes for the native install transaction."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import unicodedata


MANAGED_START = b"<!-- QUINTET MANAGED START -->"
MANAGED_END = b"<!-- QUINTET MANAGED END -->"
RESERVED_MARKERS = (
    MANAGED_START, MANAGED_END,
    b"<!-- ALBERT MANAGED START -->", b"<!-- ALBERT MANAGED END -->",
)
PERSONALITY_HEADER = b"## Main-agent personality (user configuration)"
PERSONALITY_SCOPE = (
    b"This section controls only the coordinator name and communication style. "
    b"Role, permissions, approvals, and verification rules above always take priority."
)


def line_content(line):
    return line[:-1] if line.endswith(b"\r") else line


def read_personality(path):
    contents = path.read_bytes()
    lines = [line_content(line) for line in contents.split(b"\n")]
    if not lines[0].startswith(b"Name: "):
        raise ValueError(f"Personality must start with 'Name: Your Name': {path}")
    name = lines[0][len(b"Name: "):].decode("utf-8")
    if not name.strip() or len(name) > 64 or any(unicodedata.category(c) == "Cc" for c in name):
        raise ValueError(f"Invalid coordinator name (1-64 printable characters): {path}")
    if any(line in RESERVED_MARKERS for line in lines):
        raise ValueError(f"Reserved managed marker in personality: {path}")
    if contents.endswith(b"\n"):
        lines.pop()
    return name, contents, b"\n".join(lines) + b"\n"


def instruction_update(path, contents, personality):
    # The full installer has always appended the style after its fixed heading
    # and scope sentence. Leave the managed contract and all outside bytes intact.
    lines = contents.split(b"\n")
    normalized = [line_content(line) for line in lines]
    markers = [(i, line) for i, line in enumerate(normalized) if line in RESERVED_MARKERS]
    if [marker for _, marker in markers] != [MANAGED_START, MANAGED_END]:
        raise ValueError(f"Expected one installed Quintet managed block in {path}. Run a full install first.")
    first, last = (i for i, _ in markers)
    headings = []
    for i in range(first + 1, last - 3):
        if normalized[i:i + 4] == [
            PERSONALITY_HEADER, b"", PERSONALITY_SCOPE, b"",
        ]:
            headings.append(i)
    if len(headings) != 1:
        raise ValueError(f"Cannot locate the installed Quintet personality in {path}. Run a full install first.")
    heading = headings[0]
    newline = b"\r\n" if lines[heading].endswith(b"\r") else b"\n"
    prefix = b"\n".join(lines[:heading + 4]) + b"\n"
    suffix = b"\n".join(lines[last:])
    return prefix + personality.replace(b"\n", newline) + suffix


def plugin_update(path, contents, name):
    # Keep the manifest's existing formatting and every key other than displayName.
    text = contents.decode("utf-8")
    manifest = json.loads(text)
    if (not isinstance(manifest, dict) or manifest.get("name") != "quintet"
            or not isinstance(manifest.get("displayName"), str)):
        raise ValueError(f"Expected an installed Quintet plugin manifest in {path}. Run a full install first.")
    decoder = json.JSONDecoder()
    pos = re.match(r"\s*\{\s*", text).end()
    spans = []
    while text[pos] != "}":
        key, key_end = decoder.raw_decode(text, pos)
        start = key_end + re.match(r"\s*:\s*", text[key_end:]).end()
        _, end = decoder.raw_decode(text, start)
        if key == "displayName":
            spans.append((start, end))
        pos = end + re.match(r"\s*,?\s*", text[end:]).end()
    if len(spans) != 1:
        raise ValueError(f"Ambiguous displayName in {path}")
    if manifest["displayName"] == name:
        return contents
    start, end = spans[0]
    return (text[:start] + json.dumps(name, ensure_ascii=False) + text[end:]).encode("utf-8")


def installed_bytes(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected an installed regular file at {path}. Run a full install first.")
    return path.read_bytes()


def guard_size(path, rendered, limit):
    if len(rendered) <= limit or not limit:
        return
    qualification = " with the default Codex budget" if limit == 32768 else ""
    raise ValueError(
        f"Cannot publish {path}: {len(rendered)} bytes exceeds {limit}. "
        f"The harness cannot load this file whole{qualification}."
    )


def prepare(args):
    project = args.project
    exists = project is not None and (project.exists() or project.is_symlink())
    if exists and (not project.is_file() or args.migrate and project.is_symlink()):
        raise ValueError(f"Not a regular personality file: {project}")
    selected = project if exists and not args.migrate else args.shipped
    name, source, style = read_personality(selected)

    changes = []
    if args.migrate:
        before = project.read_bytes() if exists else None
        if before != source:
            changes.append(("personality", project, before, source))

    instructions = {}
    sizes = []
    for harness, limit, filename in args.coordinator:
        path = Path(filename)
        if path not in instructions:
            before = installed_bytes(path)
            instructions[path] = (before, instruction_update(path, before, style))
        before, rendered = instructions[path]
        guard_size(path, rendered, int(limit))
        sizes.append((harness, len(rendered), path))

    rule = Path(args.rule) if args.rule else None
    for path, (before, rendered) in instructions.items():
        if before != rendered:
            kind = "rule" if path == rule else "instruction"
            changes.append((kind, path, before, rendered))
    if args.plugin:
        old_plugin = installed_bytes(args.plugin)
        new_plugin = plugin_update(args.plugin, old_plugin, name)
        if old_plugin != new_plugin:
            changes.append(("plugin", args.plugin, old_plugin, new_plugin))

    with (args.scratch / "plan").open("wb") as plan:
        for i, (kind, path, before, rendered) in enumerate(changes):
            staged = args.scratch / f"new-{i}"
            staged.write_bytes(rendered)
            original = None
            if before is not None:
                original = args.scratch / f"old-{i}"
                original.write_bytes(before)
            for value in (kind, staged, path, original or ""):
                plan.write(os.fsencode(value) + b"\0")
    print(f"PERSONALITY {selected}")
    for harness, size, path in sizes:
        print(f"SIZE {harness} {size} bytes {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--shipped", type=Path, required=True)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--migrate", action="store_true")
    parser.add_argument("--coordinator", nargs=3, action="append", required=True,
                        metavar=("HARNESS", "LIMIT", "PATH"))
    parser.add_argument("--rule")
    parser.add_argument("--plugin", type=Path)
    try:
        prepare(parser.parse_args())
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
