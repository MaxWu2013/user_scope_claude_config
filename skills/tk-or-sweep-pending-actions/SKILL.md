---
name: tk-or-sweep-pending-actions
description: From any directory, switch the session into the InfoTank repo (~/workplace/OlaChat/InfoTank) and run its project skill wf-sweep-pending-actions to update today's pending events in Daily/<YYYY-MM-DD>.md. Use when asked to update today's pending actions / 待办 / daily checklist from outside InfoTank, or invoked as /tk-or-sweep-pending-actions [args passed through].
---

# Sweep InfoTank pending actions

1. Move the session to the repo root with one Bash call: `cd /Users/wujincheng/workplace/OlaChat/InfoTank && git rev-parse --show-toplevel`.
   It must print that same path; if the folder is missing or not a git repo, stop and tell the user.
2. Run `Skill(skill="wf-sweep-pending-actions", args="$ARGUMENTS")` inline (not in an Agent) and follow it to the end, including its final report.
   If that call fails for any reason (e.g. unknown skill), Read `/Users/wujincheng/workplace/OlaChat/InfoTank/.claude/skills/wf-sweep-pending-actions/SKILL.md`
   and follow that file with `$ARGUMENTS`. Reading it also makes InfoTank's project skills available, including `wf-sync-slack-channels`, which its Step 0 calls.
3. After the final report — whether the sweep finished or stopped early — return the session home with one Bash call: `cd /Users/wujincheng`.

Steps 1 and 3 are the only `cd`s. The project skill says never to `cd` during the run, because its paths and allowlists assume the session stays at the repo root.
