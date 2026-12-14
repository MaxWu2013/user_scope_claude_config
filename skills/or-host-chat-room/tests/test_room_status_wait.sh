#!/usr/bin/env bash
# room_status.sh --wait-new against a temp host.log. No tmux, no network, no real-a2a.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATUS="$ROOT/scripts/room_status.sh"
tmp="$(mktemp -d)"
pass=0
fail=0
writer=0
cleanup() {
  if [ "$writer" != 0 ]; then
    kill "$writer" 2>/dev/null || true
  fi
  rm -rf "$tmp"
}
trap cleanup EXIT

export HOME="$tmp/home"
export CHAT_ROOM_HOME="$tmp/chat-room"
export PATH="/usr/bin:/bin:/usr/sbin:/sbin"
mkdir -p "$HOME" "$CHAT_ROOM_HOME"

ROOM="wait-room"
STATE="$CHAT_ROOM_HOME/$ROOM"
mkdir -p "$STATE"
LOG="$STATE/host.log"

run() {
  local title="$1"
  shift
  echo "===== $title ====="
  printf '+'
  printf ' %q' "$@"
  echo
  last_rc=0
  "$@" >"$tmp/out" 2>"$tmp/err" || last_rc=$?
  echo "--- exit $last_rc ---"
  echo "--- stdout ---"
  cat "$tmp/out"
  echo "--- stderr ---"
  cat "$tmp/err"
  echo
  last_out="$(cat "$tmp/out")"
  last_err="$(cat "$tmp/err")"
}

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

# 1. Two lines arrive ~1s after the wait starts. Default from-line is the current count.
: > "$LOG"
(
  sleep 1
  printf 'alpha\nbeta\n' >> "$LOG"
) &
writer=$!
run "1 wait for 2 lines" \
  bash "$STATUS" --room "$ROOM" --wait-new 2 --timeout 10
wait "$writer" || true
writer=0
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
printf 'alpha\nbeta\nfrom-line=2\n' > "$tmp/expect"
if ! cmp -s "$tmp/out" "$tmp/expect"; then ok=1; why="${why:+$why; }stdout was not the two lines plus from-line=2"; fi
finish "1 --wait-new 2 prints the new lines and exits 0" "$ok" "$why"

# 2. --from-line counts and prints only lines after that cursor.
printf 'L1\nL2\nL3\nL4\n' > "$LOG"
run "2 from-line 2" \
  bash "$STATUS" --room "$ROOM" --wait-new 2 --timeout 10 --from-line 2
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
printf 'L3\nL4\nfrom-line=4\n' > "$tmp/expect"
if ! cmp -s "$tmp/out" "$tmp/expect"; then ok=1; why="${why:+$why; }stdout was not L3 L4 from-line=4"; fi
finish "2 --from-line prints only lines after it" "$ok" "$why"

# 3. Nothing new. Timeout must still report the cursor and exit 3.
printf 'existing\n' > "$LOG"
run "3 timeout" \
  bash "$STATUS" --room "$ROOM" --wait-new 1 --timeout 4
ok=0
why=""
if [ "$last_rc" -ne 3 ]; then ok=1; why="exit $last_rc"; fi
printf 'from-line=1\n' > "$tmp/expect"
if ! cmp -s "$tmp/out" "$tmp/expect"; then ok=1; why="${why:+$why; }stdout was not from-line=1"; fi
finish "3 timeout exits 3 with from-line" "$ok" "$why"

# 4. Out-of-range values are usage errors.
ok=0
why=""
run "4a wait-new 0" \
  bash "$STATUS" --room "$ROOM" --wait-new 0 --timeout 10
if [ "$last_rc" -ne 2 ]; then ok=1; why="wait-new 0 exit $last_rc"; fi
if ! printf '%s\n' "$last_err" | grep -F -q "invalid --wait-new"; then ok=1; why="${why:+$why; }wait-new 0 missing message"; fi
run "4b wait-new 999" \
  bash "$STATUS" --room "$ROOM" --wait-new 999 --timeout 10
