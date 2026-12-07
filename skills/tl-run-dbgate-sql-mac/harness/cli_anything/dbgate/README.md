# cli_anything.dbgate

Stateful CLI that drives **DbGate.app** on macOS through Accessibility
(command palette + clipboard), the same [`cli-anything`](https://github.com/HKUDS/CLI-Anything)
methodology (command palette plus clipboard). There is no local HTTP API to call —
see [`DBGATE.md`](../../DBGATE.md).

## How to run

Installation-free. From `~/.claude/skills/tl-run-dbgate-sql-mac/harness`:

```bash
PYTHONPATH=. python3 -m cli_anything.dbgate app doctor
```

Do **not** `pip install` this tree. There is no install step; run the module in place.

`cli-anything-dbgate` in the examples below is shorthand for
`PYTHONPATH=. python3 -m cli_anything.dbgate` from that directory.

## Doctor prerequisites

`app doctor` checks, in order:

| Check | Notes |
|---|---|
| `dbgate_installed` | `/Applications/DbGate.app` binary present |
| `dbgate_running` | main process matched by exact binary path |
| `accessibility_granted` | System Events can read a menu bar (needs TCC) |
| `has_recent_connection` | **not independently verifiable** without Cmd+D; reported `ok=True` with an honest detail. Confirm the switcher lists at least one recent database. Application Support files are not inspected. |

v1 does **not** implement `display_awake`. A locked/sleeping display can
drop keystrokes silently.

The `accessibility_granted` doctor probe can succeed while a full query
round-trip is still unverified — this session did not drive `query run`
against a live connection. If `osascript` reports `-1719`, grant
Accessibility and, under tmux, run `tmux kill-server` so the grant
attaches to the controlling process.

## Examples

SELECT search:

```bash
cli-anything-dbgate db switch mydb
cli-anything-dbgate query run 'SELECT * FROM users LIMIT 10'
```

INSERT:

```bash
cli-anything-dbgate query run --db mydb \
  "INSERT INTO users (name) VALUES ('ada')"
```

UPDATE:

```bash
cli-anything-dbgate query run \
  "UPDATE users SET name = 'ada' WHERE id = 1"
```

DELETE is refused without `--yes` (or an interactive table-name confirm):

```bash
cli-anything-dbgate query run 'DELETE FROM users WHERE id = 1'
# error: destructive_refused: ...
cli-anything-dbgate query run --yes 'DELETE FROM users WHERE id = 1'
```

`--dry-run` on DELETE prints the classification and **does not** activate
the app or send keystrokes:

```bash
cli-anything-dbgate --dry-run --json query run 'DELETE FROM users'
# {"ok": true, "result": {"destructive": true, "keyword": "DELETE",
#   "sql": "...", "executed": false}}
```

`--dry-run` on `db switch` / `query run` never activates DbGate. It also
suppresses the session write (`~/.cli-anything/dbgate/session.json`).

SQL may be read from a file with `@`:

```bash
cli-anything-dbgate query run @~/tmp/q.sql --db mydb
```

REPL (default when no subcommand is given):

```bash
cli-anything-dbgate
# dbgate> query run --db mydb 'SELECT 1'
```

## Limitations

- **Clipboard is overwritten** twice per query: first with the SQL, then
  with the result TSV (`dataGrid.copyToClipboard`).
- **TSV parsing is conservative.** Lines split on `\\n`, cells on a
  literal tab. Quoting / embedded newline-or-tab reconstruction is
  unverified and is not implemented.
- **Destructive classifier** flags a script when any top-level statement
  is `DELETE` / `TRUNCATE` / `DROP`, including `WITH ... DELETE`.
  Semicolons inside `'...'` / `"..."`, `--` line comments, and `/* */`
  block comments are not statement boundaries. `#` is not treated as a
  comment.
- Query-finished is a fixed 1.5s settle; there is no reliable AX signal.
- No unverified focus-move onto the result grid before copy.
