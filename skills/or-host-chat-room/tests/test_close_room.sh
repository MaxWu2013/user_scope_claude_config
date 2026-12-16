#!/usr/bin/env bash
# close_room.sh keeps the state dir and transcript. Stub tmux/real-a2a. No network.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLOSE="$ROOT/scripts/close_room.sh"
tmp="$(mktemp -d)"
pass=0
fail=0
trap 'rm -rf "$tmp"' EXIT

export HOME="$tmp/home"
export CHAT_ROOM_HOME="$tmp/chat-room"
mkdir -p "$HOME" "$CHAT_ROOM_HOME"

# Default CHAT_ROOM_HOME is literal /tmp/chat-room (not $HOME/.cache, not $TMPDIR).
(
  unset CHAT_ROOM_HOME
  # shellcheck source=/dev/null
  . "$ROOT/scripts/_lib.sh"
  got="$(chat_room_home)"
  if [ "$got" != "/tmp/chat-room" ]; then
    echo "FAIL  default chat_room_home is $got"
    exit 1
  fi
)
echo "PASS  default CHAT_ROOM_HOME is /tmp/chat-room"
pass=$((pass + 1))

BIN="$tmp/bin"
mkdir -p "$BIN"
export PATH="$BIN:$PATH"
REAL_PYTHON="$(command -v python3)"
[ -n "$REAL_PYTHON" ] || { echo "FATAL: python3 not on PATH" >&2; exit 1; }

cat > "$BIN/tmux" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$BIN/tmux"

cat > "$BIN/real-a2a" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  send) exit 0 ;;
  list) exit 0 ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$BIN/real-a2a"

ROOM="close-12010000"
STATE="$CHAT_ROOM_HOME/$ROOM"
mkdir -p "$STATE"
printf '%s\n' "${ROOM}-mod" > "$STATE/host-identity"
printf '%s\n' "own" > "$STATE/room-mode"
printf '%s\n' "cr-$ROOM" > "$STATE/host-session"
printf '%s\n' "chat line" > "$STATE/host.log"
printf '%s\n' "approved" > "$STATE/supervise.log"
printf '%s\t%s\t%s\t%s\t%s\n' "${ROOM}-dev" "dev" "@11" "@12" "" > "$STATE/roster.tsv"
printf '%s\n' "peer log" > "$STATE/peer-${ROOM}-dev.log"
printf '%s\n' "@99" > "$STATE/nudge-window"
printf '%s\n' "@98" > "$STATE/supervisor-window"

finish() {
  local name="$1" ok="$2" why="${3:-}"
  if [ "$ok" -eq 0 ]; then
    echo "PASS  $name"
    pass=$((pass + 1))
  else
    echo "FAIL  $name${why:+ — $why}"
    fail=$((fail + 1))
  fi
  echo
}

echo "===== close keeps state ====="
last_rc=0
bash "$CLOSE" --room "$ROOM" --keep-worktrees >"$tmp/out" 2>"$tmp/err" || last_rc=$?
echo "--- exit $last_rc ---"
echo "--- stdout ---"
cat "$tmp/out"
echo "--- stderr ---"
cat "$tmp/err"
echo

ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if [ ! -d "$STATE" ]; then ok=1; why="${why:+$why; }state dir removed"; fi
if [ ! -f "$STATE/closed" ]; then ok=1; why="${why:+$why; }no closed file"; fi
if [ ! -f "$STATE/host.log" ]; then ok=1; why="${why:+$why; }host.log gone"; fi
if [ ! -f "$STATE/supervise.log" ]; then ok=1; why="${why:+$why; }supervise.log gone"; fi
if [ ! -f "$STATE/roster.tsv" ]; then ok=1; why="${why:+$why; }roster.tsv gone"; fi
if [ ! -f "$STATE/peer-${ROOM}-dev.log" ]; then ok=1; why="${why:+$why; }peer log gone"; fi
trans=""
for f in "$STATE"/transcript-*.log; do
  [ -f "$f" ] || continue
  trans="$f"
  break
done
if [ -z "$trans" ]; then ok=1; why="${why:+$why; }no transcript-*.log"; fi
if ! grep -F -q "TRANSCRIPT=" "$tmp/out"; then ok=1; why="${why:+$why; }no TRANSCRIPT="; fi
if [ -n "$trans" ] && ! grep -F -q "TRANSCRIPT=$trans" "$tmp/out"; then
  ok=1; why="${why:+$why; }TRANSCRIPT path mismatch"
fi
if ! grep -F -q "VAULT_LOG=none (ad-hoc room; transcript stays in /tmp)" "$tmp/out"; then
  ok=1; why="${why:+$why; }no VAULT_LOG=none for ad-hoc"
fi
finish "close_room.sh keeps state dir and transcript" "$ok" "$why"

setup_room() {
  local room="$1" state="$CHAT_ROOM_HOME/$1"
  mkdir -p "$state"
  printf '%s\n' "${room}-mod" > "$state/host-identity"
  printf '%s\n' "own" > "$state/room-mode"
  printf '%s\n' "cr-$room" > "$state/host-session"
  printf '%s\n' "chat line" > "$state/host.log"
  printf '%s\n' "approved" > "$state/supervise.log"
  : > "$state/roster.tsv"
}

