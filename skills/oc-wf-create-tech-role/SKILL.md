---
name: oc-wf-create-tech-role
description: Create a new OpenClaw "tech" role (a tech-lead agent that drives a remote Claude Code over SSH + tmux + an a2a room) by duplicating an existing one such as techX. Use when the user asks to add, duplicate, clone or set up a new tech role / techX-style role in OpenClaw, or to point such a role at a new remote machine or checkout.
---

# New OpenClaw tech role

A tech role is three things that must agree: an agent entry in
`~/.openclaw/openclaw.json`, a workspace of runbooks under
`~/.openclaw/workspaces/<Role>/`, and that workspace's `observer.conf`, which
tells the shared `claude-observer` scripts where the remote is. This skill
duplicates an existing role and adapts it. techMacTech (2026-10-06, duplicated
from techX onto a MacBook) is the worked example; most of the warnings below
come from that run.

Never edit the source role, and never put role-specific values into
`~/.openclaw/skills/claude-observer/scripts/` — those scripts serve every role.
Anything that differs per role goes in that role's `observer.conf`.

## 1. Collect the inputs

Work out what you can from the machine, then ask the user for the rest in one
batch. Do not invent any of these.

| Input | Notes |
|---|---|
| Role name | e.g. `techMacTech`. Must not differ from an existing role only by letter case. |
| Source role | Usually `techX`. Use `techPM` only for a multi-peer room role. |
| SSH target | A `user@host` or a `~/.ssh/config` alias. Key auth must already work (`ssh -o BatchMode=yes <host> true`). |
| Remote project path | The directory the remote Claude is launched in, which is not always the repo root. Claude Code loads `.claude/skills` and settings from its launch directory, so look for subfolders with their own `.claude/` (`find <repo> -maxdepth 2 -path '*/.claude/skills'`) and ask which one the user means. techYuanZhuoPai was first set to the repo root; the user wanted `Host/`, the folder holding the project's skill set. |
| Remote session / peer name | One value, used as both the remote tmux session name and the remote's a2a identity prefix. See the rules below. |
| Telegram bot for the role | A new BotFather bot (token + username), or none. |
| Telegram bot for the remote Claude | Usually none. If wanted, it needs its own state dir. |
| GitHub account on the remote | The runbook switches to it with `gh auth switch`. |

Rules for the remote session / peer name:

- It must not equal, or be a prefix of, any existing tmux session on the remote.
- It must not equal the role name in any letter case. The scripts lowercase it
  and match room messages case-insensitively, so `techMacTech` as a peer name
  collides with the role's own identity `techmactech-<RID>`: the join check
  would pass on the role's own message.
- Shorter is better: it eats into the maximum job-ID (RID) length (step 2).

## 2. Preflight the remote

```bash
~/.claude/skills/oc-wf-create-tech-role/scripts/remote_preflight.sh <ssh-host> '<remote-project-path>'
```

Read-only. Act on what it reports:

- **`FAIL tmux/git not on the non-interactive SSH PATH`** — the scripts run
  `ssh <host> 'tmux …'`, which does not read interactive shell startup files.
  On macOS, append to the remote `~/.zshenv` (back it up, and get the user's
  agreement first — it is their machine):
  `export PATH="$PATH:/opt/homebrew/bin:$HOME/.local/bin"`
- **`non-GNU userland`** (macOS) — set `OBSERVER_RIG_HOME` and
  `OBSERVER_RIG_A2A_DATA_DIR` in step 4, and add the platform note in step 5.
- **Max job-ID length** — the printed number minus the peer-name length is the
  remote-side cap. The local cap is `103 − 46 − len(role) − 6`. The smaller of
  the two is the role's RID limit; if it is not the 40 the source runbook
  states, the runbook must be corrected in step 5.
- **Existing tmux sessions / telegram dirs** — pick names that collide with none.
- **`ralph2ralph` missing, or no `real-a2a` allow-list entry** — the remote
  cannot join a room unattended; fix on the remote before going further.

