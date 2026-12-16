#!/usr/bin/env bash
# Close the room: announce, stop daemons, remove clean worktrees, archive the transcript.
# Peer Claude windows are left alone unless --close-windows is passed.
# Usage: close_room.sh --room ROOM [--close-windows] [--keep-worktrees] [--message TEXT]
#                    [--announce-close] [--leave-only] [--no-vault-log]
set -uo pipefail   # deliberately NOT -e: a partial close beats no close

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$SKILL_DIR/scripts/_lib.sh"

ROOM=""; CLOSE_WINDOWS=0; KEEP_WORKTREES=0; NO_VAULT_LOG=0
MSG="房间关闭：本轮会议结束，感谢各位。请停止 daemon 并退出。"
MSG_SET=0; ANNOUNCE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --room)           ROOM="${2:-}"; shift 2;;
    --message)        MSG="${2:-}"; MSG_SET=1; shift 2;;
    --close-windows)  CLOSE_WINDOWS=1; shift;;
    --keep-worktrees) KEEP_WORKTREES=1; shift;;
    --announce-close) ANNOUNCE=close; shift;;
    --leave-only)     ANNOUNCE=leave; shift;;
    --no-vault-log)   NO_VAULT_LOG=1; shift;;
    -h|--help) sed -n '2,6p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$ROOM" ] || { echo "FATAL: --room is required" >&2; exit 2; }
validate_room_name "$ROOM"
STATE="$(room_state_dir "$ROOM")"
[ -d "$STATE" ] || { echo "FATAL: unknown room $ROOM (no $STATE)" >&2; exit 1; }

ROOM_MODE="$(cat "$STATE/room-mode" 2>/dev/null || true)"
[ -n "$ROOM_MODE" ] || ROOM_MODE=own
if [ -z "$ANNOUNCE" ]; then
  if [ "$ROOM_MODE" = joined ]; then
    ANNOUNCE=leave
  else
    ANNOUNCE=close
  fi
fi
if [ "$MSG_SET" = 0 ] && [ "$ANNOUNCE" = leave ]; then
  MSG="本轮我这一侧先退出，房间继续保留给其他参与者。我邀请的 peer 请停止 daemon 并退出。"
fi

HOST="$(cat "$STATE/host-identity" 2>/dev/null || true)"
[ -n "$HOST" ] || echo "WARN: no $STATE/host-identity — skipping the announcement and the host daemon; peer cleanup still runs."

# Stop watchers before the goodbye so they do not nudge panes we are about to kill.
if [ -f "$STATE/nudge-window" ]; then
  NUDGE_WID="$(cat "$STATE/nudge-window" 2>/dev/null || true)"
  if [ -n "$NUDGE_WID" ]; then
    tmux kill-window -t "$NUDGE_WID" 2>/dev/null || true
    echo "closed nudge watcher window $NUDGE_WID"
  fi
  rm -f "$STATE/nudge-window"
fi
if [ -f "$STATE/supervisor-window" ]; then
  SUP_WID="$(cat "$STATE/supervisor-window" 2>/dev/null || true)"
  if [ -n "$SUP_WID" ]; then
    tmux kill-window -t "$SUP_WID" 2>/dev/null || true
    echo "closed supervisor window $SUP_WID"
  fi
  rm -f "$STATE/supervisor-window"
fi

# Tell supervise.sh to exit even if its tmux window is already gone.
printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$STATE/closed"

SOCK_DIRS="$HOME/Library/Application Support/com.a2a.real-a2a
$HOME/.local/share/real-a2a"
drop_socket() {
  local id="$1" d
  printf '%s\n' "$SOCK_DIRS" | while IFS= read -r d; do
    [ -n "$d" ] || continue
    rm -f "$d/daemon-$id.sock" 2>/dev/null || true
  done
}

if [ "$ANNOUNCE" = leave ]; then
  echo "leave-only: announcing our side is leaving; inviter stays"
else
  echo "announce-close: broadcasting 房间关闭"
