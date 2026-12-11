#!/usr/bin/env python3
"""Draft a development plan from a SharedPlan template.

Each subcommand prints one JSON object on stdout. On failure it prints
{"error": ...} and exits non-zero. Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import traceback
import urllib.parse
from pathlib import Path
from typing import Any

PLACEHOLDER_RE = re.compile(r"\{\{(.+?)\}\}")
FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.S)
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$")
EXAMPLES_HEADING_RE = re.compile(r"^##[ \t]+Filled-in examples[ \t]*$", re.I)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-")
DROP_LEVELS = frozenset({"##", "###"})


class AppError(Exception):
    """User-facing failure; JSON {"error": ...} on stdout."""


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.stdout.write("\n")


def vault_root() -> Path:
    env = os.environ.get("OBSIDIAN_VAULT")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / "workplace" / "project" / "Obsidian_doc").resolve()


def shared_plan_dir(vault: Path) -> Path:
    shared = vault / "SharedPlan"
    if not shared.is_dir():
        raise AppError(f"SharedPlan not found: {shared}")
    return shared


def development_plan_dir(vault: Path) -> Path:
    return shared_plan_dir(vault) / "DevelopmentPlan"


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def slugify(name: str) -> str:
    """Lowercase; each run of non-alphanumeric ASCII becomes '-'; keep non-ASCII (CJK)."""
    out: list[str] = []
    prev_dash = False
    for ch in name.lower():
        if ch.isascii() and ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif ch.isascii():
            if not prev_dash:
                out.append("-")
                prev_dash = True
        else:
            out.append(ch)
            prev_dash = False
    slug = "".join(out).strip("-")
    if not slug:
        raise AppError(f"empty slug from {name!r}")
    return slug


def without_date_prefix(name: str) -> tuple[str, bool]:
    """Strip a leading YYYY-MM-DD- from a plan name. Date stays in note content."""
    stripped = DATE_PREFIX_RE.sub("", name, count=1)
    return stripped, stripped != name


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        meta[key.strip()] = value
    return meta, text[match.end() :]


def unique_placeholders(text: str) -> list[str]:
    seen: list[str] = []
    for match in PLACEHOLDER_RE.finditer(text):
        key = match.group(1)
        if key not in seen:
            seen.append(key)
    return seen


def strip_examples(body: str) -> str:
    lines = body.splitlines(keepends=True)
    idx = None
    for i, line in enumerate(lines):
        if EXAMPLES_HEADING_RE.match(line.rstrip("\r\n")):
            idx = i
            break
    if idx is None:
        return body
    cut = idx
    j = idx - 1
    while j >= 0 and lines[j].strip() == "":
        j -= 1
    if j >= 0 and lines[j].strip() == "---":
        cut = j
    kept = "".join(lines[:cut]).rstrip()
    return kept + ("\n" if kept else "")


def strip_html_comments(text: str) -> str:
    return HTML_COMMENT_RE.sub("", text)


def drop_section(body: str, heading: str) -> str:
    want = re.sub(r"^#+\s*", "", heading).strip().lower()
    if not want:
        raise AppError(f"heading not found: {heading}")
    lines = body.splitlines(keepends=True)
    found = False
    out: list[str] = []
    i = 0
    while i < len(lines):
        match = HEADING_RE.match(lines[i].rstrip("\r\n"))
        if (
            not found
            and match
            and match.group(1) in DROP_LEVELS
            and match.group(2).strip().lower() == want
        ):
            found = True
            level = len(match.group(1))
            i += 1
            while i < len(lines):
                nxt = HEADING_RE.match(lines[i].rstrip("\r\n"))
                if nxt and len(nxt.group(1)) <= level:
                    break
                i += 1
            continue
        out.append(lines[i])
        i += 1
    if not found:
        raise AppError(f"heading not found: {heading}")
    return "".join(out)


def kind_of(template_for: str) -> str:
    if template_for.lower().startswith("pazzy-"):
        return template_for[6:]
    return template_for


def today_local() -> str:
    return datetime.date.today().isoformat()


def title_from_filename(filename: str) -> str:
    name = filename
    if name.lower().endswith(".md"):
        name = name[:-3]
    prefix = "Template - "
    if name.startswith(prefix):
        name = name[len(prefix) :]
    return name


def values_from_object(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        raise AppError("values JSON must be an object")
    values: dict[str, str] = {}
    for key, value in data.items():
        name = str(key)
        if isinstance(value, (dict, list)):
            raise AppError(f"value for {name!r} must be a string")
        values[name] = "" if value is None else str(value)
    return values


def load_values(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    if path == "-":
        raw = sys.stdin.read()
        if not raw.strip():
            raise AppError("values from stdin: empty")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AppError(f"values from stdin: {exc}") from exc
        try:
            return values_from_object(data)
        except AppError as exc:
            raise AppError(f"values from stdin: {exc}") from exc
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise AppError(f"values file not found: {file_path}")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AppError(f"invalid values JSON: {exc}") from exc
    return values_from_object(data)


def replace_placeholders(text: str, values: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return values[key]
        return match.group(0)

    return PLACEHOLDER_RE.sub(repl, text)


def new_frontmatter(
    feature_slug: str,
    template_file: str,
    template_for: str,
    kind: str,
    created: str,
) -> str:
    return (
        "---\n"
        "type: development-plan\n"
        f"feature: {feature_slug}\n"
        f'template: "{template_file}"\n'
        f"template_for: {template_for}\n"
        "status: draft\n"
        f"created: {created}\n"
        f"tags: [development-plan, {kind}]\n"
        "---\n"
    )


def obsidian_uri(vault: Path, vault_relative: str) -> str:
    file_param = vault_relative[:-3] if vault_relative.endswith(".md") else vault_relative
    encoded_file = urllib.parse.quote(file_param, safe="")
    encoded_vault = urllib.parse.quote(vault.name, safe="")
    return f"obsidian://open?vault={encoded_vault}&file={encoded_file}"


def template_entry(path: Path) -> dict[str, Any] | None:
    text = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    if meta.get("type") != "template" or not meta.get("template_for"):
        return None
    template_for = meta["template_for"]
    return {
        "file": path.name,
        "title": title_from_filename(path.name),
        "template_for": template_for,
        "kind": kind_of(template_for),
        "placeholders": unique_placeholders(strip_examples(body)),
        "_path": path,
        "_text": text,
        "_meta": meta,
        "_body": body,
    }


def list_templates(vault: Path) -> list[dict[str, Any]]:
    shared = shared_plan_dir(vault)
    entries: list[dict[str, Any]] = []
    for path in sorted(shared.glob("Template - *.md"), key=lambda p: p.name.lower()):
        if not path.is_file():
            continue
        entry = template_entry(path)
        if entry is not None:
            entries.append(entry)
    return entries


def public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "file": entry["file"],
        "title": entry["title"],
        "template_for": entry["template_for"],
        "kind": entry["kind"],
        "placeholders": list(entry["placeholders"]),
    }


def match_keys(entry: dict[str, Any]) -> set[str]:
    filename = entry["file"]
    stem = filename[:-3] if filename.lower().endswith(".md") else filename
    return {
        filename.lower(),
        stem.lower(),
        entry["title"].lower(),
        entry["template_for"].lower(),
        entry["kind"].lower(),
    }


def resolve_template(vault: Path, query: str) -> dict[str, Any]:
    templates = list_templates(vault)
    titles = [t["title"] for t in templates]
    choices = ", ".join(titles) if titles else "(none)"
    raw = query.strip()
    if not raw:
        raise AppError(f"unknown template {query!r}. Choices: {choices}")
    lowered = raw.lower()
    candidates = {lowered, Path(raw).name.lower()}
    extra: set[str] = set()
    for item in list(candidates):
        if not item.endswith(".md"):
            extra.add(item + ".md")
    candidates |= extra
    matches = [t for t in templates if candidates & match_keys(t)]
    # Unique by file in case several keys on the same template hit.
    unique: dict[str, dict[str, Any]] = {}
    for match in matches:
        unique[match["file"]] = match
    matches = list(unique.values())
    if not matches:
        raise AppError(f"unknown template {query!r}. Choices: {choices}")
    if len(matches) > 1:
        names = ", ".join(t["title"] for t in matches)
        raise AppError(f"ambiguous template {query!r}. Matches: {names}")
    return matches[0]


def cmd_templates(vault: Path) -> dict[str, Any]:
    return {"templates": [public_entry(t) for t in list_templates(vault)]}


def cmd_placeholders(vault: Path, query: str) -> dict[str, Any]:
    return public_entry(resolve_template(vault, query))


def cmd_render(
    vault: Path,
    template_query: str,
    feature: str,
    plan: str | None,
    values_path: str | None,
    drop_headings: list[str],
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    entry = resolve_template(vault, template_query)
    feature_slug = slugify(feature)
    kind = entry["kind"]
    created = today_local()
    plan_name = plan if plan else kind
    plan_slug = slugify(plan_name)
    plan_slug, stripped = without_date_prefix(plan_slug)
    stripped_note = "stripped date prefix from plan name" if stripped else None
    if not plan_slug:
        raise AppError(f"empty slug from {plan_name!r}")
    values = load_values(values_path)

    body = strip_examples(entry["_body"])
    body = strip_html_comments(body)
    dropped: list[str] = []
    for heading in drop_headings:
        body = drop_section(body, heading)
        dropped.append(heading)
    body = replace_placeholders(body, values)
    unfilled = unique_placeholders(body)
    body = body.lstrip("\n")
    if body and not body.endswith("\n"):
        body += "\n"
    text = new_frontmatter(
        feature_slug, entry["file"], entry["template_for"], kind, created
    )
    text += "\n" + body if body else "\n"

    dev_root = development_plan_dir(vault).resolve()
    target = (dev_root / feature_slug / f"{plan_slug}.md").resolve()
    if target == dev_root or not is_within(target, dev_root):
        raise AppError(f"refusing to write outside SharedPlan/DevelopmentPlan: {target}")
    if target.exists() and not force:
        raise AppError(
            f"target exists: {target}. Pass a distinct --plan name "
            "(two plans of the same kind in one feature need different names)."
        )

    written = False
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
        written = True

    rel = target.relative_to(vault.resolve()).as_posix()
    payload: dict[str, Any] = {
        "path": str(target),
        "vault_relative_path": rel,
        "obsidian_uri": obsidian_uri(vault, rel),
        "unfilled": unfilled,
        "dropped_sections": dropped,
        "written": written,
    }
    if stripped_note:
        payload["note"] = stripped_note
    return payload


def cmd_plans(vault: Path, feature: str | None) -> dict[str, Any]:
    root = development_plan_dir(vault)
    if not root.is_dir():
        return {"plans": []}
    feature_slug = slugify(feature) if feature else None
    plans: list[dict[str, Any]] = []
    for feat_dir in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name):
        if feature_slug and feat_dir.name != feature_slug:
            continue
        for md in sorted(feat_dir.glob("*.md"), key=lambda p: p.name):
            if not md.is_file():
                continue
            meta, _body = parse_frontmatter(md.read_text(encoding="utf-8"))
            plans.append(
                {
                    "feature": feat_dir.name,
                    "file": md.name,
                    "created": meta.get("created"),
                    "status": meta.get("status"),
                }
            )
    return {"plans": plans}


class JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        emit({"error": message})
        raise SystemExit(1)


def build_parser() -> JsonParser:
    parser = JsonParser(
        prog="dev_plan.py",
        description="Draft development plans from SharedPlan templates.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("templates", help="list templates")

    placeholders = sub.add_parser("placeholders", help="placeholders for one template")
    placeholders.add_argument("template")

    render = sub.add_parser("render", help="render a plan from a template")
    render.add_argument("--template", required=True)
    render.add_argument("--feature", required=True)
    render.add_argument("--plan", default=None)
    render.add_argument("--values", default=None)
    render.add_argument("--drop-section", action="append", default=None)
    render.add_argument("--force", action="store_true")
    render.add_argument("--dry-run", action="store_true")

    plans = sub.add_parser("plans", help="list existing development plans")
    plans.add_argument("--feature", default=None)
    return parser


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    vault = vault_root()
    if args.command == "templates":
        return cmd_templates(vault)
    if args.command == "placeholders":
        return cmd_placeholders(vault, args.template)
    if args.command == "render":
        return cmd_render(
            vault,
            args.template,
            args.feature,
            args.plan,
            args.values,
            args.drop_section or [],
            args.force,
            args.dry_run,
        )
    if args.command == "plans":
        return cmd_plans(vault, args.feature)
    raise AppError(f"unknown command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        emit(dispatch(args))
        return 0
    except AppError as exc:
        emit({"error": str(exc)})
        return 1
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 1
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        emit({"error": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
