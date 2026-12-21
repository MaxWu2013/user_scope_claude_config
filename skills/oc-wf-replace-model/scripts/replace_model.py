#!/usr/bin/env python3
"""Point every OpenClaw role at one model.

Dry run by default: prints the plan and validates the patch with
`openclaw config patch --dry-run`. Pass --apply to back up openclaw.json and
write it through `openclaw config patch` (one validated write).

What it changes in ~/.openclaw/openclaw.json:
  - models.providers.<p>.models[]   register the model if missing (openai, plus
                                    codex when that provider exists, so both
                                    openai/<id> and codex/<id> resolve)
  - agents.defaults.models          allowlist entry (runtime copied from the
                                    current primary's entry)
  - agents.defaults.modelPolicy.allow
  - agents.defaults.model.primary
  - agents.entries.<id>.model       every role that pins its own model
Roles without their own model inherit the default, so they follow too.
Old model ids stay in the allowlists as a rollback path.
"""
import argparse
import copy
import datetime
import json
import os
import re
import shutil
import subprocess
import sys



def active_config():
    # Same file `openclaw config patch` writes (honours OPENCLAW_CONFIG_PATH).
    out = subprocess.run(["openclaw", "config", "file"], text=True, capture_output=True)
    lines = out.stdout.strip().splitlines()
    path = os.path.expanduser(lines[-1].strip()) if lines else ""
    return path if path and os.path.isfile(path) else os.path.expanduser("~/.openclaw/openclaw.json")


def pretty_name(model_id):
    # gpt-6-luna -> GPT-6 Luna, gpt-5.6-terra -> GPT-5.6 Terra
    m = re.match(r"^gpt-([\d.]+)(?:-(.+))?$", model_id)
    if not m:
        return model_id
    tail = " ".join(w.capitalize() for w in (m.group(2) or "").split("-") if w)
    return f"GPT-{m.group(1)}" + (f" {tail}" if tail else "")


