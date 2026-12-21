# Signals: where a tech role's behaviour is observable

Read this when a script's output looks wrong, when you need a signal the
scripts do not collect, or when you are querying by hand. Everything below was
verified on this machine against OpenClaw 2026.9.4.

## Contents
- Role identity and configuration
- Activity metadata (`openclaw audit`)
- Conversation content (`chat.history`, trajectory export)
- Job state (run directories)
- Remote target health (`rig-target.sh`)
- Shared observer logs
- Scheduling (crons and heartbeat)
- What is NOT observable

## Role identity and configuration

`~/.openclaw/openclaw.json` → `agents.list[]`: `id` (mixed case, e.g.
`techMacTech`), `workspace`, `agentDir`, `heartbeat.every`. The workspace
directory basename equals `id`.

`~/.openclaw/workspaces/<Role>/observer.conf` holds everything deployment
specific, as `KEY="value"` lines. Parse line-wise; never `source` it and never
expand `$HOME` locally — `TELEGRAM_STATE_DIR` contains a literal `$HOME` that
must expand on the remote machine (`/home/feilong`), not on this box
(`/home/feilongwsl`).

| Key | Meaning |
|---|---|
| `OBSERVER_PEER_PREFIX` | The remote tmux session name AND the remote's a2a identity prefix |
| `OBSERVER_RIG_HOST` | `user@host` or ssh alias of the remote |
| `OBSERVER_GIT_CWD` | The checkout the remote Claude must work in |
| `OBSERVER_ALERT_SESSION_KEY`, `OBSERVER_ESCALATE_TELEGRAM_TARGET` | Where escalations go |
| `OBSERVER_INVITED_COUNT`, `OBSERVER_INVITED_<n>_{NAME,HOST,CWD}` | Extra peers, for multi-peer roles like techPM |

The role's runbooks (`ROLE.md`, `MONITORING.md`, `TOOLS.md`) are the behaviour
being measured: when a finding implies the role should act differently, these
are usually the files to change — by the operator, not by the role.

## Activity metadata: `openclaw audit`

```bash
openclaw audit --agent techmactech --limit 300 --json   # id MUST be lowercase
```

Returns `{"events":[…]}`, newest first. Each event: `occurredAt` (epoch ms),
`agentId`, `sessionKey`, `sessionId`, `runId`, `kind`
(`agent_run` | `tool_action` | `message`), `action`
(`agent.run.started` / `.finished`, `tool.action.started` / `.finished:<tool>`),
`status` (`started`, `succeeded`, `failed`, `cancelled`, `timed_out`,
`blocked`, `unknown`), and `toolName` on tool actions.

Pair `started` with `finished` by `runId` (runs) or `toolCallId` (tools) to get
durations. `redaction: "metadata_only"` is the key limitation: audit proves a
bash tool ran, never what the command was. Useful filters: `--kind`,
`--status`, `--after`, `--session`, `--run`, `--explain`.

## Conversation content

```bash
openclaw gateway call chat.history --json \
  --params '{"sessionKey":"agent:techmactech:main","limit":200}'
```

Gives `messages[]` with `role`, `content[]`, `model`, `timestamp` and a
`usage` block (input/output/total tokens, cache reads, cost) — the only place
token and cost per turn is visible. The CLI may print a banner before the
JSON, so find the first `{` before parsing.

Session keys worth reading, for a role `techx`:

| Key | Contents |
|---|---|
| `agent:techx:main` | The role's own reasoning and tool use |
| `agent:techx:room-<rid>` | Mirror of the a2a room — what the role and the remote said to each other |
| `agent:techx:pane-<rid>` | Mirror of remote pane snapshots — what the remote Claude was actually showing |
| `agent:techx:cron:<id>` | One per-tick poll session |
| `agent:techx:telegram:*` | Operator conversations |

`openclaw sessions --agent techx --json` lists them with `updatedAt`,
`status` and `totalTokens`. For a deep post-mortem of one session,
`openclaw sessions export-trajectory --agent techx --session-key <key> --json`
writes a bundle (events.jsonl, system-prompt.txt, tools.json, prompts.json)
under `.openclaw/trajectory-exports/` relative to the working directory —
heavier, but it includes the full event stream.