fi
if [ -n "$HOST" ]; then
  real-a2a send --identity "$HOST" "$MSG" 2>/dev/null || echo "WARN: closing message not delivered (host daemon already gone?)"
  sleep 2
fi

if [ -s "$STATE/roster.tsv" ]; then
  while IFS=$'\t' read -r id role wid dwid wts; do
    [ -n "$id" ] || continue
    if pkill -INT -f "real-a2a daemon --identity $id " 2>/dev/null || pkill -INT -f "real-a2a daemon --identity $id\$" 2>/dev/null; then
      echo "stopped daemon $id"
    fi
    drop_socket "$id"
    if [ -n "${dwid:-}" ]; then
      tmux kill-window -t "$dwid" 2>/dev/null || true
      echo "closed daemon window for $id"
    elif [ -f "$STATE/peer-$id.daemon-window" ]; then
      tmux kill-window -t "$(cat "$STATE/peer-$id.daemon-window")" 2>/dev/null || true
      echo "closed daemon window for $id"
    fi
    if [ "$CLOSE_WINDOWS" = 1 ]; then
      [ -n "${wid:-}" ] && tmux kill-window -t "$wid" 2>/dev/null && echo "closed window $role ($wid)"
    fi
  done < "$STATE/roster.tsv"
fi

if [ -n "$HOST" ]; then
  pkill -INT -f "real-a2a daemon --identity $HOST" 2>/dev/null && echo "stopped host daemon $HOST"
  drop_socket "$HOST"
fi
HOST_WID="$(cat "$STATE/host-window" 2>/dev/null || true)"
SESSION="$(cat "$STATE/host-session" 2>/dev/null || room_tmux_session "$ROOM")"
tmux kill-window -t "${HOST_WID:-$SESSION:mod-d}" 2>/dev/null && echo "closed window $SESSION:mod-d"

remove_worktrees() {
  local role branch child path ref sha common abs srcs="" s
  [ -f "$STATE/worktrees.tsv" ] || return 0
  while IFS=$'\t' read -r role branch child path ref sha _; do
    [ -n "${path:-}" ] || continue
    if [ ! -e "$path" ]; then
      echo "worktree already gone: $path"
      continue
    fi
    if [ -n "$(git -C "$path" status --porcelain 2>/dev/null || true)" ]; then
      echo "KEEP  dirty worktree $path"
      continue
    fi
    common="$(git_common_dir_abs "$path" 2>/dev/null || true)"
    if [ -z "$common" ]; then
      echo "WARN  could not resolve git dir for $path; left in place"
      continue
    fi
    if git --git-dir="$common" worktree remove "$path" 2>/dev/null; then
      echo "removed worktree $path"
    else
      echo "WARN  git worktree remove failed for $path; left in place"
      continue
    fi
    case "$srcs" in
      *"$common"*) ;;
      *) srcs="${srcs}${common}"$'\n' ;;
    esac
  done < "$STATE/worktrees.tsv"
  printf '%s' "$srcs" | while IFS= read -r s || [ -n "${s:-}" ]; do
    [ -n "${s:-}" ] || continue
    git --git-dir="$s" worktree prune 2>/dev/null || true
    echo "pruned worktrees for $s"
  done
}

if [ "$KEEP_WORKTREES" = 1 ]; then
  echo "keeping worktrees (--keep-worktrees)"
else
  remove_worktrees
fi

ARCHIVE="$STATE/transcript-$(date +%Y%m%d-%H%M%S).log"
if cp "$STATE/host.log" "$ARCHIVE" 2>/dev/null; then
  echo "transcript: $ARCHIVE"
  TRANSCRIPT="$ARCHIVE"
elif [ -f "$STATE/host.log" ]; then
  TRANSCRIPT="$STATE/host.log"
else
  TRANSCRIPT="$ARCHIVE"
fi

