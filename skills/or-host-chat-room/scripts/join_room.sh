#!/usr/bin/env bash
# Join an existing real-a2a P2P room as moderator and print our ticket for peers.
# Usage: join_room.sh --ticket TICKET --topic TEXT --room LOCAL_LABEL
#   [--inviter IDENTITY] [--inviter-role TEXT] [--no-greet] [--wait SECONDS]
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

TOPIC=""; ROOM=""
INVITE_TICKET=""; INVITER=""; INVITER_ROLE=""
NO_GREET=0; WAIT=40
while [ $# -gt 0 ]; do
  case "$1" in
    --ticket)       INVITE_TICKET="${2:-}"; shift 2;;
    --topic)        TOPIC="${2:-}";         shift 2;;
    --room)         ROOM="${2:-}";          shift 2;;
    --inviter)      INVITER="${2:-}";       shift 2;;
    --inviter-role) INVITER_ROLE="${2:-}";  shift 2;;
    --no-greet)     NO_GREET=1;             shift;;
    --wait)         WAIT="${2:-}";          shift 2;;
    -h|--help) sed -n '2,4p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

[ -n "$INVITE_TICKET" ] || { echo "FATAL: --ticket is required" >&2; exit 2; }
[ -n "$TOPIC" ] || { echo "FATAL: --topic is required" >&2; exit 2; }
[ -n "$ROOM" ] || { echo "FATAL: --room is required (local label, [a-z0-9-] ≤24)" >&2; exit 2; }
validate_room_name "$ROOM"

INVITE_TICKET="$(printf '%s' "$INVITE_TICKET" | tr -d '[:space:]')"
_ticket_ok=1
case "$INVITE_TICKET" in *[!a-z0-9]*) _ticket_ok=0 ;; esac
if [ "$_ticket_ok" -eq 0 ] || [ "${#INVITE_TICKET}" -lt 100 ]; then
  echo "FATAL: a ticket is lowercase base32 ([a-z0-9], ≥100 chars) — do not include the Ticket: label" >&2
  exit 2
fi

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

HOME_CACHE="$(chat_room_home)"
if [ -d "$HOME_CACHE" ]; then
  for f in "$HOME_CACHE"/*/ticket; do
    [ -f "$f" ] || continue
    if [ "$(tr -d '[:space:]' < "$f")" = "$INVITE_TICKET" ]; then
      echo "WARN: ticket came from a room this machine already hosts: $(basename "$(dirname "$f")")" >&2
    fi
  done
fi

mkdir -p "$STATE"
printf '%s\n' "$TOPIC"         > "$STATE/topic.txt"
printf '%s\n' "$HOST"          > "$STATE/host-identity"
printf '%s\n' "$SESSION"       > "$STATE/host-session"
printf '%s\n' "$A2A"           > "$STATE/a2a-path"
printf '%s\n' "moderator"      > "$STATE/host-label"
printf '%s\n' "joined"         > "$STATE/room-mode"
printf '%s\n' "$INVITE_TICKET" > "$STATE/invite-ticket"
[ -n "$INVITER" ] && printf '%s\n' "$INVITER" > "$STATE/inviter"
[ -n "$INVITER_ROLE" ] && printf '%s\n' "$INVITER_ROLE" > "$STATE/inviter-role"
: > "$STATE/roster.tsv"
: > "$LOG"

if tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "FATAL: tmux session $SESSION already exists — pick another --room" >&2
  exit 1
fi
HOST_WID="$(tmux new-session -d -s "$SESSION" -n "mod-d" -c "$STATE" -P -F '#{window_id}')"
[ -n "$HOST_WID" ] || { echo "FATAL: could not create tmux session $SESSION" >&2; exit 1; }
printf '%s\n' "$HOST_WID" > "$STATE/host-window"

tmux send-keys -t "$HOST_WID" "$A2A daemon --identity $HOST --room $ROOM --join $INVITE_TICKET 2>&1 | tee -a '$LOG'" Enter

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

ROOM_REACHED=no
PEERS_SEEN=0
i=0
while [ "$i" -lt "$WAIT" ]; do
  if grep -qE 'peer connected:' "$LOG" 2>/dev/null; then
    ROOM_REACHED=yes
    break
  fi
  sleep 1
  i=$((i + 1))
done

if [ "$ROOM_REACHED" = yes ]; then
  _peer_ids="$(grep -oE 'peer connected: [0-9a-f]+' "$LOG" 2>/dev/null | awk '{print $3}' | sort -u || true)"
  if [ -n "$_peer_ids" ]; then
    PEERS_SEEN="$(printf '%s\n' "$_peer_ids" | wc -l | tr -d '[:space:]')"
    echo "peer connected: $(printf '%s' "$_peer_ids" | tr '\n' ' ') ($PEERS_SEEN distinct)" >&2
  fi
else
  echo "WARN: ticket may be stale, inviter daemon down, or machines cannot reach each other; room is not confirmed" >&2
fi

if [ "$NO_GREET" -eq 0 ] && [ "$ROOM_REACHED" = yes ]; then
  _greet="已入场，本轮我作为 moderator 推进：${TOPIC}。"
  if ! "$A2A" send --identity "$HOST" "$_greet" >/dev/null 2>&1; then
    echo "WARN: failed to send join greeting" >&2
  fi
fi

_it_len=${#INVITE_TICKET}
INVITE_TICKET_SHORT="${INVITE_TICKET:0:12}…${INVITE_TICKET:$((_it_len - 12))}"

cat <<EOF
ROOM=$ROOM
ROOM_MODE=joined
TICKET=$TICKET
INVITE_TICKET=$INVITE_TICKET_SHORT
INVITER=${INVITER:-（未提供）}
HOST_IDENTITY=$HOST
ROOM_REACHED=$ROOM_REACHED
PEERS_SEEN=$PEERS_SEEN
STATE_DIR=$STATE
HOST_LOG=$LOG
HOST_SESSION=$SESSION
HOST_WINDOW=$HOST_WID
EOF
