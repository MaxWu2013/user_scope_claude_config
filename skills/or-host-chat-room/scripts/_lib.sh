#!/usr/bin/env bash
# Shared helpers for or-host-chat-room.
# Sourced by the other scripts in scripts/. Portable: macOS bash 3.2 and Ubuntu.

chat_room_home() {
  # Literal /tmp, not $TMPDIR: on macOS $TMPDIR is a long per-user path.
  printf '%s\n' "${CHAT_ROOM_HOME:-/tmp/chat-room}"
}

room_state_dir() {
  printf '%s/%s\n' "$(chat_room_home)" "$1"
}

room_worktree_root() {
  printf '%s/worktrees/%s\n' "$(chat_room_home)" "$1"
}

room_tmux_session() {
  printf 'cr-%s\n' "$1"
}

# Reject anything outside [a-z0-9-], empty, or longer than 24. No dots or colons:
# the room name becomes a tmux window/session fragment, and tmux parses
# "sess:a.b" as window "a", pane "b".
validate_room_name() {
  local name="$1"
  if [ -z "$name" ]; then
    echo "FATAL: --room is empty" >&2
    exit 2
  fi
  if [ "${#name}" -gt 24 ]; then
    echo "FATAL: --room must be at most 24 characters (got ${#name}: $name)" >&2
    exit 2
  fi
  case "$name" in
    *[!a-z0-9-]*)
      echo "FATAL: --room must be [a-z0-9-] — no dots, colons or uppercase (tmux target syntax)" >&2
      exit 2
      ;;
  esac
}

# Lowercase ASCII slug. Non [a-z0-9] runs become a single dash. $2 is max length
# (default 24). Empty input becomes "x" so callers always get a usable token.
slugify() {
  local text="$1" max="${2:-24}" out
  out="$(printf '%s' "$text" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-+//; s/-+$//; s/-{2,}/-/g')"
  if [ -z "$out" ]; then
    out="x"
  fi
  out="$(printf '%s' "$out" | cut -c "1-$max" | sed -E 's/-+$//')"
  if [ -z "$out" ]; then
    out="x"
  fi
  printf '%s\n' "$out"
}

is_git_repo() {
  git -C "$1" rev-parse --git-dir >/dev/null 2>&1
}

# POSIX cksum so debounce hashes match on macOS and Ubuntu.
screen_hash() {
  printf '%s' "$1" | cksum | awk '{print $1"-"$2}'
}

iso_time_utc() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

# A transcript message: [HH:MM:SS] <identity@nodeid> text
# Daemon status is [HH:MM:SS] ** ... ** and does not match.
# Sets ROOM_MSG_TIME, ROOM_MSG_IDENTITY, ROOM_MSG_TEXT. Returns 1 when the line is not one.
# Callers must use this in a conditional: a bare call under `set -e` exits on a non-message.
parse_room_message() {
  local line="$1"
  ROOM_MSG_TIME=""
  ROOM_MSG_IDENTITY=""
  ROOM_MSG_TEXT=""
  if [[ "$line" =~ ^\[([0-9][0-9]:[0-9][0-9]:[0-9][0-9])\][[:space:]]\<([^@\>]+)@([0-9a-f]+)\>([[:space:]](.*))?$ ]]; then
    ROOM_MSG_TIME="${BASH_REMATCH[1]}"
    ROOM_MSG_IDENTITY="${BASH_REMATCH[2]}"
    ROOM_MSG_TEXT="${BASH_REMATCH[5]}"
    return 0
  fi
  return 1
}

# Unique speaker identities in a transcript, one per line.
room_log_speakers() {
  local file="$1" line
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    if parse_room_message "$line"; then
      printf '%s\n' "$ROOM_MSG_IDENTITY"
    fi
  done < "$file" | sort -u
}

# True when $2 appears as @identity, not as a prefix of a longer identity token.
text_mentions() {
  local text="$1" id="$2" rest head after last first
  rest="$text"
  while true; do
    case "$rest" in
      *"@$id"*) ;;
      *) return 1 ;;
    esac
    head="${rest%%@"$id"*}"
    after="${rest#*"@$id"}"
    if [ "$after" = "$rest" ]; then
      return 1
    fi
    if [ -n "$head" ]; then
      last="$(printf '%s' "$head" | tail -c 1)"
      case "$last" in
        [A-Za-z0-9_-]) rest="$after"; continue ;;
      esac
    fi
    if [ -n "$after" ]; then
      first="$(printf '%s' "$after" | cut -c 1)"
      case "$first" in
        [A-Za-z0-9_-]) rest="$after"; continue ;;
      esac
    fi
    return 0
  done
}

# Type a literal line into a tmux pane and submit it.
# -l so a leading "/" is not a tmux binding; Enter is a separate call so Claude's
# slash autocomplete cannot swallow it (same technique as fan_out.sh settle).
tmux_send_line() {
  local target="$1" text="$2"
  tmux send-keys -t "$target" -l "$text" || return 1
  tmux send-keys -t "$target" Enter || return 1
}

# Absolute git common dir for a worktree or repo (for worktree remove/prune).
git_common_dir_abs() {
  local repo="$1" g
  g="$(git -C "$repo" rev-parse --git-common-dir 2>/dev/null)" || return 1
  case "$g" in
    /*) printf '%s\n' "$g" ;;
    *) (cd "$repo" && cd "$g" && pwd) ;;
  esac
}
