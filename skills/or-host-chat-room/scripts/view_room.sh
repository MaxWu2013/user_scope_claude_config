#!/usr/bin/env bash
# Read-only tiled viewer for a chat room: one pane per peer (from roster.tsv),
# plus the supervisor window and the room log (host.log). Refreshes every 2s.
# Nothing typed in the viewer reaches the peers.
#
# Usage: view_room.sh [room]        (default: newest running room; menu if several)
#        view_room.sh --kill [room] (remove the viewer session; the room keeps running)
#        view_room.sh --list        (list rooms: name, running/stopped, peers, viewer)
set -euo pipefail

HOME_DIR="${CHAT_ROOM_HOME:-/tmp/chat-room}"

view_session_name() {
  local v="view-$1"
  printf '%s\n' "${v:0:40}"
}

peer_count() {
  local n=0 win
  while IFS=$'\t' read -r _id _role win _rest; do
    [ -n "${win:-}" ] || continue
    n=$((n + 1))
  done < "$HOME_DIR/$1/roster.tsv"
  printf '%s\n' "$n"
}

room_running() {
  tmux has-session -t "cr-$1" 2>/dev/null
}

viewer_open() {
  tmux has-session -t "$(view_session_name "$1")" 2>/dev/null
}

# Newest first (ls -1t). Sets CANDIDATES.
discover_rooms() {
  CANDIDATES=()
  local d
  [ -d "$HOME_DIR" ] || return 0
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    [ -f "$HOME_DIR/$d/roster.tsv" ] || continue
    CANDIDATES+=("$d")
  done <<EOF
$(ls -1t "$HOME_DIR" 2>/dev/null || true)
EOF
}

is_interactive() {
  [ -t 0 ] && [ -t 1 ]
}

# Sets PICKED_ROOM. Empty input = first (newest). q or EOF → exit 0.
pick_room_menu() {
  local n=$# i room k extra choice num
  [ "$n" -gt 0 ] || return 1
  while :; do
    i=1
    for room in "$@"; do
      k="$(peer_count "$room")"
      extra=""
      if viewer_open "$room"; then
        extra="   [viewer open]"
      fi
      printf '  %s) %s   %s peers%s\n' "$i" "$room" "$k" "$extra" >&2
      i=$((i + 1))
    done
    printf 'Select room [1-%s, q to quit]: ' "$n" >&2
    if ! IFS= read -r choice </dev/tty; then
      exit 0
    fi
    if [ -z "$choice" ]; then
      PICKED_ROOM="$1"
      return 0
    fi
    if [ "$choice" = "q" ]; then
      exit 0
    fi
    case "$choice" in
      *[!0-9]*) continue ;;
    esac
    num=$((10#$choice))
    if [ "$num" -ge 1 ] && [ "$num" -le "$n" ]; then
      i=1
      for room in "$@"; do
        if [ "$i" -eq "$num" ]; then
          PICKED_ROOM="$room"
          return 0
        fi
        i=$((i + 1))
      done
    fi
  done
}

KILL=0
LIST=0
if [ "${1:-}" = "--kill" ]; then
  KILL=1
  shift
elif [ "${1:-}" = "--list" ]; then
  LIST=1
  shift
fi

discover_rooms

if [ "$LIST" = 1 ]; then
  for room in ${CANDIDATES[@]+"${CANDIDATES[@]}"}; do
    if room_running "$room"; then
      st="running"
    else
      st="stopped"
    fi
    k="$(peer_count "$room")"
    if viewer_open "$room"; then
      v="viewer open"
    else
      v="-"
    fi
    printf '%s\t%s\t%s peers\t%s\n' "$room" "$st" "$k" "$v"
  done
  exit 0
fi

ROOM="${1:-}"
if [ -z "$ROOM" ]; then
  if [ "$KILL" = 1 ]; then
    WITH_VIEWER=()
    for room in ${CANDIDATES[@]+"${CANDIDATES[@]}"}; do
      if viewer_open "$room"; then
        WITH_VIEWER+=("$room")
      fi
    done
    nv=${#WITH_VIEWER[@]}
    if [ "$nv" -eq 0 ]; then
      echo "no viewer sessions" >&2
      exit 0
    fi
    if [ "$nv" -eq 1 ]; then
      ROOM="${WITH_VIEWER[0]}"
    elif is_interactive; then
      pick_room_menu ${WITH_VIEWER[@]+"${WITH_VIEWER[@]}"}
      ROOM="$PICKED_ROOM"
    else
      echo "multiple viewer sessions; pass a room name or run interactively to choose:" >&2
      for room in ${WITH_VIEWER[@]+"${WITH_VIEWER[@]}"}; do
        echo "  $room" >&2
      done
      exit 1
    fi
  else
    RUNNING=()
    STOPPED=()
    for room in ${CANDIDATES[@]+"${CANDIDATES[@]}"}; do
      if room_running "$room"; then
        RUNNING+=("$room")
      else
        STOPPED+=("$room")
      fi
    done
    nr=${#RUNNING[@]}
    if [ "$nr" -eq 0 ]; then
      echo "no running rooms under $HOME_DIR" >&2
      if [ "${#STOPPED[@]}" -gt 0 ]; then
        echo "stopped rooms:" >&2
        for room in ${STOPPED[@]+"${STOPPED[@]}"}; do
          echo "  $room" >&2
        done
      fi
      exit 1
    fi
    if [ "$nr" -eq 1 ]; then
      ROOM="${RUNNING[0]}"
    elif is_interactive; then
      pick_room_menu ${RUNNING[@]+"${RUNNING[@]}"}
      ROOM="$PICKED_ROOM"
    else
      ROOM="${RUNNING[0]}"
      echo "multiple rooms running; viewing newest ($ROOM). Pass a room name or run interactively to choose." >&2
    fi
  fi
fi
[ -n "$ROOM" ] || { echo "no room found under $HOME_DIR" >&2; exit 1; }

STATE="$HOME_DIR/$ROOM"
SESSION="cr-$ROOM"
VIEW="$(view_session_name "$ROOM")"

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
