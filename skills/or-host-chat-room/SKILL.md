---
name: or-host-chat-room
description: "Open, start, or host a chat room or meeting from a meeting configuration note, invite peers with real-a2a, run a sprint grooming meeting or multi-repo discussion, check on / speak into / close a room, or join a room by ticket. Use when asked to 开个房间, 开会, 拉人进房间, host a meeting from SharedPlan/MeetingConfiguration, fan out peer Claudes per role with git worktrees, supervise and auto-approve permission prompts, save minutes to the vault, or close an already-open room."
compatibility: "macOS/Linux. Requires tmux and real-a2a (~/.local/bin/real-a2a, from the ralph2ralph plugin). Each peer window runs the `claude` CLI, so it must be on PATH. Python 3 stdlib only (python3 -I)."
---

# Host a chat room from a meeting configuration

You are the **orchestrator**, not a meeting role. You read a meeting configuration
from the Obsidian vault, open a real-a2a room, start one peer Claude per role
(host and every attendee), keep their checkouts untouched via detached worktrees,
auto-approve permission prompts, and (only when asked) write minutes back to the
vault.

State lives under `/tmp/chat-room/<room>/` (override with `CHAT_ROOM_HOME`; literal
`/tmp`, not `$TMPDIR`) while the meeting runs. At close, a room started from a
configuration note also writes the transcript next to that note (`VAULT_LOG=`).
An ad-hoc room leaves the transcript in `/tmp/chat-room/` only.
Scripts: `~/.claude/skills/or-host-chat-room/scripts/`.

## Naming

`<room>` = `<config-slug>-<MMDDHHMM>`, at most 24 characters, `[a-z0-9-]`.
`open_room.sh` refuses an existing state directory.

| Thing | Pattern | Example |
|---|---|---|
| State dir | `/tmp/chat-room/<room>/` | `/tmp/chat-room/grooming-12141530/` |
| tmux session | `cr-<room>` | `cr-grooming-12141530` |
| tmux window per role | `<role>` (slug of the role name, ≤12 chars) | `server` |
| daemon window | `<role>-d` | `server-d` |
| real-a2a identity | `<room>-<role>`; moderator `<room>-mod` | `grooming-12141530-server` |
| Worktree | `/tmp/chat-room/worktrees/<room>/<role>/<branch-slug>[/<child-repo>]` | `…/grooming-12141530/server/branch1/<repo>` |
| Claude session label | `<role>@<room>` (`claude --name`) | `server@grooming-12141530` |

Identities stay short because the daemon socket path has a 104-byte AF_UNIX limit.

## Saving configurations

A room started from a configuration note keeps that note (`source`). `save-config`
appends the room to `rooms:` when the note is under
`SharedPlan/MeetingConfiguration/<feature-slug>/<meeting-slug>.md`.

An ad-hoc room does **not** auto-save a configuration note. `save-config` is
optional: run it only when the user explicitly asks to save the ad-hoc setup as
a reusable note. Then it writes under
`SharedPlan/MeetingConfiguration/<feature-slug>/<meeting-slug>.md`.

- `feature-slug` — slug of explicit `--feature` if given; otherwise the first
  clause of the JSON `feature`, else of `objective` (stop at `:`, `(`, `,`, `.`
  or ` — `, then ≤60 characters at a word boundary).
- `meeting-slug` — slug of `--meeting` if given, else the template kind
  (`sprint-grooming` for `Template --- Sprint Grooming Meeting.md`). Ad-hoc
  rooms use `pr-review` if the objective mentions a PR / pull request review,
  `prd-review` for a PRD review, otherwise `discussion`. A leading
  `YYYY-MM-DD-` is stripped; names never start with a date.

Template and Example files at the top of MeetingConfiguration/ stay put.

Frontmatter:

```
---
type: meeting-configuration
feature: <feature-slug>
meeting: <meeting-slug>
template: "Template --- Sprint Grooming Meeting.md"   # or "adhoc"
status: active
created: <YYYY-MM-DD>
rooms: [<room>, ...]
tags: [meeting-configuration, <meeting-slug>]
---
```

Reuse: if that path already exists and the participants (name, workspace,
branches, kind) and rules match, append the room to `rooms:` (`reused`). A
different config writes `<meeting-slug>-2.md` (then `-3`, …). `--force`
overwrites the base file. A run that started from a note already has its
note; if that note is outside the pattern, it is left in place (`source`).
A source path is used only when it is an existing file in the current vault;
otherwise save-config writes a new note as usual. A Template is never left in
place as `source`.

At close, a note-started room always writes the transcript next to the
configuration note (`<dir of note>/logs/<room>.md`, `VAULT_LOG=`). That write
does not depend on the Save Minutes to Vault toggle, and the log is not added
to INDEX.md. An ad-hoc room keeps the transcript in `/tmp/chat-room/` only.
Minutes (`record`) are a separate vault write; see Save Minutes to Vault.

## Worktree rules

- The real checkout is never switched, fetched-into-the-working-tree, or written to.
- For each (role, branch): `git fetch origin <branch>` (tolerate no remote) then
  `git worktree add --detach <wt> <ref>`. `<ref>` is the local branch if it exists,
  otherwise `origin/<branch>`.
- Reuse an existing worktree at the same path.
- **Group workspace** (dir that is not a git repo but has child git repos): one
  worktree per child under `<branch-slug>/<child>`. If the child lacks the
  requested branch, fall back to its default (`origin/HEAD`'s target, then
  `main`, then `master`, each local or `origin/<name>`) and print
  `FALLBACK <child>: <branch> missing → <default>`. Skip only when no branch
  resolves at all. A single repo with a missing branch stays an error.
- **Docs workspace** (not git, no git children): no worktree; the peer reads the
  workspace directly.
- `worktrees.tsv` columns: role, branch, child, path, ref, sha, fallback (`yes`/`no`).
- `--dry-run` prints `WOULD` lines and writes nothing.

## Auto-approve policy

Always approve permission prompts, folder-trust dialogs and plan-mode dialogs.
Log every approval to `supervise.log`. There is no denylist.

## Save Minutes to Vault

Section 1 bullet `Save Minutes to Vault`: `yes` / `true` / `on` → `save_to_vault=true`.
Missing or anything else → false. Ad-hoc mode is always false. An ad-hoc room saved as a
note still has `Save Minutes to Vault: no`; minutes are only written when a run starts
from a note that says yes. The toggle does **not** control the transcript log next to
the configuration note — close always writes that for a note-started room. The `/tmp`
transcript is always kept. When true at the end of the meeting, also record minutes
in the vault and index them (step 7). When false, skip `record` / INDEX.md; still
report `TRANSCRIPT=` and (for a note-started room) `VAULT_LOG=`.

## Procedure

### 1. Configuration

If the user pointed at a configuration note, resolve it with `tl-resolve-obsidian-doc`
(`refresh`, then `resolve`) and continue at step 2 with `parse`.

