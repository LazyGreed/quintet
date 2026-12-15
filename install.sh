#!/bin/sh
# Local checkout and curl | sh entrypoint. Always unattended.
set -eu

quintet_prerequisites() {
    missing=''
    for tool in python3 bash git curl tar; do
        if ! command -v "$tool" >/dev/null 2>&1; then missing="$missing $tool"; fi
    done
    [ -n "$missing" ] || return 0
    for flag in "$@"; do
        case "$flag" in --dry-run|--help|-h)
            printf 'Missing prerequisites:%s (no changes made)\n' "$missing" >&2
            return 1 ;;
        esac
    done
    printf 'Installing prerequisites:%s\n' "$missing"
    # Do not ask for credentials or use interactive privilege escalation.
    if command -v brew >/dev/null 2>&1; then
        NONINTERACTIVE=1 HOMEBREW_NO_AUTO_UPDATE=1 brew install $missing </dev/null
        return
    fi
    run_as_root=''
    if [ "$(id -u)" -ne 0 ]; then
        if command -v sudo >/dev/null 2>&1 && sudo -n true </dev/null 2>/dev/null; then
            run_as_root='sudo -n'
        else
            printf 'Missing prerequisites:%s. Install them or provide passwordless sudo.\n' "$missing" >&2
            return 1
        fi
    fi
    if command -v apt-get >/dev/null 2>&1; then
        $run_as_root env DEBIAN_FRONTEND=noninteractive apt-get update </dev/null
        $run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y $missing </dev/null
    elif command -v dnf >/dev/null 2>&1; then
        $run_as_root dnf install -y $missing </dev/null
    elif command -v pacman >/dev/null 2>&1; then
        # Arch packages Python 3 as "python".
        packages=''
        for tool in $missing; do
            [ "$tool" != python3 ] || tool=python
            packages="$packages $tool"
        done
        $run_as_root pacman -S --needed --noconfirm $packages </dev/null
    elif command -v apk >/dev/null 2>&1; then
        $run_as_root apk add --no-interactive $missing </dev/null
    elif command -v zypper >/dev/null 2>&1; then
        $run_as_root zypper --non-interactive install $missing </dev/null
    else
        printf 'Unsupported package manager. Install:%s\n' "$missing" >&2
        return 1
    fi
}

quintet_main() {
    quintet_prerequisites "$@"
    case "$0" in
        */install.sh|install.sh)
            source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
            if [ -f "$source_dir/lib/quintet_install/install.py" ]; then
                python3 -I -B "$source_dir/lib/quintet_install/install.py" "$@"
                return
            fi
            ;;
    esac
    # Streamed shell has no source checkout. Fetch the public main archive.
    scratch=$(mktemp -d)
    trap 'rm -rf -- "$scratch"' 0
    trap 'exit 130' INT
    trap 'exit 143' TERM
    curl -fsSL --retry 3 https://codeload.github.com/LazyGreed/quintet/tar.gz/refs/heads/main -o "$scratch/source.tar.gz"
    mkdir "$scratch/source"
    tar -xzf "$scratch/source.tar.gz" -C "$scratch/source" --strip-components=1
    python3 -I -B "$scratch/source/lib/quintet_install/install.py" "$@"
}

quintet_main "$@"
