#!/usr/bin/env bash
# prepare_worktrees.sh against temp repos with a bare origin. No tmux, no real-a2a.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREPARE="$ROOT/scripts/prepare_worktrees.sh"
CLOSE="$ROOT/scripts/close_room.sh"
tmp="$(mktemp -d)"
pass=0
fail=0
trap 'rm -rf "$tmp"' EXIT

: > "$tmp/gitconfig"
export GIT_CONFIG_GLOBAL="$tmp/gitconfig"
export GIT_CONFIG_NOSYSTEM=1
export HOME="$tmp/home"
export CHAT_ROOM_HOME="$tmp/chat-room"
mkdir -p "$HOME" "$CHAT_ROOM_HOME"

git_repo() {
  local dir="$1"
  local branch="${2:-main}"
  mkdir -p "$dir"
  git init -b "$branch" "$dir" >/dev/null
  git -C "$dir" config user.email "wt-test@example.com"
  git -C "$dir" config user.name "wt-test"
  printf '%s\n' init > "$dir/README"
  git -C "$dir" add README
  git -C "$dir" commit -m init >/dev/null
}

add_branch() {
  local dir="$1" name="$2"
  git -C "$dir" checkout -b "$name" >/dev/null
  printf '%s\n' "$name" > "$dir/${name//\//-}.txt"
  git -C "$dir" add "${name//\//-}.txt"
  git -C "$dir" commit -m "$name" >/dev/null
  git -C "$dir" checkout main >/dev/null
}

attach_origin() {
  local dir="$1" bare="$2"
  git clone --bare "$dir" "$bare" >/dev/null
  git -C "$dir" remote add origin "$bare"
  git -C "$dir" fetch origin >/dev/null 2>&1 || true
}

snapshot() {
  local dir="$1"
  git -C "$dir" rev-parse --abbrev-ref HEAD
  git -C "$dir" status --porcelain
  git -C "$dir" rev-parse HEAD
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
  echo
  last_out="$(cat "$tmp/out")"
  last_err="$(cat "$tmp/err")"
}

has() {
  printf '%s\n' "$1" | grep -F -q -- "$2" && return 0
  return 1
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

make_state() {
  local room="$1"
  mkdir -p "$CHAT_ROOM_HOME/$room"
  printf '%s\n' "topic" > "$CHAT_ROOM_HOME/$room/topic.txt"
  : > "$CHAT_ROOM_HOME/$room/ticket"
}

json_for() {
  python3 -I -c 'import json,sys; json.dump(json.loads(sys.argv[1]), sys.stdout)' "$1"
}

# --- fixtures ---
git_repo "$tmp/local"
add_branch "$tmp/local" "feat/x"
attach_origin "$tmp/local" "$tmp/origin-local.git"
BEFORE_LOCAL="$(snapshot "$tmp/local")"

git_repo "$tmp/upstream"
add_branch "$tmp/upstream" "feat/x"
git clone "$tmp/upstream" "$tmp/remote-only" >/dev/null
if git -C "$tmp/remote-only" show-ref --verify --quiet refs/heads/feat/x; then
  git -C "$tmp/remote-only" branch -D feat/x >/dev/null
fi
git -C "$tmp/remote-only" show-ref --verify --quiet refs/remotes/origin/feat/x
BEFORE_REMOTE="$(snapshot "$tmp/remote-only")"

mkdir -p "$tmp/group"
git_repo "$tmp/group/with-feat"
add_branch "$tmp/group/with-feat" "feat/x"
git_repo "$tmp/group/without-feat"
attach_origin "$tmp/group/with-feat" "$tmp/origin-with.git"
attach_origin "$tmp/group/without-feat" "$tmp/origin-without.git"
BEFORE_WITH="$(snapshot "$tmp/group/with-feat")"
BEFORE_WITHOUT="$(snapshot "$tmp/group/without-feat")"

mkdir -p "$tmp/group-none"
git_repo "$tmp/group-none/with-feat"
add_branch "$tmp/group-none/with-feat" "feat/x"
git_repo "$tmp/group-none/only-develop" "develop"
BEFORE_NONE_WITH="$(snapshot "$tmp/group-none/with-feat")"
BEFORE_NONE_DEV="$(snapshot "$tmp/group-none/only-develop")"

mkdir -p "$tmp/docs"
printf '%s\n' "notes" > "$tmp/docs/README.md"

# 1. Local branch worktree; checkout unchanged.
ROOM1="local-12010000"
make_state "$ROOM1"
CFG1="$tmp/cfg1.json"
json_for "$(cat <<EOF
{"feature":"f","objective":"o","save_to_vault":false,
 "host":{"name":"Dev","role":"dev","workspace":"$tmp/local","branches":["feat/x"],"responsibility":"","kind":"single"},
 "attendees":[],"rules":""}
EOF
)" > "$CFG1"
run "1 local branch" bash "$PREPARE" --room "$ROOM1" --config-json "$CFG1"
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! has "$last_out" "worktree"; then ok=1; why="${why:+$why; }no worktree line"; fi
AFTER_LOCAL="$(snapshot "$tmp/local")"
if [ "$BEFORE_LOCAL" != "$AFTER_LOCAL" ]; then ok=1; why="${why:+$why; }checkout changed"; fi
WT1="$(awk -F'\t' '$1=="dev"{print $4; exit}' "$CHAT_ROOM_HOME/$ROOM1/worktrees.tsv")"
if [ -z "$WT1" ] || [ ! -d "$WT1" ]; then ok=1; why="${why:+$why; }missing worktree path"; fi
if [ -n "$WT1" ]; then
  if [ "$(git -C "$WT1" rev-parse --abbrev-ref HEAD)" != "HEAD" ]; then
    ok=1; why="${why:+$why; }worktree not detached"
  fi
