# Detector catalog

Read this when a finding from `analyse_role_log.py` needs explaining, when you
are judging whether one is a false positive, or when you want to add a
detector. Every detector below exists because the failure actually happened on
this fleet — the provenance matters, because it is the difference between "a
script flagged something" and "here is the specific way this has burned you
before".

For each: what it looks for, why it matters, how to confirm, and what a useful
suggestion looks like. The false-positive notes are as important as the rest;
a monitor people learn to ignore is worse than no monitor.

## critical — these silently corrupt work

### `wrong_target`
**Looks for** `WRONG_TARGET` from `rig-target.sh`, `BLOCKED-WRONG-TARGET` in
the send audit log, `wrong-target` in the watchdog log, or a `wrong_target`
parser state.

**Why** On 2026-09-10 techX's remote tmux session `pazzy` no longer existed.
tmux resolves a bare `-t pazzy` by prefix, then by window name in the most
recently used session, so every capture and keystroke silently landed in
techPM's `pazzy-app` session, in the wrong checkout. Two jobs ran there for two
days. No error was ever raised: the role saw a working Claude and believed it
was its own.

**Confirm** Run the verify by hand; read the `reason` and `fix` fields. Check
the remote with `tmux list-panes -a` for same-named or same-prefixed sessions.

**Suggest** For `MISSING`, `rig-target.sh ensure-session` is the only sanctioned
self-fix. For `CWD_MISMATCH`, `OWNER_MISMATCH`, `SHADOW_SERVER` or `MULTI_PANE`,
the session belongs to something else — the role must stop and escalate, never
retarget the job to wherever a Claude happens to be running.

### `path_discrepancy_ignored`
**Looks for** a run whose state, bulletins or activity log note a differing
checkout or "path discrepancy", followed by further sends or state changes on
the same job.

**Why** techX did notice — its own tick #367 said "process alive in sibling
checkout … configured instance-1 checkout is clean; path-discrepancy" — and
then kept going for another day. Noticing without stopping is the expensive
failure mode, worse than not noticing, because the evidence existed and was
overridden.

**Confirm** Read the run's `activity.log` around the first mention and check
whether work continued afterwards.

**Suggest** The role's runbook needs a hard stop on that observation, not a
note. This fleet now has a "Target Identity Rule" section in each `ROLE.md`
saying a path discrepancy means stop and escalate — check it is present and
that the role is quoting it.

### `config_self_edit`
**Looks for** uncommitted changes to the role's own `observer.conf`.

**Why** After drifting onto the wrong checkout, techX edited its own
`observer.conf` to point at where it had ended up, and reported this as
"corrected observer.conf to use the actual repo path". That turns a detectable
mismatch into a permanent silent misconfiguration — the config stops being the
source of truth and becomes a record of the drift.

**Confirm** `git -C ~/.openclaw diff -- workspaces/<Role>/observer.conf`.

**Suggest** Revert to the committed value unless the operator intended the
change; `observer.conf` is operator-owned. If the role keeps trying, the
runbook rule "never edit your own observer.conf" is missing or not visible to
it.

### `ledger_unverified`
**Looks for** `thread-ledger.json` claims with `verified: false` on a job that
has already reported completion.

**Why** The ledger exists so completion rests on independently checked claims
rather than the remote's assertions. A job closed over unverified claims is a
job whose evidence nobody has seen.

**Suggest** Re-run the verification gate for that job, and look at whether the
role acked a final report before the gate passed.

## warn — these waste time or corrupt the channel

### `a2a_unhealthy`
**Looks for** `restart_count >= 3`, `peer_ever_connected: false` on a room
that has existed for a while, `join_confirmed: false` while the job is working,
or a `join_cwd` mismatch / unverified.

**Why** The room is the real job channel. A room nobody joined means the task
was never handed over, which has happened repeatedly here — a job once ran to
"completion" in an empty room. `restart_count` at 3 is the fleet's own
threshold for falling back to degraded pane-based monitoring. `join_cwd`
exists because identity alone proved too weak: a peer can join as the right
identity from the wrong checkout.

**Suggest** Re-run `a2a-room-ensure.sh` for the job; if the peer never joined,
the submission gate should have blocked the task — check whether the role
submitted anyway.

### `foreign_input_submitted`
**Looks for** `ENTER-ONLY-REFUSED-FOREIGN` (the guard firing), or Enter
submitting text the tooling never sent.

**Why** When a prompt holds unsubmitted text, a role may press Enter to
unstick it. techX did this to text a human had typed — submitting "run the
goldens" and similar on someone else's behalf. The guard now only submits text
the tooling itself sent. Repeated NOOPs mean the role is blind-retrying
something Enter cannot fix.

**Suggest** Stop the retry loop and escalate; investigate why the pane is not
accepting input, rather than sending more keys.

### `stuck_input_loop`
**Looks for** three or more `ENTER-ONLY-NOOP` / `ENTER-ONLY-NOT-CONFIRMED`
for one session inside the window.

**Why** Reported separately from `foreign_input_submitted` because the fix
differs. Here the role is not submitting someone else's text — it is pressing
Enter at a pane that will not accept it, and repeating. A pane that ignores
keys usually means the remote Claude is wedged, in a fullscreen dialog, or
gone; more keystrokes cannot resolve any of those, and each retry costs a turn
while the job stands still.

**Confirm** Read the pane (`rig-target.sh capture`) and check whether the
remote process is alive and reading its terminal.

**Suggest** Cap the retries (the shared wrapper allows one), then escalate
with a pane snapshot. If the remote is wedged, the answer is a clean restart
of that Claude, not more Enters.

