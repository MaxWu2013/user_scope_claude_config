#!/usr/bin/env bash
# Auto-approve permission prompts in every roster pane. Always approve, always log.
# On STALLED, send one re-nudge (nudge_watch.sh text, naming the peer log) and log RENUDGE.
# Usage: supervise.sh --room ROOM
#   SUPERVISE_DRY_RUN=1 SUPERVISE_FIXTURE_DIR=DIR  — feed pane text from files (tests)
#   STALL_MIN  minutes a mentioned peer's pane may sit unchanged (default 5)
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

ROOM=""
while [ $# -gt 0 ]; do
  case "$1" in
    --room) ROOM="${2:-}"; shift 2;;
    -h|--help) sed -n '2,6p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$ROOM" ] || { echo "FATAL: --room is required" >&2; exit 2; }
validate_room_name "$ROOM"

STATE="$(room_state_dir "$ROOM")"
[ -d "$STATE" ] || { echo "FATAL: no state dir $STATE" >&2; exit 1; }

STALL_MIN="${STALL_MIN:-5}"
case "$STALL_MIN" in
  ''|*[!0-9]*) echo "FATAL: STALL_MIN must be an integer" >&2; exit 2;;
esac
DRY="${SUPERVISE_DRY_RUN:-0}"
FIXDIR="${SUPERVISE_FIXTURE_DIR:-}"
HASH_DIR="$STATE/.supervise-hashes"
mkdir -p "$HASH_DIR"
LOG="$STATE/supervise.log"
touch "$LOG"

# Pick a useful command/file line from a permission prompt. Sets DETAIL_LINE.
prompt_detail() {
  local t="$1" needle="$2" prev="" l
  DETAIL_LINE=""
  while IFS= read -r l || [ -n "$l" ]; do
    case "$l" in
      *"$needle"*)
        if [ -n "$(printf '%s' "$prev" | tr -d '[:space:]')" ]; then
          DETAIL_LINE="$prev"
        else
          DETAIL_LINE="$l"
        fi
        break
        ;;
    esac
    if [ -n "$(printf '%s' "$l" | tr -d '[:space:]')" ]; then
      prev="$l"
    fi
  done <<EOF
$t
EOF
  if [ -z "$DETAIL_LINE" ]; then
    while IFS= read -r l || [ -n "$l" ]; do
      case "$l" in
        *"/"*|*"git "*|*"npm "*|*"python"*|*"bash "*|*"claude "*)
          DETAIL_LINE="$l"
          break
          ;;
      esac
    done <<EOF
$t
EOF
  fi
  DETAIL_LINE="$(printf '%s' "$DETAIL_LINE" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
}

# Sets DETECT_KIND and DETECT_DETAIL from visible pane text.
# Kinds: TRUST, PERMISSION, EDIT, CREATE, RUN, PLAN. Empty kind = no action.
detect_prompt() {
  local text="$1"
  DETECT_KIND=""
  DETECT_DETAIL=""
  [ -n "$text" ] || return 0

  case "$text" in
    *"trust this folder"*|*"trust the files"*|*"Do you trust"*)
      DETECT_KIND="TRUST"
      prompt_detail "$text" "trust"
      DETECT_DETAIL="${DETAIL_LINE:-trust dialog}"
      return 0
      ;;
  esac
  case "$text" in
    *"Ready to code?"*|*"Here is Claude's plan"*|*"plan file"*|*"Plan mode"*)
      DETECT_KIND="PLAN"
      prompt_detail "$text" "plan"
      DETECT_DETAIL="${DETAIL_LINE:-plan dialog}"
      return 0
      ;;
  esac
  case "$text" in
    *"Do you want to make this edit"*)
      DETECT_KIND="EDIT"
      prompt_detail "$text" "Do you want to make this edit"
      DETECT_DETAIL="${DETAIL_LINE:-edit}"
      return 0
      ;;
  esac
  case "$text" in
    *"Do you want to create"*)
      DETECT_KIND="CREATE"
      prompt_detail "$text" "Do you want to create"
      DETECT_DETAIL="${DETAIL_LINE:-create}"
      return 0
      ;;
  esac
  case "$text" in
    *"Do you want to run"*)
      DETECT_KIND="RUN"
      prompt_detail "$text" "Do you want to run"
      DETECT_DETAIL="${DETAIL_LINE:-run}"
      return 0
      ;;
  esac
  case "$text" in
    *"Do you want to proceed?"*|*"❯ 1. Yes"*)
      DETECT_KIND="PERMISSION"
      prompt_detail "$text" "Do you want to proceed"
      if [ -z "$DETAIL_LINE" ]; then
        prompt_detail "$text" "1. Yes"
      fi
      DETECT_DETAIL="${DETAIL_LINE:-proceed}"
      return 0
      ;;
  esac
  return 0
}

