---
name: "cli-anything-dbgate"
description: "Drive the DbGate desktop app on macOS from the command line to run SQL against whatever connection is already configured in the app. Every write (INSERT, UPDATE, CREATE, … and DELETE/TRUNCATE/DROP) is refused unless --yes is passed. On DbGate 6.4 reading results back does not work yet (result_not_copied). Use when an agent needs to run SQL in a database DbGate is already connected to, without a mouse."
---

# cli-anything-dbgate

A CLI over the running **DbGate.app** desktop GUI. There is no local API to
call — see [`DBGATE.md`](../../../DBGATE.md) at `~/.claude/skills/tl-run-dbgate-sql-mac/harness/DBGATE.md` for why (verified: no listening
TCP port, IPC-only helper processes) — so every operation drives the live
app: `database.switch` (Cmd+D, then the window title must show the database)
→ `new.query` → paste SQL via the clipboard → `Cmd+Enter` → `Cmd+A` + `Cmd+C`
(`dataGrid.copyToClipboard`'s own shortcut) → `pbpaste`. Nothing about DbGate
or the target database is reimplemented; this only automates the GUI DbGate
already shows.

**Status on DbGate 6.4.0 (checked live 2026-10-27):** the result copy fails.
`dataGrid.copyToClipboard` only works while a result grid has focus, and no
command or shortcut moves focus from the SQL editor to the grid, so
`query run` ends in `result_not_copied` — **the statement may still have run**.
Reads therefore return no data; writes run but can't be confirmed from here.
The harness never reports a failed read as "0 rows".

Before any keystroke the harness checks that DbGate is frontmost and has a
window; it never types into the SQL editor.

## Prerequisites

1. `/Applications/DbGate.app` installed and **running**, with the target
   connection already configured and opened at least once (this harness
   never creates connections or stores credentials — that stays in DbGate's
   own UI, done by a human).
2. Accessibility permission granted to the terminal process sending
   keystrokes (`System Settings → Privacy & Security → Accessibility`).
   Under tmux, the grant may need `tmux kill-server` to take effect.
3. An unlocked, awake display — a locked screen silently drops keystrokes.
   v1 has no probe for this (documented gap, see `README.md`).

**Invocation.** Installation-free, run in place from the harness directory:

```bash
cd ~/.claude/skills/tl-run-dbgate-sql-mac/harness && PYTHONPATH=. python3 -m cli_anything.dbgate <args>
```

Do **not** `pip install` this tree. There is no install step; run the module in place.
The `cli_anything` directory here is only the dbgate package.

Throughout this skill, `cli-anything-dbgate` is shorthand for that module
invocation.

## Always check status first

```bash
cli-anything-dbgate --json app doctor
```

Checks (see `DBGATE.md`'s doctor table for the full rationale):
`dbgate_installed`, `dbgate_running`, `accessibility_granted`,
`has_recent_connection` (best-effort — it reports whether `Cmd+D` can be
probed at all, not a hard guarantee a specific database is listed; confirm
that yourself in the app if unsure). Only proceed to `query run` once
`accessibility_granted` is true.

## Agent usage

Pass `--json` on every call: exactly one JSON object on stdout, all logging
to stderr, exit `0` success / `1` handled failure / `2` usage error.

```json
{"ok": true, "result": {...}}
{"ok": false, "error": {"code": "destructive_refused", "message": "...", "remediation": "..."}}
```

## Search (SELECT) and writes

All statements are the same round-trip; only the SQL text differs. Pick the
target database first if it isn't already the session's active one. The
switch only succeeds when the database is in DbGate's Cmd+D recent list
(entries read `<db> on <connection>`) and the window title then ends with
` - <db> - DbGate`; otherwise `database_not_switched` and no SQL is pasted.

```bash
cli-anything-dbgate --json db switch mydb
cli-anything-dbgate --json query run 'SELECT * FROM users WHERE id = 42'
cli-anything-dbgate --json query run --db mydb --yes "INSERT INTO users (name) VALUES ('ada')"
```

`query run` also accepts a file: `query run @path/to/query.sql`.

Result shape for a SELECT, when the copy works, is
`{"columns": [...], "rows": [...], "row_count": N}` — `rows` as
`list[dict[str, str]]`, everything as **strings** (the harness reads back
DbGate's grid copy as text). A header with no rows is a real empty result;
a failed copy is `result_not_copied`, never `rows: []`.

## Writes: never skip the gate

**Any statement whose verb is a write — `INSERT`, `UPDATE`, `REPLACE`,
`MERGE`, `ALTER`, `CREATE`, `RENAME`, `GRANT`, `REVOKE`, `CALL`, `LOAD` — is
refused without `--yes` (`write_refused`).** `--dry-run` reports
`"mutating": true` for them.

**Any statement — anywhere in the script, including behind a `WITH` CTE —
whose real verb is `DELETE`, `TRUNCATE`, or `DROP` is refused by default
(`destructive_refused`).**
This is enforced by the CLI itself (`core/query.py`'s
`classify_destructive`), not by DbGate's own UI, because DbGate's built-in
grid-delete confirmation dialog is never reached — SQL sent through this
harness runs directly in the query editor, bypassing it entirely.

```bash
cli-anything-dbgate --json query run 'DELETE FROM users WHERE id = 1'
# {"ok": false, "error": {"code": "destructive_refused", ...}}

cli-anything-dbgate --json query run --yes 'DELETE FROM users WHERE id = 1'
# proceeds
```

**As the agent driving this skill, never pass `--yes` on your own
initiative.** Only pass it after the user has explicitly confirmed, in this
conversation, that they want that specific write to run in that database —
show them the exact SQL first. If the user's request is ambiguous about
scope ("delete the test users" — which ones?), resolve it with a SELECT
first and confirm the resulting row count/target with the user before
building the DELETE.

`--dry-run` prints the classification and the statement without activating
the app at all — use it to show the user what would run before asking for
confirmation:

```bash
cli-anything-dbgate --dry-run --json query run 'DELETE FROM users'
# {"ok": true, "result": {"destructive": true, "keyword": "DELETE", "sql": "...", "executed": false}}
```

## Failure modes

| `error.code` | Meaning | Action |
|---|---|---|
| `accessibility_denied` | terminal lacks assistive access | grant it; under tmux `tmux kill-server` |
| `dbgate_not_running` | main process not found | `open -a DbGate` first |
| `dbgate_not_frontmost` | DbGate didn't come to (or stay in) the foreground; no further keys were sent | bring it forward and retry once |
| `dbgate_no_window` | DbGate is running with no window (normal after a cold launch) | ask the user to open a window and connect, then retry |
| `database_not_switched` | the window title never showed the database after Cmd+D; Escape was sent, no SQL pasted | the database must be in the Cmd+D recent list — ask the user to open it once in DbGate |
| `result_not_copied` | the result grid wasn't copied (on 6.4: always — see Status); **the statement may have run** | don't report "no rows"; tell the user, and check in DbGate before re-running anything |
| `write_refused` | a write without `--yes` | confirm the exact SQL and database with the user, then pass `--yes` |
| `element_not_found` | an expected AX element is missing | usually a stale menu/UI-state assumption, not a permissions problem |
| `ax_timeout` | an `osascript` call exceeded its budget | retry; check the display isn't locked |
| `applescript_error` | uncategorised AppleScript failure | read the message |
| `destructive_refused` | DELETE/TRUNCATE/DROP without `--yes` or confirmation | confirm with the user first, then pass `--yes` |
| `no_database` | no active database and none passed via `--db` | `db switch <name>` first |

## Limitations (see the package `README.md` for the full list)

- Query-finished detection is a fixed settle delay, not a real signal.
- Result-grid TSV parsing is conservative: split on literal tabs/newlines,
  no reconstruction of embedded tab/newline values inside a cell.
- **Reading results does not work on DbGate 6.4** (see Status). Making it
  work needs focus moved into the result grid — an Accessibility click, not
  a shortcut — which is not implemented.
- `--yes` is all-or-nothing per call: it allows every write in the script.
  An `UPDATE` without a `WHERE` clause is not singled out; confirm the
  `WHERE` with the user before passing `--yes`.
- The affected-row count DbGate shows after a write is never read.

## Related

- `~/.claude/skills/tl-run-dbgate-sql-mac/harness/DBGATE.md` — full spec: why GUI automation
  (not an API), verified DbGate command ids/shortcuts, the query
  round-trip, and the destructive-statement gate design.
- `~/.claude/skills/tl-run-dbgate-sql-mac/SKILL.md` — the user-facing skill that wraps
  this tool: detects the OS, turns a natural-language database request into
  the calls above, and confirms every write with the user before ever
  passing `--yes`.
- The package layout and `utils/ax.py` conventions follow the same command-palette
  harness pattern. That sibling package is not part of this copy.
