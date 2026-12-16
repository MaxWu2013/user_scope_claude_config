#!/usr/bin/env python3
"""Meeting configuration notes: list templates, render, parse, save-config, record minutes, save-log.

Python 3 standard library only. Run with python3 -I.
On user-facing parse/record/save-log failures print a clear message to stderr and exit 2.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any

PLACEHOLDER_RE = re.compile(r"\{\{(.+?)\}\}")
FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.S)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$")
BULLET_RE = re.compile(r"^-[\t ]+\*\*(.+?):\*\*[ \t]*(.*)$")
HOST_HEADING_RE = re.compile(
    r"^###[ \t]+Host[ \t]+[—–-]+[ \t]+(.+?)[ \t]*$", re.I
)
ATTENDEE_HEADING_RE = re.compile(
    r"^###[ \t]+Attendee[ \t]+\d+[ \t]+[—–-]+[ \t]+(.+?)[ \t]*$", re.I
)
SECTION_NUM_RE = re.compile(r"^(\d+)\b")
OPTIONAL_VALUE_RE = re.compile(r"^\(?optional\)?$", re.I)
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-")
RESERVED_NOTE_RE = re.compile(r"^(template|example)\b", re.I)

TRUE_VALUES = frozenset({"yes", "true", "on", "1", "y"})
MINUTE_KEYS = ("agenda", "discussion", "decisions", "action_items", "conclusion")
DEFAULT_ADHOC_RULES = (
    "- Each peer must analyse its assigned workspace and branch.\n"
    "- Each peer must verify its actual Git branch before analysis.\n"
    "- Discussions must be based on verified facts rather than assumptions.\n"
    "- All peers can raise questions, challenge proposals and suggest solutions.\n"
    "- No source code modification during the meeting.\n"
    "- The host is responsible for coordinating the meeting and summarising the outcomes.\n"
)
SECTION_MINUTE_MAP = {
    3: "agenda",
    4: "discussion",
    5: "decisions",
    6: "action_items",
    7: "conclusion",
}


class AppError(Exception):
    """User-facing failure; message on stderr, exit 2."""


class TranscriptError(Exception):
    """No SUMMARY in a transcript; message on stderr, exit 3."""


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.stdout.write("\n")


def write_json_atomic(payload: dict[str, Any], path: str) -> Path:
    """Write JSON to path via tmp + rename. Returns the destination Path."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(target)
    return target


def vault_root() -> Path:
    env = os.environ.get("OBSIDIAN_VAULT")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / "workplace" / "project" / "Obsidian_doc").resolve()


def meeting_config_dir(vault: Path) -> Path:
    return vault / "SharedPlan" / "MeetingConfiguration"


def meeting_record_dir(vault: Path) -> Path:
    return vault / "SharedPlan" / "MeetingRecord"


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
    """Strip a leading YYYY-MM-DD- from a name. Date stays in note content."""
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


def parse_frontmatter_list(value: str | None) -> list[str]:
    if not value:
        return []
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [
            item.strip().strip("'\"") for item in inner.split(",") if item.strip()
        ]
    return [text]


def format_frontmatter_list(items: list[str]) -> str:
    return "[" + ", ".join(items) + "]"


def today_local() -> str:
    return datetime.date.today().isoformat()


def first_clause(text: str, max_len: int = 60) -> str:
    """First clause of text, at most max_len, cut at a word boundary.

    Stops at the first ':', '(', ',', '.', or ' — '.
    """
    stripped = " ".join(text.split())
    if not stripped:
        return ""
    cut = len(stripped)
    for i, ch in enumerate(stripped):
        if ch in ":(,.":
            cut = i
            break
    em = stripped.find(" — ")
    if em != -1 and em < cut:
        cut = em
    clause = stripped[:cut].strip()
    if not clause:
        clause = stripped
    if len(clause) <= max_len:
        return clause
    truncated = clause[:max_len]
    sp = truncated.rfind(" ")
    if sp > 0:
        truncated = truncated[:sp]
    return truncated.strip()


def adhoc_meeting_type(text: str) -> str:
    """pr-review / prd-review / discussion from an ad-hoc topic or objective."""
    t = text.lower()
    prd_review = bool(
        re.search(r"\bprd\s+review\b", t)
        or re.search(r"\breview(?:ing)?(?:\s+\w+){0,6}\s+prd\b", t)
    )
    pr_review = bool(re.search(r"\breview\b", t)) and (
        bool(re.search(r"\bpull\s+request\b", t))
        or bool(re.search(r"\bpr\s*#", t))
        or bool(re.search(r"\bpr\b", t))
    )
    if pr_review:
        return "pr-review"
    if prd_review:
        return "prd-review"
    return "discussion"


def meeting_kind_from_template(filename: str) -> str:
    stem = Path(filename).name
    if stem.lower().endswith(".md"):
        stem = stem[:-3]
    stem = re.sub(r"^template\s*[—–-]+\s*", "", stem, flags=re.I)
    stem = re.sub(r"\s+meeting\s*$", "", stem, flags=re.I)
    return slugify(stem)


def write_text_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)


