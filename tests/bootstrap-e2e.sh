#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# Use a controlled PATH, with no real Pi, Node or npm.
mkdir -p "$tmp/bin" "$tmp/home" "$tmp/node-build" "$tmp/archive/quintet-main"
for tool in sh bash python3 git tar dirname mkdir mktemp rm id cp chmod uname cat env gzip; do
    ln -s "$(command -v "$tool")" "$tmp/bin/$tool"
done
export PATH="$tmp/bin"
export HOME="$tmp/home" XDG_DATA_HOME="$tmp/home/.local/share"
export PI_CODING_AGENT_DIR="$tmp/home/.pi/agent"
export MOCK_PI_LOG="$tmp/pi-actions" MOCK_PI_CALLS="$tmp/pi-calls" MOCK_PI_VERSION=1.6.1
export FIXTURE_ROOT="$tmp" MOCK_PI_SOURCE="$root/tests/mock-pi.py"

# Build a fake official Node archive with working version probes.
platform="$(python3 -c 'import platform; print({"Linux":"linux","Darwin":"darwin"}[platform.system()])')"
arch="$(python3 -c 'import platform; print({"x86_64":"x64","amd64":"x64","aarch64":"arm64","arm64":"arm64"}[platform.machine().lower()])')"
version="$(python3 -B -c 'import sys; sys.path.insert(0,sys.argv[1]); from bootstrap import NODE_VERSION; print(NODE_VERSION)' "$root/lib/quintet_install")"
export NODE_FIXTURE="node-$version-$platform-$arch.tar.gz"
mkdir -p "$tmp/node-build/${NODE_FIXTURE%.tar.gz}/bin"
printf '#!/bin/sh\nprintf "%s\\n"\n' "$version" > "$tmp/node-build/${NODE_FIXTURE%.tar.gz}/bin/node"
printf '#!/bin/sh\nprintf "11.0.0\\n"\n' > "$tmp/node-build/${NODE_FIXTURE%.tar.gz}/bin/npm"
chmod +x "$tmp/node-build/${NODE_FIXTURE%.tar.gz}/bin/"*
tar -czf "$tmp/$NODE_FIXTURE" -C "$tmp/node-build" "${NODE_FIXTURE%.tar.gz}"
python3 - "$tmp" "$NODE_FIXTURE" <<'PY'
from pathlib import Path
import hashlib, sys
base, name = Path(sys.argv[1]), sys.argv[2]
(base / "SHASUMS256.txt").write_text(f"{hashlib.sha256((base / name).read_bytes()).hexdigest()}  {name}\n")
PY

# Fake upstream Pi installer; fail if the caller left a controlling TTY.
cat > "$tmp/pi-installer.sh" <<'PI'
#!/bin/sh
set -eu
if ( : <> /dev/tty ) 2>/dev/null; then exit 21; fi
node --version
npm --version
mkdir -p "$HOME/.local/bin" "$PI_CODING_AGENT_DIR"
cp "$MOCK_PI_SOURCE" "$HOME/.local/bin/pi"
chmod +x "$HOME/.local/bin/pi"
printf 'installed\n' > "$FIXTURE_ROOT/pi-installed"
PI

# Fake HTTPS downloads, including the source archive for curl | sh.
cat > "$tmp/bin/curl" <<'CURL'
#!/usr/bin/env python3
from pathlib import Path
import os, shutil, sys
base = Path(os.environ["FIXTURE_ROOT"])
args = sys.argv[1:]
url = next(arg for arg in args if arg.startswith("https://"))
out = Path(args[args.index("-o")+1])
with (base/"downloads").open("a") as log:
    print(url, file=log)
if url == "https://pi.dev/install.sh":
    src = base/"pi-installer.sh"
elif url.endswith("/SHASUMS256.txt"):
    src = base/"SHASUMS256.txt"
elif url.endswith("/" + os.environ["NODE_FIXTURE"]):
    src = base/os.environ["NODE_FIXTURE"]
elif url == "https://codeload.github.com/LazyGreed/quintet/tar.gz/refs/heads/main":
    src = base/"source.tar.gz"
else:
    sys.exit(f"unexpected URL: {url}")
shutil.copyfile(src, out)
CURL
chmod +x "$tmp/bin/curl"

# Stream the installer from an unrelated directory: fetch source and install Pi
# + Node + both extensions without a prompt. The fixture contains current files.
for entry in install.sh AGENTS.md lib agents skills config; do
    cp -R "$root/$entry" "$tmp/archive/quintet-main/"
done
tar -czf "$tmp/source.tar.gz" -C "$tmp/archive" quintet-main
(cd "$tmp" && sh < "$root/install.sh") > "$tmp/stream.log"
[[ -f "$tmp/pi-installed" && -x "$HOME/.local/bin/pi" ]]
[[ -x "$XDG_DATA_HOME/pi-node/current/bin/node" ]]
[[ -f "$PI_CODING_AGENT_DIR/AGENTS.md" ]]
python3 - "$tmp" <<'PY'
from pathlib import Path
import json, sys
base = Path(sys.argv[1])
assert "DONE" in (base / "stream.log").read_text()
for name in ("settings.json", "subagents.json", "mcp.json"):
    assert json.loads((base / "home/.pi/agent" / name).read_text()) == json.loads((base / "archive/quintet-main/config" / name).read_text())
assert len((base / "downloads").read_text().splitlines()) == 4
assert len((base / "pi-actions").read_text().splitlines()) == 5
PY

# Second local run discovers the existing Pi and skips all downloads and writes.
sh "$root/install.sh" > "$tmp/repeat.log"
python3 - "$tmp" <<'PY'
from pathlib import Path
import sys
base = Path(sys.argv[1])
assert len((base / "downloads").read_text().splitlines()) == 4
assert len((base / "pi-actions").read_text().splitlines()) == 5
assert "SKIP Pi: already installed" in (base / "repeat.log").read_text()
assert "WRITE " not in (base / "repeat.log").read_text()
PY

# Dry run never installs Pi or Node. Bad checksums must fail before installing Pi.
export HOME="$tmp/bad-home" XDG_DATA_HOME="$tmp/bad-home/.local/share"
export PI_CODING_AGENT_DIR="$HOME/.pi/agent"
mkdir -p "$HOME"
sh "$root/install.sh" --dry-run > "$tmp/preview.log"
[[ ! -e "$HOME/.pi" && ! -e "$XDG_DATA_HOME" ]]
printf '0000  %s\n' "$NODE_FIXTURE" > "$tmp/SHASUMS256.txt"
if sh "$root/install.sh" > "$tmp/bad.log" 2>&1; then
    printf 'Expected checksum failure\n' >&2
    exit 1
fi
[[ ! -e "$HOME/.local/bin/pi" && ! -e "$PI_CODING_AGENT_DIR/AGENTS.md" ]]
python3 - "$tmp/bad.log" <<'PY'
from pathlib import Path
import sys
assert "checksum verification failed" in Path(sys.argv[1]).read_text()
PY
printf 'bootstrap E2E PASS: streamed install, missing Pi/Node, all five packages and exact JSON defaults, no TTY, rerun, dry-run, checksum rejection\n'
