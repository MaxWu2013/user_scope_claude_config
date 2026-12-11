---
name: wf-draft-development-plan
description: Draft a real development plan for a feature from one of the templates in the Obsidian vault's SharedPlan/ folder ("PR review without code modification", "PR review and fix issues", "H5 PR review without code modification", "H5 PR review and fix issues", "APP sub-tasks implementation", "H5 sub-tasks implementation", "Lint rule sub-task implementation", or any new "Template - *.md"), filling every placeholder and saving it as SharedPlan/DevelopmentPlan/<feature>/<plan-name>.md. Lists the templates, picks one from the request or asks, collects the values (PR/issue numbers, Figma links, branches, sub-tasks) from the request and read-only gh lookups, asks once for anything missing, renders with a script, and indexes the new note. Use when asked to "draft/create/write a development plan", "make a plan from the template", "fill the PR review template for PR #N", "plan the sub-tasks for feature X", or /wf-draft-development-plan <feature> [template].
argument-hint: "<feature> [template] [PR/issue/Figma links...]"
---

# Draft a development plan

Arguments: `$ARGUMENTS`. Vault: `$OBSIDIAN_VAULT` or `~/workplace/project/Obsidian_doc`.

## What it produces

A note at `SharedPlan/DevelopmentPlan/<feature-slug>/<plan-slug>.md`. One folder per feature; several plans per feature are allowed. Default plan name: `<kind>` (`kind` is `template_for` without a leading `pazzy-`). Plan names never start with a date. For several plans of the same kind in one feature (e.g. one per lint rule) use a descriptive name such as the rule name (`avoid-collection-equality-checks`). Templates under `SharedPlan/Template - *.md` are never edited.

## Steps

1. Refresh the vault with `python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py refresh`. If it fails, stop and report; never reset, stash or force.
2. Run `S=~/.claude/skills/wf-draft-development-plan/scripts/dev_plan.py; python3 $S templates`. Pick the template that matches the request. If it isn't clear, ask with one AskUserQuestion listing the template titles.
3. Run `python3 $S placeholders <template>`, then collect the values from the user's message first. Then do read-only lookups. In the pazzy-app repo (`~/workplace/OlaChat/pazzy-app`), `gh pr view <n> --repo olachat/pazzy-app --json title,headRefName,body` gives the PR title and branch, and `gh issue view <n> --repo olaola-projects/pt-scrum --json title,body` gives issue titles. Export `GH_TOKEN=$(gh auth token -u jinchengwu-ola)` first, as the pazzy skills do. For H5 templates (`template_for` starting with `h5-`), run the PR lookup from `~/workplace/OlaChat/H5_repo/pt-zh-web-page` with `--repo olachat/pt-zh-web-page`. If gh fails, ask instead of guessing.
4. Ask once (one AskUserQuestion, or a short list in chat) for required values that are still missing. For optional sections (headings with "(optional)"), ask whether to fill or drop them; drop with `render --drop-section "<heading>"`. Inline "(optional)" bullets get "none" when not given. "Implement guide files (optional)" takes a Markdown bullet list (`- <path or link> — <what it covers>`); check each local path exists (vault-relative or absolute) before render. Table placeholders such as `{{sub-task rows ...}}` take whole table rows, one per line. `Acceptance criteria` is required: draft measurable "done when" bullets from the issue, PRD and the template's own tests/checks, and show them to the user before render. `PRIORITY` defaults to `P2 normal`. `REPO` (PR templates) defaults to `olachat/pazzy-app` for APP templates and `olachat/pt-zh-web-page` for H5 templates (`template_for` starting with `h5-`); use the repo of the PR the user gives. Never invent PR numbers, issue numbers, Figma links or branch names.
5. Pipe the values as JSON on stdin, never to a file: `jq -n --arg K 'v' ... '{...}' | python3 $S render --template <template> --feature <feature> --values - --dry-run` (or `printf '%s' '<json>' | ...`). Show the user the target path and any `unfilled` placeholders, then run the same pipe without `--dry-run`. If the target exists, ask before passing `--force`. Don't write the values to a file and don't use heredocs or `python -c` to get around the hooks.
6. Index the new note with tl-resolve-obsidian-doc: run `python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py plan-add '<vault_relative_path>' --title '<plan title>' --description '<one line>'`. Then give the `file-writer` agent the exact edits: insert `index_entry` after `insert_after_line` in INDEX.md (create `suggested_heading` first when `section_exists` is false), replace the `**Updated:**` line with `updated_line`, and add the note to every listed `folder_maps` note in its own table format. Main-thread Edit/Write of vault notes is blocked by a hook. If `plan-add` reports a naming problem, report it instead of renaming.
7. Report the path, the obsidian:// link, the values used (and where each came from: user, gh, default), and anything left unfilled. Don't commit; the vault's auto-sync commits.

## Rules

- No writes outside `SharedPlan/DevelopmentPlan/`, except the INDEX.md and folder-map updates in step 6. Templates are read-only.
- One plan per run unless asked for more.
- Keep the template's wording; only fill placeholders and drop sections.
- The user's own wording wins over gh lookups.

## Adding a template

Any new `SharedPlan/Template - <Title>.md` with `type: template` and `template_for:` frontmatter is picked up automatically.
