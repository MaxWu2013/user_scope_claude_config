#!/usr/bin/env python3
"""Refresh and resolve notes in the default Obsidian vault.

Prints exactly one JSON object on stdout. Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import posixpath
import re
import subprocess
import sys
import traceback
import unicodedata
import urllib.parse
from typing import Any

DEFAULT_VAULT = "~/workplace/project/Obsidian_doc"
SKIP_DIRS = frozenset({".git", ".obsidian", ".trash", "node_modules", ".claude"})
CONTENT_EXTS = frozenset({".md", ".canvas", ".base", ".txt"})
MAX_CONTENT_BYTES = 2 * 1024 * 1024
FETCH_TIMEOUT = 60
GIT_TIMEOUT = 30

NAMING_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}-)?[a-z0-9]+(?:-[a-z0-9]+)*(?:\.(?:zh|en))?\.md$"
)
FOLDER_KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HEADING_RE = re.compile(r"^(#{2,3}) (.+)$")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]")
UPDATED_RE = re.compile(r"\*\*Updated:\*\*\s*(\d{4}-\d{2}-\d{2})")
DELETED_HEADING_RE = re.compile(r"^##\s+Deleted\s*$")
MD_HREF_RE = re.compile(r"\]\(([^)]*)\)")
MAP_PHRASES = ("update it when a note is added", "map of this folder")
TODO_DESCRIPTION = "TODO: one-line description"
BACKLINK_LIMIT = 200
RULE_ALWAYS = ("naming-rules.md", "INDEX.md")
ROOT_DOCS = ("CLAUDE.md", "AGENTS.md", "README.md")
_URL_USERINFO = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")
_URL_ANY = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+")

OUTSIDE_NOTE = "explicit location outside default vault; vault defaults not applied"
VAULT_ASSUMED_NOTE = "vault parameter missing; assumed default vault"
UNIQUE_BASENAME_NOTE = "resolved by unique basename"
NAMING_NOTE = (
    "does not match the vault naming rule "
    "(lowercase kebab-case topic-slug.md, optional YYYY-MM-DD- prefix, "
    "optional .zh.md/.en.md)"
)
SAVE_OUTSIDE_NOTE = "explicit outside locations are handled by the caller directly"
DIRTY_NOTE = "local uncommitted edits are included"
IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
)


def sanitize_git_stderr(text: str) -> str:
    """Redact URL userinfo. A raw '+' is untouched; this only rewrites userinfo."""
    if not text:
        return ""
    return _URL_USERINFO.sub(r"\1***@", text)


def present_stderr(text: str, remote_name: str | None = None) -> str:
    cleaned = sanitize_git_stderr(text or "")
    if remote_name and "://" not in remote_name and remote_name.strip():
        label = remote_name.strip()
    else:
        label = "remote"
    cleaned = _URL_ANY.sub(label, cleaned)
    return cleaned.strip()


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.stdout.write("\n")


def vault_root(vault: str = DEFAULT_VAULT) -> str:
    """Expand and resolve a vault path. No I/O besides realpath, no git, no writes."""
    return os.path.realpath(os.path.expanduser(vault))


def do_root(vault: str, vault_name: str) -> tuple[dict[str, Any], int]:
    if not os.path.isdir(vault):
        return {"status": "error", "error": "vault not found", "vault": vault}, 1
    return {"status": "ok", "vault": vault, "vault_name": vault_name}, 0


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git(vault: str, args: list[str], timeout: int = GIT_TIMEOUT) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", vault, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=git_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return 124, _as_text(exc.stdout), _as_text(exc.stderr) or "timed out"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def is_within(path: str, root: str) -> bool:
    root_real = os.path.realpath(root)
    path_real = os.path.realpath(path)
    if path_real == root_real:
        return True
    try:
        return os.path.commonpath([path_real, root_real]) == root_real
    except ValueError:
        return False


def posix_rel(root: str, path: str) -> str:
    rel = os.path.relpath(os.path.abspath(path), os.path.realpath(root))
    return rel.replace(os.sep, "/")


def anchor_type_of(anchor: str | None) -> str | None:
    if not anchor:
        return None
    if anchor.startswith("^"):
        return "block"
    return "heading"


def strip_dot_slash(rel: str) -> str:
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def read_head(vault: str) -> str | None:
    code, out, _err = run_git(vault, ["rev-parse", "HEAD"])
    if code != 0:
        return None
    token = out.strip()
    return token or None


def blank_refresh(vault: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status": None,
        "vault": vault,
        "branch": None,
        "upstream": None,
        "head_before": None,
        "head_after": None,
        "ahead": None,
        "behind": None,
        "dirty": None,
        "untracked_count": None,
        "message": "",
    }


def complete_refresh(
    vault: str,
    *,
    status: str,
    ok: bool,
    message: str,
    branch: str | None = None,
    upstream: str | None = None,
    head_before: str | None = None,
    ahead: int | None = None,
    behind: int | None = None,
    dirty: bool | None = None,
    untracked_count: int | None = None,
    stderr: str | None = None,
    note: str | None = None,
    remote_name: str | None = None,
) -> tuple[dict[str, Any], int]:
    payload = blank_refresh(vault)
    head_after = read_head(vault) if os.path.isdir(vault) else None
    if head_before is None:
        head_before = head_after
    payload.update(
        {
            "ok": ok,
            "status": status,
            "branch": branch,
            "upstream": upstream,
            "head_before": head_before,
            "head_after": head_after,
            "ahead": ahead,
            "behind": behind,
            "dirty": dirty,
            "untracked_count": untracked_count,
            "message": message,
        }
    )
    if note:
        payload["note"] = note
    if stderr:
        shown = present_stderr(stderr, remote_name)
        if shown:
            payload["stderr"] = shown[:4000]
    return payload, (0 if ok else 2)


def git_dir(vault: str) -> str | None:
    code, out, _err = run_git(vault, ["rev-parse", "--git-dir"])
    if code != 0:
        return None
    path = out.strip()
    if not path:
        return None
    if not os.path.isabs(path):
        path = os.path.join(vault, path)
    return os.path.realpath(path)


def operation_in_progress(vault: str) -> bool:
    directory = git_dir(vault)
    if not directory:
        return False
    return any(os.path.exists(os.path.join(directory, name)) for name in IN_PROGRESS_MARKERS)


def measure_dirty(vault: str) -> tuple[int, str, bool, int]:
    code, out, err = run_git(vault, ["status", "--porcelain=v1", "--untracked-files=no"])
    if code != 0:
        return code, err, False, 0
    dirty = any(line.strip() for line in out.splitlines())
    code2, out2, err2 = run_git(vault, ["status", "--porcelain=v1", "--untracked-files=normal"])
    if code2 != 0:
        return code2, err2, dirty, 0
    untracked = sum(1 for line in out2.splitlines() if line.startswith("??"))
    return 0, "", dirty, untracked


def count_ahead_behind(vault: str) -> tuple[int, str, int, int]:
    code, out, err = run_git(
        vault, ["rev-list", "--left-right", "--count", "HEAD...@{upstream}"]
    )
    if code != 0:
        return code, err, 0, 0
    parts = out.split()
    if len(parts) != 2:
        return 1, out or err, 0, 0
    return 0, "", int(parts[0]), int(parts[1])


def do_refresh(vault: str) -> tuple[dict[str, Any], int]:
    if not os.path.isdir(vault):
        return complete_refresh(
            vault,
            status="not_a_work_tree",
            ok=False,
            message="Vault path is not a directory.",
        )
    code, out, err = run_git(vault, ["rev-parse", "--show-toplevel"])
    if code != 0 or os.path.realpath(out.strip()) != os.path.realpath(vault):
        return complete_refresh(
            vault,
            status="not_a_work_tree",
            ok=False,
            message="Vault is not a git work tree root.",
            stderr=err,
        )
    head_before = read_head(vault)
    if operation_in_progress(vault):
        return complete_refresh(
            vault,
            status="in_progress_operation",
            ok=False,
            message="A merge, cherry-pick, revert, or rebase is in progress.",
            head_before=head_before,
        )
    code, out, err = run_git(vault, ["symbolic-ref", "-q", "HEAD"])
    if code != 0:
        return complete_refresh(
            vault,
            status="detached_head",
            ok=False,
            message="HEAD is detached.",
            head_before=head_before,
            stderr=err,
        )
    ref = out.strip()
    branch = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
    code, out, err = run_git(
        vault, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]
    )
    if code != 0 or not out.strip():
        return complete_refresh(
            vault,
            status="no_upstream",
            ok=False,
            message="Branch has no upstream.",
            branch=branch or None,
            head_before=head_before,
            stderr=err,
        )
    upstream = out.strip()
    code, out, err = run_git(vault, ["config", "--get", f"branch.{branch}.remote"])
    if code != 0 or not out.strip():
        return complete_refresh(
            vault,
            status="no_upstream",
            ok=False,
            message="Branch remote is not configured.",
            branch=branch or None,
            upstream=upstream,
            head_before=head_before,
            stderr=err,
        )
    remote = out.strip()
    if "://" in remote:
        return complete_refresh(
            vault,
            status="no_upstream",
            ok=False,
            message="Branch remote name is not usable.",
            branch=branch or None,
            upstream=upstream,
            head_before=head_before,
        )
    code, _out, err = run_git(
        vault,
        ["fetch", "--quiet", "--no-recurse-submodules", remote],
        timeout=FETCH_TIMEOUT,
    )
    if code != 0:
        message = "git fetch timed out." if code == 124 else f"git fetch {remote} failed."
        return complete_refresh(
            vault,
            status="fetch_failed",
            ok=False,
            message=message,
            branch=branch or None,
            upstream=upstream,
            head_before=head_before,
            stderr=err,
            remote_name=remote,
        )
    code, err, ahead, behind = count_ahead_behind(vault)
    if code != 0:
        return complete_refresh(
            vault,
            status="rev_list_failed",
            ok=False,
            message="Could not compare HEAD with upstream.",
            branch=branch or None,
            upstream=upstream,
            head_before=head_before,
            stderr=err,
            remote_name=remote,
        )
    code, err, dirty, untracked_count = measure_dirty(vault)
    if code != 0:
        return complete_refresh(
            vault,
            status="status_failed",
            ok=False,
            message="Could not read working tree status.",
            branch=branch or None,
            upstream=upstream,
            head_before=head_before,
            ahead=ahead,
            behind=behind,
            stderr=err,
            remote_name=remote,
        )
    note = None
    status = "up_to_date"
    ok = True
    message = "Branch is up to date with upstream."
    stderr_out = None
    if behind == 0:
        if ahead:
            message = "Branch is ahead of upstream and not behind; local commits were left in place."
        if dirty:
            note = DIRTY_NOTE
    elif ahead > 0 and behind > 0:
        status = "diverged"
        ok = False
        message = "Local branch and upstream have diverged."
    elif dirty:
        status = "dirty_behind"
        ok = False
        message = "Tracked changes are present and the branch is behind upstream; nothing was changed."
    else:
        code, _out, err = run_git(
            vault,
            ["merge", "--ff-only", "--quiet", "@{upstream}"],
            timeout=FETCH_TIMEOUT,
        )
        if code != 0:
            status = "merge_failed"
            ok = False
            message = "Fast-forward merge failed; the worktree was left unchanged."
            stderr_out = err
        else:
            status = "fast_forwarded"
            ok = True
            message = "Fast-forwarded to upstream."
            recount, _err, ahead2, behind2 = count_ahead_behind(vault)
            if recount == 0:
                ahead, behind = ahead2, behind2
    return complete_refresh(
        vault,
        status=status,
        ok=ok,
        message=message,
        branch=branch or None,
        upstream=upstream,
        head_before=head_before,
        ahead=ahead,
        behind=behind,
        dirty=dirty,
        untracked_count=untracked_count,
        stderr=stderr_out,
        note=note,
        remote_name=remote,
    )


def stale_payload(refresh: dict[str, Any], vault: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "status": "stale_refused",
        "vault": vault,
        "refresh": refresh,
        "message": (
            "Latest upstream commit cannot be guaranteed "
            f"({refresh.get('status')})."
        ),
    }
    payload.update(extra)
    return payload


def iter_files(vault: str):
    for dirpath, dirnames, filenames in os.walk(vault, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in SKIP_DIRS and not os.path.islink(os.path.join(dirpath, name))
        ]
        if not is_within(dirpath, vault):
            dirnames.clear()
            continue
        for filename in filenames:
            full = os.path.join(dirpath, filename)
            if not os.path.isfile(full) or not is_within(full, vault):
                continue
            yield posix_rel(vault, full), full


def locate(vault: str, rel: str) -> dict[str, Any]:
    parts: list[str] = []
    for part in strip_dot_slash(rel).split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return {"status": "escapes_vault", "literal_exists": False}
        parts.append(part)
    if not parts:
        return {"status": "missing", "literal_exists": False}
    current = vault
    for part in parts:
        if part in SKIP_DIRS:
            return {"status": "missing", "literal_exists": False}
        if not is_within(current, vault) or not os.path.isdir(current):
            return {"status": "escapes_vault" if not is_within(current, vault) else "missing", "literal_exists": False}
        want = nfc(part)
        try:
            entries = os.listdir(current)
        except OSError:
            return {"status": "missing", "literal_exists": False}
        match = next((entry for entry in entries if nfc(entry) == want), None)
        if match is None:
            return {"status": "missing", "literal_exists": False}
        current = os.path.join(current, match)
        if os.path.lexists(current) and not is_within(current, vault):
            return {"status": "escapes_vault", "literal_exists": True}
    if os.path.isfile(current) and is_within(current, vault):
        return {
            "status": "found",
            "literal_exists": True,
            "path": os.path.abspath(current),
            "rel": posix_rel(vault, current),
        }
    if os.path.lexists(current):
        return {"status": "missing", "literal_exists": True}
    return {"status": "missing", "literal_exists": False}


def locate_chain(vault: str, rel: str) -> dict[str, Any]:
    normalized = strip_dot_slash(rel)
    primary = locate(vault, normalized)
    if primary["status"] in {"found", "escapes_vault"} or primary.get("literal_exists"):
        return primary
    if normalized.endswith(".md"):
        return primary
    alternate = locate(vault, normalized + ".md")
    if alternate["status"] in {"found", "escapes_vault"}:
        return alternate
    return primary


def suggestions_for(vault: str, ref_text: str, limit: int = 10) -> list[str]:
    base = strip_dot_slash(ref_text).split("/")[-1]
    stem = os.path.splitext(base)[0]
    want = nfc(stem).casefold()
    if not want:
        return []
    exact: list[str] = []
    contains: list[str] = []
    for rel, _full in iter_files(vault):
        file_stem = nfc(os.path.splitext(os.path.basename(rel))[0]).casefold()
        if file_stem == want:
            exact.append(rel)
        elif want in file_stem:
            contains.append(rel)
    chosen = exact if exact else contains
    return sorted(set(chosen))[:limit]


def base_result(
    *,
    kind: str,
    ref: str,
    anchor: str | None,
    status: str,
    exit_code: int,
) -> dict[str, Any]:
    if anchor == "":
        anchor = None
    return {
        "ok": exit_code == 0,
        "kind": kind,
        "input": ref,
        "path": None,
        "rel": None,
        "exists": False,
        "anchor": anchor,
        "anchor_type": anchor_type_of(anchor),
        "status": status,
        "candidates": [],
        "suggestions": [],
        "notes": [],
        "message": "",
        "exit": exit_code,
    }


def pack_location(
    located: dict[str, Any],
    *,
    vault: str,
    requested: str,
    kind: str,
    ref: str,
    anchor: str | None,
    notes: list[str],
    extra_notes: list[str] | None = None,
) -> dict[str, Any]:
    status = located["status"]
    if status == "found":
        result = base_result(kind=kind, ref=ref, anchor=anchor, status="found", exit_code=0)
        result["path"] = located["path"]
        result["rel"] = located["rel"]
        result["exists"] = True
        result["message"] = "Found."
    elif status == "escapes_vault":
        result = base_result(
            kind=kind, ref=ref, anchor=anchor, status="escapes_vault", exit_code=3
        )
        result["message"] = "Path escapes the vault."
    else:
        result = base_result(kind=kind, ref=ref, anchor=anchor, status="missing", exit_code=3)
        result["suggestions"] = suggestions_for(vault, requested)
        result["message"] = "No matching file in the vault."
    result["notes"] = list(notes) + list(extra_notes or [])
    return result


def resolve_relative(
    vault: str,
    rel: str,
    anchor: str | None,
    kind: str,
    ref: str,
    notes: list[str],
) -> dict[str, Any]:
    return pack_location(
        locate_chain(vault, rel),
        vault=vault,
        requested=strip_dot_slash(rel),
        kind=kind,
        ref=ref,
        anchor=anchor,
        notes=notes,
    )


def resolve_basename(
    vault: str,
    name: str,
    anchor: str | None,
    kind: str,
    ref: str,
    notes: list[str],
) -> dict[str, Any]:
    root_names = [name] if name.endswith(".md") else [name, name + ".md"]
    for candidate in root_names:
        located = locate(vault, candidate)
        if located["status"] == "escapes_vault":
            return pack_location(
                located,
                vault=vault,
                requested=name,
                kind=kind,
                ref=ref,
                anchor=anchor,
                notes=notes,
            )
        if located["status"] == "found":
            return pack_location(
                located,
                vault=vault,
                requested=name,
                kind=kind,
                ref=ref,
                anchor=anchor,
                notes=notes,
            )
    targets = {nfc(name)}
    if name.endswith(".md"):
        targets.add(nfc(name[:-3]))
    else:
        targets.add(nfc(name + ".md"))
    matches: list[str] = []
    for rel, _full in iter_files(vault):
        if nfc(os.path.basename(rel)) in targets:
            matches.append(rel)
    matches = sorted(set(matches))
    if len(matches) == 1:
        located = locate(vault, matches[0])
        if located["status"] == "escapes_vault":
            return pack_location(
                located,
                vault=vault,
                requested=name,
                kind=kind,
                ref=ref,
                anchor=anchor,
                notes=notes,
            )
        return pack_location(
            located,
            vault=vault,
            requested=name,
            kind=kind,
            ref=ref,
            anchor=anchor,
            notes=notes,
            extra_notes=[UNIQUE_BASENAME_NOTE],
        )
    if len(matches) > 1:
        result = base_result(
            kind=kind, ref=ref, anchor=anchor, status="ambiguous", exit_code=3
        )
        result["candidates"] = matches[:10]
        result["notes"] = list(notes)
        result["message"] = "Basename matched more than one file."
        if len(matches) > 10:
            result["notes"].append(f"{len(matches)} matches; showing the first 10")
        return result
    return pack_location(
        {"status": "missing", "literal_exists": False},
        vault=vault,
        requested=name,
        kind=kind,
        ref=ref,
        anchor=anchor,
        notes=notes,
    )


def split_existing_anchor(vault: str, text: str) -> tuple[str, str | None]:
    if text.startswith("~"):
        logical = os.path.expanduser(text)
    elif text.startswith("/"):
        logical = text
    else:
        logical = os.path.join(vault, text)
    if os.path.lexists(logical) or "#" not in text:
        return text, None
    left, right = text.split("#", 1)
    return left, (right or None)


def resolve_absolute(
    vault: str,
    text: str,
    anchor: str | None,
    kind: str,
    ref: str,
    notes: list[str],
) -> dict[str, Any]:
    expanded = os.path.expanduser(text)
    path = expanded
    if anchor is None and not os.path.lexists(expanded) and "#" in expanded:
        left, right = expanded.split("#", 1)
        path = os.path.expanduser(left)
        anchor = right or None
    abs_path = os.path.abspath(path)
    if is_within(abs_path, vault):
        rel = posix_rel(vault, os.path.realpath(abs_path))
        if rel == ".":
            result = base_result(kind=kind, ref=ref, anchor=anchor, status="missing", exit_code=3)
            result["notes"] = list(notes)
            result["message"] = "No matching file in the vault."
            return result
        return resolve_relative(vault, rel, anchor, kind, ref, notes)
    exists = os.path.exists(abs_path)
    result = base_result(
        kind=kind,
        ref=ref,
        anchor=anchor,
        status="outside_vault",
        exit_code=0 if exists else 3,
    )
    result["path"] = abs_path
    result["exists"] = exists
    result["notes"] = list(notes) + [OUTSIDE_NOTE]
    result["message"] = OUTSIDE_NOTE
    return result


def resolve_text(
    vault: str,
    text: str,
    anchor: str | None,
    kind: str,
    ref: str,
    notes: list[str],
) -> dict[str, Any]:
    if text.startswith("~") or text.startswith("/"):
        return resolve_absolute(vault, text, anchor, kind, ref, notes)
    body, split_anchor = split_existing_anchor(vault, text)
    if anchor is None:
        anchor = split_anchor
    if "/" in body or body in {".", ".."}:
        return resolve_relative(vault, body, anchor, kind, ref, notes)
    return resolve_basename(vault, body, anchor, kind, ref, notes)


def parse_query(query: str) -> dict[str, str]:
    params: dict[str, str] = {}
    if not query:
        return params
    for part in query.split("&"):
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
        else:
            key, value = part, ""
        params[urllib.parse.unquote(key)] = urllib.parse.unquote(value)
    return params


def split_embedded_anchor(text: str, anchor: str | None) -> tuple[str, str | None]:
    if "#" not in text:
        return text, anchor
    left, right = text.split("#", 1)
    if not anchor:
        anchor = right or None
    return left, anchor


def other_vault_result(ref: str) -> dict[str, Any]:
    result = base_result(
        kind="obsidian_uri", ref=ref, anchor=None, status="other_vault", exit_code=3
    )
    result["message"] = "URI names a different vault."
    return result


def unsupported_result(ref: str) -> dict[str, Any]:
    result = base_result(
        kind="obsidian_uri",
        ref=ref,
        anchor=None,
        status="unsupported_action",
        exit_code=3,
    )
    result["message"] = "Unsupported obsidian URI action."
    return result


def resolve_uri(vault: str, vault_name: str, ref: str) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(ref)
    action = (parsed.netloc or "").casefold()
    anchor = urllib.parse.unquote(parsed.fragment) if parsed.fragment else None
    if action == "vault":
        decoded = urllib.parse.unquote(parsed.path)
        segments = [segment for segment in decoded.split("/") if segment]
        if len(segments) < 2:
            return unsupported_result(ref)
        if nfc(segments[0]) != nfc(vault_name):
            return other_vault_result(ref)
        text, anchor = split_embedded_anchor("/".join(segments[1:]), anchor)
        return resolve_text(vault, text, anchor, "obsidian_uri", ref, [])
    if action != "open":
        return unsupported_result(ref)
    params = parse_query(parsed.query)
    if "vault" in params and nfc(params["vault"]) != nfc(vault_name):
        return other_vault_result(ref)
    notes: list[str] = []
    if "vault" not in params:
        notes.append(VAULT_ASSUMED_NOTE)
    if "file" in params:
        text, anchor = split_embedded_anchor(params["file"], anchor)
    elif "path" in params:
        text = params["path"]
    else:
        result = base_result(
            kind="obsidian_uri", ref=ref, anchor=anchor, status="missing", exit_code=3
        )
        result["notes"] = notes
        result["message"] = "URI has no file or path."
        return result
    return resolve_text(vault, text, anchor, "obsidian_uri", ref, notes)


def resolve_reference(vault: str, vault_name: str, ref: str) -> dict[str, Any]:
    if len(ref) >= 11 and ref[:11].lower() == "obsidian://":
        return resolve_uri(vault, vault_name, ref)
    if ref.startswith("/") or ref.startswith("~"):
        return resolve_absolute(vault, ref, None, "absolute", ref, [])
    body, anchor = split_existing_anchor(vault, ref)
    if "/" in body or body in {".", ".."}:
        return resolve_relative(vault, body, anchor, "vault_relative", ref, [])
    return resolve_basename(vault, body, anchor, "basename", ref, [])


def with_refresh(
    payload: dict[str, Any],
    refresh: dict[str, Any],
    vault: str,
    *,
    stale: bool,
) -> tuple[dict[str, Any], int]:
    code = int(payload.pop("exit"))
    payload["vault"] = vault
    payload["refresh"] = refresh
    if stale:
        payload["stale"] = True
    return payload, code


def do_resolve(vault: str, vault_name: str, ref: str, allow_stale: bool) -> tuple[dict[str, Any], int]:
    refresh, _code = do_refresh(vault)
    if not refresh["ok"] and not allow_stale:
        return stale_payload(refresh, vault, input=ref), 2
    payload = resolve_reference(vault, vault_name, ref)
    return with_refresh(payload, refresh, vault, stale=not refresh["ok"])


def search_paths(vault: str, query: str, limit: int) -> tuple[list[Any], bool]:
    needle = nfc(query).casefold()
    matches = [
        rel
        for rel, _full in iter_files(vault)
        if needle in nfc(rel).casefold()
    ]
    matches.sort()
    return matches[:limit], len(matches) > limit


def search_content(vault: str, query: str, limit: int) -> tuple[list[dict[str, Any]], bool]:
    needle = nfc(query).casefold()
    matches: list[dict[str, Any]] = []
    overflow = False
    files = sorted(iter_files(vault), key=lambda item: item[0])
    for rel, full in files:
        if os.path.splitext(rel)[1].lower() not in CONTENT_EXTS:
            continue
        try:
            if os.path.getsize(full) > MAX_CONTENT_BYTES:
                continue
        except OSError:
            continue
        try:
            with open(full, "r", encoding="utf-8", errors="ignore") as handle:
                for line_no, line in enumerate(handle, 1):
                    if needle not in nfc(line).casefold():
                        continue
                    if len(matches) >= limit:
                        overflow = True
                        return matches, True
                    text = line.rstrip("\r\n")
                    matches.append({"rel": rel, "line": line_no, "text": text[:200]})
        except OSError:
            continue
    return matches, overflow


def do_find(vault: str, query: str, content: bool, limit: int, allow_stale: bool) -> tuple[dict[str, Any], int]:
    if limit < 1:
        return {"ok": False, "status": "usage_error", "message": "--limit must be >= 1"}, 1
    limit = min(limit, 200)
    refresh, _code = do_refresh(vault)
    if not refresh["ok"] and not allow_stale:
        return stale_payload(refresh, vault, query=query), 2
    if content:
        results, truncated = search_content(vault, query, limit)
    else:
        results, truncated = search_paths(vault, query, limit)
    payload: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "vault": vault,
        "query": query,
        "results": results,
        "truncated": truncated,
        "refresh": refresh,
    }
    if not refresh["ok"]:
        payload["stale"] = True
    return payload, 0


def ensure_md(name: str) -> str:
    if os.path.splitext(name)[1] == "":
        return name + ".md"
    return name


def resolve_save_dir(vault: str, directory: str | None) -> dict[str, Any]:
    if directory is None or directory == "" or directory == ".":
        return {"status": "ok", "path": vault, "rel": ""}
    if directory.startswith("~") or directory.startswith("/"):
        expanded = os.path.abspath(os.path.expanduser(directory))
        if not is_within(expanded, vault):
            return {"status": "outside_vault", "path": expanded}
        real = os.path.realpath(expanded)
        rel = "" if os.path.realpath(real) == os.path.realpath(vault) else posix_rel(vault, real)
        if rel == ".":
            rel = ""
        if not os.path.isdir(real):
            return {"status": "dir_missing", "path": real, "rel": rel}
        return {"status": "ok", "path": real, "rel": rel}
    if any(part == ".." for part in directory.split("/")):
        return {"status": "escapes_vault"}
    current = vault
    matched: list[str] = []
    logical: list[str] = []
    missing = False
    for part in directory.split("/"):
        if part in ("", "."):
            continue
        logical.append(part)
        if missing:
            continue
        if part in SKIP_DIRS or not os.path.isdir(current) or not is_within(current, vault):
            if not is_within(current, vault):
                return {"status": "escapes_vault"}
            missing = True
            continue
        want = nfc(part)
        try:
            entries = os.listdir(current)
        except OSError:
            missing = True
            continue
        match = next((entry for entry in entries if nfc(entry) == want), None)
        if match is None:
            missing = True
            continue
        current = os.path.join(current, match)
        if not is_within(current, vault):
            return {"status": "escapes_vault"}
        matched.append(match)
    rel = "/".join(logical)
    if missing or not os.path.isdir(current):
        return {
            "status": "dir_missing",
            "path": os.path.join(vault, *logical),
            "rel": rel,
        }
    return {"status": "ok", "path": current, "rel": "/".join(matched)}


def do_save(vault: str, name: str, directory: str | None, allow_stale: bool) -> tuple[dict[str, Any], int]:
    refresh, _code = do_refresh(vault)
    if not refresh["ok"] and not allow_stale:
        return stale_payload(refresh, vault, name=name), 2

    def finish(payload: dict[str, Any], code: int) -> tuple[dict[str, Any], int]:
        payload["vault"] = vault
        payload["refresh"] = refresh
        if not refresh["ok"]:
            payload["stale"] = True
        return payload, code

    if name == "" or "/" in name or ".." in name:
        return finish(
            {
                "ok": False,
                "status": "bad_name",
                "path": None,
                "rel": None,
                "notes": ["name must not contain '/' or '..'"],
                "message": "Rejected file name.",
            },
            3,
        )
    filename = ensure_md(name)
    notes: list[str] = []
    if not NAMING_RE.fullmatch(filename):
        notes.append(NAMING_NOTE)
    located = resolve_save_dir(vault, directory)
    if located["status"] == "escapes_vault":
        return finish(
            {
                "ok": False,
                "status": "escapes_vault",
                "path": None,
                "rel": None,
                "notes": notes + ["Path escapes the vault."],
                "message": "Path escapes the vault.",
            },
            3,
        )
    if located["status"] == "outside_vault":
        target = os.path.join(located["path"], filename)
        return finish(
            {
                "ok": False,
                "status": "outside_vault",
                "path": target,
                "rel": None,
                "notes": notes + [SAVE_OUTSIDE_NOTE],
                "message": SAVE_OUTSIDE_NOTE,
            },
            3,
        )
    target = os.path.join(located["path"], filename)
    rel_dir = located.get("rel") or ""
    rel = filename if not rel_dir else f"{rel_dir}/{filename}"
    if not is_within(os.path.dirname(os.path.abspath(target)), vault) and not (
        os.path.isdir(located["path"]) and is_within(located["path"], vault)
    ):
        return finish(
            {
                "ok": False,
                "status": "escapes_vault",
                "path": None,
                "rel": None,
                "notes": notes + ["Path escapes the vault."],
                "message": "Path escapes the vault.",
            },
            3,
        )
    if located["status"] == "dir_missing" or not os.path.isdir(located["path"]):
        return finish(
            {
                "ok": False,
                "status": "dir_missing",
                "path": os.path.abspath(target),
                "rel": rel,
                "notes": notes,
                "message": "Destination directory does not exist.",
            },
            3,
        )
    if os.path.lexists(target):
        return finish(
            {
                "ok": False,
                "status": "exists",
                "path": os.path.abspath(target),
                "rel": rel,
                "notes": notes,
                "message": "Target already exists.",
            },
            3,
        )
    return finish(
        {
            "ok": True,
            "status": "available",
            "path": os.path.abspath(target),
            "rel": rel,
            "notes": notes,
            "message": "Path is available.",
        },
        0,
    )


def begin_command(vault: str, allow_stale: bool, **extra: Any):
    refresh, _code = do_refresh(vault)
    if not refresh["ok"] and not allow_stale:
        return None, stale_payload(refresh, vault, **extra), 2
    return refresh, None, 0


def attach_refresh(payload: dict[str, Any], refresh: dict[str, Any], vault: str) -> dict[str, Any]:
    payload["vault"] = vault
    payload["refresh"] = refresh
    if not refresh["ok"]:
        payload["stale"] = True
    return payload


def finish_command(
    vault: str, refresh: dict[str, Any], payload: dict[str, Any], code: int
) -> tuple[dict[str, Any], int]:
    return attach_refresh(payload, refresh, vault), code


def rel_without_md(rel: str) -> str:
    if rel.endswith(".md"):
        return rel[:-3]
    return rel


def stem_of(rel: str) -> str:
    return nfc(rel_without_md(os.path.basename(rel)))


def path_variants(path: str) -> set[str]:
    text = nfc(strip_dot_slash(path.strip()))
    variants = {text}
    if text.endswith(".md"):
        variants.add(text[:-3])
    elif text:
        variants.add(text + ".md")
    return variants


def path_refers(target: str, rel: str) -> bool:
    text = nfc(strip_dot_slash(target.strip()))
    if not text or text in {".", ".."} or ".." in text.split("/"):
        return False
    return bool(path_variants(text) & path_variants(rel))


def normalize_note_rel(vault: str, rel: str) -> dict[str, Any]:
    text = (rel or "").strip()
    if not text:
        return {"status": "bad_name", "message": "Path is empty."}
    if text.startswith("~") or text.startswith("/"):
        expanded = os.path.abspath(os.path.expanduser(text))
        vault_real = os.path.realpath(vault)
        if not is_within(expanded, vault) or os.path.realpath(expanded) == vault_real:
            return {"status": "escapes_vault", "message": "Path escapes the vault."}
        text = posix_rel(vault, expanded)
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return {"status": "escapes_vault", "message": "Path escapes the vault."}
        parts.append(nfc(part))
    if not parts:
        return {"status": "bad_name", "message": "Path is empty."}
    if not parts[-1].casefold().endswith(".md"):
        parts[-1] += ".md"
    if any(part in SKIP_DIRS for part in parts):
        return {"status": "escapes_vault", "message": "Path escapes the vault."}
    return {"status": "ok", "rel": "/".join(parts)}


def inspect_rel(vault: str, rel: str) -> dict[str, Any]:
    normalized = normalize_note_rel(vault, rel)
    if normalized["status"] != "ok":
        return normalized
    parts = normalized["rel"].split("/")
    current = vault
    matched: list[str] = []
    missing = False
    for part in parts:
        if missing:
            matched.append(part)
            continue
        if not is_within(current, vault):
            return {"status": "escapes_vault", "message": "Path escapes the vault."}
        if not os.path.isdir(current):
            missing = True
            matched.append(part)
            continue
        want = nfc(part)
        try:
            entries = os.listdir(current)
        except OSError:
            missing = True
            matched.append(part)
            continue
        match = next((entry for entry in entries if nfc(entry) == want), None)
        if match is None:
            missing = True
            matched.append(part)
            continue
        nxt = os.path.join(current, match)
        if not is_within(nxt, vault):
            return {"status": "escapes_vault", "message": "Path escapes the vault."}
        matched.append(match)
        current = nxt
    rel_out = "/".join(matched)
    if not missing and os.path.isfile(current):
        return {
            "status": "found",
            "rel": rel_out,
            "path": os.path.abspath(current),
            "message": "Found.",
        }
    target = os.path.join(vault, *matched) if matched else vault
    return {
        "status": "absent",
        "rel": rel_out,
        "path": os.path.abspath(target),
        "message": "Path is not an existing file.",
    }


def rel_problem(inspected: dict[str, Any]) -> dict[str, Any] | None:
    if inspected["status"] in {"escapes_vault", "bad_name"}:
        return {
            "ok": False,
            "status": inspected["status"],
            "rel": inspected.get("rel"),
            "message": inspected["message"],
        }
    return None


def missing_payload(inspected: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "missing",
        "rel": inspected.get("rel"),
        "message": "No matching file in the vault.",
    }


def read_limited(path: str) -> str | None:
    try:
        if os.path.getsize(path) > MAX_CONTENT_BYTES:
            return None
        with open(path, encoding="utf-8", errors="ignore") as handle:
            return handle.read()
    except OSError:
        return None


def parse_index(text: str) -> dict[str, Any]:
    updated = None
    updated_line = None
    sections: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    wikilinks: list[dict[str, Any]] = []
    lines = text.splitlines()
    for line_no, line in enumerate(lines, 1):
        if updated is None:
            found = UPDATED_RE.search(line)
            if found:
                updated = found.group(1)
                updated_line = line_no
        heading = HEADING_RE.match(line)
        if heading:
            sections.append(
                {
                    "level": len(heading.group(1)),
                    "title": heading.group(2).strip(),
                    "line": line_no,
                }
            )
        if line.startswith("- [["):
            entries.append({"line": line_no, "text": line})
        for match in WIKILINK_RE.finditer(line):
            wikilinks.append(
                {
                    "line": line_no,
                    "target": nfc(match.group(1).strip()),
                    "text": line,
                }
            )
    has_refactor_log = any(
        nfc(section["title"]).casefold().startswith("refactor log") for section in sections
    )
    return {
        "updated": updated,
        "updated_line": updated_line,
        "sections": sections,
        "entries": entries,
        "entry_count": len(entries),
        "wikilinks": wikilinks,
        "has_refactor_log": has_refactor_log,
        "line_count": len(lines),
    }


def read_index(vault: str) -> dict[str, Any]:
    path = os.path.join(vault, "INDEX.md")
    if not os.path.isfile(path) or not is_within(path, vault):
        return parse_index("")
    text = read_limited(path)
    if text is None:
        return parse_index("")
    return parse_index(text)


def build_file_index(files: list[tuple[str, str]]) -> dict[str, Any]:
    rel_by_nfc: dict[str, str] = {}
    bare: dict[str, list[str]] = {}

    def add(key: str, rel: str) -> None:
        bucket = bare.setdefault(key, [])
        if rel not in bucket:
            bucket.append(rel)

    for rel, _full in files:
        rel_by_nfc[nfc(rel)] = rel
        base = nfc(os.path.basename(rel))
        add(base, rel)
        stem, _ext = os.path.splitext(base)
        if stem and stem != base:
            add(stem, rel)
    return {"rel_by_nfc": rel_by_nfc, "bare": bare}


def bare_hits(index: dict[str, Any], target: str) -> list[str]:
    text = nfc(target.strip())
    if not text or "/" in text or text in {".", ".."}:
        return []
    return list(index["bare"].get(text, []))


def basename_refers(index: dict[str, Any], target: str, rel: str) -> bool:
    text = nfc(target.strip())
    if not text or "/" in text:
        return False
    hits = bare_hits(index, text)
    if len(hits) == 1:
        return nfc(hits[0]) == nfc(rel)
    if hits:
        return False
    stem = text[:-3] if text.endswith(".md") else text
    return stem == stem_of(rel)


def resolve_wikilink(index: dict[str, Any], target: str) -> str | None:
    text = nfc(strip_dot_slash(target.strip()))
    if not text or text in {".", ".."} or ".." in text.split("/"):
        return None
    for variant in path_variants(text):
        hit = index["rel_by_nfc"].get(nfc(variant))
        if hit:
            return hit
    if "/" in text:
        return None
    hits = bare_hits(index, text)
    if len(hits) == 1:
        return hits[0]
    return None


def link_refers(index: dict[str, Any], target: str, rel: str) -> bool:
    return path_refers(target, rel) or basename_refers(index, target, rel)


def matching_index_lines(index_info: dict[str, Any], rel: str, file_index: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for entry in index_info["entries"]:
        targets = [nfc(match.group(1).strip()) for match in WIKILINK_RE.finditer(entry["text"])]
        if any(link_refers(file_index, target, rel) for target in targets):
            rows.append({"line": entry["line"], "text": entry["text"]})
    return rows


def already_indexed(index_info: dict[str, Any], rel: str, file_index: dict[str, Any]) -> bool:
    return any(link_refers(file_index, link["target"], rel) for link in index_info["wikilinks"])


def note_placement(rel: str) -> tuple[str | None, str]:
    parts = [part for part in rel.split("/") if part]
    if len(parts) < 2:
        return None, ""
    return parts[0], "/".join(parts[1:-1])


def following_boundary(sections: list[dict[str, Any]], index: int) -> int | None:
    level = sections[index]["level"]
    for section in sections[index + 1 :]:
        if section["level"] <= level:
            return section["line"]
    return None


def last_entry_line(entries: list[dict[str, Any]], start: int, end: int | None) -> int:
    last = None
    for entry in entries:
        line = entry["line"]
        if line <= start:
            continue
        if end is not None and line >= end:
            continue
        if last is None or line > last:
            last = line
    return start if last is None else last


def path_key(text: str) -> str:
    return nfc(text).casefold()


def heading_key(title: str) -> str:
    return path_key(title.strip())


def heading_covers_sub(title: str, sub: str) -> bool:
    """True when the heading title equals sub or is an ancestor path of sub."""
    title_key = heading_key(title)
    sub_key = path_key(sub)
    return (sub_key + "/").startswith(title_key + "/")


def next_heading_line(sections: list[dict[str, Any]], index: int) -> int | None:
    """Line of the next ## or ### heading, the end of this heading's own entries."""
    start = sections[index]["line"]
    for section in sections[index + 1 :]:
        if section["line"] > start and section["level"] in (2, 3):
            return section["line"]
    return None