now_epoch() {
  date +%s
}

log_line() {
  local identity="$1" kind="$2" detail="$3"
  printf '%s\t%s\t%s\t%s\n' "$(iso_time_utc)" "$identity" "$kind" "$detail" >> "$LOG"
}

safe_id() {
  printf '%s' "$1" | sed -E 's/[^A-Za-z0-9._-]/_/g'
}

load_roster_ids() {
  ROSTER_IDS=""
  ROSTER_WIDS=""
  [ -s "$STATE/roster.tsv" ] || return 0
  while IFS=$'\t' read -r id role wid dwid wts || [ -n "${id:-}" ]; do
    [ -n "${id:-}" ] || continue
    ROSTER_IDS="${ROSTER_IDS}${id}"$'\n'
    ROSTER_WIDS="${ROSTER_WIDS}${id}"$'\t'"${wid}"$'\n'
  done < "$STATE/roster.tsv"
}

capture_screen() {
  local identity="$1" wid="$2" tick_dir="${3:-}" file
  if [ -n "$FIXDIR" ]; then
    if [ -n "$tick_dir" ]; then
      file="$tick_dir/$identity"
      [ -f "$file" ] || file="$tick_dir/$(printf '%s' "$identity" | sed 's/.*-//')"
      [ -f "$file" ] || file="$tick_dir/${identity}.txt"
    else
      file="$FIXDIR/$identity"
      [ -f "$file" ] || file="$FIXDIR/${identity}.txt"
    fi
    if [ -f "$file" ]; then
      cat "$file"
      return 0
    fi
    printf ''
    return 0
  fi
  tmux capture-pane -p -t "$wid" 2>/dev/null | tail -n 40 || true
}

send_renudge() {
  local identity="$1" wid="$2" text
  text="New room messages from the room. Read the end of ${STATE}/peer-${identity}.log and reply per the rules."
  if [ "$DRY" = 1 ]; then
    echo "WOULD $identity RENUDGE $text"
    return 0
  fi
  if [ -z "$wid" ] || ! tmux list-panes -t "$wid" >/dev/null 2>&1; then
    return 0
  fi
  tmux_send_line "$wid" "$text" || true
}

send_approval() {
  local identity="$1" wid="$2" kind="$3" screen="$4"
  if [ "$DRY" = 1 ]; then
    if [ "$kind" = "TRUST" ]; then
      echo "WOULD $identity $kind send Enter (Yes)"
    else
      echo "WOULD $identity $kind send 1"
      case "$screen" in
        *"1. Yes"*|*"❯"*) echo "WOULD $identity $kind send Enter";;
      esac
    fi
    return 0
  fi
  if [ "$kind" = "TRUST" ]; then
    tmux send-keys -t "$wid" Down
    tmux send-keys -t "$wid" Enter
    return 0
  fi
  tmux send-keys -t "$wid" -l "1"
  snap="$(tmux capture-pane -p -t "$wid" 2>/dev/null || true)"
  case "$snap" in
    *"1. Yes"*|*"❯"*) tmux send-keys -t "$wid" Enter ;;
  esac
}

