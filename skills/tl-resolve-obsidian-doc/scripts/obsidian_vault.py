#!/usr/bin/env python3
"""Refresh and resolve notes in the default Obsidian vault.

Prints exactly one JSON object on stdout. Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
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
    return parser


def dispatch(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    vault = os.path.realpath(os.path.expanduser(args.vault))
    vault_name = args.vault_name or os.path.basename(vault) or "Obsidian_doc"
    if args.command == "refresh":
        payload, code = do_refresh(vault)
    elif args.command == "resolve":
        payload, code = do_resolve(vault, vault_name, args.ref, args.allow_stale)
    elif args.command == "find":
        payload, code = do_find(vault, args.query, args.content, args.limit, args.allow_stale)
    elif args.command == "save-path":
        payload, code = do_save(vault, args.name, args.directory, args.allow_stale)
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
