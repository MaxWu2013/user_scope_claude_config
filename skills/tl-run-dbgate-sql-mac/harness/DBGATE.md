# DbGate automation — verified spec

Source of truth for the `cli_anything/dbgate` harness (built with the same
[`cli-anything`](https://github.com/HKUDS/CLI-Anything) command-palette
methodology as the earlier Figma harness).
**Read this before changing the harness.**

> **macOS only**, same constraint as the Figma harness. DbGate must be running,
> with the dev connection already configured in the app (the user sets this up
> once, manually, in DbGate itself — the harness never creates or stores
> credentials).

---

## Why GUI automation, not an API client

DbGate.app (`/Applications/DbGate.app`, confirmed installed, Electron 6.4.0)
looks at first glance like it should expose a local HTTP API — its
`Info.plist` carries `NSAppTransportSecurity` exceptions for `127.0.0.1` and
`localhost`, which is exactly what a local API server needs. Verified this is
a red herring:

- `ps aux` while the app is running shows two forked `packages/api/dist/bundle.js`
  helper processes (`serverConnectionProcess`, `databaseConnectionProcess`) —
  these are DbGate's per-connection database drivers, forked as child
  processes and talking to the main process over **Electron IPC**, not TCP.
- `lsof -iTCP -sTCP:LISTEN` while the app is running shows **no port owned by
  any DbGate process**. The ATS exceptions are unused boilerplate from
  DbGate's shared codebase (the same source also ships a server/Docker
  deployment mode that *does* listen on HTTP — `packages/web/public/{login,
  admin-login,set-admin-password}.html` are artifacts of that other mode, not
  reachable from the desktop app).

Conclusion: there is no network surface to call into. Automation must drive
the live GUI, same as Figma — but DbGate's UI is plain Chromium DOM (no WebGL
canvas), and — the key difference from Figma — it ships a **command palette**
(`F1`) that invokes any registered command by fuzzy name match. That turns
"find a button and click it" into "type the command's name and press Enter",
which is far more robust than coordinate clicks or deep AX-tree walks.

Verified by extracting `app.asar` (`Contents/Resources/app.asar`, `npx asar
extract`) and grepping `packages/web/public/build/bundle.js` — this is
DbGate's real minified frontend, so string literals in it (command ids,
`keyText` bindings) are ground truth, not guesses.

---

## Automation surface

| Concern | Mechanism | Needs Accessibility permission? |
|---|---|---|
| Activate app | `osascript -e 'tell application "DbGate" to activate'` | No |
| Send keystrokes (open command palette, paste, execute) | `System Events` via `osascript` | **Yes** |
| Put SQL text into the app | `pbcopy` (build the clipboard content ourselves) then `Cmd+V` | pbcopy: no. The paste keystroke: yes |
| Read query/grid results back out | run `dataGrid.copyToClipboard` via the command palette, then `pbpaste` | pbpaste: no. Triggering the copy: yes |