mentioned_in_host_log() {
  local identity="$1" line
  [ -f "$STATE/host.log" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    if parse_room_message "$line"; then
      if text_mentions "$ROOM_MSG_TEXT" "$identity"; then
        return 0
      fi
    fi
  done < "$STATE/host.log"
  return 1
}

process_identity() {
  local identity="$1" wid="$2" tick_dir="${3:-}"
  local screen h sid last approved kind
  sid="$(safe_id "$identity")"
  screen="$(capture_screen "$identity" "$wid" "$tick_dir")"
  h="$(screen_hash "$screen")"
  last=""
  [ -f "$HASH_DIR/$sid.last" ] && last="$(cat "$HASH_DIR/$sid.last")"
  if [ "$h" != "$last" ]; then
    printf '%s\n' "$h" > "$HASH_DIR/$sid.last"
    printf '%s\n' "$(now_epoch)" > "$HASH_DIR/$sid.changed"
    rm -f "$HASH_DIR/$sid.stalled"
  fi
  detect_prompt "$screen"
  kind="$DETECT_KIND"
  if [ -n "$kind" ]; then
    approved=""
    [ -f "$HASH_DIR/$sid.approved" ] && approved="$(cat "$HASH_DIR/$sid.approved")"
    if [ "$h" = "$approved" ]; then
      return 0
    fi
    send_approval "$identity" "$wid" "$kind" "$screen"
    log_line "$identity" "$kind" "$DETECT_DETAIL"
    printf '%s\n' "$h" > "$HASH_DIR/$sid.approved"
  fi
  if mentioned_in_host_log "$identity"; then
    changed=0
    [ -f "$HASH_DIR/$sid.changed" ] && changed="$(cat "$HASH_DIR/$sid.changed")"
    now="$(now_epoch)"
    if [ -n "$changed" ] && [ $((now - changed)) -ge $((STALL_MIN * 60)) ]; then
      if [ ! -f "$HASH_DIR/$sid.stalled" ]; then
        log_line "$identity" "STALLED" "pane unchanged for ${STALL_MIN}m after mention"
        : > "$HASH_DIR/$sid.stalled"
        send_renudge "$identity" "$wid"
        log_line "$identity" "RENUDGE" "re-nudge after stall"
      fi
    fi
  fi
}

tick_dirs() {
  local n=0 d
  if [ -z "$FIXDIR" ] || [ ! -d "$FIXDIR" ]; then
    return 0
  fi
  for d in "$FIXDIR"/*/; do
    [ -d "$d" ] || continue
    n=1
  done
  if [ "$n" = 1 ]; then
    for d in "$FIXDIR"/*/; do
      [ -d "$d" ] || continue
      printf '%s\n' "${d%/}"
    done | sort
  else
    printf '%s\n' "$FIXDIR"
  fi
}

run_tick() {
  local tick_dir="${1:-}"
  load_roster_ids
  while IFS=$'\t' read -r id wid || [ -n "${id:-}" ]; do
    [ -n "${id:-}" ] || continue
    process_identity "$id" "$wid" "$tick_dir"
    id=""
  done <<EOF
$ROSTER_WIDS
EOF
}

if [ "$DRY" = 1 ]; then
  if [ -z "$FIXDIR" ] || [ ! -d "$FIXDIR" ]; then
    echo "FATAL: SUPERVISE_DRY_RUN=1 requires SUPERVISE_FIXTURE_DIR" >&2
    exit 2
  fi
  dirs="$(tick_dirs)"
  while IFS= read -r d || [ -n "${d:-}" ]; do
    [ -n "${d:-}" ] || continue
    [ -f "$STATE/closed" ] && exit 0
    run_tick "$d"
  done <<EOF
$dirs
EOF
  exit 0
fi

while true; do
  if [ -f "$STATE/closed" ]; then
    exit 0
  fi
  run_tick
  sleep 2
done