def entries_between(
    entries: list[dict[str, Any]], start: int, end: int | None
) -> list[dict[str, Any]]:
    rows = []
    for entry in entries:
        line = entry["line"]
        if line <= start:
            continue
        if end is not None and line >= end:
            continue
        rows.append(entry)
    return rows


def refactor_log_insert_line(index_info: dict[str, Any]) -> int:
    for section in index_info["sections"]:
        if section["level"] == 2 and heading_key(section["title"]).startswith("refactor log"):
            return section["line"] - 1
    return int(index_info.get("line_count") or 0)


def section_choice(
    section: dict[str, Any],
    entries: list[dict[str, Any]],
    end: int | None,
    *,
    exists: bool,
    match: str,
    suggested: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "level": section["level"],
        "title": section["title"],
        "line": section["line"],
        "insert_after_line": last_entry_line(entries, section["line"], end),
        "section_exists": exists,
        "match": match,
    }
    if suggested is not None:
        payload["suggested_heading"] = suggested
    return payload


def headings_within(
    sections: list[dict[str, Any]], level: int, start: int, end: int | None
) -> list[tuple[int, dict[str, Any]]]:
    found = []
    for index, section in enumerate(sections):
        if section["level"] != level or section["line"] <= start:
            continue
        if end is not None and section["line"] >= end:
            continue
        found.append((index, section))
    return found