fi
finish "1 local branch worktree; checkout unchanged" "$ok" "$why"

# 2. Remote-only branch.
ROOM2="remote-12010001"
make_state "$ROOM2"
CFG2="$tmp/cfg2.json"
json_for "$(cat <<EOF
{"feature":"f","objective":"o","save_to_vault":false,
 "host":{"name":"Dev","role":"dev","workspace":"$tmp/remote-only","branches":["feat/x"],"responsibility":"","kind":"single"},
 "attendees":[],"rules":""}
EOF
)" > "$CFG2"
run "2 remote-only" bash "$PREPARE" --room "$ROOM2" --config-json "$CFG2"
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
AFTER_REMOTE="$(snapshot "$tmp/remote-only")"
if [ "$BEFORE_REMOTE" != "$AFTER_REMOTE" ]; then ok=1; why="${why:+$why; }checkout changed"; fi
if ! awk -F'\t' '$1=="dev"{found=1} END{exit found?0:1}' "$CHAT_ROOM_HOME/$ROOM2/worktrees.tsv"; then
  ok=1; why="${why:+$why; }no tsv row"
fi
finish "2 remote-only branch worktree; checkout unchanged" "$ok" "$why"

# 3. Group mixed children.
ROOM3="group-12010002"
make_state "$ROOM3"
CFG3="$tmp/cfg3.json"
json_for "$(cat <<EOF
{"feature":"f","objective":"o","save_to_vault":false,
 "host":{"name":"Srv","role":"server","workspace":"$tmp/group","branches":["feat/x"],"responsibility":"","kind":"group"},
 "attendees":[],"rules":""}
EOF
)" > "$CFG3"
run "3 group mixed" bash "$PREPARE" --room "$ROOM3" --config-json "$CFG3"
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! has "$last_out" "FALLBACK without-feat: feat/x missing → main"; then
  ok=1; why="${why:+$why; }missing FALLBACK without-feat"
fi
if ! awk -F'\t' '$3=="with-feat" && $7=="no"{found=1} END{exit found?0:1}' "$CHAT_ROOM_HOME/$ROOM3/worktrees.tsv"; then
  ok=1; why="${why:+$why; }missing with-feat row (fallback=no)"
fi
if ! awk -F'\t' '$3=="without-feat" && $7=="yes"{found=1} END{exit found?0:1}' "$CHAT_ROOM_HOME/$ROOM3/worktrees.tsv"; then
  ok=1; why="${why:+$why; }missing without-feat fallback row"
fi
WT3F="$(awk -F'\t' '$3=="without-feat"{print $4; exit}' "$CHAT_ROOM_HOME/$ROOM3/worktrees.tsv")"
case "$WT3F" in
  */feat-x/without-feat) ;;
  *) ok=1; why="${why:+$why; }fallback worktree not under requested branch slug ($WT3F)" ;;