def vault_relative_path(path: Path, vault: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(vault.resolve()).as_posix()
    except ValueError:
        return str(resolved)


def slugify_role(name: str, max_len: int = 12) -> str:
    raw = slugify(name) if name.strip() else "role"
    ascii_only = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    if not ascii_only:
        ascii_only = "role"
    ascii_only = ascii_only[:max_len].strip("-")
    return ascii_only or "role"


def unique_role_slugs(names: list[str]) -> list[str]:
    used: set[str] = set()
    result: list[str] = []
    for name in names:
        base = slugify_role(name)
        candidate = base
        n = 2
        while candidate in used:
            suffix = f"-{n}"
            keep = 12 - len(suffix)
            if keep < 1:
                keep = 1
            candidate = (base[:keep].rstrip("-") or "r") + suffix
            n += 1
        used.add(candidate)
        result.append(candidate)
    return result


def unique_placeholders(text: str) -> list[str]:
    seen: list[str] = []
    for match in PLACEHOLDER_RE.finditer(text):
        key = match.group(1)
        if key not in seen:
            seen.append(key)
    return seen


def strip_html_comments(text: str) -> str:
    return HTML_COMMENT_RE.sub("", text)


def replace_placeholders(text: str, values: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return values[key]
        return match.group(0)

    return PLACEHOLDER_RE.sub(repl, text)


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


def values_from_sets(pairs: list[str] | None) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise AppError(f"invalid --set {item!r}: expected key=value")
        key, value = item.split("=", 1)
        if not key:
            raise AppError(f"invalid --set {item!r}: empty key")
        values[key] = value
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
        return values_from_object(data)
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise AppError(f"values file not found: {file_path}")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AppError(f"invalid values JSON: {exc}") from exc
    return values_from_object(data)


def is_git_repo(path: Path) -> bool:
    try:
        import subprocess

        r = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--git-dir"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return r.returncode == 0
    except OSError:
        return False


def git_has_main(path: Path) -> bool:
    import subprocess

    for ref in ("refs/heads/main", "refs/remotes/origin/main"):
        r = subprocess.run(
            ["git", "-C", str(path), "show-ref", "--verify", "--quiet", ref],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if r.returncode == 0:
            return True
    return False


def git_children(path: Path) -> list[Path]:
    if not path.is_dir():
        return []
    kids: list[Path] = []
    try:
        entries = sorted(path.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for child in entries:
        if child.is_dir() and is_git_repo(child):
            kids.append(child)
    return kids


def classify_workspace(path: Path) -> str:
    if is_git_repo(path):
        return "single"
    if git_children(path):
        return "group"
    return "docs"


def workspace_has_main(path: Path, kind: str) -> bool:
    if kind == "single":
        return git_has_main(path)
    if kind == "group":
        return any(git_has_main(c) for c in git_children(path))
    return False


def heading_number(title: str) -> int | None:
    match = SECTION_NUM_RE.match(title.strip())
    if not match:
        return None
    return int(match.group(1))


def parse_branches(raw: str) -> list[str]:
    text = raw.strip()
    text = text.replace("`", "")
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    if not text:
        return []
    parts = [p.strip().strip("`").strip() for p in text.split(",")]
    return [p for p in parts if p]


def clean_optional(value: str) -> str:
    text = value.strip()
    if OPTIONAL_VALUE_RE.match(text):
        return ""
    return text


def parse_bool_toggle(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in TRUE_VALUES


def expand_workspace(raw: str) -> Path:
    return Path(raw.strip().strip("`")).expanduser()


def first_unfilled(fields: list[str]) -> str | None:
    for field in fields:
        found = unique_placeholders(field)
        if found:
            return found[0]
    return None


def parse_person_spec(spec: str, kind_slot: str) -> dict[str, Any]:
    """Parse Name=<workspace>[@b1,b2] into the same dict shape parse() uses."""
    text = spec.strip()
    if "=" not in text:
        raise AppError(
            f"invalid {kind_slot} spec {spec!r}: expected Name=<workspace>[@b1,b2]"
        )
    name, rest = text.split("=", 1)
    name = name.strip()
    if not name:
        raise AppError(f"empty name in {kind_slot} spec {spec!r}")
    if "@" in rest:
        workspace, branches_raw = rest.rsplit("@", 1)
        branches_raw = branches_raw.strip()
    else:
        workspace, branches_raw = rest, None
    workspace = workspace.strip()
    return {
        "kind_slot": kind_slot,
        "name": name,
        "workspace": workspace,
        "branches_raw": branches_raw,
        "responsibility": "",
    }


def materialize_person(person: dict[str, Any], role: str) -> dict[str, Any]:
    ws_raw = (person["workspace"] or "").strip().strip("`")
    if not ws_raw:
        raise AppError(f"missing workspace path for {person['name']!r}")
    ws = expand_workspace(ws_raw)
    if not ws.exists():
        raise AppError(
            f"workspace path does not exist for {person['name']!r}: {ws}"
        )
    if not ws.is_dir():
        raise AppError(
            f"workspace path is not a directory for {person['name']!r}: {ws}"
        )
    kind = classify_workspace(ws)
    branches = parse_branches(person["branches_raw"] or "")
    if not branches:
        if kind == "docs":
            branches = []
        elif workspace_has_main(ws, kind):
            branches = ["main"]
        else:
            raise AppError(
                f"no branches listed for {person['name']!r} and workspace "
                f"has no 'main' branch: {ws}"
            )
    return {
        "name": person["name"],
        "role": role,
        "workspace": str(ws),
        "branches": branches,
        "responsibility": person["responsibility"],
        "kind": kind,
    }


def materialize_people(
    people: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    hosts = [p for p in people if p["kind_slot"] == "host"]
    attendees_raw = [p for p in people if p["kind_slot"] == "attendee"]
    if not hosts:
        raise AppError("meeting configuration has no Host section")
    names = [p["name"] for p in hosts + attendees_raw]
    roles = unique_role_slugs(names)
    host = materialize_person(hosts[0], roles[0])
    attendees = [
        materialize_person(p, roles[i + 1]) for i, p in enumerate(attendees_raw)
    ]
    return host, attendees


def parse_configuration(text: str) -> dict[str, Any]:
    body = strip_html_comments(text)
    lines = body.splitlines()

    topic: dict[str, str] = {}
    people: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    rules_lines: list[str] = []
    section: str | None = None
    host_count = 0

    def flush_person() -> None:
        nonlocal current
        if current is not None:
            people.append(current)
            current = None

    i = 0
    while i < len(lines):
        raw_line = lines[i]
        stripped = raw_line.strip()
        heading = HEADING_RE.match(stripped)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            if level == 2:
                flush_person()
                num = heading_number(title)
                if num == 1:
                    section = "topic"
                elif num == 2:
                    section = "attendance"
                elif num == 8:
                    section = "rules"
                else:
                    section = "other"
                i += 1
                continue
            if level == 3 and section == "attendance":
                flush_person()
                host_match = HOST_HEADING_RE.match(stripped)
                att_match = ATTENDEE_HEADING_RE.match(stripped)
                if host_match:
                    host_count += 1
                    current = {
                        "kind_slot": "host",
                        "name": host_match.group(1).strip(),
                        "workspace": "",
                        "branches_raw": None,
                        "responsibility": "",
                    }
                elif att_match:
                    current = {
                        "kind_slot": "attendee",
                        "name": att_match.group(1).strip(),
                        "workspace": "",
                        "branches_raw": None,
                        "responsibility": "",
                    }
                i += 1
                continue
        if section == "rules":
            rules_lines.append(raw_line)
            i += 1
            continue
        bullet = BULLET_RE.match(stripped)
        if bullet and section == "topic":
            key = bullet.group(1).strip().lower()
            value = bullet.group(2).strip()
            topic[key] = value
        elif bullet and section == "attendance" and current is not None:
            key = bullet.group(1).strip().lower()
            value = bullet.group(2).strip()
            if key in {"workspace"}:
                current["workspace"] = value
            elif key in {"branch", "branches"}:
                current["branches_raw"] = value
            elif key in {"responsibility"}:
                current["responsibility"] = clean_optional(value)
        i += 1
    flush_person()

    rules = "\n".join(rules_lines).strip("\n")
    if rules:
        rules = rules.strip() + "\n"

    feature = topic.get("feature", "").strip()
    objective = topic.get("objective", "").strip()
    sprint = clean_optional(topic.get("sprint", ""))
    date_val = clean_optional(topic.get("date", ""))
    prd = clean_optional(topic.get("prd reference", ""))
    save_raw = topic.get("save minutes to vault")
    save_to_vault = parse_bool_toggle(save_raw)

    placeholder_fields = [
        feature,
        objective,
        sprint,
        date_val,
        prd,
        save_raw or "",
        rules,
    ]
    for person in people:
        placeholder_fields.extend(
            [
                person["name"],
                person["workspace"],
                person["branches_raw"] or "",
                person["responsibility"],
            ]
        )
    unfilled = first_unfilled(placeholder_fields)
    if unfilled is not None:
        raise AppError(
            f"unfilled placeholder {{{{{unfilled}}}}} in meeting configuration"
        )

    if host_count == 0:
        raise AppError("meeting configuration has no Host section")
    host, attendees = materialize_people(people)
    return {
        "feature": feature,
        "objective": objective,
        "sprint": sprint,
        "date": date_val,
        "prd_reference": prd,
        "save_to_vault": save_to_vault,
        "host": host,
        "attendees": attendees,
        "rules": rules,
    }


def list_templates(vault: Path) -> list[dict[str, str]]:
    folder = meeting_config_dir(vault)
    if not folder.is_dir():
        raise AppError(f"MeetingConfiguration not found: {folder}")
    entries: list[dict[str, str]] = []
    for path in sorted(folder.glob("Template*.md"), key=lambda p: p.name.lower()):
        if path.is_file():
            rel = path.relative_to(vault.resolve()).as_posix() if is_within(path, vault) else str(path)
            try:
                rel = path.resolve().relative_to(vault.resolve()).as_posix()
            except ValueError:
                rel = str(path)
            entries.append({"file": path.name, "path": str(path), "vault_relative_path": rel})
    return entries


def resolve_template(vault: Path, query: str) -> Path:
    folder = meeting_config_dir(vault)
    if not folder.is_dir():
        raise AppError(f"MeetingConfiguration not found: {folder}")
    raw = query.strip()
    if not raw:
        raise AppError("empty --template")
    candidates = list(folder.glob("Template*.md"))
    names = [p.name for p in candidates]
    choices = ", ".join(names) if names else "(none)"
    lowered = raw.lower()
    want = {lowered, Path(raw).name.lower()}
    if not lowered.endswith(".md"):
        want.add(lowered + ".md")
    matches = [p for p in candidates if p.name.lower() in want]
    if not matches:
        # substring / title match (strip "Template --- " prefix)
        extra = []
        for p in candidates:
            stem = p.name[:-3] if p.name.lower().endswith(".md") else p.name
            title = re.sub(r"^template\s*[—–-]+\s*", "", stem, flags=re.I)
            if lowered in stem.lower() or lowered == title.lower():
                extra.append(p)
        matches = extra
    if not matches:
        as_path = Path(raw).expanduser()
        if as_path.is_file():
            return as_path
        raise AppError(f"unknown template {query!r}. Choices: {choices}")
    unique: dict[str, Path] = {}
    for m in matches:
        unique[m.name] = m
    matches = list(unique.values())
    if len(matches) > 1:
        raise AppError(
            f"ambiguous template {query!r}. Matches: {', '.join(p.name for p in matches)}"
        )
    return matches[0]


def cmd_templates(vault: Path) -> dict[str, Any]:
    return {"templates": list_templates(vault)}


def cmd_render(
    vault: Path,
    template_query: str,
    name: str,
    values_path: str | None,
    force: bool,
    dry_run: bool,
    set_pairs: list[str] | None = None,
    feature: str | None = None,
    meeting: str | None = None,
) -> dict[str, Any]:
    src = resolve_template(vault, template_query)
    values = load_values(values_path)
    values.update(values_from_sets(set_pairs))
    rendered = replace_placeholders(src.read_text(encoding="utf-8"), values)
    feature_raw = (feature or "").strip()
    if not feature_raw:
        raise AppError("empty --feature")
    feature_slug = slugify(feature_raw)
    feature_slug, _feat_stripped = without_date_prefix(feature_slug)
    if not feature_slug:
        raise AppError(f"empty slug from {feature_raw!r}")
    if meeting and meeting.strip():
        meeting_slug = slugify(meeting.strip())
    else:
        meeting_slug = meeting_kind_from_template(src.name)
    meeting_slug, _stripped = without_date_prefix(meeting_slug)
    if not meeting_slug:
        raise AppError(f"empty slug from {meeting!r}")
    _old_meta, body = parse_frontmatter(rendered)
    body = body.lstrip("\n")
    title = (name or "").strip()
    if title.lower().endswith(".md"):
        title = title[:-3]
    if title:
        lines = body.splitlines(keepends=True)
        if (
            lines
            and HEADING_RE.match(lines[0].rstrip("\r\n"))
            and lines[0].lstrip().startswith("# ")
        ):
            rest = "".join(lines[1:]).lstrip("\n")
            body = f"# {title}\n\n" + rest
        else:
            body = f"# {title}\n\n" + body
    created = today_local()
    text = new_meeting_frontmatter(
        feature_slug, meeting_slug, src.name, created, []
    )
    text += "\n" + body if body else "\n"
    if not text.endswith("\n"):
        text += "\n"
    folder = meeting_config_dir(vault)
    cfg_root = folder.resolve()
    target = (cfg_root / feature_slug / f"{meeting_slug}.md").resolve()
    if not is_within(target, cfg_root) or target == cfg_root:
        raise AppError(f"refusing to write outside MeetingConfiguration: {target}")
    if target.exists() and not force:
        raise AppError(f"target exists: {target}. Pass --force to overwrite.")
    written = False
    if not dry_run:
        write_text_atomic(target, text)
        written = True
    rel = target.relative_to(vault.resolve()).as_posix()
    return {
        "path": str(target),
        "vault_relative_path": rel,
        "unfilled": unique_placeholders(text),
        "written": written,
    }


def cmd_adhoc(
    topic: str,
    host_spec: str,
    attendee_specs: list[str] | None,
    rules: str | None,
    feature: str | None = None,
) -> dict[str, Any]:
    topic_text = (topic or "").strip()
    if not topic_text:
        raise AppError("empty --topic")
    people = [parse_person_spec(host_spec, "host")]
    for spec in attendee_specs or []:
        people.append(parse_person_spec(spec, "attendee"))
    host, attendees = materialize_people(people)
    if rules is None or not str(rules).strip():
        rules_text = DEFAULT_ADHOC_RULES
    else:
        rules_text = str(rules).strip() + "\n"
    feature_text = (feature or "").strip() or topic_text
    return {
        "feature": feature_text,
        "objective": topic_text,
        "sprint": "",
        "date": "",
        "prd_reference": "",
        "save_to_vault": False,
        "host": host,
        "attendees": attendees,
        "rules": rules_text,
        "source": None,
    }


def cmd_parse(path: str) -> dict[str, Any]:
    if path == "-":
        text = sys.stdin.read()
        source = "<stdin>"
    else:
        file_path = Path(path).expanduser()
        if not file_path.is_file():
            raise AppError(f"configuration not found: {file_path}")
        text = file_path.read_text(encoding="utf-8")
        source = str(file_path)
    data = parse_configuration(text)
    data["source"] = source
    return data


def stringify_minutes_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict):
                lines.append("- " + json.dumps(item, ensure_ascii=False))
            else:
                lines.append(f"- {item}")
        return "\n".join(lines)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value).rstrip() + ("\n" if str(value).strip() else "")


def load_minutes(raw: str) -> dict[str, str]:
    text = raw.strip()
    result = {k: "" for k in MINUTE_KEYS}
    if not text:
        return result
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        for key in MINUTE_KEYS:
            if key in data:
                result[key] = stringify_minutes_value(data[key]).rstrip()
        return result
    # Markdown: split on ## headings that look like the five sections.
    current: str | None = None
    buckets: dict[str, list[str]] = {k: [] for k in MINUTE_KEYS}
    heading_map = {
        "agenda": "agenda",
        "discussion": "discussion",
        "decisions": "decisions",
        "action items": "action_items",
        "action_items": "action_items",
        "conclusion": "conclusion",
    }
    for line in raw.splitlines():
        heading = HEADING_RE.match(line.strip())
        if heading and len(heading.group(1)) <= 2:
            title = heading.group(2).strip().lower()
            title = re.sub(r"^\d+[.\s]+", "", title)
            title = re.sub(r"\(optional\)", "", title).strip()
            current = heading_map.get(title)
            continue
        if current:
            buckets[current].append(line)
    for key in MINUTE_KEYS:
        result[key] = "\n".join(buckets[key]).strip()
    return result


def replace_sections_3_to_7(text: str, minutes: dict[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    replaced: set[int] = set()
    while i < len(lines):
        heading = HEADING_RE.match(lines[i].rstrip("\r\n"))
        if heading and len(heading.group(1)) == 2:
            num = heading_number(heading.group(2).strip())
            if num in SECTION_MINUTE_MAP:
                key = SECTION_MINUTE_MAP[num]
                out.append(lines[i])
                body = minutes.get(key, "").rstrip()
                out.append("\n")
                if body:
                    if not body.endswith("\n"):
                        body += "\n"
                    out.append(body)
                    if not body.endswith("\n\n"):
                        out.append("\n")
                i += 1
                while i < len(lines):
                    nxt = HEADING_RE.match(lines[i].rstrip("\r\n"))
                    if nxt and len(nxt.group(1)) <= 2:
                        break
                    i += 1
                replaced.add(num)
                continue
        out.append(lines[i])
        i += 1
    missing = [n for n in SECTION_MINUTE_MAP if n not in replaced]
    if missing:
        insert_at = None
        for idx, line in enumerate(out):
            heading = HEADING_RE.match(line.rstrip("\r\n"))
            if heading and len(heading.group(1)) == 2:
                num = heading_number(heading.group(2).strip())
                if num == 8:
                    insert_at = idx
                    break
        block_lines: list[str] = []
        titles = {
            3: "3. Agenda",
            4: "4. Discussion",
            5: "5. Decisions",
            6: "6. Action Items",
            7: "7. Conclusion",
        }
        for n in missing:
            block_lines.append(f"## {titles[n]}\n")
            body = minutes.get(SECTION_MINUTE_MAP[n], "").rstrip()
            block_lines.append("\n")
            if body:
                block_lines.append(body + "\n\n")
            else:
                block_lines.append("\n")
        if insert_at is None:
            out.extend(block_lines)
        else:
            out = out[:insert_at] + block_lines + out[insert_at:]
    return "".join(out)


def parse_record_date(raw: str) -> str:
    text = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    # Allow other date-like strings that start with ISO date.
    match = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    if match:
        return match.group(1)
    return datetime.date.today().isoformat()


ROOM_MSG_RE = re.compile(
    r"^\[(\d{2}:\d{2}:\d{2})\][ \t]+<([^@>]+)@([0-9a-f]+)>(?:[ \t]+(.*))?$"
)


def parse_transcript_room_messages(text: str) -> list[tuple[str, str, str]]:
    """(time, identity, text) for each room message, in file order."""
    messages: list[tuple[str, str, str]] = []
    for raw in text.splitlines():
        match = ROOM_MSG_RE.match(raw)
        if match:
            messages.append((match.group(1), match.group(2), match.group(4) or ""))
    return messages


def last_summary_lines(text: str) -> list[str] | None:
    """Last SUMMARY room message plus same-identity, same-timestamp continuations."""
    messages = parse_transcript_room_messages(text)
    last_i: int | None = None
    for i, (_time, _ident, msg) in enumerate(messages):
        if msg.startswith("SUMMARY"):
            last_i = i
    if last_i is None:
        return None
    time, ident, first = messages[last_i]
    lines = [first]
    for j in range(last_i + 1, len(messages)):
        cont_time, cont_ident, msg = messages[j]
        if cont_time == time and cont_ident == ident:
            lines.append(msg)
        else:
            break
    return lines


def minute_heading_key(title: str) -> str | None:
    t = title.strip().lower()
    t = re.sub(r"^\d+[.\s]+", "", t)
    t = re.sub(r"\(optional\)", "", t).strip()
    t = t.rstrip(":").strip()
    return {
        "agenda": "agenda",
        "discussion": "discussion",
        "decisions": "decisions",
        "action items": "action_items",
        "action_items": "action_items",
        "conclusion": "conclusion",
    }.get(t)


def minutes_from_summary_lines(lines: list[str]) -> dict[str, str]:
    result = {k: "" for k in MINUTE_KEYS}
    buckets: dict[str, list[str]] = {k: [] for k in MINUTE_KEYS}
    current: str | None = None
    if len(lines) == 1 and "|" in lines[0]:
        for part in lines[0].split("|"):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                heading, rest = part.split(":", 1)
                key = minute_heading_key(heading)
                if key:
                    current = key
                    rest = rest.strip()
                    if rest:
                        buckets[current].append(rest)
                    continue
            if current:
                buckets[current].append(part)
    else:
        for line in lines:
            stripped = line.strip()
            heading = HEADING_RE.match(stripped)
            if heading:
                key = minute_heading_key(heading.group(2))
                if key:
                    current = key
                    continue
            key = minute_heading_key(stripped)
            if key:
                current = key
                continue
            if current:
                buckets[current].append(line)
    for key in MINUTE_KEYS:
        result[key] = "\n".join(buckets[key]).strip()
    return result


def append_transcript_section(text: str, transcript: str) -> str:
    path = transcript.strip()
    if not path:
        return text
    body = text if text.endswith("\n") else text + "\n"
    return body + f"\n## Transcript\n\n[`{path}`]({path})\n"


def first_sentence(text: str, max_len: int = 80) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    end = len(stripped)
    for i, ch in enumerate(stripped):
        if ch in ".!?":
            end = i + 1
            break
    sentence = stripped[:end].strip()
    if len(sentence) > max_len:
        return sentence[:max_len]
    return sentence


def feature_title(data: dict[str, Any]) -> str:
    feature = str(data.get("feature") or "").strip()
    if feature:
        return feature
    return first_sentence(str(data.get("objective") or ""))


def resolve_feature_slug(data: dict[str, Any], feature_arg: str | None) -> str:
    explicit = (feature_arg or "").strip()
    if explicit:
        raw = explicit
    else:
        derived = str(data.get("feature") or "").strip()
        if not derived:
            derived = str(data.get("objective") or "").strip()
        raw = first_clause(derived)
    if not raw:
        raise AppError(
            "empty feature: pass --feature or set JSON feature/objective"
        )
    slug = slugify(raw)
    slug, _stripped = without_date_prefix(slug)
    if not slug:
        raise AppError(f"empty slug from {raw!r}")
    return slug


def resolve_template_label(
    data: dict[str, Any], template_file: str | None = None
) -> str:
    if template_file:
        return template_file
    source = data.get("source")
    if source and str(source) not in {"<stdin>", "None"}:
        src = Path(str(source)).expanduser()
        if src.is_file():
            meta, _body = parse_frontmatter(src.read_text(encoding="utf-8"))
            tmpl = (meta.get("template") or "").strip()
            if tmpl:
                return tmpl
    return "adhoc"


def resolve_meeting_slug(
    data: dict[str, Any],
    meeting_arg: str | None,
    *,
    template_name: str | None = None,
) -> str:
    slug: str | None = None
    if meeting_arg and meeting_arg.strip():
        slug = slugify(meeting_arg.strip())
    else:
        tmpl = template_name if template_name is not None else None
        if tmpl is None:
            tmpl = resolve_template_label(data)
        if tmpl and tmpl != "adhoc":
            slug = meeting_kind_from_template(tmpl)
        else:
            source = data.get("source")
            if source and str(source) not in {"<stdin>", "None"}:
                src = Path(str(source)).expanduser()
                if src.is_file():
                    meta, _body = parse_frontmatter(
                        src.read_text(encoding="utf-8")
                    )
                    if (meta.get("meeting") or "").strip():
                        slug = slugify(meta["meeting"].strip())
                    elif (meta.get("template") or "").strip() not in {"", "adhoc"}:
                        slug = meeting_kind_from_template(meta["template"])
            if slug is None:
                topic = str(data.get("objective") or data.get("feature") or "")
                slug = adhoc_meeting_type(topic)
    slug, _stripped = without_date_prefix(slug)
    if not slug:
        raise AppError("empty slug from meeting name")
    return slug


def new_meeting_frontmatter(
    feature_slug: str,
    meeting_slug: str,
    template: str,
    created: str,
    rooms: list[str],
) -> str:
    tmpl = template.replace('"', '\\"')
    return (
        "---\n"
        "type: meeting-configuration\n"
        f"feature: {feature_slug}\n"
        f"meeting: {meeting_slug}\n"
        f'template: "{tmpl}"\n'
        "status: active\n"
        f"created: {created}\n"
        f"rooms: {format_frontmatter_list(rooms)}\n"
        f"tags: [meeting-configuration, {meeting_slug}]\n"
        "---\n"
    )


def new_record_frontmatter(
    feature_slug: str,
    meeting_slug: str,
    room: str,
    config_rel: str,
    created: str,
) -> str:
    cfg = config_rel.replace('"', '\\"')
    return (
        "---\n"
        "type: meeting-record\n"
        f"feature: {feature_slug}\n"
        f"meeting: {meeting_slug}\n"
        f"room: {room}\n"
        f'config: "{cfg}"\n'
        f"created: {created}\n"
        f"tags: [meeting-record, {meeting_slug}]\n"
        "---\n"
    )


def new_log_frontmatter(room: str, config_rel: str, created: str) -> str:
    cfg = config_rel.replace('"', '\\"')
    return (
        "---\n"
        "type: meeting-log\n"
        f"room: {room}\n"
        f'config: "{cfg}"\n'
        f"created: {created}\n"
        "tags: [meeting-log]\n"
        "---\n"
    )


def longest_backtick_run(text: str) -> int:
    longest = 0
    run = 0
    for ch in text:
        if ch == "`":
            run += 1
            if run > longest:
                longest = run
        else:
            run = 0
    return longest


def code_fence_for(text: str) -> str:
    """Opening/closing fence longer than any backtick run in text (CommonMark)."""
    return "`" * max(3, longest_backtick_run(text) + 1)


def person_signature(person: dict[str, Any]) -> tuple[Any, ...]:
    ws = str(person.get("workspace") or "").strip()
    if ws:
        ws = str(Path(ws).expanduser())
    branches = person.get("branches") or []
    if isinstance(branches, str):
        items = parse_branches(branches)
    else:
        items = [str(b).strip() for b in branches if str(b).strip()]
    return (
        str(person.get("name") or "").strip(),
        ws,
        tuple(items),
        str(person.get("kind") or "").strip(),
    )


def config_participants_equal(
    existing: dict[str, Any], room_data: dict[str, Any]
) -> bool:
    host_a = existing.get("host")
    host_b = room_data.get("host")
    if not isinstance(host_a, dict) or not isinstance(host_b, dict):
        return False
    atts_a = existing.get("attendees") or []
    atts_b = room_data.get("attendees") or []
    if not isinstance(atts_a, list) or not isinstance(atts_b, list):
        return False
    if person_signature(host_a) != person_signature(host_b):
        return False
    if len(atts_a) != len(atts_b):
        return False
    for a, b in zip(atts_a, atts_b):
        if not isinstance(a, dict) or not isinstance(b, dict):
            return False
        if person_signature(a) != person_signature(b):
            return False
    rules_a = str(existing.get("rules") or "").strip()
    rules_b = str(room_data.get("rules") or "").strip()
    return rules_a == rules_b


def upsert_frontmatter_rooms(text: str, rooms: list[str]) -> str:
    line = f"rooms: {format_frontmatter_list(rooms)}"
    match = FRONTMATTER_RE.match(text)
    if not match:
        return text
    fm = match.group(1)
    if re.search(r"^rooms:", fm, re.M):
        fm = re.sub(r"^rooms:[ \t]*.*$", line, fm, count=1, flags=re.M)
        if not fm.endswith("\n"):
            fm += "\n"
    else:
        if not fm.endswith("\n"):
            fm += "\n"
        fm += line + "\n"
    rest = text[match.end() :]
    if rest.startswith("\n"):
        rest = rest[1:]
    return f"---\n{fm}---\n" + rest


def is_template_note(path: Path) -> bool:
    return bool(re.match(r"^template\b", path.name, re.I))


def usable_source_path(source_raw: Any, vault: Path) -> Path | None:
    """Existing file inside the current vault, else None (ignore stale source)."""
    if not source_raw or str(source_raw) in {"<stdin>", "None"}:
        return None
    src = Path(str(source_raw)).expanduser()
    if not src.is_file():
        return None
    if not is_within(src, vault):
        return None
    return src


def is_pattern_config(path: Path, vault: Path) -> bool:
    root = meeting_config_dir(vault).resolve()
    resolved = path.resolve()
    if not is_within(resolved, root) or resolved == root:
        return False
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return False
    if len(rel.parts) != 2:
        return False
    feature_dir, filename = rel.parts
    if not filename.lower().endswith(".md"):
        return False
    if RESERVED_NOTE_RE.match(filename) or RESERVED_NOTE_RE.match(feature_dir):
        return False
    return True


def pick_config_target(
    folder: Path,
    meeting_slug: str,
    data: dict[str, Any],
    force: bool,
) -> tuple[Path, str]:
    """Return (path, 'write'|'reuse')."""
    base = folder / f"{meeting_slug}.md"
    if force:
        return base, "write"
    n = 1
    while True:
        if n == 1:
            cand = base
        else:
            cand = folder / f"{meeting_slug}-{n}.md"
        if not cand.exists():
            return cand, "write"
        try:
            existing = parse_configuration(cand.read_text(encoding="utf-8"))
        except AppError:
            n += 1
            continue
        if config_participants_equal(existing, data):
            return cand, "reuse"
        n += 1


def home_relative_workspace(workspace: str) -> str:
    """Write $HOME as ~ so notes stay portable. Leave paths outside $HOME as-is."""
    text = workspace.strip()
    if not text or text == "~" or text.startswith("~/"):
        return text
    home = str(Path.home())
    if text == home:
        return "~"
    prefix = home.rstrip(os.sep) + os.sep
    if text.startswith(prefix):
        return "~/" + text[len(prefix) :].replace(os.sep, "/")
    return text


def format_branches_list(branches: Any) -> str:
    if not branches:
        return "[]"
    if isinstance(branches, str):
        items = parse_branches(branches)
    else:
        items = [str(b).strip() for b in branches if str(b).strip()]
    return "[" + ", ".join(items) + "]"


def format_person_section(heading: str, person: dict[str, Any]) -> str:
    name = str(person.get("name") or "").strip()
    ws = home_relative_workspace(str(person.get("workspace") or ""))
    branches = format_branches_list(person.get("branches"))
    resp = str(person.get("responsibility") or "").strip()
    if not resp:
        resp = "(Optional)"
    return (
        f"### {heading} — {name}\n"
        "\n"
        f"- **Workspace:** `{ws}`\n"
        "\n"
        f"- **Branches:** {branches}\n"
        "\n"
        f"- **Responsibility:** {resp}\n"
        "\n"
    )


def render_save_note(
    data: dict[str, Any],
    room: str,
    name: str | None,
    feature_slug: str,
    meeting_slug: str,
    template: str,
    created: str,
    rooms: list[str],
) -> str:
    title = (name or "").strip() or feature_title(data) or room
    feature = str(data.get("feature") or "").strip() or feature_title(data)
    objective = str(data.get("objective") or "").strip()
    sprint = str(data.get("sprint") or "").strip() or "(Optional)"
    date_val = str(data.get("date") or "").strip() or "(Optional)"
    prd = str(data.get("prd_reference") or "").strip() or "(Optional)"
    save = "yes" if data.get("save_to_vault") else "no"
    host = data.get("host")
    if not isinstance(host, dict):
        raise AppError("config JSON has no host")
    attendees = data.get("attendees") or []
    if not isinstance(attendees, list):
        raise AppError("config JSON attendees must be a list")
    rules = str(data.get("rules") or "")
    if rules and not rules.endswith("\n"):
        rules += "\n"
    parts: list[str] = [
        new_meeting_frontmatter(
            feature_slug, meeting_slug, template, created, rooms
        ),
        f"# {title}\n",
        "\n",
        "## 1. Topic\n",
        "\n",
        f"- **Feature:** {feature}\n",
        "\n",
        f"- **Objective:** {objective}\n",
        "\n",
        f"- **Sprint:** {sprint}\n",
        "\n",
        f"- **Date:** {date_val}\n",
        "\n",
        f"- **PRD Reference:** {prd}\n",
        "\n",
        f"- **Save Minutes to Vault:** {save}\n",
        "\n",
        "## 2. Attendance\n",
        "\n",
        format_person_section("Host", host),
    ]
    for i, att in enumerate(attendees, start=1):
        if not isinstance(att, dict):
            raise AppError(f"attendee {i} is not an object")
        parts.append(format_person_section(f"Attendee {i}", att))
    parts.extend(
        [
            "## 3. Agenda (Optional)\n",
            "\n",
            "## 4. Discussion (Optional)\n",
            "\n",
            "## 5. Decisions (Optional)\n",
            "\n",
            "## 6. Action Items (Optional)\n",
            "\n",
            "## 7. Conclusion (Optional)\n",
            "\n",
            "## 8. Meeting Rules\n",
            "\n",
            rules,
        ]
    )
    text = "".join(parts)
    if not text.endswith("\n"):
        text += "\n"
    return text


def load_config_json(path: str) -> tuple[Path, dict[str, Any]]:
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise AppError(f"config JSON not found: {file_path}")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AppError(f"invalid config JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AppError("config JSON must be an object")
    return file_path, data


def _save_config_result(
    status: str,
    path: Path,
    vault: Path,
    index_needed: bool,
    dry_run: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": status,
        "path": vault_relative_path(path, vault),
        "index_needed": index_needed,
    }
    if dry_run:
        payload["dry_run"] = True
    return payload


def cmd_save_config(
    vault: Path,
    config_json: str,
    room: str,
    name: str | None,
    force: bool,
    dry_run: bool,
    feature: str | None = None,
    meeting: str | None = None,
) -> dict[str, Any]:
    room_id = (room or "").strip()
    if not room_id:
        raise AppError("empty --room")
    json_path, data = load_config_json(config_json)
    cfg_root = meeting_config_dir(vault).resolve()

    src = usable_source_path(data.get("source"), vault)
    if src is not None and not is_template_note(src):
        if not is_pattern_config(src, vault):
            return _save_config_result("source", src, vault, False, dry_run)
        if not dry_run:
            text = src.read_text(encoding="utf-8")
            meta, _body = parse_frontmatter(text)
            rooms = parse_frontmatter_list(meta.get("rooms"))
            if room_id not in rooms:
                rooms.append(room_id)
                text = upsert_frontmatter_rooms(text, rooms)
                write_text_atomic(src, text)
            data["source"] = str(src.resolve())
            write_json_atomic(data, str(json_path))
        return _save_config_result("reused", src, vault, False, dry_run)

    feature_slug = resolve_feature_slug(data, feature)
    template = resolve_template_label(data)
    meeting_slug = resolve_meeting_slug(data, meeting, template_name=template)
    folder = cfg_root / feature_slug
    target, action = pick_config_target(folder, meeting_slug, data, force)
    target = target.resolve()
    if not is_within(target, cfg_root) or target == cfg_root:
        raise AppError(
            f"refusing to write outside MeetingConfiguration: {target}"
        )

    if action == "reuse":
        if not dry_run:
            text = target.read_text(encoding="utf-8")
            meta, _body = parse_frontmatter(text)
            rooms = parse_frontmatter_list(meta.get("rooms"))
            if room_id not in rooms:
                rooms.append(room_id)
                text = upsert_frontmatter_rooms(text, rooms)
                write_text_atomic(target, text)
            data["source"] = str(target)
            write_json_atomic(data, str(json_path))
        return _save_config_result("reused", target, vault, False, dry_run)

    created = today_local()
    text = render_save_note(
        data,
        room_id,
        name,
        feature_slug,
        meeting_slug,
        template,
        created,
        [room_id],
    )
    if not dry_run:
        write_text_atomic(target, text)
        data["source"] = str(target)
        write_json_atomic(data, str(json_path))
    return _save_config_result("wrote", target, vault, True, dry_run)


def cmd_configs(vault: Path, feature: str | None) -> dict[str, Any]:
    root = meeting_config_dir(vault)
    if not root.is_dir():
        return {"configs": []}
    feature_slug = None
    if feature:
        feature_slug = slugify(feature)
        feature_slug, _stripped = without_date_prefix(feature_slug)
    configs: list[dict[str, Any]] = []
    feat_dirs = sorted(
        (p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name
    )
    for feat_dir in feat_dirs:
        if RESERVED_NOTE_RE.match(feat_dir.name):
            continue
        if feature_slug and feat_dir.name != feature_slug:
            continue
        for md in sorted(feat_dir.glob("*.md"), key=lambda p: p.name):
            if not md.is_file():
                continue
            if RESERVED_NOTE_RE.match(md.name):
                continue
            meta, _body = parse_frontmatter(md.read_text(encoding="utf-8"))
            configs.append(
                {
                    "feature": feat_dir.name,
                    "file": md.name,
                    "created": meta.get("created"),
                    "status": meta.get("status"),
                    "rooms": parse_frontmatter_list(meta.get("rooms")),
                }
            )
    return {"configs": configs}


def cmd_record(
    vault: Path,
    config_path: str,
    room: str,
    minutes_path: str,
    force: bool,
    transcript: str | None = None,
    from_transcript: str | None = None,
) -> dict[str, Any]:
    cfg_file = Path(config_path).expanduser()
    if not cfg_file.is_file():
        raise AppError(f"configuration not found: {cfg_file}")
    config_text = cfg_file.read_text(encoding="utf-8")
    parsed = parse_configuration(config_text)
    if from_transcript:
        tp = Path(from_transcript).expanduser()
        if not tp.is_file():
            raise AppError(f"transcript not found: {tp}")
        block = last_summary_lines(tp.read_text(encoding="utf-8"))
        if block is None:
            raise TranscriptError(f"no SUMMARY message found in transcript: {tp}")
        minutes = minutes_from_summary_lines(block)
        if not transcript:
            transcript = str(tp)
    elif minutes_path == "-":
        raw = sys.stdin.read()
        minutes = load_minutes(raw)
    else:
        mp = Path(minutes_path).expanduser()
        if not mp.is_file():
            raise AppError(f"minutes file not found: {mp}")
        raw = mp.read_text(encoding="utf-8")
        minutes = load_minutes(raw)
    new_text = replace_sections_3_to_7(config_text, minutes)
    if transcript:
        new_text = append_transcript_section(new_text, transcript)
    meta, body = parse_frontmatter(new_text)
    feature_raw = (meta.get("feature") or parsed.get("feature") or "").strip()
    if not feature_raw:
        feature_raw = feature_title(parsed)
    if not feature_raw:
        raise AppError("empty feature on configuration; cannot name MeetingRecord")
    feature_slug = slugify(feature_raw)
    feature_slug, _feat_stripped = without_date_prefix(feature_slug)
    if not feature_slug:
        raise AppError(f"empty slug from {feature_raw!r}")
    meeting_raw = (meta.get("meeting") or "").strip()
    if meeting_raw:
        meeting_slug = slugify(meeting_raw)
        meeting_slug, _stripped = without_date_prefix(meeting_slug)
        if not meeting_slug:
            raise AppError("empty slug from meeting name")
    else:
        tmpl = (meta.get("template") or "").strip() or None
        meeting_slug = resolve_meeting_slug(
            parsed, None, template_name=tmpl
        )
    created = today_local()
    if is_within(cfg_file, vault):
        config_rel = cfg_file.resolve().relative_to(vault.resolve()).as_posix()
    else:
        config_rel = str(cfg_file)
    record_text = new_record_frontmatter(
        feature_slug, meeting_slug, room, config_rel, created
    )
    body = body.lstrip("\n")
    record_text += "\n" + body if body else "\n"
    if not record_text.endswith("\n"):
        record_text += "\n"
    filename = f"{meeting_slug}-{room}.md"
    dest_dir = meeting_record_dir(vault) / feature_slug
    target = (dest_dir / filename).resolve()
    record_root = meeting_record_dir(vault).resolve()
    if not is_within(target, record_root) or target == record_root:
        raise AppError(f"refusing to write outside MeetingRecord: {target}")
    if target.exists() and not force:
        raise AppError(f"target exists: {target}. Pass --force to overwrite.")
    write_text_atomic(target, record_text)
    rel = target.relative_to(vault.resolve()).as_posix()
    sys.stdout.write(rel + "\n")
    return {
        "path": str(target),
        "vault_relative_path": rel,
        "written": True,
    }


def cmd_save_log(
    vault: Path,
    config_path: str,
    room: str,
    transcript: str,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    room_id = (room or "").strip()
    if not room_id or "/" in room_id or "\\" in room_id or room_id in {".", ".."}:
        raise AppError("invalid --room")
    cfg_file = Path(config_path).expanduser()
    if not cfg_file.is_file():
        raise AppError(f"configuration not found: {cfg_file}")
    if not is_within(cfg_file, vault):
        raise AppError(f"configuration is not inside the vault: {cfg_file}")
    tp = Path(transcript).expanduser()
    if not tp.is_file():
        raise AppError(f"transcript not found: {tp}")
    trans_text = tp.read_text(encoding="utf-8")
    body = trans_text if trans_text.endswith("\n") or not trans_text else trans_text + "\n"
    fence = code_fence_for(body)
    config_rel = vault_relative_path(cfg_file, vault)
    created = today_local()
    text = new_log_frontmatter(room_id, config_rel, created)
    text += f"\n# Transcript — {room_id}\n\n{fence}\n{body}{fence}\n"
    target = (cfg_file.resolve().parent / "logs" / f"{room_id}.md").resolve()
    if not is_within(target, vault):
        raise AppError(f"refusing to write outside the vault: {target}")
    if target.exists() and not force:
        raise AppError(f"target exists: {target}. Pass --force to overwrite.")
    if not dry_run:
        write_text_atomic(target, text)
        note_text = cfg_file.read_text(encoding="utf-8")
        meta, _rest = parse_frontmatter(note_text)
        if "rooms" in meta:
            rooms = parse_frontmatter_list(meta.get("rooms"))
            if room_id not in rooms:
                rooms.append(room_id)
                note_text = upsert_frontmatter_rooms(note_text, rooms)
                write_text_atomic(cfg_file, note_text)
    rel = vault_relative_path(target, vault)
    payload: dict[str, Any] = {"status": "wrote", "path": rel}
    if dry_run:
        payload["dry_run"] = True
    return payload


class StderrParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"error: {message}", file=sys.stderr)
        raise SystemExit(2)


def build_parser() -> StderrParser:
    parser = StderrParser(
        prog="meeting_config.py",
        description="Meeting configuration helpers for or-host-chat-room.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("templates", help="list MeetingConfiguration templates")

    render = sub.add_parser("render", help="render a configuration from a template")
    render.add_argument("--template", required=True)
    render.add_argument("--feature", required=True)
    render.add_argument("--meeting", default=None)
    render.add_argument("--name", required=True, help="note title (not the filename)")
    render.add_argument("--values", default=None)
    render.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="placeholder value (repeatable). Overrides --values for the same key.",
    )
    render.add_argument("--force", action="store_true")
    render.add_argument("--dry-run", action="store_true")

    parse_p = sub.add_parser("parse", help="parse a meeting configuration to JSON")
    parse_p.add_argument("path")
    parse_p.add_argument(
        "--out",
        default=None,
        help="write JSON to this path (tmp + rename) and print 'wrote <path>'",
    )

    adhoc = sub.add_parser(
        "adhoc",
        help="build meeting JSON with no configuration note (save_to_vault=false)",
    )
    adhoc.add_argument("--topic", required=True)
    adhoc.add_argument(
        "--host",
        required=True,
        help="Name=<workspace>[@b1,b2]",
    )
    adhoc.add_argument(
        "--attendee",
        action="append",
        default=[],
        help="Name=<workspace>[@b1,b2] (repeatable)",
    )
    adhoc.add_argument(
        "--feature",
        default=None,
        help="short feature name stored on the JSON (else the topic)",
    )
    adhoc.add_argument(
        "--rules",
        default=None,
        help="meeting rules; default is the Example's six rules",
    )
    adhoc.add_argument(
        "--out",
        default=None,
        help="write JSON to this path (tmp + rename) and print 'wrote <path>'",
    )

    save_parent = argparse.ArgumentParser(add_help=False)
    save_parent.add_argument("--config-json", required=True)
    save_parent.add_argument("--room", required=True)
    save_parent.add_argument("--feature", default=None)
    save_parent.add_argument("--meeting", default=None)
    save_parent.add_argument("--name", default=None)
    save_parent.add_argument("--force", action="store_true")
    save_parent.add_argument("--dry-run", action="store_true")
    sub.add_parser(
        "save-config",
        parents=[save_parent],
        help="write JSON as SharedPlan/MeetingConfiguration/<feature>/<meeting>.md",
    )
    sub.add_parser(
        "save-note",
        parents=[save_parent],
        help="alias of save-config",
    )

    configs_p = sub.add_parser(
        "configs",
        help="list saved MeetingConfiguration notes",
    )
    configs_p.add_argument("--feature", default=None)

    record = sub.add_parser("record", help="write minutes into MeetingRecord")
    record.add_argument("--config", required=True)
    record.add_argument("--room", required=True)
    record.add_argument("--minutes", default="-")
    record.add_argument("--force", action="store_true")
    record.add_argument(
        "--transcript",
        default=None,
        help="path to the /tmp transcript; appended as ## Transcript",
    )
    record.add_argument(
        "--from-transcript",
        default=None,
        metavar="PATH",
        help="extract last SUMMARY from this transcript (also sets the Transcript link)",
    )

    save_log = sub.add_parser(
        "save-log",
        help="write the transcript next to a configuration note (logs/<room>.md)",
    )
    save_log.add_argument("--config", required=True, help="configuration note path")
    save_log.add_argument("--room", required=True)
    save_log.add_argument("--transcript", required=True)
    save_log.add_argument("--force", action="store_true")
    save_log.add_argument("--dry-run", action="store_true")
    return parser


def dispatch(args: argparse.Namespace) -> dict[str, Any] | None:
    vault = vault_root()
    if args.command == "templates":
        return cmd_templates(vault)
    if args.command == "render":
        return cmd_render(
            vault,
            args.template,
            args.name,
            args.values,
            args.force,
            args.dry_run,
            args.set,
            args.feature,
            args.meeting,
        )
    if args.command == "parse":
        data = cmd_parse(args.path)
        if args.out:
            target = write_json_atomic(data, args.out)
            sys.stdout.write(f"wrote {target}\n")
            return None
        return data
    if args.command == "adhoc":
        data = cmd_adhoc(
            args.topic, args.host, args.attendee, args.rules, args.feature
        )
        if args.out:
            target = write_json_atomic(data, args.out)
            sys.stdout.write(f"wrote {target}\n")
            return None
        return data
    if args.command in {"save-config", "save-note"}:
        return cmd_save_config(
            vault,
            args.config_json,
            args.room,
            args.name,
            args.force,
            args.dry_run,
            args.feature,
            args.meeting,
        )
    if args.command == "configs":
        return cmd_configs(vault, args.feature)
    if args.command == "record":
        return cmd_record(
            vault,
            args.config,
            args.room,
            args.minutes,
            args.force,
            args.transcript,
            args.from_transcript,
        )
    if args.command == "save-log":
        return cmd_save_log(
            vault,
            args.config,
            args.room,
            args.transcript,
            args.force,
            args.dry_run,
        )
    raise AppError(f"unknown command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        payload = dispatch(args)
        # record already printed the vault-relative path.
        if args.command == "record":
            return 0
        if payload is not None:
            emit(payload)
        return 0
    except TranscriptError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except AppError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 2
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