def best_heading_match(
    headings: list[tuple[int, dict[str, Any]]], sub: str
) -> tuple[int, dict[str, Any]] | None:
    best: tuple[int, int, dict[str, Any]] | None = None
    for index, section in headings:
        if not heading_covers_sub(section["title"], sub):
            continue
        length = len(heading_key(section["title"]))
        if best is None or length > best[0]:
            best = (length, index, section)
    if best is None:
        return None
    return best[1], best[2]


def link_folder_under_top(target: str, top: str) -> str | None:
    """Parent folder of a wikilink target, relative to top. Empty when the note sits in top."""
    text = strip_dot_slash(target.strip())
    if not text or text in {".", ".."} or ".." in text.split("/"):
        return None
    if text.casefold().endswith(".md"):
        text = text[:-3]
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if len(parts) < 2 or path_key(parts[0]) != path_key(top):
        return None
    return "/".join(parts[1:-1])


def folder_is_sub_or_descendant(folder: str, sub: str) -> bool:
    folder_key = path_key(folder)
    sub_key = path_key(sub)
    if folder_key == sub_key:
        return True
    return bool(sub_key) and folder_key.startswith(sub_key + "/")


def entry_links_under_sub(entry: dict[str, Any], top: str, sub: str) -> bool:
    for match in WIKILINK_RE.finditer(entry["text"]):
        folder = link_folder_under_top(match.group(1), top)
        if folder is not None and folder_is_sub_or_descendant(folder, sub):
            return True
    return False