**Retention:** transcripts are not durable. A role's `sessions/` directory
holds `*.jsonl.deleted.<ts>.<hash>.zst` or nothing, so reading transcript
files directly is unreliable; go through `chat.history` and keep your own copy
(`role_snapshot.py --capture-transcript N`).

## Job state: run directories

`~/.openclaw/workspaces/<Role>/runs/<RID>/`, moving to `runs/.archive/<RID>/`
at closeout:

| File | Signal |
|---|---|
| `parser-state.json` | `state`, `state_v2`, `session`, `last_poll`, idle counters, `state_history` — the role's own view of the remote pane |
| `a2a/room.json` | `restart_count`, `peer_connected`, `peer_ever_connected`, `join_confirmed`, `join_confirmed_peers{}`, `join_cwd*` |
| `a2a/daemon.log` | Raw room traffic, including `** peer connected`, `JOINED <RID>` lines and protocol messages |
| `thread-ledger.json` | Claims with `verified` true/false — what was independently checked versus merely asserted |
| `activity.log` | Per-tick narrative |
| `escalations/<ts>/` | Diagnostic bundles the role raised for a human |

A run directory with no `parser-state.json` is a ghost left by a stale tick,
not an active job. The absence of any directory under `runs/` means the role
is between jobs, which for most roles here is the normal state.

## Remote target health

```bash
~/.openclaw/skills/claude-observer/scripts/rig-target.sh verify \
  --session <OBSERVER_PEER_PREFIX> --workspace ~/.openclaw/workspaces/<Role>
```

`TARGET_OK session=… role=… host=… cwd=…` (exit 0), or `WRONG_TARGET
reason=… fix="…"` (exit 7), or exit 1 when the remote is unreachable. Reasons:
`MISSING`, `SHADOW_SERVER`, `MULTI_PANE`, `CWD_MISMATCH`, `OWNER_MISMATCH`,
`UNSTAMPED`, `UNKNOWN_OWNER`, `AMBIGUOUS_OWNER`, `HOST_MISMATCH`. This is the
single most important health signal: a role with a wrong target may be driving
another role's Claude in the wrong checkout. It costs an SSH round trip, so
time it out.

## Shared observer logs

| File | Format and use |
|---|---|
| `~/.openclaw/logs/watchdog.log` | `<iso> [watchdog] <reason> \| <rid/role/path> \| <detail>`; reasons: `stale-poll`, `tmux-session-gone`, `wrong-target`, `config-drift`, `abandoned-run`, `rig-unreachable`, `a2a-daemon-reaped` |
| `~/.openclaw/logs/tmux-send-keys.log` | TAB-separated audit of every keystroke the fleet sent: `<iso> send <STATUS> session=… …`. Statuses include `OK`, `ENTER-ONLY-OK/NOOP/NOT-CONFIRMED/REFUSED-FOREIGN`, `BLOCKED-WRONG-TARGET`, `BLOCKED-CONTENT-RELAY`, `CONTENT-RELAY-OVERRIDE`, `HUMAN-BLOCK-RELAY` |
| `~/.openclaw/logs/pazzy-stuck-input-healer.log` | Stuck-prompt self-heal attempts |
| `~/.openclaw/logs/a2a-invite-peers.log` | Multi-peer invitations |

These are fleet-wide: filter by the role's session name, RIDs or workspace
path, or you will attribute another role's behaviour to this one.

Config drift is a git question, because `~/.openclaw` is a git repository:

```bash
git -C ~/.openclaw status --porcelain -- workspaces/<Role>/observer.conf
```

Non-empty output means the file changed outside a commit.

## Scheduling

`openclaw cron list --json` → jobs with `agentId` (lowercase), `name`,
`enabled`, `schedule.everyMs`, `sessionTarget`, `payload.kind`. Two kinds
matter: the per-role `heartbeat:<role>` declaration (usually 30m, and the
mechanism by which a role wakes at all — a role missing from the gateway's
wake map simply never runs), and per-job poll jobs named `<role>-poll-<RID>`
that are supposed to remove themselves when the job is archived.

## What is NOT observable

- Tool arguments and outputs through audit (metadata only) — use transcripts.
- Anything the remote Claude did outside its tmux pane and the a2a room.
- Why a model chose something, beyond what it said in its own turn.
- Cost for providers reporting zero (this fleet's `cost` fields are often 0
  because of subscription auth); token counts are still meaningful.