If there is no configuration, do **not** force drafting a note. Collect the roles
from the request (ask once if a role's workspace is missing). Choose the room
name first, the same way as step 2 (`ROOM=<slug>-$(date +%m%d%H%M)`), then:

```bash
python3 -I ~/.claude/skills/or-host-chat-room/scripts/meeting_config.py adhoc \
  --topic '<text>' \
  [--feature '<feature>'] \
  --host 'Name=<workspace>[@b1,b2]' \
  [--attendee 'Name=<workspace>[@b1,b2]']... \
  [--rules '<text>'] \
  --out "/tmp/chat-room/<room>.config.json"
```

Pass a short `--feature` (prefer an existing `SharedPlan/DevelopmentPlan/<feature>`
folder name when the room is about that feature).

`adhoc` writes the same JSON schema as `parse`, with `save_to_vault=false` and
`source=null`. Default rules are the Example's six. Branches default to `[main]`
for git workspaces and `[]` for docs.

Continue at step 2 with that JSON. Do **not** run `save-config` for an ad-hoc
room unless the user explicitly asks to save the setup as a reusable note.

`render` is for drafting a brand-new note from the template, not the ad-hoc save path:

```bash
python3 -I ~/.claude/skills/or-host-chat-room/scripts/meeting_config.py templates
python3 -I ~/.claude/skills/or-host-chat-room/scripts/meeting_config.py render \
  --template 'Sprint Grooming Meeting' --feature '<feature>' \
  [--meeting '<meeting>'] --name '<Title>' \
  --set key=value [--set key=value]... [--force] [--dry-run]
```

### 2. Plan

Room name: slug of the feature (≤15) + `-` + `date +%m%d%H%M`, then truncate to 24
characters, `[a-z0-9-]` only.

```bash
ROOM=<slug>-$(date +%m%d%H%M)
```

If step 1 already wrote JSON via `adhoc --out`, skip `parse`. Otherwise:

```bash
python3 -I ~/.claude/skills/or-host-chat-room/scripts/meeting_config.py parse '<config-path>' \
  --out "/tmp/chat-room/<room>.config.json"
```

After `parse` (a room started from a note) and the room name is chosen, run
`save-config` so the note's `rooms:` list includes this room (interactive and
unattended alike).

After `adhoc --out`, skip `save-config` unless the user explicitly asks to save
the ad-hoc setup as a reusable note.

```bash
python3 -I ~/.claude/skills/or-host-chat-room/scripts/meeting_config.py save-config \
  --config-json "/tmp/chat-room/<room>.config.json" \
  --room '<room>' \
  [--feature '<feature>'] [--meeting '<meeting>']
```

It prints one JSON object:
`{"status": "wrote|reused|source", "path": "<vault-relative>", "index_needed": true|false}`
plus `"dry_run": true` when `--dry-run`. `index_needed` is true only for `wrote`
(including a dry run that would write).

If `index_needed`:

```bash
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py plan-add \
  '<path>' --title '<feature> — <meeting>' --description '<objective, one line>'
```

Then give the `file-writer` agent the exact edits it returns. The INDEX.md
section is `### MeetingConfiguration/<feature-slug>` under `## SharedPlan`, in
the same style as `### DevelopmentPlan/<feature>`.

Show a table: role, workspace, branches → worktree paths, identity, save-to-vault.
Confirm once. `--out` writes the JSON (the rest of the scripts take `--config-json`).
Do not redirect with `>`.

### 3. Open

We open it:

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/open_room.sh \
  --room '<room>' --topic '<objective or feature>'
```

Someone handed us a ticket:

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/join_room.sh \
  --room '<room>' --topic '<objective or feature>' --ticket '<ticket>' \
  [--inviter '<id>' --inviter-role '<text>']
```

Keep `ROOM` and `TICKET`. In a joined room, fan-out uses **our** ticket
(`$STATE/ticket`), never the inviter's. If `ROOM_REACHED=no`, do not fan out.

### 4. Worktrees

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/prepare_worktrees.sh \
  --room '<room>' --config-json '<json-path>' [--dry-run]
```

Stop if any **code** role (single/group) has no worktree. Docs roles are expected
to have none.

### 5. Peers

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/fan_out.sh \
  --room '<room>' --config-json '<json-path>' [--dry-run]
```

`fan_out.sh` starts the watchers. To restart them:

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/start_watchers.sh --room '<room>'
```

Host and attendees all become peers. Peer cwd = the role's real workspace.
`--add-dir` each worktree and the state dir. Launch line:

`claude --name '<role>@<room>' --permission-mode default --add-dir … --allowedTools 'Bash(real-a2a *)'`

Each daemon is started **host-side** before Claude (`pgrep` guard, wait for ready).
`roster.tsv`: identity, role, window_id, daemon_window_id, worktrees (`;`-joined).

### 6. Run the meeting

Read logs via `room_status.sh` (it prints them). Do not `cat` or `tail` the log files.

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/room_status.sh --room '<room>' --tail 40
bash ~/.claude/skills/or-host-chat-room/scripts/room_status.sh --room '<room>' \
  --wait-new 1 --timeout 120 [--from-line <L>]
```