def best_sibling_section(
    sections: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    h2_index: int,
    h2_end: int | None,
    h3s: list[tuple[int, dict[str, Any]]],
    top: str,
    sub: str,
) -> tuple[int, dict[str, Any]] | None:
    ranges: list[tuple[int, int, int | None]] = []
    direct_end = h3s[0][1]["line"] if h3s else h2_end
    ranges.append((h2_index, sections[h2_index]["line"], direct_end))
    for index, section in h3s:
        end = following_boundary(sections, index)
        if h2_end is not None and (end is None or end > h2_end):
            end = h2_end
        ranges.append((index, section["line"], end))
    best_count = 0
    best_index: int | None = None
    for index, start, end in ranges:
        count = sum(
            1
            for entry in entries_between(entries, start, end)
            if entry_links_under_sub(entry, top, sub)
        )
        if count > best_count:
            best_count = count
            best_index = index
    if best_index is None:
        return None
    return best_index, sections[best_index]


def plan_section(index_info: dict[str, Any], rel: str) -> dict[str, Any]:
    top, sub = note_placement(rel)
    sections = index_info["sections"]
    entries = index_info["entries"]
    if top is None:
        return {
            "level": None,
            "title": None,
            "line": None,
            "insert_after_line": None,
            "section_exists": False,
            "match": "none",
        }
    h2_index = next(
        (
            index
            for index, section in enumerate(sections)
            if section["level"] == 2 and heading_key(section["title"]) == path_key(top)
        ),
        None,
    )
    if h2_index is None:
        return {
            "level": None,
            "title": None,
            "line": None,
            "insert_after_line": refactor_log_insert_line(index_info),
            "section_exists": False,
            "match": "none",
            "suggested_heading": f"## {top}",
        }
    h2_end = following_boundary(sections, h2_index)
    h3s = headings_within(sections, 3, sections[h2_index]["line"], h2_end)
    matched = best_heading_match(h3s, sub)
    if matched is not None:
        index, section = matched
        exact = heading_key(section["title"]) == path_key(sub)
        return section_choice(
            section,
            entries,
            next_heading_line(sections, index),
            exists=True,
            match="exact" if exact else "ancestor",
        )
    # An empty sub is the top folder itself. Counting descendant entries here
    # would hide match "top" whenever the section already lists anything.
    if sub:
        sibling = best_sibling_section(sections, entries, h2_index, h2_end, h3s, top, sub)
        if sibling is not None:
            index, section = sibling
            return section_choice(
                section,
                entries,
                next_heading_line(sections, index),
                exists=True,
                match="by_siblings",
            )
    if not sub:
        return section_choice(
            sections[h2_index],
            entries,
            next_heading_line(sections, h2_index),
            exists=True,
            match="top",
        )
    return section_choice(
        sections[h2_index],
        entries,
        h2_end,
        exists=False,
        match="none",
        suggested=f"### {sub}",
    )


