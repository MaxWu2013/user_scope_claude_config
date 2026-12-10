---
name: tl-resolve-obsidian-doc
description: "Default home for the user's documents - the Obsidian vault at ~/workplace/project/Obsidian_doc (vault \"Obsidian_doc\"). Use whenever the user mentions, asks to find, open, read, summarize or edit a document, note, plan or spec without saying where it is; pastes an obsidian://open?vault=...&file=... link; gives a vault-relative path like 10_projects/plan/openclaw/<note> (with or without .md); gives an absolute path inside that vault; or asks to save/write a new document without naming a location. Also use when adding, moving, renaming or deleting notes in that vault and keeping INDEX.md and folder maps up to date. Refreshes the vault to the latest upstream commit (safe fast-forward only) before every lookup or search. Explicit locations elsewhere always win."
---

# Obsidian_doc, the default document vault

## When this applies / when not

Use this when the user mentions, asks to find, open, read, summarize, or edit a document, note, plan, or spec without saying where it is. The vault is `~/workplace/project/Obsidian_doc` (vault name `Obsidian_doc`). Also use it when adding, moving, renaming, or deleting notes there.

An explicit location outside that vault wins: use that path directly and turn vault defaults off. Other vault names in an obsidian URI are not mapped here.

## Helper

Run the helper by its full path. Every command prints one JSON object on stdout. `rules`, `plan-add`, `plan-remove`, `plan-move`, and `index-check` only report a plan; they do not write files.

```bash
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py refresh
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve '<reference>'
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py find '<query>'
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py save-path '<name>'
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py rules
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py plan-add '<rel>' --title '<title>' --description '<text>'
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py plan-remove '<rel>'
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py plan-move '<rel>' '<new-rel>'
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py index-check
```

| Exit | Meaning |
| --- | --- |
| 0 | Ok |
| 1 | Usage or internal error |
| 2 | Freshness cannot be guaranteed |
| 3 | Reference not resolved: missing, ambiguous, other vault, outside vault for save, or target exists |

`--vault` defaults to `~/workplace/project/Obsidian_doc`. `--vault-name` defaults to that directory's basename.

## Getting the vault path (for other tools)

Run `python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py root` and read `"vault"`. It never refreshes; use `refresh` when the content must be current.

## Every lookup or search refreshes first

`resolve`, `find`, `save-path`, `rules`, `plan-add`, `plan-remove`, `plan-move`, and `index-check` refresh automatically. For any other search over the vault (Grep, rg), run `refresh` immediately before that search, every time, not once per session. There is no `--no-refresh` flag. `find '<query>' --content` searches text in `.md`, `.canvas`, `.base`, and `.txt` files.

## If refresh fails (exit 2)

Tell the user plainly that the latest commit could not be guaranteed and why (`status`: `dirty_behind`, `diverged`, `detached_head`, `no_upstream`, `fetch_failed`, `merge_failed`, `in_progress_operation`), and stop. Only with the user's explicit permission rerun with `--allow-stale` and label every answer from it as possibly stale. Never fix it by reset, rebase, stash, force pull, discarding edits, or deleting untracked files.

## Resolving references

Always quote the reference as one shell argument.

```bash
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve 'obsidian://open?vault=Obsidian_doc&file=10_projects%2Fplan%2Fopenclaw%2F2026-11-10-pty-bridge-v3-s2-interaction-projector-spec'
```

```bash
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve '0_projects/plan/openclaw/2026-11-10-pty-bridge-v3-s2-interaction-projector-spec'
```

That relative path is literal. If it is `missing`, show `suggestions` and ask. Never silently correct `0_projects` to `10_projects`.

```bash
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve '~/workplace/project/Obsidian_doc/10_projects/plan/openclaw/2026-11-10-pty-bridge-v3-s2-interaction-projector-spec.md'
```

`ambiguous`: show `candidates` and ask. `missing`: say so and offer `suggestions`. Never invent a path. Anchors: after reading the file, jump to the heading, or to the `^block` id when `anchor_type` is `block`.

## Never launch Obsidian

Never launch Obsidian or any other application.

## Adding, moving or removing notes (follow the vault's rules)

1. Refresh happens through the helper commands. First run `rules` and read the listed rule files (`naming-rules.md` and any other listed rule file) and the relevant part of `INDEX.md` before deciding. If the vault rules differ from this skill, the vault rules win.
2. **Add.** `save-path` (or an explicit `--dir`), then `plan-add <rel> --title ... --description ...`. Fix the file name so `naming` is ok before writing; if the user insisted on a non-conforming name, ask. Write the note, insert `index_entry` in `INDEX.md` after `insert_after_line` (create `suggested_heading` in INDEX style when `section_exists` is false), set the `**Updated:**` date to today (`updated_line`), and update every listed `folder_maps` note in its own table format.
3. **Move or rename.** `plan-move`, then `git mv` if the file is tracked, otherwise `mv` (never overwrite; stop on `exists`). Update the INDEX entry (path, and section if the folder changed) from `new_index_entry` and `new_index_section`, update every `backlinks` hit (Obsidian only rewrites links in its GUI), update `folder_maps`, and bump `**Updated:**`.
4. **Remove.** Always confirm with the user first and ask archive versus delete, offering `archive_options` (the vault has no fixed rule; past practice archived placeholders to `50_archive/legacy/`). Archive is a move, as above. Delete tracked files with `git rm` (never `rm -rf`). Then remove the INDEX entry, add a dated line to INDEX's refactor log (`## Refactor Log (<today>)`, creating today's section if it is absent) listing what was moved or deleted, add a row to any folder map `## Deleted` table with the date, the note, and the `last_commit` hash, and report `backlinks` that now dangle (ask before editing other notes' text).
5. Never commit or push. Tell the user the vault's hourly auto-sync (`scripts/hourly-auto-sync.sh`) will commit and push these changes within about an hour, so a mistaken change should be fixed promptly.
6. `index-check` is an audit. Report its findings (`missing_from_index` and `dead_index_links`). Only fix entries for files you touched unless the user asks for a full index update.

## Saving

No location given: plan with `save-path` (vault root by default). Follow vault `naming-rules.md`: lowercase kebab-case `topic-slug.md`, optional `YYYY-MM-DD-` prefix, optional `.zh.md` or `.en.md`. An explicit folder is `--dir`.

```bash
python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py save-path '<name>' --dir '<folder>'
```

`save-path` does not create the file. When refresh succeeded and status is `available`, write it with the Write tool. `exists`: ask before overwriting. Do not `git add`, commit, or push unless the user asks.

## Tests

```bash
python3 -I -B -m unittest discover -s ~/.claude/skills/tl-resolve-obsidian-doc/tests -v
```

Tests use temporary git repositories only, never the live vault.