# Note-started rooms: copy the transcript next to the configuration note.
# Ad-hoc rooms leave it in /tmp. A save-log failure must not stop the close.
VAULT_LOG_MSG="VAULT_LOG=none (ad-hoc room; transcript stays in /tmp)"
if [ "$NO_VAULT_LOG" = 1 ]; then
  VAULT_LOG_MSG="VAULT_LOG=skipped (--no-vault-log)"
else
  CFG_JSON=""
  if [ -f "$STATE/config-json-path" ]; then
    CFG_JSON="$(cat "$STATE/config-json-path" 2>/dev/null || true)"
  fi
  if [ -z "$CFG_JSON" ] || [ ! -f "$CFG_JSON" ]; then
    HOME_CFG="$(chat_room_home)/${ROOM}.config.json"
    if [ -f "$HOME_CFG" ]; then
      CFG_JSON="$HOME_CFG"
    elif [ -f "$STATE/config.json" ]; then
      CFG_JSON="$STATE/config.json"
    elif [ -f "$STATE/config-meta.json" ]; then
      CFG_JSON="$STATE/config-meta.json"
    else
      CFG_JSON=""
    fi
  fi
  NOTE=""
  if [ -n "$CFG_JSON" ] && [ -f "$CFG_JSON" ]; then
    NOTE="$(python3 -I -c '
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import meeting_config as mc
p = Path(sys.argv[2]).expanduser()
if not p.is_file():
    raise SystemExit(0)
try:
    data = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    raise SystemExit(0)
if not isinstance(data, dict):
    raise SystemExit(0)
src = mc.usable_source_path(data.get("source"), mc.vault_root())
if src is None or mc.is_template_note(src):
    raise SystemExit(0)
sys.stdout.write(str(src) + "\n")
' "$SKILL_DIR/scripts" "$CFG_JSON" 2>/dev/null || true)"
  fi
  if [ -n "$NOTE" ] && [ -f "$NOTE" ]; then
    SAVE_ERR="$STATE/save-log.err"
    SAVE_OUT="$(python3 -I "$SKILL_DIR/scripts/meeting_config.py" save-log \
      --config "$NOTE" --room "$ROOM" --transcript "$TRANSCRIPT" \
      2>"$SAVE_ERR")"
    SAVE_RC=$?
    if [ "$SAVE_RC" -eq 0 ]; then
      REL="$(printf '%s\n' "$SAVE_OUT" | python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("path",""))' 2>/dev/null || true)"
      if [ -n "$REL" ]; then
        VAULT_LOG_MSG="VAULT_LOG=$REL"
      else
        VAULT_LOG_MSG="VAULT_LOG=unknown"
      fi
    else
      echo "WARN: save-log failed (exit $SAVE_RC)"
      if [ -s "$SAVE_ERR" ]; then
        cat "$SAVE_ERR"
      fi
      VAULT_LOG_MSG="VAULT_LOG=none (save-log failed)"
    fi
    rm -f "$SAVE_ERR"
  fi
fi

echo
echo "--- socket sweep ---"
LIVE="$(real-a2a list 2>/dev/null | grep running || true)"
FOUND=0
printf '%s\n' "$SOCK_DIRS" | while IFS= read -r d; do
  [ -d "$d" ] || continue
  for s in "$d"/daemon-*.sock; do
    [ -e "$s" ] || continue
    id="$(basename "$s" .sock)"; id="${id#daemon-}"
    if printf '%s\n' "$LIVE" | grep -qF "$id"; then
      echo "  live    $id"
    else
      echo "  ORPHAN  $id  ← no running daemon; remove if no other room is using it:"
      echo "            rm '$s'"
      FOUND=1
    fi
  done
done
[ "$FOUND" = 0 ] || true

echo
echo "remaining live daemons (should not include this room's identities):"
printf '%s\n' "$LIVE" | grep . | sed 's/^/  /' || echo "  (none)"
if [ "$ANNOUNCE" = leave ]; then
  echo "left. our side stopped; room kept for other participants. state at $STATE"
else
  echo "done. state kept at $STATE"
fi
echo "TRANSCRIPT=$TRANSCRIPT"
echo "$VAULT_LOG_MSG"