if [ "$last_rc" -ne 2 ]; then ok=1; why="${why:+$why; }wait-new 999 exit $last_rc"; fi
if ! printf '%s\n' "$last_err" | grep -F -q "invalid --wait-new"; then ok=1; why="${why:+$why; }wait-new 999 missing message"; fi
run "4c timeout 0" \
  bash "$STATUS" --room "$ROOM" --timeout 0
if [ "$last_rc" -ne 2 ]; then ok=1; why="${why:+$why; }timeout 0 exit $last_rc"; fi
if ! printf '%s\n' "$last_err" | grep -F -q "invalid --timeout"; then ok=1; why="${why:+$why; }timeout 0 missing message"; fi
finish "4 invalid --wait-new and --timeout exit 2" "$ok" "$why"

# 5. Without --wait-new the normal report is still printed.
run "5 normal report" \
  bash "$STATUS" --room "$ROOM"
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! printf '%s\n' "$last_out" | grep -F -q "room:"; then ok=1; why="${why:+$why; }missing room:"; fi
if ! printf '%s\n' "$last_out" | grep -F -q "mode:"; then ok=1; why="${why:+$why; }missing mode:"; fi
if ! printf '%s\n' "$last_out" | grep -F -q "supervisor:"; then ok=1; why="${why:+$why; }missing supervisor:"; fi
finish "5 without --wait-new prints the status header" "$ok" "$why"

printf '%s\n' "wait-room-host" > "$STATE/host-role-identity"

# 6. --wait-summary finds a SUMMARY from the host-role identity.
printf '%s\n' \
  '[12:00:00] <wait-room-other@aaaaaa> hello' \
  '[12:00:01] <wait-room-host@bbbbbb> SUMMARY' \
  '[12:00:01] <wait-room-host@bbbbbb> Agenda' \
  '[12:00:01] <wait-room-host@bbbbbb> - item' \
  > "$LOG"
run "6 wait-summary found" \
  bash "$STATUS" --room "$ROOM" --wait-summary --timeout 10
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! printf '%s\n' "$last_out" | grep -Fxq "SUMMARY_LINE=2"; then
  ok=1; why="${why:+$why; }stdout was not SUMMARY_LINE=2"
fi
finish "6 --wait-summary found prints SUMMARY_LINE and exits 0" "$ok" "$why"

# 7. Timeout when host.log has no SUMMARY.
printf '%s\n' '[12:00:00] <wait-room-host@bbbbbb> still talking' > "$LOG"
run "7 wait-summary timeout" \
  bash "$STATUS" --room "$ROOM" --wait-summary --timeout 4
ok=0
why=""
if [ "$last_rc" -ne 3 ]; then ok=1; why="exit $last_rc"; fi
if printf '%s\n' "$last_out" | grep -F -q "SUMMARY_LINE="; then
  ok=1; why="${why:+$why; }timeout printed SUMMARY_LINE"
fi
finish "7 --wait-summary timeout exits 3" "$ok" "$why"

# 8. SUMMARY from a non-host identity is ignored (times out).
printf '%s\n' \
  '[12:00:00] <wait-room-other@aaaaaa> SUMMARY' \
  '[12:00:00] <wait-room-other@aaaaaa> Agenda' \
  '[12:00:00] <wait-room-other@aaaaaa> - not the host' \
  > "$LOG"
run "8 wait-summary wrong speaker" \
  bash "$STATUS" --room "$ROOM" --wait-summary --timeout 4
ok=0
why=""
if [ "$last_rc" -ne 3 ]; then ok=1; why="exit $last_rc"; fi
if printf '%s\n' "$last_out" | grep -F -q "SUMMARY_LINE="; then
  ok=1; why="${why:+$why; }wrong speaker matched SUMMARY_LINE"
fi
finish "8 --wait-summary ignores the wrong speaker" "$ok" "$why"

echo "-----"
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
