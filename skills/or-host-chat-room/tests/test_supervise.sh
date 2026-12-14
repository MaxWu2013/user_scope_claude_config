#!/usr/bin/env bash
# supervise.sh against pane fixtures. No tmux, no real-a2a, no Claude.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUP="$ROOT/scripts/supervise.sh"
tmp="$(mktemp -d)"
pass=0
fail=0
trap 'rm -rf "$tmp"' EXIT

export HOME="$tmp/home"
export CHAT_ROOM_HOME="$tmp/chat-room"
mkdir -p "$HOME" "$CHAT_ROOM_HOME"

ROOM="sup-12010000"
STATE="$CHAT_ROOM_HOME/$ROOM"
mkdir -p "$STATE"
printf '%s\n' "${ROOM}-mod" > "$STATE/host-identity"
printf '%s\n' "own" > "$STATE/room-mode"
# roster: identity, role, window_id, daemon_window_id, worktrees
printf '%s\t%s\t%s\t%s\t%s\n' "${ROOM}-server" "server" "@11" "@12" "" > "$STATE/roster.tsv"
: > "$STATE/host.log"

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

run_sup() {
  local fix="$1"
  rm -rf "$STATE/.supervise-hashes"
  : > "$STATE/supervise.log"
  SUPERVISE_DRY_RUN=1 SUPERVISE_FIXTURE_DIR="$fix" \
    bash "$SUP" --room "$ROOM" >"$tmp/out" 2>"$tmp/err" || true
  last_out="$(cat "$tmp/out")"
  last_err="$(cat "$tmp/err")"
  last_log="$(cat "$STATE/supervise.log")"
  echo "===== $fix ====="
  echo "--- stdout ---"
  cat "$tmp/out"
  echo "--- stderr ---"
  cat "$tmp/err"
  echo "--- log ---"
  cat "$STATE/supervise.log"
  echo
}

has() {
  printf '%s\n' "$1" | grep -F -q -- "$2" && return 0
  return 1
}

PERM="$tmp/fx-perm"
mkdir -p "$PERM"
cat > "$PERM/${ROOM}-server" <<'EOF'
  Bash command

  git status --porcelain

  Do you want to proceed?
  ❯ 1. Yes
    2. No
EOF

EDIT="$tmp/fx-edit"
mkdir -p "$EDIT"
cat > "$EDIT/${ROOM}-server" <<'EOF'
  Edit file

  /tmp/example.py

  Do you want to make this edit?
  ❯ 1. Yes
    2. No
EOF

TRUST="$tmp/fx-trust"
mkdir -p "$TRUST"
cat > "$TRUST/${ROOM}-server" <<'EOF'
  Do you trust the files in this folder?

  /tmp/workspace

  ❯ 1. Yes, proceed
    2. No, exit
EOF

PLAN="$tmp/fx-plan"
mkdir -p "$PLAN"
cat > "$PLAN/${ROOM}-server" <<'EOF'
  Here is Claude's plan:
  1. Read the worktree
  Ready to code?
  ❯ 1. Yes
    2. No
EOF

IDLE="$tmp/fx-idle"
mkdir -p "$IDLE"
cat > "$IDLE/${ROOM}-server" <<'EOF'
  Claude Code v1
  ────────────────────────────────
  >
EOF

DUP="$tmp/fx-dup"
mkdir -p "$DUP/01" "$DUP/02"
cp "$PERM/${ROOM}-server" "$DUP/01/${ROOM}-server"
cp "$PERM/${ROOM}-server" "$DUP/02/${ROOM}-server"

# 1. permission prompt
run_sup "$PERM"
ok=0
why=""
if ! has "$last_out" "WOULD ${ROOM}-server PERMISSION send 1"; then ok=1; why="no send 1"; fi
if ! has "$last_log" $'\tPERMISSION\t'; then ok=1; why="${why:+$why; }log missing PERMISSION"; fi
if ! has "$last_log" "git status --porcelain"; then ok=1; why="${why:+$why; }log missing command line"; fi
finish "1 permission prompt sends 1 and logs command" "$ok" "$why"