Also tell the user if the project path is a checkout they work in themselves:
the role will switch branches there.

## 3. Duplicate the workspace

```bash
~/.claude/skills/oc-wf-create-tech-role/scripts/duplicate_role.py --source techX --new <Role> --dry-run
```

Show the user the dry-run output and get a yes before the real run, which
creates `~/.openclaw/workspaces/<Role>/`:

```bash
~/.claude/skills/oc-wf-create-tech-role/scripts/duplicate_role.py --source techX --new <Role>
```

It copies only the runbooks (`AGENTS.md`, `IDENTITY.md`, `SOUL.md`, `USER.md`,
`ROLE.md`, `MONITORING.md`, `TASK_SUBMISSION_TEMPLATE.md`, `mempalace.yaml`),
creates empty `memory/ runs/ skills/ a2a/ .learnings/`, and rewrites the role
name in its three case forms. Run history, memories, dreams and `.bak` files
are deliberately not copied. Then write a fresh one-line `MEMORY.md` saying
when the role was created and from what.

## 4. Write observer.conf

Create `~/.openclaw/workspaces/<Role>/observer.conf` (mode 600), strictly
`KEY="value"` lines — it is both sourced as shell and parsed line-wise.
If the session's cursor-agent gate blocks writing it, route the write through
`~/.claude/hooks/bin/cursor-run` rather than working around the gate.

```
OBSERVER_PEER_PREFIX="<session/peer name>"
OBSERVER_RIG_HOST="<ssh target>"
OBSERVER_GIT_CWD="~/path/to/project"
OBSERVER_ESCALATE_TELEGRAM_TARGET="<user's telegram id, copy from source role>"
OBSERVER_ALERT_SESSION_KEY="agent:main:main"
TELEGRAM_STATE_DIR="$HOME/.claude/channels/telegram-<unique>"
```

Add these when they apply:

- `OBSERVER_RIG_HOME="/Users/<user>"` — required when the SSH target is an
  alias with no `user@`, or the remote home is not `/home/<user>`.
- `OBSERVER_RIG_A2A_DATA_DIR="~/Library/Application Support/com.a2a.real-a2a"`
  — required for a macOS remote (default is the Linux `~/.local/share/real-a2a`).

`TELEGRAM_STATE_DIR` must be unique per role and must not be a directory the
remote already uses; keep `$HOME` literal. Keep it even when the remote Claude
has no Telegram bot — it stops that shell falling back to someone else's dir.

Then check it:

```bash
S=~/.openclaw/skills/claude-observer/scripts
$S/rig-target.sh lint-registry
$S/rig-target.sh ensure-session --session <name> --workspace ~/.openclaw/workspaces/<Role>
$S/rig-target.sh verify         --session <name> --workspace ~/.openclaw/workspaces/<Role>
```

`ensure-session` creates the remote tmux session; both must print `TARGET_OK`.

**Changing `OBSERVER_GIT_CWD` later** takes three things, not one. First,
restart the remote Claude in the new directory (exit it, `cd`, then the full
Step 5 launch). `tmux-send-keys.sh` refuses to type into the session once the
config and the pane disagree, so do this over SSH with `-t "=<session>:"`.
Second, update the session's ownership stamp, which still holds the old path;
`ensure-session` refuses a stale stamp by design, so set it by hand:
`tmux set-option -t "=<session>:" @openclaw_cwd <new absolute path>`. Third,
re-run `verify` until it prints `TARGET_OK`, then commit `observer.conf`.
Skip the stamp and the watchdog reports a critical `wrong-target` every run.

## 5. Adapt the runbooks

The copied docs use `$RIG` / `$SESSION` / `$GIT_CWD` placeholders, so only a
few literal values need changing. Find them with:

