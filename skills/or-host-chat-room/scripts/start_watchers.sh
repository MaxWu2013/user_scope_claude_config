#!/usr/bin/env bash
# Start supervisor and nudge watcher windows in the room tmux session.
# Idempotent: if the recorded window still exists, do not start a second one.
# Usage: start_watchers.sh --room ROOM
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

ROOM=""
while [ $# -gt 0 ]; do
  case "$1" in
    --room) ROOM="${2:-}"; shift 2;;
    -h|--help) sed -n '2,5p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$ROOM" ] || { echo "FATAL: --room is required" >&2; exit 2; }
validate_room_name "$ROOM"

STATE="$(room_state_dir "$ROOM")"
[ -d "$STATE" ] || { echo "FATAL: no state dir $STATE" >&2; exit 1; }
SESSION="$(cat "$STATE/host-session" 2>/dev/null || room_tmux_session "$ROOM")"
SESSION="${SESSION//$'\r'/}"
SESSION="${SESSION//$'\n'/}"
[ -n "$SESSION" ] || SESSION="$(room_tmux_session "$ROOM")"

command -v tmux >/dev/null || { echo "FATAL: tmux not on PATH" >&2; exit 1; }
if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "FATAL: tmux session $SESSION does not exist" >&2
  exit 1
fi

window_live() {
  local id="$1" found
  [ -n "$id" ] || return 1
  found="$(tmux list-windows -t "$SESSION" -F '#{window_id}' 2>/dev/null || true)"
  printf '%s\n' "$found" | grep -Fxq "$id"
}

# Start (or reuse) a named watcher window. Prints the window id.
ensure_watcher() {
  local name="$1" rec="$2" script="$3"
  local existing="" wid
  if [ -f "$rec" ]; then
    existing="$(tr -d '\r\n' < "$rec")"
  fi
  if window_live "$existing"; then
    printf '%s\n' "$existing"
    return 0
  fi
  wid="$(tmux new-window -d -t "$SESSION" -n "$name" -c "$STATE" -P -F '#{window_id}')"
  [ -n "$wid" ] || { echo "FATAL: could not create tmux window $name in $SESSION" >&2; exit 1; }
  printf '%s\n' "$wid" > "$rec"
  tmux send-keys -t "$wid" "exec bash '$SKILL_DIR/scripts/$script' --room '$ROOM'" Enter
  printf '%s\n' "$wid"
}

SUP="$(ensure_watcher supervisor "$STATE/supervisor-window" supervise.sh)"
NUDGE="$(ensure_watcher nudge "$STATE/nudge-window" nudge_watch.sh)"
printf 'SUPERVISOR=%s NUDGE=%s\n' "$SUP" "$NUDGE"