def index_entry_line(rel: str, title: str | None, description: str | None) -> str:
    shown = title if title else stem_of(rel)
    desc = TODO_DESCRIPTION if description is None else description
    return f"- [[{rel_without_md(rel)}|{shown}]]: {desc}"


def updated_payload(index_info: dict[str, Any]) -> dict[str, Any]:
    return {
        "line": index_info.get("updated_line"),
        "date": datetime.date.today().isoformat(),
    }


def existing_directory(vault: str, rel: str) -> bool:
    current = vault
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or not is_within(current, vault) or not os.path.isdir(current):
            return False
        want = nfc(part)
        try:
            entries = os.listdir(current)
        except OSError:
            return False
        match = next((entry for entry in entries if nfc(entry) == want), None)
        if match is None:
            return False
        current = os.path.join(current, match)
        if not is_within(current, vault):
            return False
    return os.path.isdir(current) and is_within(current, vault) and current != os.path.realpath(vault)


def check_naming(vault: str, rel: str) -> dict[str, Any]:
    problems: list[str] = []
    filename = os.path.basename(rel)
    if not NAMING_RE.fullmatch(filename):
        problems.append(
            "file name must be kebab-case topic-slug.md or YYYY-MM-DD-topic-slug.md, "
            "with an optional .zh.md or .en.md suffix; avoid spaces, repeated punctuation, and trailing dots"
        )
    parent = os.path.dirname(rel.replace("\\", "/"))
    if parent and parent != ".":
        acc: list[str] = []
        for part in parent.split("/"):
            if not part:
                continue
            acc.append(part)
            if existing_directory(vault, "/".join(acc)):
                continue
            if not FOLDER_KEBAB_RE.fullmatch(part):
                problems.append(f"folder {part} is not kebab-case and does not exist yet")
    return {"ok": not problems, "problems": problems}