So exactly one capability gates everything: **Accessibility access for the
process sending the keystrokes** (same prerequisite as the Figma harness's
`accessibility_granted` doctor check — grant it under *System Settings →
Privacy & Security → Accessibility*; under tmux the grant needs `tmux
kill-server` to take effect, per the Figma harness's own finding).

Deliberately **not** using: raw AX-tree reads of the results grid (DbGate's
grid is virtualized — the accessibility tree may only materialize visible
rows, which is silently wrong for anything larger than one screen, rather
than cleanly failing); CGEvent coordinate clicks (unnecessary — the command
palette replaces essentially every click this harness needs); and DbGate's
native "Export" dialog (`Cmd+E` / `sqlDataGrid.export`) — it opens a native
macOS save-file panel, which would need its own AX automation for no benefit
over the clipboard route.

---

## Verified command ids and shortcuts

(all confirmed present in `packages/web/public/build/bundle.js`; `keyText`
values are DbGate's own literal strings)

| Command id | Shortcut | Effect |
|---|---|---|
| `commandPalette.show` | `F1` | Opens the command palette — the primary control surface |
| `new.query` | `Cmd+T` | New SQL query tab, bound to whatever database is currently active |
| `database.switch` | `Cmd+D` | "Switch to recent database" — lists recently opened connections/databases |
| `query.execute` (whole script) | `F5` or `Cmd+Enter` | Runs the full editor contents |
| `query.executeCurrent` | `Cmd+Shift+Enter` | Runs only the statement under the cursor |
| `dataGrid.copyToClipboard` | *(palette only, no default binding)* | Copies the grid's current selection as tab-separated text with a header row |
| `dataGrid.insertNewRow` | *(palette only)* | Inserts a blank editable row into an open data grid |
| `dataGrid.deleteSelectedRows` | *(palette only)* | DbGate's own grid-delete, which shows its own confirmation dialog — **not used** by this harness; see the delete design below |
| `edit.selectAll` | `Cmd+A` | Select all — used both for clearing the query editor and for selecting all result rows before copy |

`new.query`'s "currently active database" behavior means every mutating
command in this harness starts with an explicit `database.switch` (or
sidebar navigation, as a fallback) rather than trusting whatever tab last had
focus — silently running SQL against the wrong database is a much worse
failure mode than a slower CLI.

---

## Query round-trip (the only real workflow)

1. Activate DbGate.
2. `database.switch` (Cmd+D) → type/select the target connection+database.
3. `new.query` (Cmd+T) → focus lands in a blank SQL editor.
4. `edit.selectAll` + Delete → guarantee an empty editor (defensive; `new.query`
   should already be blank, but never assume).
5. `pbcopy` the SQL text from our side, then `Cmd+V` in the editor. (Never
   type SQL character-by-character via `keystroke "..."` — AppleScript string
   escaping for arbitrary user SQL, quotes, and newlines is exactly the kind
   of fragile surface this avoids.)
6. `Cmd+Enter` to execute; poll/settle (fixed short sleep for v1 — no
   reliable "query finished" signal was found without deeper AX work).
7. `Cmd+A` inside the result grid, then open the command palette and run
   `dataGrid.copyToClipboard`.
8. `pbpaste`, parse the tab-separated result (header row + data rows) into
   the CLI's `--json` shape.

`search` (SELECT), `insert` (INSERT), and `edit` (UPDATE) all use this exact
same round-trip — they differ only in the SQL text placed on the clipboard in
step 5. `insert`/`edit` don't have meaningful "result rows" beyond DbGate's
own status text, but the same copy step is harmless and gives a consistent
success signal.

---

## Delete: hard confirmation gate

DbGate's own grid-delete (`dataGrid.deleteSelectedRows`) has a built-in
confirmation dialog — but this harness never reaches it, because DELETE goes
through the same typed-SQL round-trip as everything else (step 5 above),
which bypasses that dialog entirely. That means confirmation has to be
enforced **in the CLI itself**, not assumed from the app:

- Any statement whose first keyword (case-insensitive, ignoring leading
  comments/whitespace) is `DELETE`, `TRUNCATE`, or `DROP` is classified as
  destructive.
- A destructive statement is refused unless the caller passes `--yes`
  (non-interactive/scripted use) **or**, in an interactive terminal, retypes
  the exact table name at a confirmation prompt that echoes the full SQL
  first.
- `--dry-run` on a destructive statement prints the classification and the
  statement without ever touching the app.
- This classification logic is pure Python (no GUI dependency) and must have
  its own unit tests — it's the one part of this harness that's fully
  testable without a running DbGate instance or Accessibility access.

---

## Doctor checks (`app doctor`, mirrors the Figma harness's five checks)

| Check | Why |
|---|---|
| `dbgate_installed` | `/Applications/DbGate.app` present |
| `dbgate_running` | `ps aux` shows the main `DbGate` process — no headless mode |
| `accessibility_granted` | every keystroke-sending command needs assistive access |

A locked/sleeping display silently drops keystrokes — the same failure shape
as Figma's black captures — but v1 does **not** implement Figma's
screenshot-based `display_awake` probe (that machinery is a PNG decoder
whose only job elsewhere is detecting an all-black capture; this harness
never takes a screenshot, so duplicating it isn't justified yet). Documented
as a known gap: an unattended run against a locked screen fails silently
rather than with a clear diagnostic. `has_recent_connection` — `database.switch`
(Cmd+D) must list at least one recent database — otherwise there is nothing to
point `new.query` at — stands in for it as the harness's actual doctor check.

---

## Layout

```
~/.claude/skills/tl-run-dbgate-sql-mac/harness/
├── DBGATE.md             # this file — verified spec, source of truth
└── cli_anything/
    └── dbgate/
        ├── dbgate_cli.py  # CLI entry point + REPL
        ├── core/
        │   ├── app.py     # lifecycle + doctor()
        │   ├── session.py # session state (active connection/database)
        │   └── query.py   # the round-trip above + destructive-statement gate
        ├── utils/
        │   ├── ax.py      # osascript activation + System Events keystrokes
        │   └── clipboard.py  # pbcopy / pbpaste + TSV parsing
        ├── skills/SKILL.md    # packaged compatibility copy for agents
        └── tests/
            ├── TEST.md
            └── test_core.py  # unit tests — focused on the destructive-statement
                               # classifier and TSV parsing, which need no GUI
```

## Related

- `~/.claude/skills/tl-run-dbgate-sql-mac/SKILL.md` — the user-facing skill: detects the
  current OS, picks this tool when on macOS, and turns a natural-language
  database request into the CLI calls above (with the delete gate enforced
  again at the skill-instruction level, not just in the CLI).
- The structure and conventions follow the earlier Figma harness. That package
  is not part of this copy.
