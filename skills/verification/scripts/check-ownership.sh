#!/usr/bin/env bash
# Verify that changed (and optionally untracked) paths stay within declared WRITE OWNERSHIP patterns.
set -euo pipefail

# Discover the repository and index for the supplied directory, including in Git hooks.
unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_IMPLICIT_WORK_TREE GIT_INDEX_FILE \
  GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_QUARANTINE_PATH \
  GIT_NAMESPACE GIT_PREFIX GIT_SHALLOW_FILE GIT_REPLACE_REF_BASE \
  GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
export GIT_OPTIONAL_LOCKS=0 GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null GIT_NO_LAZY_FETCH=1

usage() {
  cat <<'USAGE'
Usage: check-ownership.sh --base <ref> [--head <ref>] [--worktree <dir>] [--repo <dir>] [--commits | --clean] [--require-changes] -- <allow-pattern>...

Options:
  --base <ref>        Base commit/ref to diff against (required).
  --head <ref>        Head commit/ref when checking committed diff (default: HEAD).
                      Cannot be combined with --worktree.
  --worktree <dir>    Check the union of base-to-HEAD, staged, unstaged, and
                      non-ignored untracked paths in <dir>.
  --repo <dir>        Git repository directory when --worktree is not set (default: .).
  --commits           In committed mode, check every commit from --base to --head
                      in one invocation and print one result per commit.
                      Rejects merge commits. --require-changes applies to the
                      net patch only.
  --clean             Require --worktree at --base, without local changes,
                      populated gitlinks, or an in-progress Git operation.
  --require-changes   Fail (exit 1) if zero changed paths are found.
  -h, --help          Show this help message.

Paths are relative to the repository root. Keep HEAD, the index, and working
files stable during the scan. The checker uses Git's content filters and
ignore rules, and checks executable bits and symlink types. Worktree mode
exits 2 for assume-unchanged or skip-worktree entries and for populated or
unreadable submodule directories. Committed mode checks gitlink changes at
their paths in the parent repository.

Allow patterns:
  Exact paths         AGENTS.md, src/app.py
  Directory prefixes  server/validation/ or server/validation/**
  Globs               tests/*.sh (* stays within one segment), **/*.md, server/**/*.ts
USAGE
}

base=""
head_ref=""
worktree=""
repo_dir="."
require_changes=0
commits=0
clean=0
patterns=()

