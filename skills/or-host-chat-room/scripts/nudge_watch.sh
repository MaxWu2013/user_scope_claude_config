#!/usr/bin/env bash
# Host-side watcher. tail -F host.log and, when the moderator or a roster peer
# speaks, type one reminder into each targeted peer's tmux pane so their turn
# starts again. A few seconds of quiet are coalesced into one nudge per peer.
#
# Usage: nudge_watch.sh --room ROOM [--state-dir DIR]
#   NUDGE_DRY_RUN=1  print "NUDGE <window id> <identity> <time>" instead of calling tmux
#   NUDGE_QUIET_SECS seconds of quiet before flushing a burst (default 3)
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

ROOM=""; STATE_DIR=""
while [ $# -gt 0 ]; do
  case "$1" in
    --room)      ROOM="${2:-}"; shift 2;;
    --state-dir) STATE_DIR="${2:-}"; shift 2;;
    -h|--help)   sed -n '2,8p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

if [ -n "$STATE_DIR" ]; then
  STATE="$STATE_DIR"
elif [ -n "$ROOM" ]; then
  validate_room_name "$ROOM"
  STATE="$(room_state_dir "$ROOM")"
else
  echo "FATAL: --room or --state-dir is required" >&2
  exit 2
fi
[ -d "$STATE" ] || { echo "FATAL: no state dir $STATE" >&2; exit 1; }
[ -f "$STATE/host-identity" ] || { echo "FATAL: no host-identity in $STATE" >&2; exit 1; }

HOST="$(cat "$STATE/host-identity")"
HOST="${HOST//$'\r'/}"
HOST="${HOST//$'\n'/}"
[ -n "$HOST" ] || { echo "FATAL: empty host-identity in $STATE" >&2; exit 1; }

# Host-role peer (the chair), not the moderator. Written by fan_out.sh.
HOST_ROLE=""
if [ -f "$STATE/host-role-identity" ]; then
  HOST_ROLE="$(cat "$STATE/host-role-identity")"
  HOST_ROLE="${HOST_ROLE//$'\r'/}"
  HOST_ROLE="${HOST_ROLE//$'\n'/}"
fi

QUIET="${NUDGE_QUIET_SECS:-3}"
case "$QUIET" in
  ''|*[!0-9]*) echo "FATAL: NUDGE_QUIET_SECS must be an integer number of seconds" >&2; exit 2;;
esac

nudge_log() {
  printf '%s %s\n' "$(date +%H:%M:%S)" "$*" >> "$STATE/nudge.log"
}

# roster.tsv: identity, role, window_id, daemon_window_id, worktrees
load_roster() {
  roster_pairs=""
  [ -s "$STATE/roster.tsv" ] || return 0
  roster_pairs="$(awk -F '\t' '
    $1 != "" {
      if (!seen[$1]) { seq[++n] = $1; seen[$1] = 1 }
      wid[$1] = $3
    }
    END {
      for (i = 1; i <= n; i++) print seq[i] "\t" wid[seq[i]]
    }
  ' "$STATE/roster.tsv")"
  roster_pairs="${roster_pairs}"$'\n'
}

add_pending() {
  local id="$1" wid="$2"
  if [ -n "$pending_targets" ] && printf '%s\n' "$pending_targets" | cut -f1 | grep -qxF "$id"; then
    return 0
  fi
  pending_targets="${pending_targets}${id}"$'\t'"${wid}"$'\n'
}

add_speaker() {
  local id="$1"
  if [ -n "$pending_speakers" ] && printf '%s\n' "$pending_speakers" | grep -qxF "$id"; then
    return 0
  fi
  pending_speakers="${pending_speakers}${id}"$'\n'
}

roster_wid() {
  local want="$1" id wid
  while IFS=$'\t' read -r id wid || [ -n "${id:-}" ]; do
    [ -n "${id:-}" ] || continue
    if [ "$id" = "$want" ]; then
      printf '%s\n' "$wid"
      return 0
    fi
    id=""
  done <<EOF
$roster_pairs
EOF
  return 1
}

speakers_fmt() {
  printf '%s' "$pending_speakers" | awk 'NF { if (n++) printf " "; printf "%s", $0 }'
}

nudge_one() {
  local id="$1" wid="$2" ts="$3" speakers="$4" text
  text="New room messages from ${speakers}. Read the end of ${STATE}/peer-${id}.log and reply per the rules."
  if [ "${NUDGE_DRY_RUN:-}" = 1 ]; then
    printf 'NUDGE %s %s %s\n' "$wid" "$id" "$ts"
    nudge_log "NUDGE $wid $id $ts"
    return 0
  fi
  if [ -z "$wid" ] || ! tmux list-panes -t "$wid" >/dev/null 2>&1; then
    nudge_log "SKIP $id window ${wid:-<none>} gone"
    return 0
  fi
  if ! tmux_send_line "$wid" "$text"; then
    nudge_log "SKIP $id send-keys failed for $wid"
    return 0
  fi
  nudge_log "NUDGE $wid $id $ts"
}

