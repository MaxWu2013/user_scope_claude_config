#!/usr/bin/env bash
# start_watchers.sh against a stub tmux on PATH. No real tmux.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
START="$ROOT/scripts/start_watchers.sh"
tmp="$(mktemp -d)"
pass=0
fail=0
trap 'rm -rf "$tmp"' EXIT

export HOME="$tmp/home"
export CHAT_ROOM_HOME="$tmp/chat-room"
mkdir -p "$HOME" "$CHAT_ROOM_HOME"

ROOM="watch-12010000"
STATE="$CHAT_ROOM_HOME/$ROOM"
SESSION="cr-$ROOM"
mkdir -p "$STATE"
printf '%s\n' "$SESSION" > "$STATE/host-session"

BIN="$tmp/bin"
mkdir -p "$BIN"
export PATH="$BIN:$PATH"
export TMUX_LOG="$tmp/tmux.log"
export TMUX_WINDOWS="$tmp/tmux.windows"
export TMUX_HAS_SESSION=1
: > "$TMUX_LOG"
: > "$TMUX_WINDOWS"

cat > "$BIN/tmux" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$TMUX_LOG"
cmd="${1:-}"
shift || true
case "$cmd" in
  has-session)
    if [ "${TMUX_HAS_SESSION:-1}" = 1 ]; then
      exit 0
    fi
    exit 1
    ;;
  list-windows)
    if [ -s "$TMUX_WINDOWS" ]; then
      cat "$TMUX_WINDOWS"
    fi
    exit 0
    ;;
  new-window)
    n=0
    if [ -s "$TMUX_WINDOWS" ]; then
      n="$(wc -l < "$TMUX_WINDOWS" | tr -d '[:space:]')"
    fi
    n=$((n + 1))
    id="@$n"
    printf '%s\n' "$id" >> "$TMUX_WINDOWS"
    printf '%s\n' "$id"
    exit 0
    ;;
  send-keys)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
EOF
chmod +x "$BIN/tmux"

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

run() {
  local title="$1"
  shift
  echo "===== $title ====="
  last_rc=0
  "$@" >"$tmp/out" 2>"$tmp/err" || last_rc=$?
  echo "--- exit $last_rc ---"
  echo "--- stdout ---"
  cat "$tmp/out"
  echo "--- stderr ---"
  cat "$tmp/err"
  echo "--- tmux log ---"
  cat "$TMUX_LOG"
  echo
  last_out="$(cat "$tmp/out")"
  last_err="$(cat "$tmp/err")"
}

count_cmd() {
  local needle="$1"
  grep -c "^${needle} " "$TMUX_LOG" 2>/dev/null || true
}

# 1. first start creates supervisor + nudge, records ids, send-keys both scripts
: > "$TMUX_LOG"
: > "$TMUX_WINDOWS"
rm -f "$STATE/supervisor-window" "$STATE/nudge-window"
run "1 first start" bash "$START" --room "$ROOM"
ok=0
why=""
if [ "$last_rc" != 0 ]; then ok=1; why="exit $last_rc"; fi
if ! printf '%s\n' "$last_out" | grep -Fq "SUPERVISOR=@1 NUDGE=@2"; then
  ok=1; why="${why:+$why; }want SUPERVISOR=@1 NUDGE=@2"
fi
nw="$(count_cmd new-window)"
sk="$(count_cmd send-keys)"
if [ "$nw" != 2 ]; then ok=1; why="${why:+$why; }expected 2 new-window, got $nw"; fi
if [ "$sk" != 2 ]; then ok=1; why="${why:+$why; }expected 2 send-keys, got $sk"; fi
if ! grep -Fq "supervise.sh" "$TMUX_LOG"; then ok=1; why="${why:+$why; }no supervise.sh"; fi
if ! grep -Fq "nudge_watch.sh" "$TMUX_LOG"; then ok=1; why="${why:+$why; }no nudge_watch.sh"; fi
if [ "$(tr -d '\r\n' < "$STATE/supervisor-window")" != "@1" ]; then
  ok=1; why="${why:+$why; }supervisor-window"
fi
if [ "$(tr -d '\r\n' < "$STATE/nudge-window")" != "@2" ]; then
  ok=1; why="${why:+$why; }nudge-window"
fi
finish "1 first start creates supervisor and nudge" "$ok" "$why"

# 2. second start is idempotent: recorded windows still exist
: > "$TMUX_LOG"
run "2 idempotent restart" bash "$START" --room "$ROOM"
ok=0
why=""
if [ "$last_rc" != 0 ]; then ok=1; why="exit $last_rc"; fi
if ! printf '%s\n' "$last_out" | grep -Fq "SUPERVISOR=@1 NUDGE=@2"; then
  ok=1; why="${why:+$why; }want same ids"
fi
nw="$(count_cmd new-window)"
sk="$(count_cmd send-keys)"
if [ "$nw" != 0 ]; then ok=1; why="${why:+$why; }expected 0 new-window, got $nw"; fi
if [ "$sk" != 0 ]; then ok=1; why="${why:+$why; }expected 0 send-keys, got $sk"; fi
if [ "$(tr -d '\r\n' < "$STATE/supervisor-window")" != "@1" ]; then
  ok=1; why="${why:+$why; }supervisor-window changed"
fi
if [ "$(tr -d '\r\n' < "$STATE/nudge-window")" != "@2" ]; then
  ok=1; why="${why:+$why; }nudge-window changed"
fi
finish "2 idempotent: recorded windows still exist, no second start" "$ok" "$why"

# 3. dead recorded window is replaced
: > "$TMUX_LOG"
: > "$TMUX_WINDOWS"
run "3 replace dead windows" bash "$START" --room "$ROOM"
ok=0
why=""
if [ "$last_rc" != 0 ]; then ok=1; why="exit $last_rc"; fi
if ! printf '%s\n' "$last_out" | grep -Fq "SUPERVISOR=@1 NUDGE=@2"; then
  ok=1; why="${why:+$why; }want replacement ids"
fi
nw="$(count_cmd new-window)"
if [ "$nw" != 2 ]; then ok=1; why="${why:+$why; }expected 2 new-window, got $nw"; fi
finish "3 dead recorded windows are replaced" "$ok" "$why"

echo "-----"
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
