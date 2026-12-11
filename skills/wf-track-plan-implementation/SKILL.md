---
name: wf-track-plan-implementation
description: Create and maintain the implementation file for a development plan drafted by wf-draft-development-plan - a detailed, owner-approved roadmap plus a live handover record - at SharedPlan/ImplementPlan/<feature>/<plan-name>.impl.md in the Obsidian vault. Modes create (read the plan and the code, write the roadmap, get approval), update (step started/done, decision, blocker, question), pause (commit locally and write the handover before stopping), takeover (verify the recorded state and continue a half-done task) and finish (final summary, status done). Use before changing code for a plan, after every implementation step, before ending a session, when asked to "continue/take over this plan", "write the implementation file/roadmap for <plan>", "update implementation status", or /wf-track-plan-implementation <mode> <plan or impl path>.
argument-hint: "<create|update|pause|takeover|finish> <plan path | impl path>"
---

# Track a plan's implementation

Arguments: `$ARGUMENTS`. Vault: `$OBSIDIAN_VAULT` or `~/workplace/project/Obsidian_doc`.
Script: `S=~/.claude/skills/wf-track-plan-implementation/scripts/impl_file.py` (JSON out; exit 1 = error, `check` exit 2 = problems).
Format and rules: read `references/standard.md` once per session before writing. Skeleton: `assets/impl-template.md` (used by `init`).

The plan note is the requirement and is **never edited** by this skill. The implementation file holds the roadmap and the handover.
Plan `SharedPlan/DevelopmentPlan/<feature>/<plan-name>.md` → impl `SharedPlan/ImplementPlan/<feature>/<plan-name>.impl.md` (`python3 $S path <plan>`).
Code for a step goes to cursor-agent through `~/.claude/hooks/bin/cursor-run new <task> --impl <impl>`; its specs and results land in `SharedPlan/ImplementPlan/<feature>/<plan-name>/specs/` (created by cursor-run, never by hand).

These change **only through the script**: frontmatter `status`, `current_step`, `updated`, `updated_by`, `ref`; the Handover table; the Status and Commit cells of roadmap rows; the Progress log. Everything else is written with Edit: Approach, roadmap rows themselves (adding or changing a step), step blocks, Approval, Decisions, Open questions, Final summary, and `roadmap_revision` when the roadmap is re-approved. Run `python3 $S check <impl>` after every change; fix what it reports.

## create `<plan path>`

1. Refresh the vault: `python3 -I ~/.claude/skills/tl-resolve-obsidian-doc/scripts/obsidian_vault.py refresh`. Stop and report if it fails.
2. Read the plan note fully. Find the repo (Repo / Target / PR link section) and its local path; ask if unclear.
3. `python3 $S init <plan> --repo <local repo path> --base <base branch>`. For a PR review plan, where the PR branch is not checked out, add `--ref origin/<headRefName>` so the handover shows the PR head, not the local checkout. If it exists, stop: use `show` and ask whether to continue it instead (`--force` only if I say so).
4. Read the code the plan touches (real files and symbols, no guessing). Then write:
   - **Approach**: 3–8 lines; `D-nn` decisions and `I-nn` rules only if not already in the plan.
   - **Roadmap** table rows `| n | step | files | depends on | done when | todo | |` and one `### Step n — <name>` block each (*Do*, *Files*, *Check*, *Notes*). Small, one commit per step; every plan acceptance criterion covered; last step "Check acceptance criteria + DoD".
   - **Open questions** for anything only I can decide (`- **Q-01** … · blocking: yes|no · owner: … · status: open`).
5. `python3 $S status <impl> awaiting-approval`, then show me the roadmap and blocking questions and ask "Approve the roadmap in `<impl path>`?" (AskUserQuestion: approve / change). On "change": ask what to change, edit the file, run `check`, and ask again. Don't continue until approved.
6. On approval, write my words verbatim under **Approval** (`- Roadmap approved: "<words>" — <date>, revision <n>`), then `python3 $S status <impl> in-progress` and `python3 $S handover <impl> --next "Start step 1" --verify "<first check command>"`.
7. Index the file like wf-draft-development-plan step 6: `obsidian_vault.py plan-add '<vault_relative_path>' --title '<title> — implementation' --description '<one line>'`, then have the `file-writer` agent insert `index_entry` after `index_section.insert_after_line` in INDEX.md (create `index_section.suggested_heading` first when `section_exists` is false), replace the `**Updated:**` line with `updated_line`, and update every listed folder map.
8. Report the path and obsidian link.

