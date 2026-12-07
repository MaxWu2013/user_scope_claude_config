---
name: tl-run-dbgate-sql-mac
description: Turn a natural-language database request (search, insert, edit or delete rows) into calls to the cli-anything-dbgate harness, which drives the running DbGate app on macOS through whatever connection is already configured there. Usable from any project, not only pazzy-app. Every write is shown to the user as the exact SQL and database and runs only after they approve it. On DbGate 6.4 results cannot be read back yet; the skill says so instead of reporting "no rows". Use when asked to query, search, insert into, update or delete from a database through DbGate ("look it up in DbGate", "query the dev database", "insert a test row").
---

# Query through DbGate

macOS-only: it drives the DbGate app through macOS Accessibility (`osascript`, `pbcopy`/`pbpaste`, `open -a`).

Thin skill in front of the harness `~/.claude/skills/tl-run-dbgate-sql-mac/harness/cli_anything/dbgate/`. Its own reference —
commands, error codes, limitations — is `~/.claude/skills/tl-run-dbgate-sql-mac/harness/cli_anything/dbgate/skills/SKILL.md`; the
design is `~/.claude/skills/tl-run-dbgate-sql-mac/harness/DBGATE.md`. Copied from the pazzy-app DbGate skill so it can be used from any project. This skill never talks to the database directly and never
creates connections or handles credentials.

**Reads don't work on DbGate 6.4.0** (checked live 2026-10-27): the result copy needs focus in the result grid,
which the harness can't give it, so `query run` ends in `result_not_copied`. Say this up front when the request
is a read, and offer to run the query so the user reads the result in DbGate themselves.

Every command below is self-contained. Run it from any working directory:

```bash
cd ~/.claude/skills/tl-run-dbgate-sql-mac/harness && PYTHONPATH=. python3 -m cli_anything.dbgate --json <args>
```

Run each command on its own and capture logs with `2>&1`; don't redirect stderr to a file.

## Step 0 — OS

`uname -s` must be `Darwin`. Anything else: say the harness is macOS-only and stop. Don't improvise other
automation and don't connect to the database some other way.

## Step 1 — preflight

```bash
cd ~/.claude/skills/tl-run-dbgate-sql-mac/harness && PYTHONPATH=. python3 -m cli_anything.dbgate --json app doctor
```

- `accessibility_granted: false` → tell the user what to grant (the check's `remediation`), stop.
- `dbgate_running: false` → `open -a DbGate`, wait a few seconds, re-run doctor **once**; still not running → stop.

## Step 2 — the SQL and the database

Turn the request into one SQL statement and name the target database. If the request is vague about which rows
("the test users", "old records"), resolve it to a concrete `WHERE` first and confirm it with the user.

Classify it without touching DbGate:

```bash
cd ~/.claude/skills/tl-run-dbgate-sql-mac/harness && PYTHONPATH=. python3 -m cli_anything.dbgate --json --dry-run query run --db <database> '<sql>'
```

`"mutating": false` → Step 4. `"mutating": true` → Step 3.

## Step 3 — the write gate (every write)

Writes include INSERT, UPDATE, REPLACE, CREATE, ALTER and DELETE/TRUNCATE/DROP; the harness refuses all of them
without `--yes` (`write_refused`, `destructive_refused`).

Show the user the **database** and the **exact SQL** (not a paraphrase). For an UPDATE or DELETE also give the
`WHERE` and the rows it targets in words. Then ask one blocking question:

- **Run it** — Step 4 with `--yes`;
- **Change it** — the user says what; rebuild the SQL, back to Step 2;
- **Stop**.

A "go ahead" given before the user saw this exact SQL doesn't count; nor does approval of an earlier version.
Never pass `--yes` without this answer.

## Step 4 — run

```bash
cd ~/.claude/skills/tl-run-dbgate-sql-mac/harness && PYTHONPATH=. python3 -m cli_anything.dbgate --json query run --db <database> [--yes] '<sql>'
```

| Result | Report |
|---|---|
| `ok: true` | the `columns` and `rows` (all strings); `row_count: 0` with columns is a real empty result |
| `result_not_copied` | "The query was sent but its result couldn't be read back — it may have run." Never say "no rows". For a write: ask the user to check in DbGate before anything is re-run. No automatic retry |
| `database_not_switched` | the database isn't in DbGate's Cmd+D recent list (entries read `<db> on <connection>`); ask the user to open it once in DbGate. Nothing was run |
| `dbgate_no_window` | ask the user to open a DbGate window and connect. Nothing was run |
| `dbgate_not_frontmost` | retry once; again → stop and say so |
| other codes | the harness skill's failure table |

After a write that returned `ok: true`, say what was run and where; the affected-row count is not available.

## Related

- `~/.claude/skills/tl-run-dbgate-sql-mac/harness/cli_anything/dbgate/skills/SKILL.md` — harness commands, errors, limits.
- `~/.claude/skills/tl-run-dbgate-sql-mac/harness/DBGATE.md` — why GUI automation, verified commands, the round-trip.
- Same shape as any thin skill in front of a `cli_anything` harness: this file only chooses the call and enforces the write gate.