esac
if [ -n "$WT3F" ] && [ ! -d "$WT3F" ]; then ok=1; why="${why:+$why; }fallback worktree missing"; fi
AFTER_WITH="$(snapshot "$tmp/group/with-feat")"
AFTER_WITHOUT="$(snapshot "$tmp/group/without-feat")"
if [ "$BEFORE_WITH" != "$AFTER_WITH" ]; then ok=1; why="${why:+$why; }with-feat checkout changed"; fi
if [ "$BEFORE_WITHOUT" != "$AFTER_WITHOUT" ]; then ok=1; why="${why:+$why; }without-feat checkout changed"; fi
finish "3 group mixed children" "$ok" "$why"

# 4. Docs dir: no worktree.
ROOM4="docs-12010003"
make_state "$ROOM4"
CFG4="$tmp/cfg4.json"
json_for "$(cat <<EOF
{"feature":"f","objective":"o","save_to_vault":false,
 "host":{"name":"PM","role":"prd","workspace":"$tmp/docs","branches":[],"responsibility":"","kind":"docs"},
 "attendees":[],"rules":""}
EOF
)" > "$CFG4"
run "4 docs" bash "$PREPARE" --room "$ROOM4" --config-json "$CFG4"
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! has "$last_out" "docs workspace, no worktree"; then ok=1; why="${why:+$why; }missing docs OK"; fi
if [ -s "$CHAT_ROOM_HOME/$ROOM4/worktrees.tsv" ]; then
  ok=1; why="${why:+$why; }docs wrote worktree rows"
fi
finish "4 docs dir has no worktree" "$ok" "$why"

# 5. Same branch in two rooms simultaneously.
ROOM5A="twoa-12010004"
ROOM5B="twob-12010005"
make_state "$ROOM5A"
make_state "$ROOM5B"
CFG5="$tmp/cfg5.json"
json_for "$(cat <<EOF
{"feature":"f","objective":"o","save_to_vault":false,
 "host":{"name":"Dev","role":"dev","workspace":"$tmp/local","branches":["feat/x"],"responsibility":"","kind":"single"},
 "attendees":[],"rules":""}
EOF
)" > "$CFG5"
run "5a room A" bash "$PREPARE" --room "$ROOM5A" --config-json "$CFG5"
run "5b room B" bash "$PREPARE" --room "$ROOM5B" --config-json "$CFG5"
ok=0
why=""
WTA="$(awk -F'\t' '$1=="dev"{print $4; exit}' "$CHAT_ROOM_HOME/$ROOM5A/worktrees.tsv")"
WTB="$(awk -F'\t' '$1=="dev"{print $4; exit}' "$CHAT_ROOM_HOME/$ROOM5B/worktrees.tsv")"
if [ -z "$WTA" ] || [ -z "$WTB" ]; then ok=1; why="missing paths"; fi
if [ "$WTA" = "$WTB" ]; then ok=1; why="${why:+$why; }same path"; fi
if [ ! -d "$WTA" ] || [ ! -d "$WTB" ]; then ok=1; why="${why:+$why; }a worktree missing"; fi
AFTER_LOCAL2="$(snapshot "$tmp/local")"
if [ "$BEFORE_LOCAL" != "$AFTER_LOCAL2" ]; then ok=1; why="${why:+$why; }checkout changed"; fi
finish "5 same branch in two rooms" "$ok" "$why"

# 6. --dry-run prints WOULD and does not write.
ROOM6="dry-12010006"
make_state "$ROOM6"
run "6 dry-run" bash "$PREPARE" --room "$ROOM6" --config-json "$CFG1" --dry-run
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! has "$last_out" "WOULD"; then ok=1; why="${why:+$why; }no WOULD"; fi
if [ -s "$CHAT_ROOM_HOME/$ROOM6/worktrees.tsv" ]; then ok=1; why="${why:+$why; }wrote tsv"; fi
finish "6 dry-run prints WOULD" "$ok" "$why"

