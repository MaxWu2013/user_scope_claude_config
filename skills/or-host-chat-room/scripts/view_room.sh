#!/usr/bin/env bash
# Read-only tiled viewer for a chat room: one pane per peer (from roster.tsv),
# plus the supervisor window and the room log (host.log). Refreshes every 2s.
# Nothing typed in the viewer reaches the peers.
#
# Usage: view_room.sh [room]        (default: the newest room under the state home)
#        view_room.sh --kill [room] (remove the viewer session; the room keeps running)
set -euo pipefail

HOME_DIR="${CHAT_ROOM_HOME:-/tmp/chat-room}"
KILL=0
if [ "${1:-}" = "--kill" ]; then KILL=1; shift; fi

ROOM="${1:-}"
if [ -z "$ROOM" ]; then
  ROOM="$(ls -1t "$HOME_DIR" 2>/dev/null | while read -r d; do
    [ -f "$HOME_DIR/$d/roster.tsv" ] && { echo "$d"; break; }; done)"
fi
[ -n "$ROOM" ] || { echo "no room found under $HOME_DIR" >&2; exit 1; }

STATE="$HOME_DIR/$ROOM"
SESSION="cr-$ROOM"
VIEW="view-$ROOM"
VIEW="${VIEW:0:40}"

if [ "$KILL" = 1 ]; then
  tmux kill-session -t "$VIEW" 2>/dev/null && echo "removed $VIEW" || echo "no viewer $VIEW"
  exit 0
fi

[ -f "$STATE/roster.tsv" ] || { echo "no roster: $STATE/roster.tsv" >&2; exit 1; }
tmux has-session -t "$SESSION" 2>/dev/null || { echo "room session $SESSION is not running" >&2; exit 1; }

INTERVAL="${VIEW_INTERVAL:-2}"
LINES_SHOWN="${VIEW_LINES:-45}"

pane_cmd() { # $1 = window id, $2 = label
  printf 'while :; do clear; printf "\\033[1m== %s (%s) ==\\033[0m\\n" "%s" "%s"; tmux capture-pane -p -t %s 2>/dev/null | grep -v "^$" | tail -n %s || echo "(window gone)"; sleep %s; done' \
    "$2" "$1" "$2" "$1" "$1" "$LINES_SHOWN" "$INTERVAL"
}

TARGETS=()
LABELS=()
while IFS=$'\t' read -r _id role win _rest; do
  [ -n "${win:-}" ] || continue
  TARGETS+=("$win"); LABELS+=("$role")
done < "$STATE/roster.tsv"

SUP="$(tmux list-windows -t "$SESSION" -F '#{window_id} #{window_name}' | awk '$2=="supervisor"{print $1; exit}')"
if [ -n "$SUP" ]; then TARGETS+=("$SUP"); LABELS+=("supervisor"); fi

tmux kill-session -t "$VIEW" 2>/dev/null || true
tmux new-session -d -s "$VIEW" -n view "$(pane_cmd "${TARGETS[0]}" "${LABELS[0]}")"
for i in "${!TARGETS[@]}"; do
  [ "$i" -eq 0 ] && continue
  tmux split-window -t "$VIEW" "$(pane_cmd "${TARGETS[$i]}" "${LABELS[$i]}")"
  tmux select-layout -t "$VIEW" tiled
done
tmux split-window -t "$VIEW" \
  "while :; do clear; printf '\\033[1m== room log (host.log) ==\\033[0m\\n'; tail -n $LINES_SHOWN '$STATE/host.log'; sleep $INTERVAL; done"
tmux select-layout -t "$VIEW" tiled
tmux set-option -t "$VIEW" mouse on >/dev/null

echo "viewer: $VIEW  (room $ROOM, $(( ${#TARGETS[@]} + 1 )) panes)"
if [ -n "${TMUX:-}" ]; then
  tmux switch-client -t "$VIEW"
else
  tmux attach -t "$VIEW"
fi
