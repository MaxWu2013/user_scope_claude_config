---
name: oc-wf-replace-model
description: Switch every OpenClaw role (agent) to one model, e.g. "gpt-6-luna" — registers the model, allowlists it, repins the fleet default and every role that pins its own model, restarts the gateway and verifies with real agent turns. Use when the user asks to replace, switch, change, upgrade, repin or move OpenClaw's roles/agents/fleet to a model, or names a new GPT model for OpenClaw.
---

# Replace the OpenClaw model

Input: one model id, such as `gpt-6-luna` or `openai/gpt-6-luna`. A bare id
gets the `openai/` namespace. Don't pin under `codex/`: `openclaw doctor --fix`
rewrites `codex/<id>` to `openai/<id>` across the fleet, so an `openai/` pin is
the form that lasts.

All the model settings live in `~/.openclaw/openclaw.json`:

| Path | What it does |
|---|---|
| `agents.defaults.model.primary` | Fleet default. Roles with no `model` of their own (main, techX, techXX, techH5, techPM, …) inherit it. |
| `agents.entries.<id>.model` | Per-role pin (job-search, market, doc-manager, techplugin, techlint, web, …). |
| `agents.defaults.models` | Allowlist. An entry needs `agentRuntime: {id: codex}` to run on the Codex harness. |
| `agents.defaults.modelPolicy.allow` | Second allowlist. |
| `models.providers.{openai,codex}.models[]` | Model registration. Without it the model fails with "Unknown model". |

Leave `agents/<id>/agent/models.json` alone. Those files are stale generated
caches, and the config doesn't read them.

## 1. Dry run

```bash
~/.claude/skills/oc-wf-replace-model/scripts/replace_model.py <model>
```

The script prints each change it would make, lists the roles that inherit the
default, and validates the patch with `openclaw config patch --dry-run`.
Nothing is written yet. Useful options:

- `--context-window N` sets the size for a newly registered model. By default
  the script copies the current primary's metadata (`api`, `contextWindow`,
  `input`, `reasoning`). If the new model's window is different, ask the user
  or look it up. Don't guess.
- `--name "GPT-6 Luna"` sets the display name. By default it's derived from the id.
- `--only <agentId>` (repeatable) switches only those roles by pinning them,
  and leaves the fleet default alone.

Show the user the plan and get a yes before going on. The change affects every
live role.

If `openclaw models list --all` doesn't list the model, test it before
switching the fleet. Back up the config, then apply only the `models.providers`
and allowlist parts of the dry-run patch. Leave out `agents.defaults.model`
and `agents.entries`, and pass `--replace-path` for each array. Then run one
turn:

```bash
openclaw agent --agent main --model openai/<id> --session-key preflight-<id> -m "Reply with exactly: PONG"
```

If the turn fails, restore the backup and stop. On 2026-10-21, gpt-6-luna
failed here with "not supported when using Codex with a ChatGPT account".

## 2. Apply

```bash
~/.claude/skills/oc-wf-replace-model/scripts/replace_model.py <model> --apply
```

This backs the config up to `openclaw.json.bak-replace-model-<stamp>`, writes
all changes in one validated `openclaw config patch`, and reads the file back
to check it. Old model ids stay in both allowlists, so rolling back is a
one-line repin. For the same reason, rerunning the script is harmless.

## 3. Restart the gateway

Hot reload doesn't rebuild everything, so restart the gateway. Ask the user
first, because a restart interrupts any role that is mid-turn:

```bash
openclaw gateway restart && openclaw gateway status
```

## 4. Verify with real agent turns

`openclaw infer model run` doesn't test the Codex app-server harness, so it
can't verify the switch. Run real turns instead: one on a role that inherits
the default and one on a role that pins its own model.

```bash
openclaw agent --agent main --session-key verify-model -m "Reply with exactly: PONG"
openclaw agent --agent web  --session-key verify-model -m "Reply with exactly: PONG"
```

Each should answer PONG. `openclaw models status --agent <id>` shows which
model a role resolved to.

## Known failures

- **"model is not supported when using Codex with a ChatGPT account"**: the
  ChatGPT subscription doesn't offer this model. Roll back.
- **"requires a newer version of Codex" / "app-server X or newer is required"**:
  the Codex binary bundled with the plugin is too old for the model. Run
  `npm i -g @openai/codex@latest`, then set
  `plugins.entries.codex.config.appServer.command` to the absolute path that
  `realpath ~/.npm-global/bin/codex` prints, and restart. `openclaw config
  validate` warns about this override, so remove it once the bundled binary
  catches up.
- **Asks for an API key**: the registered model has `api: openai-responses`.
  It has to be `openai-chatgpt-responses`, which uses ChatGPT OAuth.
  `openai-codex-responses` is builtin-only and fails config validation.
- **Effective context lower than `contextWindow`**: expected. Codex clamps the
  window to what the subscription allows (for example, 272k for gpt-5.6-luna).
  Don't try to raise it.

## Rollback

Run the script again with the previous model id; it's still registered and
allowlisted. Then restart the gateway. Or restore the backup:

```bash
cp ~/.openclaw/openclaw.json.bak-replace-model-<stamp> ~/.openclaw/openclaw.json
openclaw gateway restart
```

## Afterwards

Update the default-model history in memory
`openclaw_brain_not_claude_cli.md`: record the new canonical id, the date, and
what verification passed.
