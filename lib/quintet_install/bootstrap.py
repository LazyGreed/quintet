"""Noninteractive, user-local Pi bootstrap using official upstream installers."""
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

NODE_VERSION = "v24.24.0"
PI_INSTALLER = "https://pi.dev/install.sh"
NODE_BASE = "https://nodejs.org/dist"


def run(*argv, **kwargs):
    # Neither the installer nor its descendants have a controlling terminal.
    return subprocess.run(argv, stdin=subprocess.DEVNULL, start_new_session=True,
                          check=True, **kwargs)


def download(url, path):
    run("curl", "-fsSL", "--retry", "3", url, "-o", str(path))


def node_ready():
    try:
        result = run("node", "--version", capture_output=True, text=True)
        match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", result.stdout.strip())
        if not match or tuple(map(int, match.groups())) < (22, 19, 0):
            return False
        run("npm", "--version", capture_output=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def prepend_path(path):
    os.environ["PATH"] = str(path) + os.pathsep + os.environ.get("PATH", "")


def ensure_node():
    if node_ready():
        return
    base = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "pi-node"
    current = base / "current"
    if (current / "bin/node").is_file() and (current / "bin/npm").is_file():
        prepend_path(current / "bin")
        if node_ready():
            return
    system = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system())
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if system is None or arch is None:
        raise ValueError("Automatic Node setup supports Linux/macOS x64 and arm64. Install Node >=22.19 and npm for this platform.")
    if system == "linux" and platform.libc_ver()[0] != "glibc":
        raise ValueError("Official Node binaries require glibc; install Node >=22.19 and npm from your distribution.")
    name = f"node-{NODE_VERSION}-{system}-{arch}"
    filename = name + ".tar.gz"
    base.mkdir(parents=True, exist_ok=True)
    target = base / name
    if not (target / "bin/node").is_file():
        print(f"INSTALL Node.js {NODE_VERSION} ({system}/{arch})", flush=True)
        with tempfile.TemporaryDirectory(dir=base, prefix=".quintet-node-") as scratch:
            stage = Path(scratch)
            download(f"{NODE_BASE}/{NODE_VERSION}/SHASUMS256.txt", stage / "SHASUMS256.txt")
            download(f"{NODE_BASE}/{NODE_VERSION}/{filename}", stage / filename)
            expected = next((line.split()[0] for line in (stage / "SHASUMS256.txt").read_text().splitlines()
                             if len(line.split()) == 2 and line.split()[1].lstrip("*") == filename), None)
            with (stage / filename).open("rb") as stream:
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if expected is None or digest.hexdigest() != expected:
                raise ValueError("Node.js archive checksum verification failed")
            run("tar", "-xzf", str(stage / filename), "-C", str(stage))
            if not (stage / name / "bin/node").is_file() or not (stage / name / "bin/npm").is_file():
                raise ValueError("Incomplete Node.js archive")
            # Do not overwrite an existing unknown directory.
            (stage / name).rename(target)
    prepend_path(target / "bin")
    if not node_ready():
        raise ValueError("Downloaded Node.js cannot run on this platform")
    # Pi's managed launcher knows this location. Preserve non-symlink user files.
    if current.exists() and not current.is_symlink():
        raise ValueError(f"Cannot update Node link: {current} is not a symlink")
    with tempfile.TemporaryDirectory(dir=base, prefix=".quintet-link-") as scratch:
        link = Path(scratch) / "current"
        link.symlink_to(target, target_is_directory=True)
        link.replace(current)


def ensure_pi(pi_dir):
    # Discover an existing user-local Pi even if the current shell lacks its path.
    if not shutil.which("pi"):
        for directory in (Path.home() / ".local/bin", pi_dir / "bin"):
            if (directory / "pi").is_file():
                prepend_path(directory)
                break
    if shutil.which("pi"):
        # An existing launcher may need Node restored or put on PATH.
        try:
            run("pi", "--version", capture_output=True)
        except subprocess.CalledProcessError:
            ensure_node()
            run("pi", "--version", capture_output=True)
        print("SKIP Pi: already installed", flush=True)
        return
    print("INSTALL Pi via https://pi.dev/install.sh", flush=True)
    ensure_node()
    prepend_path(Path.home() / ".local/bin")
    os.environ["PI_CODING_AGENT_DIR"] = str(pi_dir)
    with tempfile.TemporaryDirectory(prefix="quintet-pi-") as scratch:
        script = Path(scratch) / "install.sh"
        download(PI_INSTALLER, script)
        run("sh", str(script))
    if not shutil.which("pi") and (pi_dir / "bin/pi").is_file():
        prepend_path(pi_dir / "bin")
    if not shutil.which("pi"):
        raise ValueError("Pi installer returned without a discoverable pi executable")
    print("Pi installed:", shutil.which("pi"), flush=True)
    print("If pi is not on your shell PATH, add $HOME/.local/bin or use the path above.")