# 7. close_room.sh removes clean worktrees; state dir and transcript stay.
printf '%s\n' "host log line" > "$CHAT_ROOM_HOME/$ROOM1/host.log"
printf '%s\n' "supervise" > "$CHAT_ROOM_HOME/$ROOM1/supervise.log"
printf '%s\t%s\t%s\t%s\t%s\n' "${ROOM1}-dev" "dev" "@1" "@2" "" > "$CHAT_ROOM_HOME/$ROOM1/roster.tsv"
printf '%s\n' "peer" > "$CHAT_ROOM_HOME/$ROOM1/peer-${ROOM1}-dev.log"
run "7 close" bash "$CLOSE" --room "$ROOM1"
ok=0
why=""
if [ ! -d "$CHAT_ROOM_HOME/$ROOM1" ]; then ok=1; why="state dir removed"; fi
if [ ! -f "$CHAT_ROOM_HOME/$ROOM1/closed" ]; then ok=1; why="${why:+$why; }no closed file"; fi
if [ ! -f "$CHAT_ROOM_HOME/$ROOM1/host.log" ]; then ok=1; why="${why:+$why; }host.log gone"; fi
if [ ! -f "$CHAT_ROOM_HOME/$ROOM1/supervise.log" ]; then ok=1; why="${why:+$why; }supervise.log gone"; fi
if [ ! -f "$CHAT_ROOM_HOME/$ROOM1/roster.tsv" ]; then ok=1; why="${why:+$why; }roster.tsv gone"; fi
if [ ! -f "$CHAT_ROOM_HOME/$ROOM1/peer-${ROOM1}-dev.log" ]; then ok=1; why="${why:+$why; }peer log gone"; fi
if ! ls "$CHAT_ROOM_HOME/$ROOM1"/transcript-*.log >/dev/null 2>&1; then
  ok=1; why="${why:+$why; }no transcript archive"
fi
if ! has "$last_out" "TRANSCRIPT="; then ok=1; why="${why:+$why; }no TRANSCRIPT="; fi
if [ -n "${WT1:-}" ] && [ -e "$WT1" ]; then ok=1; why="${why:+$why; }worktree still exists $WT1"; fi
if git -C "$tmp/local" worktree list | grep -F -q "${WT1:-__none__}"; then
  ok=1; why="${why:+$why; }still listed in git worktree list"
fi
AFTER_CLOSE="$(snapshot "$tmp/local")"
if [ "$BEFORE_LOCAL" != "$AFTER_CLOSE" ]; then ok=1; why="${why:+$why; }checkout changed on close"; fi
finish "7 close removes worktrees; keeps state dir and transcript" "$ok" "$why"

# 8. Group child with none of the fallback branches is skipped.
ROOM8="none-12010008"
make_state "$ROOM8"
CFG8="$tmp/cfg8.json"
json_for "$(cat <<EOF
{"feature":"f","objective":"o","save_to_vault":false,
 "host":{"name":"Srv","role":"server","workspace":"$tmp/group-none","branches":["feat/x"],"responsibility":"","kind":"group"},
 "attendees":[],"rules":""}
EOF
)" > "$CFG8"
run "8 group none-of-branches" bash "$PREPARE" --room "$ROOM8" --config-json "$CFG8"
ok=0
why=""
if [ "$last_rc" -ne 0 ]; then ok=1; why="exit $last_rc"; fi
if ! has "$last_out" "SKIP  only-develop"; then ok=1; why="${why:+$why; }missing SKIP only-develop"; fi
if ! awk -F'\t' '$3=="with-feat"{found=1} END{exit found?0:1}' "$CHAT_ROOM_HOME/$ROOM8/worktrees.tsv"; then
  ok=1; why="${why:+$why; }missing with-feat row"
fi
if awk -F'\t' '$3=="only-develop"{found=1} END{exit found?0:1}' "$CHAT_ROOM_HOME/$ROOM8/worktrees.tsv"; then
  ok=1; why="${why:+$why; }unexpected only-develop row"
fi
AFTER_NONE_WITH="$(snapshot "$tmp/group-none/with-feat")"
AFTER_NONE_DEV="$(snapshot "$tmp/group-none/only-develop")"
if [ "$BEFORE_NONE_WITH" != "$AFTER_NONE_WITH" ]; then ok=1; why="${why:+$why; }with-feat checkout changed"; fi
if [ "$BEFORE_NONE_DEV" != "$AFTER_NONE_DEV" ]; then ok=1; why="${why:+$why; }only-develop checkout changed"; fi
finish "8 group child with no resolvable branch is skipped" "$ok" "$why"

echo "-----"
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
