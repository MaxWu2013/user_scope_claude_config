## Skill names

When creating, copying or renaming a skill (including with skill-creator),
name it `[<project>-]<type>-<skill-name>` as defined in
~/.claude/skills/wf-refactor-skill-names/SKILL.md ("The naming convention").
Read that section before picking the name; project codes are in its projects.md.
After creating the skill, add its path under "Mine" in that skill's ownership.md.
Never rename skills made by others.

## Skills must run on macOS and Ubuntu

This repo is shared between macOS and Ubuntu. When creating or changing a
skill, make it work on both: use `~`/`$HOME`/`Path.home()` instead of
`/Users/...` or `/home/...`, find tools via PATH instead of `/opt/homebrew`,
use `/tmp` or `$TMPDIR` instead of `/private/tmp`, and avoid BSD- or GNU-only
flags (`sed -i ''`, `stat -f`, `date -j`). If a skill cannot run on both, add
`-mac` or `-linux` to the end of its name (see "The naming convention") and
say why in its SKILL.md.

## After creating a new skill

When a new skill of mine has been created (by skill-creator, by copying, or by
hand), do these in order before calling the work finished:

1. Run the `wf-refactor-skill-names` skill on it, so the name, `name:` field
   and ownership entry are right.
2. If its type is `wf` (workflow) or `or` (orchestrator), run the
   `wf-refactor-skill-composition` skill on it with its final name. That skill
   proposes changes and asks before applying any.

Skip both for skills made by someone else.

## Code changes

For code implementation, run ~/.claude/hooks/bin/cursor-run new <task> to get a
spec path, write the approved task spec there, then invoke
~/.claude/hooks/bin/cursor-run <printed path>; cursor-run is a Bash executable,
not a subagent. Without options the spec goes under /tmp/<repo>/<date-time>/specs/.
When the work belongs to a plan tracked by wf-track-plan-implementation, use
cursor-run new <task> --impl <path to .impl.md> (absolute or vault-relative): the
spec then goes to SharedPlan/ImplementPlan/<feature>/<plan>/specs/<ts>-<task>.md
in the vault (path from the tl-resolve-obsidian-doc `root` command), with its
.result.json next to it. Never put specs in .claude/specs and never call
cursor-agent -p directly.

The control-plane check hashes only the security keys of
`~/.cursor/cli-config.json` (`permissions`, `approvalMode`, `sandbox`,
`attribution`, `autoAcceptWebSearch`; see `CLI_CONFIG_CONTROL_KEYS` in
`~/.claude/hooks/_control.py`). Changes to its caches, model selection or
display settings are not reported. So when cursor-run reports that file as
changed, a security key changed: stop and ask like any other control change.

## Opus arbitration

Opus subagents need arbitration: if a hook replies ARBITRATION_REQUIRED or ARBITRATION_CANDIDATE, launch the opus-judge agent in the foreground with the short prompt the hook gives (ARBITRATION-PACKET request_id=…), then follow its ARBITRATION_DECISION (CONTINUE/RETRY at most once/STOP without Opus; ESCALATE: issue exactly the granted call). Never retry an Opus call directly, never launch opus-judge without a packet, and never use background or nested Opus agents.
If the hook replies ARBITRATION_PENDING, the judge is running in the background: wait for its completion notification and the hook's decision before using Opus or reporting an outcome.
A pending judge is not a failure.
In strict mode, Opus subagents are denied; use sonnet or haiku.
A request_id is correlation only, not permission. In unattended runs, record ARBITRATION_FAILED/STOP/QUOTA outcomes as unresolved and continue other safe steps.

## PR reviews

Small reviews: do them yourself.
Routine or parallel reviews: `sonnet-pr-reviewer`, background allowed.
High-risk PRs: build the input bundles, run `~/.claude/hooks/bin/review-batch request --manifest <path>`, launch `opus-judge` in the foreground with the printed packet reference, then launch `opus-pr-reviewer` once per granted item, with the exact REVIEW-GRANT header line.
Never pass `model` to a reviewer. Never retry a denied lane launch with another agent.
The lane is off unless the policy says `enabled: true`.
