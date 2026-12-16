---
name: wf-format-markdown
description: "Write, create, edit, format and lint Markdown files with markdownlint-cli2 through the bundled format_markdown.py (fix in place, check, or stdin→stdout formatting of a new draft), respecting project markdownlint config and falling back to a bundled default. Use when asked to write/create/format/lint/clean up a .md file, fix markdownlint warnings like MD022/MD032/MD040, \"format this markdown\", or invoked as /wf-format-markdown [files...] [--check]."
argument-hint: "[files...] [--check to only report]"
---

# Format Markdown

## Helper

Call by full path (Python 3 stdlib only; `python3 -I`):

```bash
python3 -I ~/.claude/skills/wf-format-markdown/scripts/format_markdown.py <check|fix|stdin> ...
```

- `check FILE...` — lint only.
- `fix FILE...` — `--fix` in place, repeated until the file stops changing (max 3 passes), then a plain run; the JSON is the last run.
- `stdin [--path-hint FILE]` — `--format`: stdin Markdown in, formatted Markdown on stdout (stdout is Markdown only; JSON on stderr).
- `--allow-npx` — if `markdownlint-cli2` is not installed, run `npx --yes markdownlint-cli2@0.24.2`.

Prints one JSON object on stdout (`check`/`fix`; `stdin` puts it on stderr). Each run includes `evidence` mapping every requested file to `checked`, `ignored`, or `unverified`. Top-level `all_checked` is true only when every requested file is `checked`. Exit codes:

| Code | Meaning |
|---|---|
| 0 | clean and every file has evidence `checked` |
| 1 | lint issues |
| 2 | tool failure or check modified a file (restored) |
| 3 | tool missing |
| 4 | a file was ignored or could not be verified as checked (not a pass) |
| 64 | usage / missing file |

## Workflow

1. Determine target files, dialect, project instructions and markdownlint config. Change only the files the user asked for. Respect project config (rules, overrides, ignores, custom rules); never edit it or disable rules to obtain a pass.
2. Create and edit Markdown only through the route the active policy permits: normally Write for new files and Edit for existing ones; if hooks route document edits elsewhere (e.g. a document-writer agent), use that route. Never use shell redirects, heredocs, `tee`, `sed -i` or scripts to get around a writing restriction. `stdin` mode is only for integrations/pipelines whose input and output handling is permitted; never use it to create a file through a shell redirect.
3. Run `fix <files>` only if the active policy permits this session to modify those files. `fix` rewrites files from a script, which hooks may not see; if the policy routes this session's document edits elsewhere or denies them, treat `fix` as not permitted. If a hook rejects `fix`, do not retry through another command or wrapper. Fallback (also used when `fix` is not permitted): `check`, apply the needed changes through the permitted editing route, `check` again.
4. Run `check <files>` after automatic fixes or approved manual edits. With `--check` in the invocation arguments, run only `check` and report; never modify files.
5. If `check` reports lint issues, make one focused set of manual edits, then run `check` once — that is one round. At most two rounds. If issues remain after round two, stop and report the remaining rule IDs, file:line locations and diagnostics; do not claim a pass.
6. On exit 2, 3 or 64 stop the loop and report the exit code and the relevant JSON/stderr; it is not a lint pass. Retry only after identifying and correcting a specific, legitimate cause (e.g. a mistyped path, npx approved for a missing tool). Never change flags to get past a hook, ignore project config, widen the file scope or suppress failures. If the cause is unclear, stop and report.
7. Report a pass only when `check` exited 0 and `all_checked` is true with every requested file `checked` in `evidence`. Exit 4 (ignored/unverified) is never a pass: report which files and why. Report the command(s), config used and final exit code.

## Tool missing (exit 3)

Ask once (AskUserQuestion) whether to use `npx --yes markdownlint-cli2@0.24.2` (downloads the package). If yes, rerun with `--allow-npx` for the rest of the session. If no, print:

- `npm install -g markdownlint-cli2`
- `brew install markdownlint-cli2`

and report that lint was not run. Do not install anything globally yourself.

## Default rules

`assets/default.markdownlint-cli2.jsonc` is used only when no project config is found walking from the file up to the project root (`.git` or `package.json`). It enables `default`, ATX headings, dash lists, 2-space list indent, `MD013` off, `MD024` siblings only, ordered-list style `one_or_ordered`, inline HTML (`MD033`) and first-line H1 (`MD041`) off, fenced/backtick/underscore/asterisk styles.

## Common issues

- **MD022** — blank lines around headings (`--fix` can repair).
- **MD021** — spaces inside closed ATX headings (`## Title ##`); check project settings.
- **MD031 / MD032** — blank lines around fences and lists (`--fix` can repair).
- **MD040** — fence language; **not** auto-fixable, set it by hand.
- **MD013** — line length; **not** auto-fixable; do not break URLs, tables or code. Off in the skill default.
- **MD024 / MD036 / MD041** — **not** auto-fixable.

The project may customize or disable any of these. markdownlint is a linter with fixes for some violations, not a full formatter. Reference: https://github.com/DavidAnson/markdownlint-cli2