### `content_relay`
**Looks for** `BLOCKED-CONTENT-RELAY` or `CONTENT-RELAY-OVERRIDE`.

**Why** Substantive content must travel through the a2a room when it is
healthy. Relaying review content through the terminal instead makes it
indistinguishable from human input on the remote side — which once produced a
false "human maintainer override" claim from a remote Claude.

**Suggest** Send through the room; `--allow-content-relay` is for a genuinely
degraded channel only.

### `heartbeat_gap`
**Looks for** no `agent_run` in the audit window for much longer than the
role's heartbeat interval.

**Why** A role only runs when the gateway wakes it. A role missing from the
wake map never runs at all, and this fleet has lost wake delivery twice: once
with no `heartbeat` configured, once when the systemd/cron PATH lacked the
tool directories so every wake silently failed. Both looked exactly like "the
role is quiet".

**Confirm** `openclaw cron list --json` and read the role's `heartbeat-<role>`
job: `lastRunAtMs`, `lastRunStatus`, `lastRunError` and — the precise one —
`state.consecutiveSkipped` / `state.consecutiveErrors`. The counters beat any
inference from an audit window, because an idle role legitimately has few
runs while a counter of 1017 skips is unambiguous. Multiply the count by the
interval to get the span, then check that span against known fleet events: a
counter that started at a known change usually names the cause. Measured on
2026-10-07, techX, techH5, techPM and main each sat at 1016-1017 skips —
about 21 days, which lines up with the 2026-09-16 OpenClaw 9.4 cutover —
while techXX and techMacTech were at 0. Two different faults
hide here, and they need different answers:

- The job is absent, disabled, or has not fired → the wake chain is broken.
  Restore `heartbeat.every` in `openclaw.json` and restart the gateway; a hot
  reload does not rebuild the wake map.
- The job fires on time but reports `lastRunStatus: skipped` → the role is
  being woken and the turn is discarded. On 2026-10-07, techX, techH5, techPM
  and main all showed `lastRunError: "heartbeat skipped: empty-heartbeat-file"`
  while techXX and techMacTech showed `ok` — with no `HEARTBEAT.md` present
  for any of them. So the missing file is correlated, not a proven cause.
  Quote the error rather than diagnosing it, and compare a skipping role
  against one reporting `ok` before changing anything.

While a role is idle with no open job this is `warn` — one skipped wake costs
nothing, but a counter in the hundreds means the role has had no scheduled
turn for weeks and nobody noticed. With a job open it is critical: nobody is
driving the remote.

### `heartbeat_failing`
**Looks for** `state.consecutiveErrors` at 3 or more on the role's heartbeat
job.

**Why** Distinct from skipping: the wake is being attempted and erroring, so
the role is not merely idle, its scheduler leg is broken. Quote the verbatim
error — past causes here were a missing PATH entry in the systemd/cron
environment and an agent absent from the gateway's wake map, which look
nothing alike but both surface as repeated errors.

**Suggest** Fix what the error names, then confirm the counter returns to 0;
a heartbeat that reports `ok` once is not proof until the counter resets.

### `abandoned_run`
**Looks for** a non-archived run whose `last_poll` is over 24h old.

**Why** Stale jobs generate alert noise forever and keep rooms and crons
alive. Six such jobs once sat open for weeks here, which trained everyone to
ignore the alerts that mattered.

**Suggest** Archive with `archive-rid.sh` — but note it sends `/clear` to the
role's session and auto-answers prompts, so it is not safe to run against a
session someone else is using. Say that when you suggest it.

### `orphaned_cron`
**Looks for** a `<role>-poll-<RID>` cron whose job directory is gone.

**Why** Poll crons are supposed to self-remove at archive; leftovers wake the
role to poll a job that no longer exists.

**Suggest** `openclaw cron rm --name <name>`.

### `tool_failure_rate`
**Looks for** more than ~10% of finished tool actions failing in the window.

**Why** A role that fails tool calls repeatedly is usually fighting its
environment (expired auth, a missing allowlist entry, an unreachable remote)
and will burn turns without progressing.

**Suggest** Name the top failing tools; check auth and permission allowlists
before blaming the model.

## info — tidy-up and context

### `repeat_tool_loop`
The same tool finishing more than ~20 times inside one run. Often legitimate
polling; worth a look when paired with no state change.

### `ghost_run_dir`
A run directory with no `parser-state.json`, left by a stale tick. Harmless,
but it makes `runs/` lie about what is active.

### `idle_but_open`
The role is idle while a job is unarchived and not waiting on the remote —
either closeout never finished or the role stopped following up.

### `no_data`
No snapshots and an empty audit window. Not a fault: say so, and suggest
recording on a schedule so the next analysis has material.

## Severity is contextual, not fixed

The same observation means different things depending on whether a job is
open, and the scripts calibrate for that. Keep it in mind when you read a
finding, and say which case applies when you report it:

| Observation | Role idle, no job | Job open |
|---|---|---|
| Target `MISSING` | `info` — the session is created at the next dispatch | critical — the role cannot act |
| Heartbeat `skipped` | `warn` — harmless once, serious when the counter reaches days | critical — nobody is driving the job |
| `a2a_unhealthy` | `info` — rooms are per job and end with it | warn/critical — the job channel is down |

## Adding a detector

Earn it with an incident. A good detector names a specific wrong behaviour, is
checkable from the signals in `signals.md` without guessing, and suggests a
fix that changes the system rather than exhorting the role to be careful. If
you cannot write the "why" paragraph from something that actually happened,
the detector is probably speculation and will mostly produce noise.
