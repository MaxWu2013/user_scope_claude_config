#!/usr/bin/env bash
# nudge_watch.sh against a temp state dir. No tmux: NUDGE_DRY_RUN prints the nudge line.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WATCH="$ROOT/scripts/nudge_watch.sh"
tmp="$(mktemp -d)"
watcher=0
cleanup() {
  if [ "$watcher" != 0 ]; then
    kill "$watcher" 2>/dev/null || true
    pkill -P "$watcher" 2>/dev/null || true
    wait "$watcher" 2>/dev/null || true
  fi
  rm -rf "$tmp"
}
trap cleanup EXIT

STATE="$tmp/state"
mkdir -p "$STATE"
printf '%s\n' 'nudge-test-mod' > "$STATE/host-identity"
printf '%s\n' 'nudge-test-alpha' > "$STATE/host-role-identity"
# roster.tsv: identity, role, window_id, daemon_window_id, worktrees
printf '%s\t%s\t%s\t%s\t%s\n' 'nudge-test-alpha' 'alpha' '@11' '@12' '' > "$STATE/roster.tsv"
printf '%s\t%s\t%s\t%s\t%s\n' 'nudge-test-beta' 'beta' '@22' '@23' '' >> "$STATE/roster.tsv"
printf '%s\t%s\t%s\t%s\t%s\n' 'nudge-test-gamma' 'gamma' '@33' '@34' '' >> "$STATE/roster.tsv"
: > "$STATE/host.log"
: > "$tmp/out"
: > "$tmp/err"

pass=0
fail=0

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

nudge_count() {
  local n
  # nudge.log is opened per write, so it is visible without waiting on stdout flush.
  n="$(awk '$2=="NUDGE"{c++} END{print c+0}' "$STATE/nudge.log" 2>/dev/null || true)"
  printf '%s\n' "${n:-0}"
}

wait_count() {
  local want="$1" secs="$2" start n
  start=$SECONDS
  while true; do
    n="$(nudge_count)"
    if [ "$n" -ge "$want" ]; then
      printf '%s\n' "$n"
      return 0
    fi
    if [ $((SECONDS - start)) -ge "$secs" ]; then
      echo "timed out waiting for >= $want NUDGE lines (have ${n:-0})" >&2
      echo "--- watcher stdout ---" >&2
      cat "$tmp/out" >&2 || true
      echo "--- watcher stderr ---" >&2
      cat "$tmp/err" >&2 || true
      echo "--- nudge.log ---" >&2
      cat "$STATE/nudge.log" >&2 || true
      return 1
    fi
    sleep 0.2
  done
}

show_out() {
  echo "--- stdout ---"
  cat "$tmp/out"
  echo "--- nudge.log ---"
  cat "$STATE/nudge.log"
  echo
}

append() {
  printf '%s\n' "$1" >> "$STATE/host.log"
  echo "+ $1"
}

# Identities in NUDGE log rows after the first `before` NUDGE events.
new_ids() {
  local before="$1"
  awk '$2=="NUDGE"{print $4}' "$STATE/nudge.log" | tail -n +"$((before + 1))" | sort
}

new_lines() {
  local before="$1"
  awk '$2=="NUDGE"' "$STATE/nudge.log" | tail -n +"$((before + 1))" || true
}

ids_equal() {
  local got want
  got="$(printf '%s\n' "$1" | sed '/^$/d')"
  want="$(printf '%s\n' "$2" | sed '/^$/d')"
  [ "$got" = "$want" ]
}

export NUDGE_DRY_RUN=1
export NUDGE_QUIET_SECS=1
bash "$WATCH" --state-dir "$STATE" >"$tmp/out" 2>"$tmp/err" &
watcher=$!

echo "===== start watcher pid=$watcher ====="
ready=0
i=0
while [ "$i" -lt 50 ]; do
  if [ -f "$STATE/nudge.log" ] && grep -q 'watching' "$STATE/nudge.log"; then
    ready=1
    break
  fi
  if ! kill -0 "$watcher" 2>/dev/null; then
    echo "watcher exited before ready" >&2
    echo "--- stderr ---" >&2
    cat "$tmp/err" >&2 || true
    exit 1
  fi
  sleep 0.1
  i=$((i + 1))
done
if [ "$ready" != 1 ]; then
  echo "watcher never logged 'watching'" >&2
  echo "--- stderr ---" >&2
  cat "$tmp/err" >&2 || true
  exit 1
fi
# tail -n 0 seeks to EOF after the ready line is logged. A short pause keeps the
# first appended line from landing before follow mode.
sleep 0.3
echo "watcher ready"
echo

