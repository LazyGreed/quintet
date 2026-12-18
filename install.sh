#!/usr/bin/env bash
set -euo pipefail

script="${BASH_SOURCE[0]}"
_link_hops=0
while [[ -L "$script" ]]; do
  ((++_link_hops <= 40)) || { printf 'Symlink loop: %s\n' "$script" >&2; exit 1; }
  link_dir="$(cd -- "$(dirname -- "$script")" && pwd -P)"
  script="$(readlink -- "$script")"
  [[ "$script" == /* ]] || script="$link_dir/$script"
done
source_dir="$(cd -- "$(dirname -- "$script")" && pwd -P)"
exec bash "$source_dir/lib/install.sh" "$source_dir" "$@"