def ancestor_folders(rel: str) -> list[str]:
    parts = [part for part in rel.split("/")[:-1] if part]
    return ["/".join(parts[:i]) for i in range(len(parts), 0, -1)]


def has_deleted_table(text: str) -> bool:
    return any(DELETED_HEADING_RE.match(line) for line in text.splitlines())


def is_folder_map_text(text: str) -> bool:
    folded = text.casefold()
    return any(phrase in folded for phrase in MAP_PHRASES)


def folder_maps_in(vault: str, folder_rel: str) -> list[dict[str, Any]]:
    if not existing_directory(vault, folder_rel):
        return []
    folder_name = folder_rel.split("/")[-1]
    wanted = {"readme.md", "index.md", nfc(folder_name).casefold() + ".md"}
    current = vault
    for part in folder_rel.split("/"):
        if not part:
            continue
        match = next(
            (entry for entry in os.listdir(current) if nfc(entry) == nfc(part)),
            None,
        )
        if match is None:
            return []
        current = os.path.join(current, match)
    try:
        names = os.listdir(current)
    except OSError:
        return []
    found: list[tuple[int, str]] = []
    for name in names:
        if nfc(name).casefold() not in wanted:
            continue
        full = os.path.join(current, name)
        if not os.path.isfile(full) or not is_within(full, vault):
            continue
        folded = nfc(name).casefold()
        if folded == "readme.md":
            rank = 0
        elif folded == "index.md":
            rank = 1
        else:
            rank = 2
        found.append((rank, posix_rel(vault, full)))
    found.sort(key=lambda item: (item[0], item[1]))
    maps = []
    for _rank, rel in found:
        text = read_limited(os.path.join(vault, *rel.split("/")))
        if text is None or not is_folder_map_text(text):
            continue
        maps.append({"rel": rel, "has_deleted_table": has_deleted_table(text)})
    return maps