write_note_config() {
  local room="$1" note="$2"
  local cfg="$CHAT_ROOM_HOME/${room}.config.json"
  local state="$CHAT_ROOM_HOME/$room"
  "$REAL_PYTHON" -I -c 'import json,sys; json.dump({"source": sys.argv[1]}, open(sys.argv[2],"w"))' "$note" "$cfg"
  printf '%s\n' "$cfg" > "$state/config-json-path"
}

echo "===== note-started room writes VAULT_LOG ====="
ROOM_NOTE="note-12010001"
setup_room "$ROOM_NOTE"
VAULT="$tmp/vault"
NOTE_DIR="$VAULT/SharedPlan/MeetingConfiguration/feat"
mkdir -p "$NOTE_DIR"
NOTE="$NOTE_DIR/sprint-grooming.md"
cat > "$NOTE" <<'EOF'
---
type: meeting-configuration
rooms: [other]
---
# Config
EOF
write_note_config "$ROOM_NOTE" "$NOTE"
export OBSIDIAN_VAULT="$VAULT"
last_rc=0
bash "$CLOSE" --room "$ROOM_NOTE" --keep-worktrees >"$tmp/out-note" 2>"$tmp/err-note" || last_rc=$?
echo "--- exit $last_rc ---"
echo "--- stdout ---"
cat "$tmp/out-note"
echo "--- stderr ---"
cat "$tmp/err-note"
echo
ok=0
why=""
WANT_REL="SharedPlan/MeetingConfiguration/feat/logs/${ROOM_NOTE}.md"
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! grep -F -q "VAULT_LOG=$WANT_REL" "$tmp/out-note"; then
  ok=1; why="${why:+$why; }missing VAULT_LOG=$WANT_REL"
fi
if [ ! -f "$VAULT/$WANT_REL" ]; then
  ok=1; why="${why:+$why; }log file not written"
fi
if [ -f "$VAULT/$WANT_REL" ] && ! grep -F -q "type: meeting-log" "$VAULT/$WANT_REL"; then
  ok=1; why="${why:+$why; }log missing meeting-log frontmatter"
fi
finish "note-started room produces VAULT_LOG=<path>" "$ok" "$why"

echo "===== save-log failure does not stop close ====="
ROOM_FAIL="fail-12010002"
setup_room "$ROOM_FAIL"
NOTE_FAIL="$NOTE_DIR/fail-meeting.md"
cat > "$NOTE_FAIL" <<'EOF'
---
type: meeting-configuration
rooms: []
---
# Fail
EOF
write_note_config "$ROOM_FAIL" "$NOTE_FAIL"
FAILBIN="$tmp/failbin"
mkdir -p "$FAILBIN"
cat > "$FAILBIN/python3" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do
  if [ "\$a" = "save-log" ]; then
    echo "simulated save-log failure" >&2
    exit 4
  fi
done
exec "$REAL_PYTHON" "\$@"
EOF
chmod +x "$FAILBIN/python3"
last_rc=0
PATH="$FAILBIN:$PATH" bash "$CLOSE" --room "$ROOM_FAIL" --keep-worktrees >"$tmp/out-fail" 2>"$tmp/err-fail" || last_rc=$?
echo "--- exit $last_rc ---"
echo "--- stdout ---"
cat "$tmp/out-fail"
echo "--- stderr ---"
cat "$tmp/err-fail"
echo
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if [ ! -f "$CHAT_ROOM_HOME/$ROOM_FAIL/closed" ]; then
  ok=1; why="${why:+$why; }no closed file"
fi
if ! grep -F -q "WARN: save-log failed (exit 4)" "$tmp/out-fail"; then
  ok=1; why="${why:+$why; }missing WARN with exit code"
fi
if ! grep -F -q "TRANSCRIPT=" "$tmp/out-fail"; then
  ok=1; why="${why:+$why; }no TRANSCRIPT="
fi
finish "save-log failure does not stop the close" "$ok" "$why"

echo "===== --no-vault-log skips save-log ====="
ROOM_SKIP="skip-12010003"
setup_room "$ROOM_SKIP"
write_note_config "$ROOM_SKIP" "$NOTE"
last_rc=0
bash "$CLOSE" --room "$ROOM_SKIP" --keep-worktrees --no-vault-log >"$tmp/out-skip" 2>"$tmp/err-skip" || last_rc=$?
echo "--- exit $last_rc ---"
echo "--- stdout ---"
cat "$tmp/out-skip"
echo "--- stderr ---"
cat "$tmp/err-skip"
echo
ok=0
why=""
SKIP_LOG="$VAULT/SharedPlan/MeetingConfiguration/feat/logs/${ROOM_SKIP}.md"
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if [ -f "$SKIP_LOG" ]; then
  ok=1; why="${why:+$why; }log was written despite --no-vault-log"
fi
if ! grep -F -q "VAULT_LOG=skipped (--no-vault-log)" "$tmp/out-skip"; then
  ok=1; why="${why:+$why; }missing VAULT_LOG=skipped"
fi
finish "--no-vault-log skips vault log" "$ok" "$why"

echo "-----"
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
