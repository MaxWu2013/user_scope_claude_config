---
name: tl-resolve-obsidian-doc
description: "Default home for the user's documents - the Obsidian vault at ~/workplace/project/Obsidian_doc (vault \"Obsidian_doc\"). Use whenever the user mentions, asks to find, open, read, summarize or edit a document, note, plan or spec without saying where it is; pastes an obsidian://open?vault=...&file=... link; gives a vault-relative path like 10_projects/plan/openclaw/<note> (with or without .md); gives an absolute path inside that vault; or asks to save/write a new document without naming a location. Refreshes the vault to the latest upstream commit (safe fast-forward only) before every lookup or search. Explicit locations elsewhere always win."
---

# Obsidian_doc, the default document vault

## When this applies / when not

Use this when the user mentions, asks to find, open, read, summarize, or edit a document, note, plan, or spec without saying where it is. The vault is `~/workplace/project/Obsidian_doc` (vault name `Obsidian_doc`).

An explicit location outside that vault wins: use that path directly and turn vault defaults off. Other vault names in an obsidian URI are not mapped here.

## Helper

Run the helper by its full path. Every command prints one JSON object on stdout.

```bash
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py refresh
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve '<reference>'
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py find '<query>'
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py save-path '<name>'
```

| Exit | Meaning |
| --- | --- |
| 0 | Ok |
| 1 | Usage or internal error |
| 2 | Freshness cannot be guaranteed |
| 3 | Reference not resolved: missing, ambiguous, other vault, outside vault for save, or target exists |

`--vault` defaults to `~/workplace/project/Obsidian_doc`. `--vault-name` defaults to that directory's basename.

## Every lookup or search refreshes first

`resolve`, `find`, and `save-path` refresh automatically. For any other search over the vault (Grep, rg), run `refresh` immediately before that search, every time, not once per session. There is no `--no-refresh` flag. `find '<query>' --content` searches text in `.md`, `.canvas`, `.base`, and `.txt` files.

## If refresh fails (exit 2)

Tell the user plainly that the latest commit could not be guaranteed and why (`status`: `dirty_behind`, `diverged`, `detached_head`, `no_upstream`, `fetch_failed`, `merge_failed`, `in_progress_operation`), and stop. Only with the user's explicit permission rerun with `--allow-stale` and label every answer from it as possibly stale. Never fix it by reset, rebase, stash, force pull, discarding edits, or deleting untracked files.

## Resolving references

Always quote the reference as one shell argument.

```bash
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve 'obsidian://open?vault=Obsidian_doc&file=10_projects%2Fplan%2Fopenclaw%2F2026-11-10-pty-bridge-v3-s2-interaction-projector-spec'
```

```bash
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve '0_projects/plan/openclaw/2026-11-10-pty-bridge-v3-s2-interaction-projector-spec'
```

That relative path is literal. If it is `missing`, show `suggestions` and ask. Never silently correct `0_projects` to `10_projects`.

```bash
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py resolve '/Users/wujincheng/workplace/project/Obsidian_doc/10_projects/plan/openclaw/2026-11-10-pty-bridge-v3-s2-interaction-projector-spec.md'
```

`ambiguous`: show `candidates` and ask. `missing`: say so and offer `suggestions`. Never invent a path. Anchors: after reading the file, jump to the heading, or to the `^block` id when `anchor_type` is `block`.

## Never launch Obsidian

Never launch Obsidian or any other application.

## Saving

No location given: plan with `save-path` (vault root by default). Follow vault `naming-rules.md`: lowercase kebab-case `topic-slug.md`, optional `YYYY-MM-DD-` prefix, optional `.zh.md` or `.en.md`. An explicit folder is `--dir`.

```bash
python3 -I /Users/wujincheng/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py save-path '<name>' --dir '<folder>'
```

`save-path` does not create the file. When refresh succeeded and status is `available`, write it with the Write tool. `exists`: ask before overwriting. Do not `git add`, commit, or push unless the user asks.

## Tests

```bash
python3 -I -m unittest discover -s ~/.claude/skills/tl-resolve-obsidian-doc/tests -v
```

Tests use temporary git repositories only, never the live vault.