def folder_maps_for(vault: str, rels: list[str]) -> list[dict[str, Any]]:
    maps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel in rels:
        for folder in ancestor_folders(rel):
            for item in folder_maps_in(vault, folder):
                key = nfc(item["rel"])
                if key in seen:
                    continue
                seen.add(key)
                maps.append(item)
    return maps


def archive_options(vault: str) -> list[str]:
    root = os.path.join(vault, "50_archive")
    if not os.path.isdir(root) or not is_within(root, vault):
        return []
    names = []
    try:
        entries = os.listdir(root)
    except OSError:
        return []
    for name in entries:
        if name in SKIP_DIRS:
            continue
        full = os.path.join(root, name)
        if os.path.isdir(full) and not os.path.islink(full) and is_within(full, vault):
            names.append(name)
    names.sort()
    return names


def last_commit_hash(vault: str, rel: str) -> str | None:
    code, out, _err = run_git(vault, ["log", "-1", "--format=%H", "--", rel])
    if code != 0:
        return None
    token = out.strip()
    return token or None


def md_candidates(file_rel: str, href: str) -> list[str]:
    text = href.strip().strip("<>")
    if not text or text.startswith("#"):
        return []
    text = urllib.parse.unquote(text).split("#", 1)[0].strip()
    if not text or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", text):
        return []
    found: list[str] = []
    if text.startswith("/"):
        candidate = strip_dot_slash(text.lstrip("/"))
        if candidate and not candidate.startswith("..") and ".." not in candidate.split("/"):
            found.append(candidate)
        return found
    base = posixpath.dirname(file_rel)
    joined = posixpath.normpath(posixpath.join(base, text)) if base else posixpath.normpath(text)
    if joined not in {".", ""} and not joined.startswith("../") and not joined.startswith(".."):
        found.append(joined)
    if not text.startswith("."):
        rootish = posixpath.normpath(text)
        if (
            rootish not in {".", ""}
            and not rootish.startswith("../")
            and not rootish.startswith("..")
            and rootish not in found
        ):
            found.append(rootish)
    return found


def collect_backlinks(note_rel: str, files: list[tuple[str, str]], file_index: dict[str, Any]) -> list[dict[str, Any]]:
    hits = []
    for rel, full in files:
        if os.path.splitext(rel)[1].lower() not in {".md", ".canvas"}:
            continue
        try:
            if os.path.getsize(full) > MAX_CONTENT_BYTES:
                continue
        except OSError:
            continue
        try:
            with open(full, encoding="utf-8", errors="ignore") as handle:
                for line_no, line in enumerate(handle, 1):
                    text = line.rstrip("\r\n")
                    matched = False
                    for match in WIKILINK_RE.finditer(text):
                        if link_refers(file_index, match.group(1), note_rel):
                            matched = True
                            break
                    if not matched:
                        for match in MD_HREF_RE.finditer(text):
                            if any(path_refers(candidate, note_rel) for candidate in md_candidates(rel, match.group(1))):
                                matched = True
                                break
                    if matched:
                        hits.append({"rel": rel, "line": line_no, "text": text[:500]})
        except OSError:
            continue
    hits.sort(key=lambda item: (item["rel"], item["line"]))
    return hits[:BACKLINK_LIMIT]


def list_rule_files(vault: str) -> list[dict[str, Any]]:
    by_fold: dict[str, str] = {}
    try:
        names = os.listdir(vault)
    except OSError:
        names = []
    for name in names:
        if not name.casefold().endswith(".md"):
            continue
        full = os.path.join(vault, name)
        if os.path.isfile(full) and is_within(full, vault):
            by_fold.setdefault(nfc(name).casefold(), name)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(rel: str, exists: bool) -> None:
        key = nfc(rel).casefold()
        if key in seen:
            return
        seen.add(key)
        result.append({"rel": rel, "exists": exists})

    for rel in RULE_ALWAYS:
        actual = by_fold.get(rel.casefold())
        add(actual or rel, actual is not None)
    extras = [
        actual
        for fold, actual in by_fold.items()
        if fold not in seen and ("rule" in fold or "convention" in fold)
    ]
    for actual in sorted(extras, key=lambda name: nfc(name).casefold()):
        add(actual, True)
    for rel in ROOT_DOCS:
        actual = by_fold.get(rel.casefold())
        if actual:
            add(actual, True)
    return result


def scoped_top_folders(vault: str, sections: list[dict[str, Any]]) -> set[str]:
    try:
        entries = os.listdir(vault)
    except OSError:
        return set()
    directories = []
    for name in entries:
        if name in SKIP_DIRS:
            continue
        full = os.path.join(vault, name)
        if os.path.isdir(full) and not os.path.islink(full) and is_within(full, vault):
            directories.append(name)
    chosen = set()
    for section in sections:
        if section["level"] != 2:
            continue
        title = nfc(section["title"])
        for name in directories:
            if nfc(name) == title:
                chosen.add(name)
                break
    return chosen


def root_file_listing(vault: str) -> list[tuple[str, str]]:
    return list(iter_files(vault))


def do_rules(vault: str, allow_stale: bool) -> tuple[dict[str, Any], int]:
    refresh, denied, code = begin_command(vault, allow_stale)
    if denied:
        return denied, code
    index_info = read_index(vault)
    payload = {
        "ok": True,
        "status": "ok",
        "message": "Vault rule sources.",
        "rule_files": list_rule_files(vault),
        "index": {
            "updated": index_info["updated"],
            "sections": [
                {"level": section["level"], "title": section["title"], "line": section["line"]}
                for section in index_info["sections"]
            ],
            "entry_count": index_info["entry_count"],
            "has_refactor_log": index_info["has_refactor_log"],
        },
    }
    return finish_command(vault, refresh, payload, 0)


def do_plan_add(
    vault: str,
    rel: str,
    title: str | None,
    description: str | None,
    allow_stale: bool,
) -> tuple[dict[str, Any], int]:
    refresh, denied, code = begin_command(vault, allow_stale, input=rel)
    if denied:
        return denied, code
    inspected = inspect_rel(vault, rel)
    problem = rel_problem(inspected)
    if problem:
        return finish_command(vault, refresh, problem, 3)
    note_rel = inspected["rel"]
    index_info = read_index(vault)
    file_index = build_file_index(root_file_listing(vault))
    payload = {
        "ok": True,
        "status": "ok",
        "message": "Add plan.",
        "rel": note_rel,
        "index_entry": index_entry_line(note_rel, title, description),
        "index_section": plan_section(index_info, note_rel),
        "already_indexed": already_indexed(index_info, note_rel, file_index),
        "folder_maps": folder_maps_for(vault, [note_rel]),
        "naming": check_naming(vault, note_rel),
        "updated_line": updated_payload(index_info),
    }
    return finish_command(vault, refresh, payload, 0)


def removal_fields(
    vault: str, note_rel: str, path: str | None, index_info: dict[str, Any], files: list[tuple[str, str]]
) -> dict[str, Any]:
    file_index = build_file_index(files)
    return {
        "rel": note_rel,
        "path": path,
        "index_lines": matching_index_lines(index_info, note_rel, file_index),
        "backlinks": collect_backlinks(note_rel, files, file_index),
        "folder_maps": folder_maps_for(vault, [note_rel]),
        "last_commit": last_commit_hash(vault, note_rel),
    }


