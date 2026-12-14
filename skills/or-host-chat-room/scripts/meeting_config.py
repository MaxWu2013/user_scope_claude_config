#!/usr/bin/env python3
"""Meeting configuration notes: list templates, render, parse, record minutes.

Python 3 standard library only. Run with python3 -I.
On user-facing parse/record failures print a clear message to stderr and exit 2.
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
) -> dict[str, Any]:
    src = resolve_template(vault, template_query)
    values = load_values(values_path)
    values.update(values_from_sets(set_pairs))
    text = replace_placeholders(src.read_text(encoding="utf-8"), values)
    if not name.lower().endswith(".md"):
        filename = name + ".md"
    else:
        filename = name
    folder = meeting_config_dir(vault)
    target = (folder / filename).resolve()
    if not is_within(target, folder) or target == folder.resolve():
        raise AppError(f"refusing to write outside MeetingConfiguration: {target}")
    if target.exists() and not force:
        raise AppError(f"target exists: {target}. Pass --force to overwrite.")
    written = False
    if not dry_run:
        folder.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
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
    return {
        "feature": topic_text,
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
    feature = parsed.get("feature") or ""
    feature_slug = slugify(feature)
    date_str = parse_record_date(parsed.get("date") or "")
    filename = f"{date_str}-{room}.md"
    dest_dir = meeting_record_dir(vault) / feature_slug
    target = (dest_dir / filename).resolve()
    record_root = meeting_record_dir(vault).resolve()
    if not is_within(target, record_root) or target == record_root:
        raise AppError(f"refusing to write outside MeetingRecord: {target}")
    if target.exists() and not force:
        raise AppError(f"target exists: {target}. Pass --force to overwrite.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    tmp.replace(target)
    rel = target.relative_to(vault.resolve()).as_posix()
    sys.stdout.write(rel + "\n")
    return {
        "path": str(target),
        "vault_relative_path": rel,
        "written": True,
    }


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
    render.add_argument("--name", required=True)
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
        "--rules",
        default=None,
        help="meeting rules; default is the Example's six rules",
    )
    adhoc.add_argument(
        "--out",
        default=None,
        help="write JSON to this path (tmp + rename) and print 'wrote <path>'",
    )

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
        )
    if args.command == "parse":
        data = cmd_parse(args.path)
        if args.out:
            target = write_json_atomic(data, args.out)
            sys.stdout.write(f"wrote {target}\n")
            return None
        return data
    if args.command == "adhoc":
        data = cmd_adhoc(args.topic, args.host, args.attendee, args.rules)
        if args.out:
            target = write_json_atomic(data, args.out)
            sys.stdout.write(f"wrote {target}\n")
            return None
        return data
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
    raise AppError(f"unknown command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        payload = dispatch(args)
        # record already printed the vault-relative path; still emit JSON after it
        # so callers can parse either line. For record, print JSON on stderr? Spec
        # says print the vault-relative path. Keep stdout as that path only.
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