while (($#)); do
  case "$1" in
    --base)
      [[ $# -ge 2 ]] || { echo "check-ownership: --base requires an argument" >&2; exit 2; }
      base="$2"
      shift 2
      ;;
    --head)
      [[ $# -ge 2 ]] || { echo "check-ownership: --head requires an argument" >&2; exit 2; }
      head_ref="$2"
      shift 2
      ;;
    --worktree)
      [[ $# -ge 2 ]] || { echo "check-ownership: --worktree requires an argument" >&2; exit 2; }
      worktree="$2"
      shift 2
      ;;
    --repo)
      [[ $# -ge 2 ]] || { echo "check-ownership: --repo requires an argument" >&2; exit 2; }
      repo_dir="$2"
      shift 2
      ;;
    --commits)
      commits=1
      shift
      ;;
    --clean)
      clean=1
      shift
      ;;
    --require-changes)
      require_changes=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      while (($#)); do
        patterns+=("$1")
        shift
      done
      break
      ;;
    -*)
      echo "check-ownership: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      patterns+=("$1")
      shift
      ;;
  esac
done

if [[ -z "$base" ]]; then
  echo "check-ownership: --base <ref> is required" >&2
  usage >&2
  exit 2
fi

if [[ -n "$worktree" && -n "$head_ref" ]]; then
  echo "check-ownership: --head cannot be combined with --worktree" >&2
  exit 2
fi

if (( commits )) && [[ -n "$worktree" ]]; then
  echo "check-ownership: --commits cannot be combined with --worktree" >&2
  exit 2
fi

if (( clean )) && [[ -z "$worktree" || "$require_changes" == 1 ]]; then
  echo "check-ownership: --clean requires --worktree and is incompatible with --require-changes" >&2
  exit 2
fi

if [[ ${#patterns[@]} -eq 0 ]]; then
  echo "check-ownership: at least one <allow-pattern> is required" >&2
  usage >&2
  exit 2
fi

git_dir="$repo_dir"
if [[ -n "$worktree" ]]; then
  git_dir="$worktree"
fi

if [[ ! -d "$git_dir" ]]; then
  echo "check-ownership: directory not found: $git_dir" >&2
  exit 2
fi

if [[ -n "$worktree" ]]; then
  if ! top="$(git -C "$git_dir" rev-parse --show-toplevel 2>/dev/null)"; then
    echo "check-ownership: not a git work tree: $git_dir" >&2
    exit 2
  fi
  git_dir="$top"
else
  if ! git -C "$git_dir" rev-parse --git-dir >/dev/null 2>&1; then
    echo "check-ownership: not a git repository: $git_dir" >&2
    exit 2
  fi
fi

if ! base_commit="$(git -C "$git_dir" rev-parse --verify --end-of-options "${base}^{commit}" 2>/dev/null)"; then
  echo "check-ownership: invalid --base ref: $base" >&2
  exit 2
fi

head_ref="${head_ref:-HEAD}"
if ! head_commit="$(git -C "$git_dir" rev-parse --verify --end-of-options "${head_ref}^{commit}" 2>/dev/null)"; then
  echo "check-ownership: invalid head ref: $head_ref" >&2
  exit 2
fi

# Convert a path glob pattern into an anchored POSIX ERE.
glob_to_ere() {
  local pat="$1"
  while [[ "$pat" == ./* ]]; do
    pat="${pat#./}"
  done
  if [[ -z "$pat" ]]; then
    echo "check-ownership: empty allow-pattern is not valid" >&2
    return 2
  fi
  if [[ "$pat" == */ ]]; then
    pat="${pat}**"
  fi

  local len=${#pat}
  local i=0
  local ere="^"
  local ch prev

  while (( i < len )); do
    if (( i + 3 <= len )) && [[ "${pat:i:3}" == "**/" ]]; then
      prev=""
      if (( i > 0 )); then
        prev="${pat:i-1:1}"
      fi
      if (( i == 0 )) || [[ "$prev" == "/" ]]; then
        ere+="(.*/)?"
        (( i += 3 ))
        continue
      fi
    fi

    if (( i + 2 <= len )) && [[ "${pat:i:2}" == "**" ]]; then
      ere+=".*"
      (( i += 2 ))
      continue
    fi

    ch="${pat:i:1}"
    case "$ch" in
      '*') ere+="[^/]*" ;;
      '?') ere+="[^/]" ;;
      '.'|'+'|'('|')'|'{'|'}'|'^'|'$'|'|'|'\'|'['|']') ere+="\\$ch" ;;
      *) ere+="$ch" ;;
    esac
    (( i += 1 ))
  done

  ere+="$"
  printf '%s\n' "$ere"
}

regexes=()
for pat in "${patterns[@]}"; do
  re="$(glob_to_ere "$pat")" || exit $?
  regexes+=("$re")
done

fail_range() {
  printf 'ownership-range: %s\n' "$1" >&2
  shift
  printf '%s\n' "$@" >&2
  exit 1
}

# One git log carries every commit's parent list and name-only diff.
check_commit_range() {
  local path sha="" parent current="$head_commit" first_path=0
  local count=0 results="$tmp_git_out/results"
  : > "$results"
  run_git_scan --no-pager log --topo-order -z --name-only --no-renames --no-relative \
    --no-ext-diff --no-textconv --ignore-submodules=none --no-notes --no-decorate \
    --no-show-signature --no-color --pretty=format:'%H %P%x00' "$base_commit..$head_commit" --

  # Git separates commits with an empty NUL field and prefixes the first path with LF.
  while IFS= read -r -d '' path; do
    if [[ -z "$path" ]]; then
      report_paths "COMMIT $sha " "commit $sha" 0 >> "$results"
      (( count += 1 ))
      sha=""
      changed_paths=()
    elif [[ -z "$sha" ]]; then
      read -r sha parent <<< "$path"
      if [[ "$sha" != "$current" || ! "$parent" =~ ^[0-9a-f]+$ ]]; then
        fail_range merge "OWNERSHIP FAIL: merge commit above BASE"
      fi
      current="$parent"
      first_path=1
    else
      if (( first_path )); then
        path="${path#$'\n'}"
        first_path=0
      fi
      changed_paths+=("$path")
    fi
  done < "$tmp_git_out/paths"
  if [[ -n "$sha" ]]; then
    report_paths "COMMIT $sha " "commit $sha" 0 >> "$results"
    (( count += 1 ))
  fi
  if [[ "$current" != "$base_commit" ]]; then
    fail_range gap "OWNERSHIP FAIL: history does not reach BASE"
  fi
  # For a single commit, its parent diff is also the net patch.
  if (( count != 1 )) || [[ -z "$sha" ]]; then
    changed_paths=()
    if [[ "$base_commit" != "$head_commit" ]]; then
      collect_git_z_paths diff "${diff_options[@]}" "$base_commit" "$head_commit" --
    fi
  fi
  report_paths "NET " net "$require_changes" >> "$results"
  cat "$results"
}

changed_paths=()
add_unique_path() {
  local candidate="$1"
  local existing
  for existing in "${changed_paths[@]+"${changed_paths[@]}"}"; do
    if [[ "$existing" == "$candidate" ]]; then
      return 0
    fi
  done
  changed_paths+=("$candidate")
}

tmp_git_out="$(mktemp -d)"
trap 'rm -rf -- "$tmp_git_out"' EXIT
# Git resolves GIT_INDEX_FILE after -C, so use an absolute temporary path.
tmp_git_out="$(cd -- "$tmp_git_out" && pwd -P)"

run_git_scan() {
  # Git can warn about unreadable paths and still exit successfully.
  if ! git -C "$git_dir" -c advice.graftFileDeprecated=false \
    -c core.fsmonitor=false -c core.untrackedCache=false -c core.ignoreCase=false \
    -c core.trustctime=true -c core.checkStat=default -c core.ignoreStat=false \
    "$@" > "$tmp_git_out/paths" 2> "$tmp_git_out/errors" || [[ -s "$tmp_git_out/errors" ]]; then
    cat "$tmp_git_out/errors" >&2
    printf 'check-ownership: incomplete Git scan (%s)\n' "$*" >&2
    return 2
  fi
}

collect_git_z_paths() {
  local path
  run_git_scan "$@"
  while IFS= read -r -d '' path; do
    add_unique_path "$path"
  done < "$tmp_git_out/paths"
}

check_submodule_directory() (
  local path="$1" directory="$git_dir/$1" ancestor
  # A missing or empty directory represents an unpopulated gitlink. Git's
  # parent diff cannot establish the state of a populated child worktree.
  if [[ -d "$directory" && ! -L "$directory" ]]; then
    unset GLOBIGNORE
    shopt -s dotglob nullglob
    local contents=("$directory"/*)
    if [[ -r "$directory" && -x "$directory" ]] && (( ${#contents[@]} == 0 )); then
      return 0
    fi
  elif (( !clean )); then
    return 0
  elif [[ ! -e "$directory" && ! -L "$directory" ]]; then
    ancestor="${directory%/*}"
    while [[ "$ancestor" != "$git_dir" ]]; do
      # Bash file tests treat an inaccessible path as missing.
      if [[ -e "$ancestor" || -L "$ancestor" ]]; then
        [[ -d "$ancestor" && -x "$ancestor" ]] && return 0
        break
      fi
      ancestor="${ancestor%/*}"
    done
    [[ "$ancestor" == "$git_dir" && -x "$git_dir" ]] && return 0
  fi
  if (( clean )); then
    printf 'check-ownership: populated or unreadable submodule path is unsupported: %s\n' "$path" >&2
  else
    printf 'check-ownership: populated or unreadable submodule directory prevents a complete scan\n  %s\n' "$path" >&2
  fi
  exit 2
)

report_paths() {
  local prefix="$1" marker="$2" require="$3" total=${#changed_paths[@]}
  local path re matched
  local -a out_of_scope=()
  if (( total == 0 )); then
    if (( require )); then
      [[ -z "$marker" ]] || printf 'ownership-range: empty\n' >&2
      echo "OWNERSHIP FAIL: no changed paths found (--require-changes)" >&2
      return 1
    fi
    printf '%sOWNERSHIP PASS: 0 changed paths\n' "$prefix"
    return 0
  fi

  for path in "${changed_paths[@]}"; do
    matched=0
    if (( !clean )); then
      for re in "${regexes[@]}"; do
        if [[ "$path" =~ $re ]]; then
          matched=1
          break
        fi
      done
    fi
    if (( !matched )); then
      out_of_scope+=("$path")
    fi
  done

  if (( ${#out_of_scope[@]} )); then
    [[ -z "$marker" ]] || printf 'ownership-range: %s\n' "$marker" >&2
    printf 'OWNERSHIP FAIL: %d out-of-scope path(s) (checked %d total)\n' "${#out_of_scope[@]}" "$total" >&2
    printf '  %s\n' "${out_of_scope[@]}" >&2
    return 1
  fi

  printf '%sOWNERSHIP PASS: %d path(s) verified\n' "$prefix" "$total"
  if [[ "$marker" != 'commit '* ]]; then
    printf '  %s\n' "${changed_paths[@]}"
  fi
}

# Disabling rename detection includes both names. Compare each pair of adjacent
# states so an index or worktree change cannot cancel an earlier change.
diff_options=(--name-only --no-renames --no-relative --no-ext-diff --no-textconv --ignore-submodules=none -z)
if (( commits )); then
  check_commit_range
  exit 0
fi

if (( clean )); then
  if [[ "$head_commit" != "$base_commit" ]]; then
    printf 'check-ownership: worktree HEAD changed (expected %s, current %s)\n' "$base_commit" "$head_commit" >&2
    exit 1
  fi
  run_git_scan rev-parse --absolute-git-dir
  IFS= read -r -d '' git_admin_dir < "$tmp_git_out/paths" || :
  git_admin_dir="${git_admin_dir%$'\n'}"
  for marker in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-apply rebase-merge sequencer; do
    if [[ -e "$git_admin_dir/$marker" || -L "$git_admin_dir/$marker" ]]; then
      printf 'check-ownership: worktree has a Git operation in progress: %s\n' "$marker" >&2
      exit 2
    fi
  done
  # A staged gitlink deletion can hide a populated path from the index scan.
  run_git_scan ls-tree -r -z "$head_commit" --
  while IFS= read -r -d '' entry; do
    if [[ "$entry" == '160000 commit '* ]]; then
      check_submodule_directory "${entry#*$'\t'}"
    fi
  done < "$tmp_git_out/paths"
fi

if [[ -n "$worktree" ]]; then
  run_git_scan ls-files -v --stage -z
  while IFS= read -r -d '' entry; do
    path="${entry#*$'\t'}"
    # Lowercase tags are assume-unchanged. S is skip-worktree.
    if [[ "$entry" == [a-zS]\ * ]]; then
      printf 'check-ownership: hidden index path (assume-unchanged or skip-worktree) prevents a complete scan\n  %s\n' "$path" >&2
      exit 2
    fi
    if (( !clean )) && [[ "$entry" == ?\ 160000\ * ]]; then
      check_submodule_directory "$path"
    fi
    printf '%s\0' "${entry:2}"
  done < "$tmp_git_out/paths" > "$tmp_git_out/index-info"

  # Rebuild the index from paths, modes, object IDs, and stages. Git then
  # checks working files without trusting cached stat data from the real index.
  GIT_INDEX_FILE="$tmp_git_out/index" run_git_scan -c core.splitIndex=false \
    update-index -z --index-info < "$tmp_git_out/index-info"
fi

if [[ "$base_commit" != "$head_commit" ]]; then
  collect_git_z_paths diff "${diff_options[@]}" "$base_commit" "$head_commit" --
fi
if [[ -n "$worktree" ]]; then
  # The private index omits intent-to-add flags. In the real index, a
  # placeholder is either a staged addition or stands in for a removed path.
  collect_git_z_paths diff --cached --ita-visible-in-index "${diff_options[@]}" "$head_commit" --
  collect_git_z_paths diff --cached --ita-invisible-in-index --diff-filter=D \
    "${diff_options[@]}" "$head_commit" --
  GIT_INDEX_FILE="$tmp_git_out/index" collect_git_z_paths -c core.fileMode=true \
    -c core.symlinks=true diff "${diff_options[@]}" --
  collect_git_z_paths ls-files --others --exclude-standard -z
fi

if (( clean )); then
  run_git_scan rev-parse --verify HEAD
  IFS= read -r current_head < "$tmp_git_out/paths"
  if [[ "$current_head" != "$head_commit" ]]; then
    printf 'check-ownership: worktree HEAD changed during cleanliness scan\n' >&2
    exit 1
  fi
fi
report_paths '' '' "$require_changes"