```bash
cd ~/.openclaw/workspaces/<Role>
grep -nE '192\.168|pazzy-instance|feilong@|/home/feilong\b|`pazzy`|ssh-remote|--channels|RIDs? ≤' *.md
```

- The three value tables (ROLE.md intro note, AGENTS.md "Remote Development
  Server", MONITORING.md near the top) and USER.md's SSH line.
- `ssh-remote` → `ssh` when the remote is not the rig at 192.168.0.101 (the
  wrapper only exists to wake that box; for other hosts it is a pass-through).
- ROLE.md Step 5 launch command: keep `claude --permission-mode manual`; drop
  `--channels plugin:telegram…` in all three places if the remote has no bot.
- The RID length limit in MONITORING.md and the RID-minting step (T1) in
  ROLE.md, if step 2 gave a limit other than 40.
- For a non-Linux remote, add a platform note at the top of AGENTS.md's
  "Environment Notes": no `timeout`/`systemctl`/`stat -c`/`date -d`/`pgrep -a`
  on the remote, where tools live, the remote home, the real-a2a data dir, and
  that `gh`/`claude` credentials live in the Keychain (a bare `ssh` session
  reports them as logged out; check from inside tmux).
- If the remote is the user's own daily machine, say so in that note: never
  touch other tmux sessions, check `git status` before switching branches.

Use the Edit tool's exact-match replacements (it refuses a match that is not
unique), never `sed`; these files are 70 KB+ and a loose `sed` will rewrite
postmortem narratives.

## 6. Register the agent

```bash
cd ~/.openclaw && cp -p openclaw.json openclaw.json.bak-before-<role>-$(date +%Y%m%d)
openclaw agents add <Role> --workspace ~/.openclaw/workspaces/<Role> \
  --agent-dir ~/.openclaw/agents/<Role>/agent --non-interactive --json
```

The agent id is the lowercased name. Then change `openclaw.json` with
`openclaw config patch --stdin` (pipe a JSON5 patch in; validated; `--dry-run`
first, `--replace-path` for arrays, as oc-wf-replace-model does), never by
hand or `sed`, so the new entry matches the source role's:

- `agents.entries.<id>`: copy `heartbeat` and `models` from the source; remove
  the `model` key the CLI added (roles follow the fleet default); set
  `groupChat.mentionPatterns` to `["@?<bot_username_lowercase>", "\\b<id>\\b"]`.
  **Without `heartbeat` the role is never wakeable** and jobs stall silently.
- `agents.entries.main.subagents.allowAgents`: add the role if the source is in it.
- `channels.telegram.accounts.<id>`: copy the source account's shape, set
  `"tokenFile": "/home/<user>/.openclaw/credentials/telegram/<id>.token"`
  (absolute path, regular file, mode 0600, untracked — never a literal
  `botToken`; openclaw.json is tracked in git and a pre-commit secret scan
  blocks literals), and set `execApprovals.agentFilter` to `["<Role>"]`. With
  no token yet, add it with `"enabled": false` and no token file. Never write
  the token into AGENTS.md / TOOLS.md either; docs read it with
  `$(cat ~/.openclaw/credentials/telegram/<id>.token)`.
- `bindings`: a `route` entry mapping telegram account `<id>` to the agent.

Verify a token before storing it:
`curl -s https://api.telegram.org/bot<TOKEN>/getMe`. Ask the user to put a
token in a file rather than paste it into chat; if it was pasted, say it is now
in the session transcript and offer to swap it after a BotFather `/revoke`.

Finally add the role to both maps (`WING` and `AGENT`) in
`~/.openclaw/workspace/scripts/auto-mine-all-workspaces.sh`, or its memory is
never mined.

## 7. Verify

```bash
openclaw config validate
openclaw agents list | grep -iA8 '<id>'
openclaw channels status --probe | grep -i '<id>'
openclaw agent --agent <id> -m "Liveness check. Reply with your role name, then the exact ssh command and remote project path from your own observer.conf. Run nothing remotely."
```

