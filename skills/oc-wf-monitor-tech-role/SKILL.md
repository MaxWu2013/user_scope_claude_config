---
name: oc-wf-monitor-tech-role
description: Observe what an OpenClaw tech role (techX, techXX, techH5, techPM, techMacTech or any techXxx agent that drives a remote Claude Code over SSH + tmux + an a2a room) is actually doing, keep a durable activity log of it, and analyse that log into concrete improvement suggestions for the role. Use this whenever the user asks what a role is doing or whether it is stuck, to check in on / watch / babysit a role, to review or audit a role's recent behaviour, to find out why a job stalled or went wrong, to start recording a role's activity, or to suggest improvements to a role's runbooks — including vaguer asks like "is techX ok?", "what happened on that job?", "keep an eye on techMacTech", or "how can this role do better next time?".
---

# Monitor an OpenClaw tech role

A tech role is a tech-lead agent that never writes code itself: it drives a
remote Claude Code instance over SSH + tmux + an a2a chat room, using the
shared scripts in `~/.openclaw/skills/claude-observer/scripts/`. That means
"what is the role doing" is never answerable from one place — the role's own
turns, the remote pane, the a2a room and the job state each hold a different
piece, and the most useful findings come from disagreements between them (the
role believing a job is progressing while the remote sits at a prompt, for
example).

This skill does three things, and they build on each other:

1. **Snapshot** — assemble the pieces into one status view, now.
2. **Record** — append snapshots to a durable log, because the interesting
   evidence expires (see "Retention" below).
3. **Analyse** — turn the log into metrics plus findings, each with a concrete
   suggestion for the role.

## The one hard rule: monitoring is read-only toward the role

Observation must not become participation. A monitor that types into the
remote pane, answers a permission prompt, archives a job or edits a role's
`observer.conf` stops being a monitor: it corrupts the very behaviour it is
measuring, and it can take over a session another role owns. Both bundled
scripts are read-only by design, with one deliberate exception
(`--learnings`, which only appends).

So when you find a problem: report it, and offer the fix as a suggestion the
user applies. Do not fix the role by driving it. In particular never send tmux
keys, never run `archive-rid.sh` to tidy up, and never edit `observer.conf`,
`ROLE.md` or `MONITORING.md` as part of monitoring — those are operator-owned,
and a role editing its own config is itself one of the failures this skill
looks for.

## 1. Snapshot: what is the role doing right now

```bash
~/.claude/skills/oc-wf-monitor-tech-role/scripts/role_snapshot.py --role techX
```

Prints one status block: where the role points, whether it is idle or working
and for how long, per-job state, remote target health, heartbeat and cron
health, and anything that looks wrong. Add `--json` for the same data as one
object when you want to pick fields out of it.

Read the block before narrating it. The fields that usually carry the answer:

| Field | What it tells you |
|---|---|
| `target` | `TARGET_OK` means the role's remote session exists, is tagged to this role and sits in its configured checkout. Anything else means the role cannot safely act at all. |
| run `state` / `state_v2` | The remote pane's state at the last poll. `idle_a2a_owns_closure` is healthy waiting; `stuck_unsubmitted_input`, `unknown` and `wrong_target` are not. |
| `last_poll` age | How stale the role's own view is. Minutes is normal, hours means its cron or wake chain stopped. |
| a2a `restart_count`, `join_confirmed` | Room health. A room nobody joined means the job was never really handed over. |
| `heartbeat_only` | The role woke on schedule but did no work — normal when idle, suspicious when a job is open. |

## 2. Record: keep the evidence before it expires

```bash
# one snapshot into the log
~/.claude/skills/oc-wf-monitor-tech-role/scripts/role_snapshot.py --role techX --record

# and keep a copy of the conversation itself, which retention will delete
~/.claude/skills/oc-wf-monitor-tech-role/scripts/role_snapshot.py --role techX --record --capture-transcript 200
```

Logs land in `~/.openclaw/logs/role-monitor/<Role>/activity-<YYYY-MM>.ndjson`
(one JSON object per line) with captured transcripts alongside in
`transcripts/`.

A recorded line keeps counts plus a handful of interesting log lines rather
than full tails, which holds a snapshot near 2-3 KB — roughly 100 KB per role
per day at a 30-minute cadence. `--full-logs` persists everything for a
one-off deep capture, and `--prune-days N` drops transcripts and monthly files
older than N days. Captured transcripts are the bulky part, so prune those
first if the directory grows.

**Retention is why this matters.** Under OpenClaw 9.4 a role's session
transcripts are not durable files: the per-agent `sessions/` directory ends up
holding only `*.jsonl.deleted.*.zst` entries, or nothing. `openclaw audit`
keeps metadata longer but is explicitly `metadata_only` — it records that a
tool ran, never what it did. So if nobody snapshots, the detail needed to
explain a bad job is gone by the time anyone asks. Recording on a schedule is
what makes the analysis in step 3 possible at all.