# 1. Moderator line with no mention → all peers.
echo "===== 1 moderator, no mention ====="
before=0
append "[12:00:01] <nudge-test-mod@abc123> hello everyone, status please"
ok=0
why=""
if ! got="$(wait_count 3 8)"; then
  ok=1
  why="no nudge"
else
  sleep 2
  got="$(nudge_count)"
  echo "count=$got"
  show_out
  if [ "$got" != 3 ]; then ok=1; why="expected 3 NUDGE, got $got"; fi
  ids="$(new_ids "$before")"
  want="$(printf '%s\n' 'nudge-test-alpha' 'nudge-test-beta' 'nudge-test-gamma' | sort)"
  if ! ids_equal "$ids" "$want"; then
    ok=1
    why="${why:+$why; }ids='$ids' want='$want'"
  fi
  if printf '%s\n' "$(new_lines "$before")" | grep -q 'nudge-test-mod'; then
    ok=1
    why="${why:+$why; }moderator was nudged"
  fi
fi
finish "1 moderator line with no mention nudges all peers" "$ok" "$why"

# 2. Attendee reply with no mention → everyone except the speaker, including the host.
echo "===== 2 attendee, no mention ====="
before="$(nudge_count)"
append "[12:01:00] <nudge-test-beta@def456> here is the PORT from git log"
ok=0
why=""
if ! got="$(wait_count $((before + 2)) 8)"; then
  ok=1
  why="did not reach 2 new nudges"
else
  sleep 2
  got="$(nudge_count)"
  echo "count=$got (was $before)"
  show_out
  if [ "$got" != $((before + 2)) ]; then ok=1; why="expected +2, got count $got from $before"; fi
  ids="$(new_ids "$before")"
  want="$(printf '%s\n' 'nudge-test-alpha' 'nudge-test-gamma' | sort)"
  if ! ids_equal "$ids" "$want"; then
    ok=1
    why="${why:+$why; }ids='$ids' want='$want'"
  fi
  if printf '%s\n' "$(new_lines "$before")" | grep -q 'nudge-test-beta'; then
    ok=1
    why="${why:+$why; }speaker beta was nudged"
  fi
fi
finish "2 attendee reply with no mention nudges everyone except speaker, including host" "$ok" "$why"

# 3. Attendee mentioning another attendee → that attendee plus the host.
echo "===== 3 attendee @other attendee ====="
before="$(nudge_count)"
append "[12:02:00] <nudge-test-beta@def456> @nudge-test-gamma please check feat/x"
ok=0
why=""
if ! got="$(wait_count $((before + 2)) 8)"; then
  ok=1
  why="did not reach 2 new nudges"
else
  sleep 2
  got="$(nudge_count)"
  echo "count=$got (was $before)"
  show_out
  if [ "$got" != $((before + 2)) ]; then ok=1; why="expected +2, got count $got from $before"; fi
  ids="$(new_ids "$before")"
  want="$(printf '%s\n' 'nudge-test-alpha' 'nudge-test-gamma' | sort)"
  if ! ids_equal "$ids" "$want"; then
    ok=1
    why="${why:+$why; }ids='$ids' want='$want'"
  fi
  if printf '%s\n' "$(new_lines "$before")" | grep -q 'nudge-test-beta'; then
    ok=1
    why="${why:+$why; }speaker beta was nudged"
  fi
fi
finish "3 attendee mentioning another attendee nudges that attendee plus the host" "$ok" "$why"

# 4. Host-role line mentioning an attendee → only that attendee.
echo "===== 4 host role @attendee ====="
before="$(nudge_count)"
append "[12:03:00] <nudge-test-alpha@aaa111> @nudge-test-beta please report the count"
ok=0
why=""
if ! got="$(wait_count $((before + 1)) 8)"; then
  ok=1
  why="no nudge"
else
  sleep 2
  got="$(nudge_count)"
  echo "count=$got (was $before)"
  show_out
  if [ "$got" != $((before + 1)) ]; then ok=1; why="expected +1, got count $got from $before"; fi
  ids="$(new_ids "$before")"
  want="$(printf '%s\n' 'nudge-test-beta')"
  if ! ids_equal "$ids" "$want"; then
    ok=1
    why="${why:+$why; }ids='$ids' want='$want'"
  fi
  if printf '%s\n' "$(new_lines "$before")" | grep -q 'nudge-test-alpha'; then
    ok=1
    why="${why:+$why; }speaker alpha was nudged"
  fi
  if printf '%s\n' "$(new_lines "$before")" | grep -q 'nudge-test-gamma'; then
    ok=1
    why="${why:+$why; }gamma was nudged"
  fi