Pass the user's messages into the room with:

```bash
real-a2a send --identity '<room>-mod' '<text>'
```

Room messages from the moderator and from roster peers nudge targets via the
nudge watcher: `@identity` reaches that peer; an attendee line also nudges the
host-role peer; no mention reaches every other roster peer. The speaker is
never nudged for its own line. Report stalled peers (`STALLED` in
`supervise.log`) and approvals. When `supervise.sh` logs `STALLED` for a peer,
it sends that peer one re-nudge (the same text format as `nudge_watch.sh`,
naming its `peer-<id>.log`) and logs `RENUDGE`. At most one re-nudge per stall;
the stall state resets when the pane changes.

Do not gate on the roster. `JOINED` in `room_status.sh` means the identity has
spoken in `host.log`.

### 7. End

The meeting host (the Host role, not you) posts a `SUMMARY` message with headings
Agenda / Discussion / Decisions / Action Items / Conclusion. `<host-id>` is the
host-role identity in `$STATE/host-role-identity`.

1. Ask the host to summarise:

```bash
real-a2a send --identity '<room>-mod' '@<host-id> please post the SUMMARY now'
```

2. Wait for that SUMMARY:

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/room_status.sh --room '<room>' \
  --wait-summary [--timeout 600] [--from-line <L>]
```

`--wait-summary` prints `SUMMARY_LINE=<n>` and exits 0 when a `SUMMARY` from
`<host-id>` appears in `host.log`. Default timeout 600s (max 1800). Exit 3 on
timeout.

3. On exit 3, send one more reminder (the same `real-a2a send` as step 1) and
   `--wait-summary` again.
4. On a second exit 3, close the room, report "no summary", and skip the vault
   even if the toggle is yes.
5. On success, close, then (when the toggle is yes) run `record --from-transcript`,
   then `plan-add`, then the file-writer agent.

Close:

```bash
bash ~/.claude/skills/or-host-chat-room/scripts/close_room.sh --room '<room>' \
  [--close-windows] [--keep-worktrees] [--no-vault-log]
```

Close writes `closed`, sends SIGINT to daemons we started, removes clean
worktrees (`git worktree remove`; dirty ones are kept and reported), and
`git worktree prune` on each source repo. `--keep-worktrees` skips removal.
The state dir stays (transcript, `supervise.log`, `roster.tsv`, peer logs).
It prints `TRANSCRIPT=<path>` at the end.

For a note-started room it also writes the transcript next to the configuration
note (`<dir of note>/logs/<room>.md`) and prints `VAULT_LOG=<vault-relative>`.
That log is not added to INDEX.md. For an ad-hoc room it prints
`VAULT_LOG=none (ad-hoc room; transcript stays in /tmp)`. `--no-vault-log`
skips the vault log write. A save-log failure prints a warning and does not
stop the close.

If `save_to_vault` is yes (never for ad-hoc) and a SUMMARY was found:

```bash
python3 -I ~/.claude/skills/or-host-chat-room/scripts/meeting_config.py record \
  --config '<config-path>' --room '<room>' --from-transcript '<TRANSCRIPT>'
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py plan-add \
  '<vault-relative-path>'