To record continuously, install a cron job per role. Propose it, let the user
decide, and keep the interval modest — snapshots are cheap but each one runs
an SSH check:

```bash
openclaw cron add --name monitor-techx --agent techX --every 30m \
  --description "Record a techX monitoring snapshot" \
  --message "Run: ~/.claude/skills/oc-wf-monitor-tech-role/scripts/role_snapshot.py --role techX --record --capture-transcript 200. Reply NO_REPLY."
```

A plain crontab line works too and avoids spending a model turn:

```bash
*/30 * * * * ~/.claude/skills/oc-wf-monitor-tech-role/scripts/role_snapshot.py --role techX --record >> ~/.openclaw/logs/role-monitor/cron.log 2>&1
```

## 3. Analyse: metrics, findings, suggestions

```bash
~/.claude/skills/oc-wf-monitor-tech-role/scripts/analyse_role_log.py --role techX --since 7d
```

Writes a markdown report to
`~/.openclaw/logs/role-monitor/<Role>/reports/analysis-<ts>.md` and prints a
summary. It reads the recorded snapshots plus live audit, run artifacts and
the shared observer logs, so it still produces something useful on the first
run when no snapshots exist yet — it will say so.

Add `--learnings` to also append a dated summary to the role's
`.learnings/LEARNINGS.md`, which is where this fleet keeps per-role lessons.
Offer it rather than assuming it.

The detector catalog — what each finding means, and the real incident behind
it — is in `references/detectors.md`. Read that file when a finding needs
explaining or when you are judging whether one is a false positive. The data
sources and their formats are in `references/signals.md`; read it when a
script's output looks wrong or you need a signal the scripts do not collect.

### Turning findings into suggestions worth acting on

The scripts produce a mechanical suggestion per finding. Your job is to make
it specific to this role before you hand it over, because a suggestion the
user cannot act on is noise. A good suggestion names the place to change
(which runbook section, which `observer.conf` key, which shared script), says
what the new behaviour should be, and explains what went wrong without it.

Prefer fixing the system over asking the role to try harder. If a role
repeatedly blind-pressed Enter on a stuck prompt, the durable fix is the
guard in the shared script, not a sterner sentence in `ROLE.md`. Rules in a
runbook are the right answer only for judgement calls a script cannot make.

Group findings by what the user would do about them, and lead with the ones
that would silently corrupt work (wrong target, a role editing its own
config, a job reported done on unverified claims) rather than the merely
untidy ones (ghost directories, orphaned crons).

## Reporting to the user

Answer the question that was asked first — "is it stuck?" deserves a verdict
in the first line, not a metrics table. Then the evidence, then suggestions.
State plainly when the role is fine; a monitor that always finds something
trains people to ignore it.

If data is missing (no snapshots yet, gateway unreachable, remote asleep), say
which part is missing and what it would take to get it, rather than reporting
a confident picture built from one surviving source.

## Gotchas that have cost real time here

- **`openclaw audit --agent` needs the id lowercased.** `--agent techX`
  returns zero events and looks exactly like an idle role; `--agent techx`
  returns the records. The scripts handle this; remember it when you query by
  hand.
- **Agent directories are mixed case, session keys are lowercase.** Both are
  live; `openclaw doctor` wrongly calls the mixed-case ones orphans.
- **`rig-target.sh verify` makes an SSH call.** It is slow when the remote's
  Wi-Fi radio is asleep, and it is the one part of a snapshot that can hang;
  the scripts time it out rather than block a cron run forever.
- **An idle role is usually correct.** Most roles in this fleet are
  deliberately inactive between jobs, waking on a 30-minute heartbeat. Do not
  report "no activity" as a fault unless a job is open or the heartbeat itself
  stopped.
- **A skipped heartbeat is not the same as a broken wake chain.** The cron
  can fire on time and still report `lastRunStatus: skipped`, and
  `state.consecutiveSkipped` counts exactly how long that has been true —
  check it rather than guessing from how quiet the role looks. On 2026-10-07,
  techX, techH5, techPM and main reported
  `lastRunError: "heartbeat skipped: empty-heartbeat-file"` while techXX and
  techMacTech reported `ok`, with no `HEARTBEAT.md` present for any of them —
  so quote that error rather than diagnosing it from the missing file.
- **Mirror sessions are the remote's side.** `agent:<role>:room-<rid>` holds
  the a2a room chat and `agent:<role>:pane-<rid>` holds pane snapshots. When
  the role's own turns are uninformative, these usually show what the remote
  Claude actually did.