def do_plan_remove(vault: str, rel: str, allow_stale: bool) -> tuple[dict[str, Any], int]:
    refresh, denied, code = begin_command(vault, allow_stale, input=rel)
    if denied:
        return denied, code
    inspected = inspect_rel(vault, rel)
    problem = rel_problem(inspected)
    if problem:
        return finish_command(vault, refresh, problem, 3)
    if inspected["status"] != "found":
        return finish_command(vault, refresh, missing_payload(inspected), 3)
    note_rel = inspected["rel"]
    files = root_file_listing(vault)
    payload = {
        "ok": True,
        "status": "ok",
        "message": "Removal plan.",
        "archive_options": archive_options(vault),
    }
    payload.update(removal_fields(vault, note_rel, inspected.get("path"), read_index(vault), files))
    return finish_command(vault, refresh, payload, 0)


def do_plan_move(vault: str, rel: str, new_rel: str, allow_stale: bool) -> tuple[dict[str, Any], int]:
    refresh, denied, code = begin_command(vault, allow_stale, input=rel, new_rel=new_rel)
    if denied:
        return denied, code
    source = inspect_rel(vault, rel)
    problem = rel_problem(source)
    if problem:
        return finish_command(vault, refresh, problem, 3)
    if source["status"] != "found":
        return finish_command(vault, refresh, missing_payload(source), 3)
    dest = inspect_rel(vault, new_rel)
    problem = rel_problem(dest)
    if problem:
        return finish_command(vault, refresh, problem, 3)
    dest_exists = dest["status"] == "found" or (
        dest.get("path") is not None and os.path.lexists(dest["path"])
    )
    if dest_exists:
        return finish_command(
            vault,
            refresh,
            {
                "ok": False,
                "status": "exists",
                "rel": source["rel"],
                "new_rel": dest.get("rel"),
                "path": dest.get("path"),
                "message": "Target already exists.",
            },
            3,
        )
    note_rel = source["rel"]
    destination = dest["rel"]
    files = root_file_listing(vault)
    index_info = read_index(vault)
    file_index = build_file_index(files)
    payload = {
        "ok": True,
        "status": "ok",
        "message": "Move plan.",
        "rel": note_rel,
        "path": source.get("path"),
        "new_rel": destination,
        "index_lines": matching_index_lines(index_info, note_rel, file_index),
        "backlinks": collect_backlinks(note_rel, files, file_index),
        "folder_maps": folder_maps_for(vault, [note_rel, destination]),
        "last_commit": last_commit_hash(vault, note_rel),
        "new_index_entry": index_entry_line(destination, None, None),
        "new_index_section": plan_section(index_info, destination),
        "naming": check_naming(vault, destination),
    }
    return finish_command(vault, refresh, payload, 0)


def do_index_check(vault: str, limit: int, allow_stale: bool) -> tuple[dict[str, Any], int]:
    if limit < 1:
        return {"ok": False, "status": "usage_error", "message": "--limit must be >= 1"}, 1
    refresh, denied, code = begin_command(vault, allow_stale)
    if denied:
        return denied, code
    files = root_file_listing(vault)
    file_index = build_file_index(files)
    index_info = read_index(vault)
    scope = {nfc(name) for name in scoped_top_folders(vault, index_info["sections"])}
    linked: set[str] = set()
    dead: list[dict[str, Any]] = []
    for link in index_info["wikilinks"]:
        resolved = resolve_wikilink(file_index, link["target"])
        if resolved is None:
            dead.append({"target": link["target"], "line": link["line"], "text": link["text"]})
        else:
            linked.add(nfc(resolved))
    missing = []
    for rel, _full in files:
        if not rel.endswith(".md") or "/" not in rel:
            continue
        if nfc(rel.split("/", 1)[0]) not in scope:
            continue
        if nfc(rel) not in linked:
            missing.append(rel)
    missing.sort()
    dead.sort(key=lambda item: (item["line"], item["target"]))
    payload = {
        "ok": True,
        "status": "ok",
        "message": "Index audit.",
        "missing_from_index": [{"rel": rel} for rel in missing[:limit]],
        "missing_from_index_total": len(missing),
        "dead_index_links": dead[:limit],
        "dead_index_links_total": len(dead),
        "limit": limit,
    }
    return finish_command(vault, refresh, payload, 0)


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        emit({"ok": False, "status": "usage_error", "message": message})
        raise SystemExit(1)


def build_parser() -> JsonArgumentParser:
    parser = JsonArgumentParser(
        prog="obsidian_vault.py",
        description="Refresh and resolve notes in the default Obsidian vault.",
    )
    parser.add_argument("--vault", default=DEFAULT_VAULT, help="vault root (default: ~/workplace/project/Obsidian_doc)")
    parser.add_argument("--vault-name", default=None, help="vault name (default: basename of --vault)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("root", help="print the resolved vault path without refreshing")

    sub.add_parser("refresh", help="fast-forward the vault to upstream when that is safe")

    resolve = sub.add_parser("resolve", help="resolve one note reference")
    resolve.add_argument("ref")
    resolve.add_argument("--allow-stale", action="store_true")

    find = sub.add_parser("find", help="search vault-relative paths or note text")
    find.add_argument("query")
    find.add_argument("--content", action="store_true")
    find.add_argument("--limit", type=int, default=20)
    find.add_argument("--allow-stale", action="store_true")

    save = sub.add_parser("save-path", help="plan a new note path without creating it")
    save.add_argument("name")
    save.add_argument("--dir", dest="directory", default=None)
    save.add_argument("--allow-stale", action="store_true")

    rules = sub.add_parser("rules", help="list vault rule files and summarize INDEX.md")
    rules.add_argument("--allow-stale", action="store_true")

    plan_add = sub.add_parser("plan-add", help="plan INDEX and folder-map updates for a new note")
    plan_add.add_argument("rel")
    plan_add.add_argument("--title", default=None)
    plan_add.add_argument("--description", default=None)
    plan_add.add_argument("--allow-stale", action="store_true")

    plan_remove = sub.add_parser("plan-remove", help="plan INDEX, backlink, and archive updates for removing a note")
    plan_remove.add_argument("rel")
    plan_remove.add_argument("--allow-stale", action="store_true")

    plan_move = sub.add_parser("plan-move", help="plan INDEX and backlink updates for moving a note")
    plan_move.add_argument("rel")
    plan_move.add_argument("new_rel")
    plan_move.add_argument("--allow-stale", action="store_true")

    index_check = sub.add_parser("index-check", help="audit INDEX.md coverage for headed top-level folders")
    index_check.add_argument("--limit", type=int, default=50)
    index_check.add_argument("--allow-stale", action="store_true")
    return parser


def dispatch(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    vault = vault_root(args.vault)
    vault_name = args.vault_name or os.path.basename(vault) or "Obsidian_doc"
    if args.command == "root":
        payload, code = do_root(vault, vault_name)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False))
        sys.stdout.write("\n")
        return code
    if args.command == "refresh":
        payload, code = do_refresh(vault)
    elif args.command == "resolve":
        payload, code = do_resolve(vault, vault_name, args.ref, args.allow_stale)
    elif args.command == "find":
        payload, code = do_find(vault, args.query, args.content, args.limit, args.allow_stale)
    elif args.command == "save-path":
        payload, code = do_save(vault, args.name, args.directory, args.allow_stale)
    elif args.command == "rules":
        payload, code = do_rules(vault, args.allow_stale)
    elif args.command == "plan-add":
        payload, code = do_plan_add(vault, args.rel, args.title, args.description, args.allow_stale)
    elif args.command == "plan-remove":
        payload, code = do_plan_remove(vault, args.rel, args.allow_stale)
    elif args.command == "plan-move":
        payload, code = do_plan_move(vault, args.rel, args.new_rel, args.allow_stale)
    elif args.command == "index-check":
        payload, code = do_index_check(vault, args.limit, args.allow_stale)
    else:
        payload, code = {"ok": False, "status": "usage_error", "message": "unknown command"}, 1
    emit(payload)
    return code


def main(argv: list[str] | None = None) -> int:
    try:
        return dispatch(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        if isinstance(code, int):
            return code
        return 1
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        emit(
            {
                "ok": False,
                "status": "internal_error",
                "message": f"{type(exc).__name__}: {exc}",
            }
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