```

Then the `file-writer` agent updates `INDEX.md` from that plan.
`record` writes
`SharedPlan/MeetingRecord/<feature-slug>/<meeting-slug>-<room>.md`
with frontmatter `type: meeting-record`, `feature`, `meeting`, `room`,
`config: "<vault-relative config path>"`, `created`,
`tags: [meeting-record, <meeting-slug>]`
(the configuration with sections 3–7 replaced, plus a `## Transcript` section
linking the `/tmp` log). It refuses overwrite without `--force` and prints the
vault-relative path. `--from-transcript` extracts the last `SUMMARY` (multi-line
or `|`-separated) and sets the Transcript link. `--minutes -` remains for
compatibility; do not use it from this skill (stdin is blocked).

If `save_to_vault` is no, the run was ad-hoc, or there was no summary: skip
`record` and INDEX.md. Still report `TRANSCRIPT=` (and `VAULT_LOG=` from close).

**Close on every exit path.** An open room leaves daemon sockets that make the
ralph2ralph Stop hook refuse to stop any session on the machine.

### 8. Check or close an already-open room

```bash
ls "${CHAT_ROOM_HOME:-/tmp/chat-room}/"
bash ~/.claude/skills/or-host-chat-room/scripts/room_status.sh --room '<room>'
bash ~/.claude/skills/or-host-chat-room/scripts/close_room.sh --room '<room>'
```

## Troubleshooting

**Sessions everywhere refuse to stop.** The Stop hook only looks for socket
*files*, so a daemon killed without cleanup leaves a stale `daemon-<id>.sock`
that wedges every session. `close_room.sh` ends with a sweep listing each socket
as `live` or `ORPHAN`. To check without closing:

```bash
ls ~/Library/Application\ Support/com.a2a.real-a2a/    # Linux: ~/.local/share/real-a2a/
real-a2a list
```

**Socket path too long.** macOS caps AF_UNIX paths at 104 bytes. Keep `<room>`
and `<role>` to the table above. A longer identity makes the daemon die silently
right after printing the ticket.

**SIGINT, not SIGTERM.** real-a2a only removes its socket on SIGINT.
`close_room.sh` uses `pkill -INT`. Never `kill` / `pkill` without `-INT`.

**`--permission-mode default`.** Global settings use `defaultMode: plan`, which
stops the peer on "proceed?" and swallows a nudge typed into that dialog. Peers
are launched with `--permission-mode default` so they actually run.

**A hook blocking `>`.** Peers must not start their own daemon, redirect with
`>`, or background a long-running process. The host starts each daemon in
`<role>-d` and `tee`s stdout to `peer-<id>.log`. A global PreToolUse hook
rejects `>` in peer sessions.

**Orchestrator commands must not use `>`/heredocs; every script writes its own files.**

**`ROOM_REACHED=no` after joining.** You are not in the room. Ask the inviter
for a fresh ticket, `close_room.sh` the failed attempt, then `join_room.sh`
with a new `--room` label.

**A peer is `WAITING` / never answers.** Capture its pane
(`tmux capture-pane -p -t <window id> | tail -n 30`). It is usually a permission
prompt — `supervise.sh` should have approved it; check `supervise.log`. If the
daemon is up but the peer never spoke, re-deliver `$STATE/prompt-<id>.txt`.

**Target tmux windows by id, never by `session:name`.** tmux parses `sess:app.v2`
as window `app`, pane `v2`. Scripts store `#{window_id}` in `roster.tsv` and
`host-window`. `--room` rejects dots for the same reason.

**A CLI prompt is not submitted.** `claude "text"` leaves the text unsent. The
settle pass types into the running session (`tmux send-keys -l`, then Enter).
Avoid a leading `/`, whose autocomplete can swallow the Enter.

**Peers do not poll with Monitor or `tail -F`.** The routing hook blocks that.
They Read `$STATE/peer-<id>.log` when nudged.

**Test a directory with git, not `ls .git`.** A stray empty `.git/` is not a
repo. Scripts use `git rev-parse --git-dir`. Docs mode never requires git.

**Two rooms at once** is supported: distinct tmux sessions, identities and
worktrees. Closing one must leave the other running. Never reuse a room name
whose state dir already exists.
