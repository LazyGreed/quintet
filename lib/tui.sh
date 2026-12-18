#!/usr/bin/env bash
# Quintet installer TUI. No external TUI programs required.
# Sourced by install.sh; opens /dev/tty so preview/install output may be redirected.

quintet_tui() {
  if [[ ! -r /dev/tty || ! -w /dev/tty ]]; then
    printf 'Interactive installation needs a terminal. Use --no-tui with --harness/--scope flags.\n' >&2
    return 2
  fi
  exec 3<>/dev/tty || return 2

  local ti_pi=0 ti_claude=0 ti_agy=0 ti_codex=0 ti_scope="$scope" ti_target="${target:-$PWD}"
  local ti_workflow="$workflow" ti_web="$with_web"
  # Runtime routing, per role in order: coordinator felix vera iris nora. Seeded from
  # options/environment; the child installer then gets everything through flags only.
  local ti_rt_roles=(coordinator felix vera iris nora) ti_rt_vars=(main felix vera iris nora)
  local ti_rt_h=() ti_rt_m=() ti_rt_e=() ti_rt_a=() ti_rt_with="$rt_with" _ti_i _ti_v
  for _ti_i in 0 1 2 3 4; do
    _ti_v="rt_h_${ti_rt_vars[_ti_i]}"; ti_rt_h[_ti_i]="${!_ti_v}"; [[ "${ti_rt_h[_ti_i]}" != antigravity ]] || ti_rt_h[_ti_i]=agy
    _ti_v="rt_m_${ti_rt_vars[_ti_i]}"; ti_rt_m[_ti_i]="${!_ti_v}"
    _ti_v="rt_e_${ti_rt_vars[_ti_i]}"; ti_rt_e[_ti_i]="${!_ti_v}"
    _ti_v="rt_a_${ti_rt_vars[_ti_i]}"; ti_rt_a[_ti_i]="${!_ti_v}"
  done
  unset QUINTET_COORDINATOR QUINTET_WITH_RUNTIME
  for _ti_v in FELIX VERA IRIS NORA; do
    unset "QUINTET_$_ti_v" "QUINTET_${_ti_v}_MODEL" "QUINTET_${_ti_v}_EFFORT" "QUINTET_${_ti_v}_ACCOUNT"
  done
  unset QUINTET_COORDINATOR_MODEL QUINTET_COORDINATOR_EFFORT QUINTET_COORDINATOR_ACCOUNT
  local _ti_h _ti_list=()
  IFS=',' read -r -a _ti_list <<< "$harness"
  for _ti_h in "${_ti_list[@]}"; do
    case "$_ti_h" in
      pi) ti_pi=1 ;;
      claude) ti_claude=1 ;;
      antigravity|agy) ti_agy=1 ;;
      codex) ti_codex=1 ;;
    esac
  done
  local ti_focus=0 ti_message='' ti_preview='' ti_preview_file='' ti_rt_file='' ti_key='' ti_next=''
  local ti_bold='' ti_reset='' ti_reverse=''
  if [[ -z "${NO_COLOR:-}" && "${TERM:-dumb}" != dumb ]]; then
    ti_bold=$'\033[1m'; ti_reset=$'\033[0m'; ti_reverse=$'\033[7m'
  fi

  _quintet_tui_cleanup() {
    trap - INT TERM RETURN
    printf '\033[?25h%s\n' "$ti_reset" >&3 2>/dev/null || true
    if [[ -n "$ti_preview_file" ]]; then rm -f -- "$ti_preview_file"; ti_preview_file=''; fi
    if [[ -n "$ti_rt_file" ]]; then rm -f -- "$ti_rt_file"; ti_rt_file=''; fi
    exec 3>&- 2>/dev/null || true
  }
  trap '_quintet_tui_cleanup; trap - RETURN' RETURN
  trap '_quintet_tui_cleanup; exit 130' INT
  trap '_quintet_tui_cleanup; exit 143' TERM
  # No stty changes; Bash read -s handles each key and preserves terminal settings.
  _quintet_tui_line() {
    local idx="$1" txt="$2" mark='  '
    [[ "$ti_focus" -eq "$idx" ]] && mark='> '
    if [[ "$ti_focus" -eq "$idx" ]]; then
      printf ' %s%s%s%s\n' "$ti_reverse" "$mark" "$txt" "$ti_reset" >&3
    else
      printf ' %s%s\n' "$mark" "$txt" >&3
    fi
  }
  _quintet_tui_draw() {
    printf '\033[?25l\033[H\033[J' >&3
    printf '%sQUINTET  /  INSTALL%s\n' "$ti_bold" "$ti_reset" >&3
    printf 'Native Pi, Claude Code, Codex, and Antigravity CLI agents. No extra TUI dependencies.\n\n' >&3
    printf '%sHARNESS%s  (select one or more)\n' "$ti_bold" "$ti_reset" >&3
    _quintet_tui_line 0 "[$([[ $ti_pi -eq 1 ]] && echo x || echo ' ')] Pi"
    _quintet_tui_line 1 "[$([[ $ti_claude -eq 1 ]] && echo x || echo ' ')] Claude Code"
    _quintet_tui_line 2 "[$([[ $ti_agy -eq 1 ]] && echo x || echo ' ')] Antigravity CLI"
    _quintet_tui_line 3 "[$([[ $ti_codex -eq 1 ]] && echo x || echo ' ')] Codex"
    printf '\n%sSCOPE%s\n' "$ti_bold" "$ti_reset" >&3
    _quintet_tui_line 4 "($([[ "$ti_scope" == global ]] && echo '*' || echo ' ')) Global    (~/.pi/agent, ~/.claude, ~/.codex, Antigravity)"
    _quintet_tui_line 5 "($([[ "$ti_scope" == project ]] && echo '*' || echo ' ')) Project   (repo-local .pi, .claude, .codex, .agents)"
    if [[ "$ti_scope" == project ]]; then
      _quintet_tui_line 6 "Project directory: $ti_target"
    else
      printf '   Project directory: (choose Project to edit)\n' >&3
    fi
    printf '\n%sWORKFLOW%s\n' "$ti_bold" "$ti_reset" >&3
    _quintet_tui_line 7 "($([[ "$ti_workflow" == v1 ]] && echo '*' || echo ' ')) v1  Coordinator-sequenced handoffs"
    _quintet_tui_line 8 "($([[ "$ti_workflow" == v2 ]] && echo '*' || echo ' ')) v2  Dependency graph and revision-bound review"
    _quintet_tui_line 9 "($([[ "$ti_workflow" == v4 ]] && echo '*' || echo ' ')) v4  Colored Workflow Net kernel [experimental]"
    printf '\n%sOPTIONAL%s\n' "$ti_bold" "$ti_reset" >&3
    _quintet_tui_line 10 "[$([[ $ti_web -eq 1 ]] && echo x || echo ' ')] Web search and fetch (Pi extension / Claude & Antigravity native tools)"
    printf '   Runtime routing: %s  (press r to configure)\n' "$(_quintet_tui_rt_summary)" >&3
    printf '\n' >&3
    _quintet_tui_line 11 'Review installation →'
    _quintet_tui_line 12 'Cancel'
    printf '\n↑/↓ or j/k navigate  ·  Space/Enter select  ·  4 workflow v4  ·  r runtime routing  ·  Esc quit\n' >&3
    [[ -z "$ti_message" ]] || printf '\n%s\n' "$ti_message" >&3
  }
  _quintet_tui_readkey() {
    ti_key=''
    IFS= read -rsn1 ti_key <&3 || return 1
    if [[ "$ti_key" == $'\e' ]]; then
      ti_next=''
      if IFS= read -rsn1 -t 0.12 ti_next <&3; then
        if [[ "$ti_next" == '[' || "$ti_next" == 'O' ]]; then
          IFS= read -rsn1 -t 0.12 ti_next <&3 || true
          case "$ti_next" in A) ti_key=up ;; B) ti_key=down ;; C) ti_key=right ;; D) ti_key=left ;; *) ti_key=other ;; esac
        else
          ti_key=other
        fi
      else
        ti_key=escape
      fi
    elif [[ -z "$ti_key" ]]; then
      ti_key=enter
    fi
  }
  _quintet_tui_harness() {
    local hs=()
    ((ti_pi)) && hs+=(pi)
    ((ti_claude)) && hs+=(claude)
    ((ti_agy)) && hs+=(antigravity)
    ((ti_codex)) && hs+=(codex)
    local IFS=','
    printf '%s' "${hs[*]}"
  }
  _quintet_tui_args() {
    ti_args=(--harness "$(_quintet_tui_harness)" --scope "$ti_scope" --workflow "$ti_workflow")
    [[ "$ti_scope" != project ]] || ti_args+=(--target "$ti_target")
    if ((ti_web)); then ti_args+=(--with-web); else ti_args+=(--no-web); fi
    local i r
    for i in 0 1 2 3 4; do
      r="${ti_rt_roles[i]}"
      [[ -z "${ti_rt_h[i]}" ]] || ti_args+=("--$r" "${ti_rt_h[i]}")
      [[ -z "${ti_rt_m[i]}" ]] || ti_args+=(--model "$r=${ti_rt_m[i]}")
      [[ -z "${ti_rt_e[i]}" ]] || ti_args+=(--effort "$r=${ti_rt_e[i]}")
      [[ -z "${ti_rt_a[i]}" ]] || ti_args+=(--account "$r=${ti_rt_a[i]}")
    done
    if ((ti_rt_with)); then ti_args+=(--with-runtime); fi
  }
  _quintet_tui_rt_summary() {
    local i custom=0
    for i in 0 1 2 3 4; do
      [[ -z "${ti_rt_h[i]}${ti_rt_m[i]}${ti_rt_e[i]}${ti_rt_a[i]}" ]] || custom=1
    done
    if ((custom || ti_rt_with)); then printf 'configured'; else printf 'all native'; fi
  }
  _quintet_tui_rt_next() {
    case "$1" in '') printf pi ;; pi) printf claude ;; claude) printf codex ;; codex) printf agy ;; *) printf '' ;; esac
  }
  # Edit one text field of a role; empty input keeps it, '-' clears it.
  _quintet_tui_rt_edit() {
    local kind="$1" i="$2" cur new=''
    case "$kind" in m) cur="${ti_rt_m[i]}" ;; e) cur="${ti_rt_e[i]}" ;; a) cur="${ti_rt_a[i]}" ;; esac
    printf '\033[?25h\n%s %s [%s] (- clears): ' "${ti_rt_roles[i]}" "$([[ $kind == m ]] && echo model || { [[ $kind == e ]] && echo effort || echo account; })" "$cur" >&3
    IFS= read -r new <&3 || return 1
    [[ -n "$new" ]] || return 0
    [[ "$new" != - ]] || new=''
    case "$kind" in m) ti_rt_m[i]="$new" ;; e) ti_rt_e[i]="$new" ;; a) ti_rt_a[i]="$new" ;; esac
  }
  _quintet_tui_runtime() {
    local rf=0 i pv_status line name
    while :; do
      printf '\033[?25l\033[H\033[J' >&3
      printf '%sQUINTET  /  RUNTIME ROUTING%s\n' "$ti_bold" "$ti_reset" >&3
      printf 'Run a role on another harness, model, effort, or account through quintet-rt.\n\n' >&3
      for i in 0 1 2 3 4; do
        name="${ti_rt_roles[i]}"
        local hv="${ti_rt_h[i]:-(default)}"
        ti_focus_rt_line "$i" "$(printf '%-12s harness=%-9s model=%s effort=%s account=%s' "$name" "$hv" "${ti_rt_m[i]:--}" "${ti_rt_e[i]:--}" "${ti_rt_a[i]:--}")"
      done
      ti_focus_rt_line 5 "[$([[ $ti_rt_with -eq 1 ]] && echo x || echo ' ')] Write runtime files and runtime.json even if every role is native"
      ti_focus_rt_line 6 'Back'
      printf '\nEnter/Space: cycle harness or toggle  ·  m model  ·  e effort  ·  a account  ·  Esc back\n' >&3
      printf '\n%sROUTING PREVIEW%s\n' "$ti_bold" "$ti_reset" >&3
      if (( !ti_pi && !ti_claude && !ti_agy && !ti_codex )); then
        printf '  Select at least one harness first.\n' >&3
      else
        _quintet_tui_args
        ti_rt_file="$(mktemp)"
        pv_status=0
        "$source_dir/install.sh" "${ti_args[@]}" --routing-preview > "$ti_rt_file" 2>&1 || pv_status=$?
        if ((pv_status)); then
          printf '  ERROR: %s\n' "$(tail -n 1 "$ti_rt_file")" >&3
        else
          while IFS= read -r line; do printf '  %s\n' "${line:0:110}" >&3; done < "$ti_rt_file"
        fi
        rm -f -- "$ti_rt_file"; ti_rt_file=''
      fi
      _quintet_tui_readkey || return 1
      case "$ti_key" in
        up|k) rf=$(((rf+6)%7)) ;;
        down|j) rf=$(((rf+1)%7)) ;;
        escape) return 0 ;;
        m|e|a) if ((rf < 5)); then _quintet_tui_rt_edit "$ti_key" "$rf" || return 1; fi ;;
        enter|' ')
          if ((rf < 5)); then ti_rt_h[rf]="$(_quintet_tui_rt_next "${ti_rt_h[rf]}")"
          elif ((rf == 5)); then ti_rt_with=$((1-ti_rt_with))
          else return 0; fi ;;
      esac
    done
  }
  ti_focus_rt_line() {
    local idx="$1" txt="$2"
    if [[ "$rf" -eq "$idx" ]]; then printf ' %s> %s%s\n' "$ti_reverse" "$txt" "$ti_reset" >&3
    else printf '   %s\n' "$txt" >&3; fi
  }
  _quintet_tui_review() {
    if (( !ti_pi && !ti_claude && !ti_agy && !ti_codex )); then
      ti_message='Select at least one harness.'; return 1
    fi
    if [[ "$ti_scope" == project && ! -d "$ti_target" ]]; then
      ti_message='Project directory does not exist.'; return 1
    fi
    _quintet_tui_args
    ti_preview_file="$(mktemp)"
    if ! "$source_dir/install.sh" "${ti_args[@]}" --dry-run > "$ti_preview_file" 2>&1; then
      ti_message="Preview failed: $(tail -n 1 "$ti_preview_file")"
      rm -f -- "$ti_preview_file"; ti_preview_file=''; return 1
    fi
    local n relocations preview_focus=0 result=0 preview_limit=10 migration='' carry='' line=''
    n="$(grep -c '^WRITE ' "$ti_preview_file" || true)"
    relocations="$(grep -c '^RELOCATE RULE ' "$ti_preview_file" || true)"
    if grep -q '^ARCHIVE ' "$ti_preview_file"; then
      migration='Archive the previous Antigravity plugin under ~/.gemini/config/quintet-backups.'
    elif grep -q '^KEEP ' "$ti_preview_file"; then
      migration='Keep the previous Antigravity plugin in place.'
    fi
    if grep -q '^CARRY ' "$ti_preview_file"; then
      carry='Carry user rules into the new plugin before archiving.'
    fi
    local routing=''
    routing="$(grep -E '^(ROUTING|RUNTIME) ' "$ti_preview_file" | cut -c1-110 || true)"
    if [[ -n "$routing" ]]; then preview_limit=$((preview_limit-$(printf '%s\n' "$routing" | wc -l | tr -d ' ')-1)); fi
    [[ -z "$migration" ]] || preview_limit=$((preview_limit-1))
    [[ -z "$carry" ]] || preview_limit=$((preview_limit-1))
    if ((relocations)); then preview_limit=$((preview_limit-1)); fi
    ((preview_limit >= 2)) || preview_limit=2
    while :; do
      printf '\033[?25l\033[H\033[J' >&3
      printf '%sQUINTET  /  REVIEW%s\n\n' "$ti_bold" "$ti_reset" >&3
      printf ' Harness   %s\n Scope     %s\n' "$(_quintet_tui_harness)" "$ti_scope" >&3
      [[ "$ti_scope" != project ]] || printf ' Target    %s\n' "$ti_target" >&3
      printf ' Workflow  %s\n Web       %s\n Planned   %s file writes\n' "$ti_workflow" "$([[ $ti_web -eq 1 ]] && echo enabled || echo disabled)" "$n" >&3
      [[ -z "$migration" ]] || printf ' %s\n' "$migration" >&3
      [[ -z "$carry" ]] || printf ' %s\n' "$carry" >&3
      if [[ -n "$routing" ]]; then
        printf '\n %sRouting%s\n' "$ti_bold" "$ti_reset" >&3
        while IFS= read -r line; do printf '  %s\n' "$line" >&3; done <<< "$routing"
      fi
      if ((relocations)); then
        printf ' Old rule backups to relocate: %s (outside rule discovery).\n' "$relocations" >&3
      fi
      printf '\n%sPlanned file writes%s\n' "$ti_bold" "$ti_reset" >&3
      grep '^WRITE ' "$ti_preview_file" | head -n "$preview_limit" >&3 || true
      if ((n > preview_limit)); then printf '  ... and %s more\n' "$((n-preview_limit))" >&3; fi
      printf '\nExisting changed files are backed up. Model settings remain unchanged.\n\n' >&3
      if ((preview_focus == 0)); then printf ' %s> Install%s     Back     Cancel\n' "$ti_reverse" "$ti_reset" >&3
      elif ((preview_focus == 1)); then printf '   Install    %s> Back%s     Cancel\n' "$ti_reverse" "$ti_reset" >&3
      else printf '   Install     Back    %s> Cancel%s\n' "$ti_reverse" "$ti_reset" >&3; fi
      printf '\n←/→ or h/l select  ·  Enter confirm  ·  Esc back\n' >&3
      _quintet_tui_readkey || { result=2; break; }
      case "$ti_key" in
        up|left|k|h) preview_focus=$(((preview_focus+2)%3)) ;;
        down|right|j|l) preview_focus=$(((preview_focus+1)%3)) ;;
        escape) result=1; break ;;
        enter|' ')
          case "$preview_focus" in 0) result=0 ;; 1) result=1 ;; *) result=2 ;; esac
          break ;;
      esac
    done
    rm -f -- "$ti_preview_file"; ti_preview_file=''
    return "$result"
  }
  while :; do
    _quintet_tui_draw
    _quintet_tui_readkey || return 2
    ti_message=''
    case "$ti_key" in
      up|k) ti_focus=$(((ti_focus+12)%13)) ;;
      down|j) ti_focus=$(((ti_focus+1)%13)) ;;
      escape) return 0 ;;
      4) ti_workflow=v4 ;;
      r) _quintet_tui_runtime || return 2 ;;
      enter|' ')
        case "$ti_focus" in
          0) ti_pi=$((1-ti_pi)) ;;
          1) ti_claude=$((1-ti_claude)) ;;
          2) ti_agy=$((1-ti_agy)) ;;
          3) ti_codex=$((1-ti_codex)) ;;
          4) ti_scope=global ;;
          5) ti_scope=project ;;
          6)
            if [[ "$ti_scope" == project ]]; then
              printf '\033[?25h\nProject directory [%s]: ' "$ti_target" >&3
              local new_target=''
              IFS= read -r new_target <&3 || return 2
              if [[ "$new_target" == '~' ]]; then new_target="$HOME";
              elif [[ "$new_target" == '~/'* ]]; then new_target="$HOME/${new_target:2}"; fi
              [[ -z "$new_target" ]] || ti_target="$new_target"
            fi ;;
          7) ti_workflow=v1 ;;
          8) ti_workflow=v2 ;;
          9) ti_workflow=v4 ;;
          10) ti_web=$((1-ti_web)) ;;
          11)
            local review_status=0
            _quintet_tui_review || review_status=$?
            if ((review_status == 0)); then
              _quintet_tui_args
              printf '\033[?25h\033[H\033[J%sQUINTET  /  INSTALLING%s\n\n' "$ti_bold" "$ti_reset" >&3
              "$source_dir/install.sh" "${ti_args[@]}"; return $?
            elif ((review_status == 2)); then return 0; fi ;;
          12) return 0 ;;
        esac ;;
    esac
  done
}