def model_ref(value):
    """Return the model string from either "p/id" or {"primary": "p/id"}."""
    if isinstance(value, dict):
        return value.get("primary")
    return value


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model", help="model id, e.g. gpt-6-luna or openai/gpt-6-luna")
    ap.add_argument("--provider", default="openai",
                    help="provider namespace for the pin (default: openai; doctor --fix "
                         "canonicalizes codex/* to openai/*)")
    ap.add_argument("--name", help="display name (default: derived, e.g. GPT-6 Luna)")
    ap.add_argument("--context-window", type=int,
                    help="contextWindow for a newly registered model "
                         "(default: copied from the current primary's entry)")
    ap.add_argument("--only", action="append", default=[],
                    help="limit to these agent ids (repeatable); default changes "
                         "agents.defaults too and every role that pins a model")
    ap.add_argument("--apply", action="store_true", help="write the change")
    args = ap.parse_args()
    args.config = active_config()

    if "/" in args.model:
        provider, model_id = args.model.split("/", 1)
    else:
        provider, model_id = args.provider, args.model
    target = f"{provider}/{model_id}"

    with open(args.config) as f:
        cfg = json.load(f)

    agents = cfg.get("agents", {})
    defaults = agents.get("defaults", {})
    entries = agents.get("entries", {})
    providers = cfg.get("models", {}).get("providers", {})
    old_primary = model_ref(defaults.get("model"))

    unknown = [a for a in args.only if a not in entries]
    if unknown:
        sys.exit(f"unknown agent id(s): {', '.join(unknown)} "
                 f"(known: {', '.join(entries)})")

    patch = {}
    plan = []

    # 1. Register the model under each relevant provider.
    template = None
    if old_primary and "/" in old_primary:
        op, oid = old_primary.split("/", 1)
        for m in providers.get(op, {}).get("models", []):
            if m.get("id") == oid:
                template = m
    register_in = [provider] + (["codex"] if provider == "openai" and "codex" in providers else [])
    for p in register_in:
        if p not in providers:
            sys.exit(f"provider '{p}' is not configured under models.providers")
        models = providers[p].get("models", [])
        if any(m.get("id") == model_id for m in models):
            plan.append(f"models.providers.{p}: {model_id} already registered")
            continue
        entry = copy.deepcopy(template) if template else {
            "api": "openai-chatgpt-responses", "reasoning": True, "input": ["text", "image"]}
        entry["id"] = model_id
        entry["name"] = args.name or pretty_name(model_id)
        if args.context_window:
            entry["contextWindow"] = args.context_window
        patch.setdefault("models", {}).setdefault("providers", {})[p] = {
            "models": models + [entry]}
        plan.append(f"models.providers.{p}: register {model_id} "
                    f"(api={entry.get('api')}, contextWindow={entry.get('contextWindow')})")

    # 2. Allowlists.
    allow_models = defaults.get("models", {})
    if target not in allow_models:
        runtime = copy.deepcopy(allow_models.get(old_primary, {}))
        patch.setdefault("agents", {}).setdefault("defaults", {}).setdefault(
            "models", {})[target] = runtime
        plan.append(f"agents.defaults.models: add {target} {json.dumps(runtime)}")
    policy = defaults.get("modelPolicy", {}).get("allow")
    if policy is not None and target not in policy:
        patch.setdefault("agents", {}).setdefault("defaults", {})["modelPolicy"] = {
            "allow": policy + [target]}
        plan.append(f"agents.defaults.modelPolicy.allow: add {target}")

    # 3. Default model.
    if not args.only:
        if old_primary != target:
            new = copy.deepcopy(defaults.get("model")) if isinstance(defaults.get("model"), dict) else {}
            new["primary"] = target
            patch.setdefault("agents", {}).setdefault("defaults", {})["model"] = new
            plan.append(f"agents.defaults.model.primary: {old_primary} -> {target}")
        else:
            plan.append(f"agents.defaults.model.primary: already {target}")

    # 4. Roles that pin their own model (or the --only list, pinned explicitly).
    inherit = []
    for aid, e in entries.items():
        cur = model_ref(e.get("model"))
        if args.only:
            if aid not in args.only:
                continue
        elif cur is None:
            inherit.append(aid)
            continue
        if cur == target:
            plan.append(f"agents.entries.{aid}.model: already {target}")
            continue
        if isinstance(e.get("model"), dict):
            new = copy.deepcopy(e["model"])
            new["primary"] = target
        else:
            new = target
        patch.setdefault("agents", {}).setdefault("entries", {})[aid] = {"model": new}
        plan.append(f"agents.entries.{aid}.model: {cur or '(inherits default)'} -> {target}")
    if inherit:
        plan.append(f"inherit the default (follow automatically): {', '.join(inherit)}")

    print(f"config: {args.config}")
    print(f"target: {target}")
    print("\n".join("  - " + line for line in plan))
    if not patch:
        print("nothing to change")
        return 0

    patch_text = json.dumps(patch, indent=2)
    replace_paths = []
    for p in patch.get("models", {}).get("providers", {}):
        replace_paths += ["--replace-path", f"models.providers.{p}.models"]
    if "modelPolicy" in patch.get("agents", {}).get("defaults", {}):
        replace_paths += ["--replace-path", "agents.defaults.modelPolicy.allow"]

    dry = subprocess.run(["openclaw", "config", "patch", "--stdin", "--dry-run", *replace_paths],
                         input=patch_text, text=True, capture_output=True)
    print("\ndry-run validation:", "OK" if dry.returncode == 0 else f"FAILED (exit {dry.returncode})")
    if dry.returncode != 0:
        print(dry.stdout + dry.stderr)
        return 2
    if not args.apply:
        print("\npatch (not written; rerun with --apply):")
        print(patch_text)
        return 0

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = f"{args.config}.bak-replace-model-{stamp}"
    shutil.copy2(args.config, backup)
    print(f"backup: {backup}")
    res = subprocess.run(["openclaw", "config", "patch", "--stdin", *replace_paths],
                         input=patch_text, text=True, capture_output=True)
    if res.returncode != 0:
        print(res.stdout + res.stderr)
        print(f"write FAILED (exit {res.returncode}); openclaw.json unchanged or restore from {backup}")
        return 3

    # Read back and confirm.
    with open(args.config) as f:
        after = json.load(f)
    bad = []
    if not args.only and model_ref(after["agents"]["defaults"].get("model")) != target:
        bad.append("agents.defaults.model.primary")
    for aid in patch.get("agents", {}).get("entries", {}):
        if model_ref(after["agents"]["entries"][aid].get("model")) != target:
            bad.append(f"agents.entries.{aid}.model")
    if bad:
        print("read-back mismatch: " + ", ".join(bad))
        return 4
    print("applied and read back OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