fi
finish "4 host line mentioning an attendee nudges only that attendee" "$ok" "$why"

# 5. Speaker is never nudged for its own line (self-mention + host no-mention).
echo "===== 5 speaker not nudged for own line ====="
before="$(nudge_count)"
append "[12:04:00] <nudge-test-beta@def456> @nudge-test-beta I am talking to myself"
ok=0
why=""
if ! got="$(wait_count $((before + 1)) 8)"; then
  ok=1
  why="did not nudge host for attendee self-mention"
else
  sleep 2
  got="$(nudge_count)"
  echo "count=$got (was $before)"
  show_out
  if [ "$got" != $((before + 1)) ]; then ok=1; why="expected +1 (host only), got count $got from $before"; fi
  ids="$(new_ids "$before")"
  want="$(printf '%s\n' 'nudge-test-alpha')"
  if ! ids_equal "$ids" "$want"; then
    ok=1
    why="${why:+$why; }ids='$ids' want='$want'"
  fi
  if printf '%s\n' "$(new_lines "$before")" | grep -q 'nudge-test-beta'; then
    ok=1
    why="${why:+$why; }speaker beta was nudged for its own line"
  fi
fi
finish "5 speaker is never nudged for its own line" "$ok" "$why"

# 6. Batching: several lines inside the quiet window → one nudge per recipient.
echo "===== 6 burst batches to one nudge per recipient ====="
before="$(nudge_count)"
echo "+ three lines in one write"
printf '%s\n' \
  "[12:05:01] <nudge-test-beta@def456> @nudge-test-gamma first" \
  "[12:05:01] <nudge-test-beta@def456> @nudge-test-gamma second" \
  "[12:05:02] <nudge-test-gamma@fff000> @nudge-test-beta third" >> "$STATE/host.log"
ok=0
why=""
# beta@gamma → gamma + host alpha; second line same; gamma@beta → beta + host alpha.
# Union: alpha, beta, gamma. One each, not two for alpha or gamma.
if ! got="$(wait_count $((before + 3)) 8)"; then
  ok=1
  why="did not reach 3 new nudges"
else
  sleep 2
  got="$(nudge_count)"
  echo "count=$got (was $before)"
  show_out
  if [ "$got" != $((before + 3)) ]; then
    ok=1
    why="expected exactly +3 coalesced nudges, got count $got from $before"
  fi
  ids="$(new_ids "$before")"
  want="$(printf '%s\n' 'nudge-test-alpha' 'nudge-test-beta' 'nudge-test-gamma' | sort)"
  if ! ids_equal "$ids" "$want"; then
    ok=1
    why="${why:+$why; }ids='$ids' want='$want'"
  fi
  # Latest timestamp in the burst is used; no per-line duplicates at 12:05:01.
  if ! awk '$2=="NUDGE" && $3=="@11" && $4=="nudge-test-alpha" && $5=="12:05:02"{found=1} END{exit !found}' "$STATE/nudge.log"; then
    ok=1
    why="${why:+$why; }missing coalesced alpha at 12:05:02"
  fi
  if awk '$2=="NUDGE" && $3=="@33" && $4=="nudge-test-gamma" && $5=="12:05:01"{found=1} END{exit !found}' "$STATE/nudge.log"; then
    ok=1
    why="${why:+$why; }gamma was nudged per line"
  fi
fi
finish "6 lines inside the quiet window batch to one nudge per recipient" "$ok" "$why"

# Daemon status lines are ignored (same as before).
echo "===== 7 daemon lines ====="
before="$(nudge_count)"
append "** peer connected **"
append "[12:06:00] ** peer connected: e6986735... **"
sleep 3
got="$(nudge_count)"
echo "count=$got (was $before)"
show_out
ok=0
why=""
if [ "$got" != "$before" ]; then ok=1; why="daemon line produced a nudge ($before -> $got)"; fi
if ! kill -0 "$watcher" 2>/dev/null; then ok=1; why="${why:+$why; }watcher died"; fi
finish "7 daemon ** peer connected ** produces no nudge" "$ok" "$why"

echo "-----"
echo "$pass passed, $fail failed"
echo "--- nudge.log ---"
cat "$STATE/nudge.log" 2>/dev/null || true
echo "--- watcher stderr ---"
cat "$tmp/err" 2>/dev/null || true
[ "$fail" -eq 0 ]