## update `<impl>` (during implementation)

| Event | Do |
|---|---|
| Start step n | `python3 $S step <impl> n --status doing`; `handover --now "<what>" --next "<action>"` |
| Hand step n to cursor-agent | `~/.claude/hooks/bin/cursor-run new <task> --impl <impl>`; write the spec at the printed path; `~/.claude/hooks/bin/cursor-run <spec>`; then `python3 $S log <impl> --note "step n spec: <vault-relative spec path>, result: <status>"` |
| Finish step n | commit; `python3 $S step <impl> n --status done --commit <sha> --result "<test result>"`; `handover --next "<next step>" --verify "<command>"`; fill the step's *Notes* if useful |
| L1 decision | note under **Decisions and deviations** only if non-obvious |
| L2 decision (new dependency, abstraction, layout) | ask me first; then record it with "approved by me" |
| Change of scope / acceptance criteria (L3) | stop; ask me; I change the plan |
| Roadmap change after approval | ask me; on yes, edit the roadmap, bump `roadmap_revision` by editing frontmatter, record approval and a Decisions line |
| Blocker | `python3 $S status <impl> blocked --note "<why>"`; `handover --blockers "<what, waiting on whom>"`; add an open question if I must answer |
| Blocker cleared | `status <impl> in-progress`; `handover --blockers none` |
| Anything else worth keeping | `python3 $S log <impl> --note "<text>"` |

## pause `<impl>` (before stopping: end of session, context running out, hand-over)

1. Commit the work in progress locally on the task branch (`wip(<plan-name>): step n in progress`), **never push**. If the repo forbids WIP commits, leave it uncommitted; `handover` records the files. The session that finishes the step folds the WIP commit into the step's own commit (`git commit --amend` or a squash) before `step … --status done`, so the plan's one-commit-per-step rule holds.
2. `python3 $S handover <impl> --now "<exactly what is half done>" --next "<one concrete action>" --verify "<command that proves the state>" --watch "<traps found>"`.
3. `python3 $S check <impl>` and report the handover to me.

## takeover `<impl or plan>`

1. `python3 $S show <impl>`; read **Handover**, the plan note, **Approach**, open questions and the last log lines.
2. In the repo: if the current working tree has changes that are not the recorded ones, stop and ask before switching. If the frontmatter has `ref`, do not check anything out; run `git fetch` for that ref and confirm `git rev-parse --short <ref>` matches the sha in *Branch @ last commit*. Otherwise check out the recorded branch and confirm the short HEAD matches *Branch @ last commit*. In either case confirm `git status` matches *Uncommitted work*.
3. Run *Verify before continuing*.
4. Any mismatch or failure: stop and report it; don't guess or repair silently.
5. `python3 $S log <impl> --event "taken over" --note "by <who>"`, then continue from *Next action* using **update**.

## finish `<impl>`

1. Confirm every plan acceptance criterion and Definition of Done item holds (the last roadmap step).
2. Write **Final summary**: 3–5 lines — what was built, PR link, tests and results, anything left open.
3. `python3 $S handover <impl> --now "done" --next "none"`, then `python3 $S status <impl> done` (refused while steps are unfinished).
4. `python3 $S check <impl>` must pass. Report the summary.

## Rules

- Never edit the plan note, the templates or anything outside `SharedPlan/ImplementPlan/` (plus INDEX.md / folder maps in create step 7). The `<plan-name>/specs/` folder is written only by cursor-run and the session writing a spec there.
- Never start code changes before the roadmap is approved (status `in-progress`).
- Never push, merge or change the plan's scope from this skill.
- If the script refuses or `check` fails, fix the file or ask; never bypass it by editing structured parts by hand.
