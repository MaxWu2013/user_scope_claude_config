#!/usr/bin/env bash
# Show who is in the room and the recent transcript.
# --wait-new skips that report and blocks until host.log grows (read-only).
# --wait-summary skips that report and blocks until the host-role posts SUMMARY.
# Usage: room_status.sh --room ROOM [--tail N]
#        room_status.sh --room ROOM --wait-new N [--timeout S] [--from-line L]
#        room_status.sh --room ROOM --wait-summary [--timeout S] [--from-line L]
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

is_num() {
  case "$1" in
    ''|*[!0-9]*) return 1;;
  esac
  return 0
}

in_range() {
  local n
  n=$((10#$1))
  if [ "$n" -ge "$2" ] && [ "$n" -le "$3" ]; then
    return 0
  fi
  return 1
}

wait_new_lines() {
  local from total new deadline log
  log="$STATE/host.log"
  if [ "$FROM_SET" = 1 ]; then
    from="$FROM_LINE"
  elif [ -f "$log" ]; then
    from="$(wc -l < "$log" | tr -d '[:space:]')"
  else
    from=0
  fi
  deadline=$((SECONDS + TIMEOUT))
  while true; do
    if [ -f "$log" ]; then
      total="$(wc -l < "$log" | tr -d '[:space:]')"
    else
      total=0
    fi
    new=$((total - from))
    if [ "$new" -ge "$WAIT_NEW" ]; then
      if [ "$new" -gt 0 ] && [ -f "$log" ]; then
        tail -n "$new" "$log"
      fi
      echo "from-line=$total"
      exit 0
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      if [ "$new" -gt 0 ] && [ -f "$log" ]; then
        tail -n "$new" "$log"
      fi
      echo "from-line=$total"
      exit 3
    fi
    sleep 3
  done
}

wait_summary() {
  local from deadline log host_role line_no line
  log="$STATE/host.log"
  host_role=""
  if [ -f "$STATE/host-role-identity" ]; then
    host_role="$(cat "$STATE/host-role-identity")"
    host_role="${host_role//$'\r'/}"
    host_role="${host_role//$'\n'/}"
  fi
  if [ "$FROM_SET" = 1 ]; then
    from="$FROM_LINE"
  else
    from=0
  fi
  deadline=$((SECONDS + TIMEOUT))
  while true; do
    if [ -f "$log" ] && [ -n "$host_role" ]; then
      line_no=0
      while IFS= read -r line || [ -n "$line" ]; do
        line_no=$((line_no + 1))
        if [ "$line_no" -le "$from" ]; then
          continue
        fi
        if parse_room_message "$line"; then
          if [ "$ROOM_MSG_IDENTITY" = "$host_role" ]; then
            case "$ROOM_MSG_TEXT" in
              SUMMARY*)
                echo "SUMMARY_LINE=$line_no"
                exit 0
                ;;
            esac
          fi
        fi
      done < "$log"
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      exit 3
    fi
    sleep 3
  done
}

ROOM=""; N=40; WAIT_NEW=""; TIMEOUT=300; FROM_LINE=""
WAIT_SET=0; TIMEOUT_SET=0; FROM_SET=0; WAIT_SUMMARY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --room)          ROOM="${2:-}"; shift 2;;
    --tail)          N="${2:-40}"; shift 2;;
    --wait-new)      WAIT_NEW="${2:-}"; WAIT_SET=1; shift 2;;
    --wait-summary)  WAIT_SUMMARY=1; shift;;
    --timeout)       TIMEOUT="${2:-}"; TIMEOUT_SET=1; shift 2;;
    --from-line)     FROM_LINE="${2:-}"; FROM_SET=1; shift 2;;
    -h|--help)       sed -n '2,7p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$ROOM" ] || { echo "FATAL: --room is required" >&2; exit 2; }

if [ "$WAIT_SET" = 1 ] && [ "$WAIT_SUMMARY" = 1 ]; then
  echo "cannot combine --wait-new and --wait-summary" >&2
  exit 2
fi
if [ "$WAIT_SET" = 1 ]; then
  if ! is_num "$WAIT_NEW" || ! in_range "$WAIT_NEW" 1 200; then
    echo "invalid --wait-new: $WAIT_NEW (1..200)" >&2
    exit 2
  fi
fi
if [ "$WAIT_SUMMARY" = 1 ]; then
  if [ "$TIMEOUT_SET" = 0 ]; then
    TIMEOUT=600
  fi
  if ! is_num "$TIMEOUT" || ! in_range "$TIMEOUT" 1 1800; then
    echo "invalid --timeout: $TIMEOUT (1..1800)" >&2
    exit 2
  fi
elif [ "$WAIT_SET" = 1 ] || [ "$TIMEOUT_SET" = 1 ]; then
  if ! is_num "$TIMEOUT" || ! in_range "$TIMEOUT" 1 600; then
    echo "invalid --timeout: $TIMEOUT (1..600)" >&2
    exit 2
  fi
