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
finish "close_room.sh keeps state dir and transcript" "$ok" "$why"

echo "-----"
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