# 2. edit prompt
run_sup "$EDIT"
ok=0
why=""
if ! has "$last_out" "WOULD ${ROOM}-server EDIT send 1"; then ok=1; why="no EDIT send 1"; fi
if ! has "$last_log" $'\tEDIT\t'; then ok=1; why="${why:+$why; }log missing EDIT"; fi
if ! has "$last_log" "/tmp/example.py"; then ok=1; why="${why:+$why; }log missing file"; fi
finish "2 edit prompt" "$ok" "$why"

# 3. trust dialog
run_sup "$TRUST"
ok=0
why=""
if ! has "$last_out" "WOULD ${ROOM}-server TRUST send Enter (Yes)"; then ok=1; why="no TRUST Enter"; fi
if ! has "$last_log" $'\tTRUST\t'; then ok=1; why="${why:+$why; }log missing TRUST"; fi
if has "$last_out" "send 1"; then ok=1; why="${why:+$why; }trust sent 1"; fi
finish "3 trust dialog sends Enter on Yes" "$ok" "$why"

# 4. plan dialog
run_sup "$PLAN"
ok=0
why=""
if ! has "$last_out" "WOULD ${ROOM}-server PLAN send 1"; then ok=1; why="no PLAN send 1"; fi
if ! has "$last_log" $'\tPLAN\t'; then ok=1; why="${why:+$why; }log missing PLAN"; fi
finish "4 plan dialog" "$ok" "$why"

# 5. idle screen: no action
run_sup "$IDLE"
ok=0
why=""
if has "$last_out" "WOULD"; then ok=1; why="unexpected WOULD"; fi
if [ -s "$STATE/supervise.log" ]; then ok=1; why="${why:+$why; }log not empty"; fi
finish "5 idle screen no action" "$ok" "$why"

# 6. duplicate screen: no second press
run_sup "$DUP"
ok=0
why=""
count="$(printf '%s\n' "$last_out" | grep -c "send 1" || true)"
logcount="$(printf '%s\n' "$last_log" | grep -c $'\tPERMISSION\t' || true)"
if [ "$count" != 1 ]; then ok=1; why="expected 1 send 1, got $count"; fi
if [ "$logcount" != 1 ]; then ok=1; why="${why:+$why; }expected 1 log line, got $logcount"; fi
finish "6 duplicate screen no second press" "$ok" "$why"

# 7. log format: ISO time, identity, kind, detail
run_sup "$PERM"
ok=0
why=""
line="$(printf '%s\n' "$last_log" | head -n 1)"
# 2026-12-14T09:00:00Z<TAB>identity<TAB>KIND<TAB>detail
if ! printf '%s\n' "$line" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z	'; then
  ok=1; why="bad time"
fi
if ! printf '%s\n' "$line" | grep -F -q "${ROOM}-server"; then ok=1; why="${why:+$why; }missing identity"; fi
fields="$(printf '%s\n' "$line" | awk -F'\t' '{print NF}')"
if [ "$fields" -lt 4 ]; then ok=1; why="${why:+$why; }want 4 tab fields, got $fields"; fi
finish "7 log format ISO time, identity, kind, detail" "$ok" "$why"

# 8. A STALLED peer gets exactly one RENUDGE (two ticks, same idle pane).
STALL="$tmp/fx-stall"
mkdir -p "$STALL/01" "$STALL/02"
cp "$IDLE/${ROOM}-server" "$STALL/01/${ROOM}-server"
cp "$IDLE/${ROOM}-server" "$STALL/02/${ROOM}-server"
printf '[12:00:00] <%s-mod@abc123> @%s-server please answer\n' "$ROOM" "$ROOM" > "$STATE/host.log"
STALL_MIN=0 run_sup "$STALL"
ok=0
why=""
stalled="$(printf '%s\n' "$last_log" | grep -c $'\tSTALLED\t' || true)"
renudge="$(printf '%s\n' "$last_log" | grep -c $'\tRENUDGE\t' || true)"
if [ "$stalled" != 1 ]; then ok=1; why="expected 1 STALLED, got $stalled"; fi
if [ "$renudge" != 1 ]; then ok=1; why="${why:+$why; }expected 1 RENUDGE, got $renudge"; fi
if ! has "$last_out" "peer-${ROOM}-server.log"; then
  ok=1; why="${why:+$why; }re-nudge text missing peer log path"
fi
finish "8 STALLED peer gets exactly one RENUDGE" "$ok" "$why"

echo "-----"
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