fi
if [ "$FROM_SET" = 1 ]; then
  if ! is_num "$FROM_LINE"; then
    echo "invalid --from-line: $FROM_LINE" >&2
    exit 2
  fi
fi

validate_room_name "$ROOM"
STATE="$(room_state_dir "$ROOM")"
[ -d "$STATE" ] || { echo "FATAL: unknown room $ROOM (no $STATE)" >&2; exit 1; }

if [ "$WAIT_SET" = 1 ]; then
  wait_new_lines
fi
if [ "$WAIT_SUMMARY" = 1 ]; then
  wait_summary
fi
HOST="$(cat "$STATE/host-identity" 2>/dev/null || echo '?')"
SESSION="$(cat "$STATE/host-session" 2>/dev/null || echo '?')"
ROOM_MODE="$(cat "$STATE/room-mode" 2>/dev/null || true)"
[ -n "$ROOM_MODE" ] || ROOM_MODE=own
INVITER="$(cat "$STATE/inviter" 2>/dev/null || true)"

echo "room:  $ROOM"
if [ "$ROOM_MODE" = joined ]; then
  echo "mode:  joined (invited by ${INVITER:-（未提供）})"
else
  echo "mode:  own room"
fi
echo "host:  $HOST  ($(cat "$STATE/host-label" 2>/dev/null || echo '?'), session $SESSION)"
echo "topic: $(cat "$STATE/topic.txt" 2>/dev/null || echo '?')"
echo "state: $STATE"
NUDGE_WID=""
if [ -f "$STATE/nudge-window" ]; then
  NUDGE_WID="$(cat "$STATE/nudge-window" 2>/dev/null || true)"
fi
if [ -n "$NUDGE_WID" ] && tmux list-panes -t "$NUDGE_WID" >/dev/null 2>&1; then
  echo "nudge: running ($NUDGE_WID)"
else
  echo "nudge: not running"
fi
SUP_WID=""
if [ -f "$STATE/supervisor-window" ]; then
  SUP_WID="$(cat "$STATE/supervisor-window" 2>/dev/null || true)"
fi
if [ -n "$SUP_WID" ] && tmux list-panes -t "$SUP_WID" >/dev/null 2>&1; then
  echo "supervisor: running ($SUP_WID)"
elif [ -f "$STATE/closed" ]; then
  echo "supervisor: stopped (room closed)"
else
  echo "supervisor: not running"
fi
if [ "$ROOM_MODE" = joined ]; then
  _invite="$(cat "$STATE/invite-ticket" 2>/dev/null || true)"
  if [ -n "$_invite" ]; then
    echo "invite: ${_invite:0:24}…"
  else
    echo "invite: （无）"
  fi
  if grep -qE 'peer connected' "$STATE/host.log" 2>/dev/null; then
    echo "reached: yes"
  else
    echo "reached: no"
  fi
fi
echo

SPOKEN="$(room_log_speakers "$STATE/host.log")"
has_spoken() { [ -n "$SPOKEN" ] && printf '%s\n' "$SPOKEN" | grep -qxF "$1"; }

echo "--- participants (JOINED = has spoken in the room) ---"
if [ -s "$STATE/roster.tsv" ]; then
  awk -F'\t' '!seen[$1]++ {print $1 "\t" $2 "\t" $3 "\t" $4}' "$STATE/roster.tsv" \
  | while IFS=$'\t' read -r id role wid dwid; do
      [ -n "$id" ] || continue
      if has_spoken "$id"; then st="JOINED "; else st="WAITING"; fi
      if [ -n "${dwid:-}" ] || [ -f "$STATE/peer-$id.daemon-window" ]; then
        dwin="daemon-window"
      else
        dwin="no daemon-window"
      fi
      printf '  %s  %-28s role=%-12s %s  %s\n' "$st" "$id" "${role:--}" "${wid:-(no window id)}" "$dwin"
    done
else
  echo "  (nothing launched yet — run fan_out.sh)"
fi

if [ -n "$SPOKEN" ]; then
  printf '%s\n' "$SPOKEN" | while IFS= read -r s; do
    [ -n "$s" ] || continue
    [ "$s" = "$HOST" ] && continue
    cut -f1 "$STATE/roster.tsv" 2>/dev/null | grep -qxF "$s" && continue
    if [ "$ROOM_MODE" = joined ]; then
      echo "  EXTERNAL  $s  (房间原有参与者，不是我们启动的；close_room.sh 不会停止它)"
    else
      echo "  JOINED  $s  (not in roster — joined by hand; close_room.sh will not stop it)"
    fi
  done
fi
echo
echo "--- daemon identities (real-a2a list) ---"
real-a2a list 2>/dev/null | sed 's/^/  /' || echo "  (real-a2a list failed)"
echo
echo "--- last 5 lines of supervise.log ---"
if [ -f "$STATE/supervise.log" ]; then
  tail -n 5 "$STATE/supervise.log"
else
  echo "(no supervise.log)"
fi
echo
echo "--- last $N lines of host.log ---"
tail -n "$N" "$STATE/host.log" 2>/dev/null || echo "(no log)"