Diff `openclaw.json` against the backup as parsed JSON and confirm every added
line belongs to the new role. Config changes hot-reload, including starting the
bot's poller — but **a new role's heartbeat wake-up needs a gateway restart**.
Restarting interrupts every role and has taken about 5.5 minutes (the old
process hangs until systemd's stop timeout), so ask the user when to do it.

The user then pairs their DM (they send the bot a message and paste the code;
approve with `openclaw pairing approve telegram <CODE> --account <id> --notify`
after checking the sender id is theirs) and adds the bot to the group.

## 8. First real job

Config that validates is not a working role. Ask the user for one small job
that needs delegation, with a job ID inside the RID limit, and watch for the
failures seen on the first techMacTech run:

- **Slash commands typed into a bare shell** — the role sent `/clear` and the
  join command before Claude was running.
- **Bare `claude` launch** — the remote came up in auto mode: no permission
  prompts for the role to answer, and outside writes (`gh` replies) denied by
  the auto-mode classifier. Seen again on techYuanZhuoPai's first job
  (2026-10-19): the role typed plain `claude` twice, so it is not a one-off.
- **Folder-trust dialog** — Claude Code has never opened a new project
  directory, so the first launch stops on "Is this a project you trust?",
  which also lists the `real-a2a` pre-approvals. On techYuanZhuoPai the role
  answered `2` after the dialog had already exited, so the keystroke landed in
  the shell. Avoid this by having the user launch `claude` once in that
  directory on the remote and accept trust during setup (step 2).
- **No per-job poll** — `openclaw cron list` should show `<id>-poll-<RID>`;
  without it nothing reads the pane or answers prompts.
- **Truncated task brief** — on a macOS remote, tmux pastes over about 1 KB
  lose data (651 bytes arrived intact, 1,302 and 2,466 did not). Long briefs
  should go through the a2a room.
- **Report format** — the closing message must be the single-line
  `A2A_MSG … KIND:final_report`; a prose `REPORT` is not accepted.

Evidence lives in `~/.openclaw/logs/tmux-send-keys.log`,
`runs/<RID>/a2a/daemon.log`, and
`rig-target.sh capture --session <name> --workspace … -S -60`.

## 9. Commit, report and record

`~/.openclaw` is a git repo, and `liveness-watchdog.sh` (Check 5) raises a
critical `config-drift` alert on every run for any `observer.conf` that
`git status` reports as untracked or modified. Commit the new role in the same
session, after asking the user. Stage files by name, never `git add -A`:

```bash
cd ~/.openclaw && W=workspaces/<Role>
git add -- $W/{AGENTS,IDENTITY,MEMORY,MONITORING,ROLE,SOUL,TASK_SUBMISSION_TEMPLATE,USER}.md \
  $W/observer.conf workspace/scripts/auto-mine-all-workspaces.sh
git diff --cached --name-status   # nothing outside the role
git commit -m "Add <Role> role (<host>, <project>)"
git status --porcelain -- $W/observer.conf   # must print nothing
```

Do not commit `openclaw.json` along with it: it holds every bot token, and its
working-tree diff usually carries unrelated changes. Leave out `DREAMS.md` and
`memory/dreaming/` too; no other role commits them. Do not push unless asked.

Then tell the user what exists, what was verified and how, what was changed on the
remote machine (with backup paths), and what is still unproven. Save a project
memory with the role's host, session name, RID limit and open items.

## If a shared script fails on the new remote

Do not patch around it in the role's docs. Find the assumption (Linux paths,
GNU-only flags, the remote login shell not being bash), get the user's go-ahead
because the scripts are live for every role, back the file up as
`<name>.bak-before-<change>-<date>`, make the behaviour configurable through an
`OBSERVER_*` key whose default keeps today's behaviour, then run the suites in
`~/.openclaw/skills/claude-observer/tests/` and re-verify one existing role
with `rig-target.sh verify` before and after.
