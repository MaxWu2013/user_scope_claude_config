#!/usr/bin/env bash
# Open a real-a2a P2P meeting room in tmux session cr-<room>.
# Usage: open_room.sh --room ROOM --topic TEXT [--config-json PATH]
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

TOPIC=""; ROOM=""; CONFIG_JSON=""
while [ $# -gt 0 ]; do
  case "$1" in
    --topic) TOPIC="${2:-}"; shift 2;;
    --room)  ROOM="${2:-}";  shift 2;;
    --config-json) CONFIG_JSON="${2:-}"; shift 2;;
    -h|--help) sed -n '2,3p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

[ -n "$TOPIC" ] || { echo "FATAL: --topic is required" >&2; exit 2; }
[ -n "$ROOM" ] || { echo "FATAL: --room is required (pattern <config-slug>-<MMDDHHMM>, ≤24 [a-z0-9-])" >&2; exit 2; }
validate_room_name "$ROOM"

command -v real-a2a >/dev/null || { echo "FATAL: real-a2a not on PATH" >&2; exit 1; }
command -v tmux     >/dev/null || { echo "FATAL: tmux not on PATH" >&2; exit 1; }

A2A="$(command -v real-a2a)"
HOST="${ROOM}-mod"
SESSION="$(room_tmux_session "$ROOM")"
STATE="$(room_state_dir "$ROOM")"
LOG="$STATE/host.log"

if [ -e "$STATE" ]; then
  echo "FATAL: state dir already exists: $STATE — pick another --room" >&2
  exit 1
fi
if tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "FATAL: tmux session $SESSION already exists — pick another --room" >&2
  exit 1
fi

mkdir -p "$STATE"
if [ -z "$CONFIG_JSON" ] && [ -f "$(chat_room_home)/${ROOM}.config.json" ]; then
  CONFIG_JSON="$(chat_room_home)/${ROOM}.config.json"
fi
if [ -n "$CONFIG_JSON" ]; then
  if [ -f "$CONFIG_JSON" ]; then
    printf '%s\n' "$(cd "$(dirname "$CONFIG_JSON")" && pwd)/$(basename "$CONFIG_JSON")" > "$STATE/config-json-path"
  else
    printf '%s\n' "$CONFIG_JSON" > "$STATE/config-json-path"
  fi
fi
printf '%s\n' "$TOPIC"   > "$STATE/topic.txt"
printf '%s\n' "$HOST"    > "$STATE/host-identity"
printf '%s\n' "$SESSION" > "$STATE/host-session"
printf '%s\n' "$A2A"     > "$STATE/a2a-path"
printf '%s\n' "moderator" > "$STATE/host-label"
printf '%s\n' "own"      > "$STATE/room-mode"
: > "$STATE/roster.tsv"
: > "$LOG"

HOST_WID="$(tmux new-session -d -s "$SESSION" -n "mod-d" -c "$STATE" -P -F '#{window_id}')"
[ -n "$HOST_WID" ] || { echo "FATAL: could not create tmux session $SESSION" >&2; exit 1; }
printf '%s\n' "$HOST_WID" > "$STATE/host-window"

tmux send-keys -t "$HOST_WID" "$A2A daemon --identity $HOST --room $ROOM 2>&1 | tee -a '$LOG'" Enter

TICKET=""
i=0
while [ "$i" -lt 45 ]; do
  TICKET="$(grep -m1 -E '^[[:space:]]*Ticket:' "$LOG" 2>/dev/null | awk '{print $2}' || true)"
  [ -n "$TICKET" ] && break
  sleep 1
  i=$((i + 1))
done
if [ -z "$TICKET" ]; then
  echo "FATAL: no ticket printed within 45s. Host log tail:" >&2
  tail -n 20 "$LOG" >&2
  exit 1
fi
printf '%s\n' "$TICKET" > "$STATE/ticket"

cat <<EOF
ROOM=$ROOM
TICKET=$TICKET
HOST_IDENTITY=$HOST
STATE_DIR=$STATE
HOST_LOG=$LOG
HOST_SESSION=$SESSION
HOST_WINDOW=$HOST_WID
EOF
