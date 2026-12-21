#!/usr/bin/env bash
# Read-only check of a remote machine before it becomes a tech role's rig.
# Reports what plain `ssh <host> '<cmd>'` can see, which is what every
# claude-observer script gets — not what an interactive login shell sees.
#
# Usage: remote_preflight.sh <ssh-host> <remote-project-path>
set -u
HOST="${1:?usage: remote_preflight.sh <ssh-host> <remote-project-path>}"
CWD="${2:?usage: remote_preflight.sh <ssh-host> <remote-project-path>}"

if ! ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" true 2>/dev/null; then
    echo "FAIL  cannot ssh to $HOST with key auth (BatchMode)"; exit 1
fi
echo "OK    ssh $HOST"

ssh -o BatchMode=yes "$HOST" "REMOTE_CWD='$CWD' bash -s" <<'REMOTE'
os=$(uname -s); echo "INFO  os=$os arch=$(uname -m) login_shell=$SHELL home=$HOME bash=${BASH_VERSION}"
# tmux and git are run directly over ssh by the observer scripts, so they
# must resolve here. claude/real-a2a/gh run inside the tmux session's
# interactive shell, so a miss is only a warning (check them in the session).
for t in tmux git; do
    if p=$(command -v "$t" 2>/dev/null); then echo "OK    $t -> $p"
    else echo "FAIL  $t is not on the non-interactive SSH PATH (scripts will get 'command not found')"; fi
done
for t in claude real-a2a gh; do
    if p=$(command -v "$t" 2>/dev/null); then echo "OK    $t -> $p"
    else echo "WARN  $t is not on the non-interactive SSH PATH (fine if the interactive shell has it)"; fi
done
if realpath -m / >/dev/null 2>&1; then echo "INFO  GNU userland (realpath -m works)"
else echo "INFO  non-GNU userland: no realpath -m / timeout / stat -c / date -d"; fi

case "$REMOTE_CWD" in "~/"*) cwd="$HOME/${REMOTE_CWD#\~/}";; *) cwd="$REMOTE_CWD";; esac
if [ -d "$cwd/.git" ] || git -C "$cwd" rev-parse --git-dir >/dev/null 2>&1; then
    echo "OK    project $cwd (branch $(git -C "$cwd" rev-parse --abbrev-ref HEAD), $(git -C "$cwd" status --short | wc -l | tr -d ' ') uncommitted)"
elif [ -d "$cwd" ]; then echo "WARN  $cwd exists but is not a git repo (multi-project holder?)"
else echo "FAIL  project path not found: $cwd"; fi

mac="$HOME/Library/Application Support/com.a2a.real-a2a"; lin="$HOME/.local/share/real-a2a"
if [ "$os" = Darwin ]; then dir="$mac"; limit=103; else dir="$lin"; limit=103; fi
echo "INFO  real-a2a data dir: $dir"
echo "INFO  max job-ID length = $limit - ${#dir} - len('/daemon-') - len(peer name) - 1 - len('.sock')  => $((limit - ${#dir} - 8 - 1 - 5)) minus the peer-name length"

if command -v tmux >/dev/null 2>&1; then
    echo "INFO  existing tmux sessions (the new session name must not equal or prefix any): $(tmux ls 2>/dev/null | cut -d: -f1 | tr '\n' ' ')"
fi
echo "INFO  telegram channel dirs in use: $(ls "$HOME/.claude/channels" 2>/dev/null | tr '\n' ' ')"
plug="$HOME/.claude/plugins/installed_plugins.json"
if [ -f "$plug" ] && grep -q 'ralph2ralph' "$plug"; then echo "OK    ralph2ralph plugin installed"
else echo "FAIL  ralph2ralph plugin not found in $plug"; fi
sl="$cwd/.claude/settings.local.json"
if [ -f "$sl" ] && grep -q 'real-a2a' "$sl"; then echo "OK    real-a2a is allow-listed in the project's settings.local.json"
else echo "WARN  no real-a2a permission allow-list entry in $sl"; fi
hook=$(ls "$HOME"/.claude/plugins/cache/reala2a/ralph2ralph/*/scripts/continue-chatting.sh 2>/dev/null | head -1)
[ -n "$hook" ] && echo "INFO  ralph2ralph Stop hook to review (stock version blocks idle while ANY daemon-*.sock exists): $hook"
REMOTE
