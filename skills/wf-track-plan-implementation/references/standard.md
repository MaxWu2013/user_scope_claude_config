# Implementation file standard (v1)

Every development plan made by `wf-draft-development-plan` gets one **implementation file**. It answers two questions and nothing else:

1. **Roadmap** — how exactly will this plan be implemented, step by step?
2. **Handover** — if the work stops halfway, can someone (the owner or another agent) pick it up and continue without asking the previous worker anything?

The plan note stays the requirement (what and why). The implementation file is the how and how far.

## 1. Rules

| # | Rule |
|---|---|
| R1 | **One implementation file per plan file**, created before any code change. |
| R2 | **Don't copy the plan.** Link to it; repeat nothing from the issue, PRD, Figma or plan note. |
| R3 | **The roadmap is written before any code change** and approved by the owner. Code starts only after approval. |
| R4 | **Every step is takeover-ready**: someone who only reads this file and the plan can do the step and check it is done. |
| R5 | **Update after every step, before every stop, and on every blocker or decision.** An out-of-date file is a bug. |
| R6 | **Handover is overwritten, the log is appended.** *Handover* always shows the state now; *Progress log* keeps history. |
| R7 | **Nothing is only in someone's head or chat.** Decisions, deviations and open questions go into the file. |
| R8 | **Agents never change the plan's scope.** A step that would change scope or the plan's acceptance criteria stops and asks the owner. |

## 2. Location and name

Plan: `SharedPlan/DevelopmentPlan/<feature>/<plan-name>.md`
Implementation file: `SharedPlan/ImplementPlan/<feature>/<plan-name>.impl.md`
(same `<feature>` folder name and same `<plan-name>` stem as the plan).

## 3. Status values

| File status | Meaning |
|---|---|
| `drafting` | Roadmap being written |
| `awaiting-approval` | Roadmap done, waiting for the owner |
| `in-progress` | Approved, being implemented |
| `blocked` | Waiting on the owner or someone else (see Handover) |
| `done` | All steps done or skipped, acceptance criteria and DoD checked |
| `abandoned` | Stopped on purpose (reason in log) |

Step status: `todo` · `doing` · `done` · `blocked` · `skipped` (with reason).

## 4. Sections (in this order)

1. **Handover** — table, read first when taking over: Status, Branch @ last commit, Uncommitted work, Done, Now, Next action, Verify before continuing, Blockers, Watch out.
2. **Approach** — 3–8 lines on how the solution works and why; key decisions (`D-nn`: chosen — because — rejected) and rules that must not break (`I-nn`: rule — check), only those not already in the plan.
3. **Roadmap** — table `# | Step | Files | Depends on | Done when | Status | Commit`, then one `### Step n — <name>` block per step with *Do*, *Files*, *Check*, *Notes*.
4. **Approval** — the owner's approval, recorded verbatim with date and roadmap revision.
5. **Decisions and deviations** — `<date> · L1/L2/L3 · what · why · approved by`.
6. **Open questions** — `Q-nn <question> · blocking: yes/no · owner · status`.
7. **Progress log** — append only, newest last: `<YYYY-MM-DD HH:MM> · <who> · <event> · <commit> · <result> · <note>`.
8. **Final summary** — 3–5 lines at finish: what was built, PR link, tests, anything left open.

The file skeleton is `assets/impl-template.md`.

## 5. Writing the roadmap

- Steps are ordered and small enough to finish and commit in one go (normally one commit per step).
- Each step has **Done when**: a check that fails if the step is not done (test, fixture, command, screenshot, review item).
- Together the steps cover every acceptance criterion of the plan; the last step is "check acceptance criteria + DoD".
- Name real files and symbols, found by reading the code, not guessed.
- Anything that cannot be decided without the owner becomes an open question, not a guess.
- Changing, adding or removing steps after approval bumps the roadmap revision and needs approval again (log it in *Decisions and deviations*).

## 6. Decision levels

| Level | What | Who decides |
|---|---|---|
| L1 | Local choice inside the plan and roadmap (helper names, data structures, fixture layout) | Agent; note it only if non-obvious |
| L2 | Material choice that does not change the plan (new dependency, new abstraction, new file layout) | Ask the owner first |
| L3 | Changes the plan's scope or acceptance criteria | Stop; the owner changes the plan |

## 7. Updating during the work

| When | Update |
|---|---|
| Start a step | Step `doing`, Handover *Now* / *Next action*, `current_step`, log line |
| Finish a step | Step `done` + commit sha, Handover, log line with test result |
| Decision or deviation | *Decisions and deviations*; Handover *Watch out* if it matters for the next person |
| Blocker | Status `blocked`, Handover *Blockers*, open question if needed, log line |
| Before stopping (end of session, context running out) | Commit the work locally (not pushed), full Handover update, log line |
| Finish | Status `done`, *Final summary* |

Always update `updated` and `updated_by`.

## 8. Taking over

1. Read **Handover**, then the plan note, then **Approach**.
2. Check out the branch and confirm the last commit matches; confirm uncommitted work matches the list.
3. Run *Verify before continuing*. If it fails or anything does not match: stop and report, don't guess.
4. Read open questions and the last few log lines.
5. Continue from *Next action*; add a log line `taken over by <who>`.