flush_nudges() {
  local id wid speakers
  [ "$pending" = 1 ] || return 0
  pending=0
  speakers="$(speakers_fmt)"
  while IFS=$'\t' read -r id wid || [ -n "${id:-}" ]; do
    [ -n "${id:-}" ] || continue
    nudge_one "$id" "$wid" "$pending_time" "$speakers"
    id=""
  done <<EOF
$pending_targets
EOF
  pending_targets=""
  pending_time=""
  pending_speakers=""
}

consider_line() {
  local line="$1" id wid mentioned=0 any=0 speaker speaker_on_roster=0 is_attendee=0 host_wid
  if ! parse_room_message "$line"; then
    return 0
  fi
  speaker="$ROOM_MSG_IDENTITY"
  load_roster
  # Roster @mentions. The speaker is never queued for its own line.
  while IFS=$'\t' read -r id wid || [ -n "${id:-}" ]; do
    [ -n "${id:-}" ] || continue
    if [ "$id" = "$speaker" ]; then
      speaker_on_roster=1
    fi
    if text_mentions "$ROOM_MSG_TEXT" "$id"; then
      mentioned=1
      if [ "$id" != "$speaker" ]; then
        add_pending "$id" "$wid"
        any=1
      fi
    fi
    id=""
  done <<EOF
$roster_pairs
EOF
  # @moderator (not on the roster) still counts as a mention, so we do not
  # fan the line out to every peer.
  if [ -n "$HOST" ] && text_mentions "$ROOM_MSG_TEXT" "$HOST"; then
    mentioned=1
  fi
  if [ "$speaker_on_roster" = 1 ] && [ -n "$HOST_ROLE" ] && [ "$speaker" != "$HOST_ROLE" ]; then
    is_attendee=1
  fi
  # Host-role peer is nudged on any attendee line, mention or not.
  if [ "$is_attendee" = 1 ]; then
    host_wid="$(roster_wid "$HOST_ROLE" || true)"
    if [ -n "$host_wid" ] && [ "$HOST_ROLE" != "$speaker" ]; then
      add_pending "$HOST_ROLE" "$host_wid"
      any=1
    fi
  fi
  # No mention at all → every roster peer except the speaker.
  if [ "$mentioned" = 0 ]; then
    while IFS=$'\t' read -r id wid || [ -n "${id:-}" ]; do
      [ -n "${id:-}" ] || continue
      if [ "$id" != "$speaker" ]; then
        add_pending "$id" "$wid"
        any=1
      fi
      id=""
    done <<EOF
$roster_pairs
EOF
  fi
  if [ "$any" = 0 ] && [ "$pending" != 1 ]; then
    nudge_log "$speaker $ROOM_MSG_TIME — nobody to nudge"
    return 0
  fi
  add_speaker "$speaker"
  pending=1
  pending_time="$ROOM_MSG_TIME"
  deadline=$((SECONDS + QUIET))
}

read_line() {
  read_rc=0
  if [ "$pending" = 1 ]; then
    remain=$((deadline - SECONDS))
    if [ "$remain" -le 0 ]; then
      read_rc=1
      return 0
    fi
    IFS= read -r -u 3 -t "$remain" line || read_rc=$?
  else
    IFS= read -r -u 3 line || read_rc=$?
  fi
}

tail_pid=""
fifo=""
stop_watcher() {
  trap - EXIT INT TERM
  if [ -n "${tail_pid:-}" ]; then
    kill "$tail_pid" 2>/dev/null || true
    wait "$tail_pid" 2>/dev/null || true
  fi
  [ -n "${fifo:-}" ] && rm -f "$fifo"
  exit 0
}
trap stop_watcher EXIT INT TERM

fifo="$STATE/.nudge-fifo"
rm -f "$fifo"
mkfifo "$fifo"
tail -n 0 -F "$STATE/host.log" >"$fifo" &
tail_pid=$!
exec 3<"$fifo"
sleep 0.2
nudge_log "watching $STATE/host.log"

pending=0
pending_targets=""
pending_speakers=""
pending_time=""
deadline=0
line=""

while true; do
  if [ -f "$STATE/closed" ]; then
    [ "$pending" = 1 ] && flush_nudges
    break
  fi
  read_line
  if [ "$read_rc" -ne 0 ]; then
    if ! kill -0 "$tail_pid" 2>/dev/null; then
      [ "$pending" = 1 ] && flush_nudges
      break
    fi
    [ "$pending" = 1 ] && flush_nudges
    continue
  fi
  consider_line "$line"
done
