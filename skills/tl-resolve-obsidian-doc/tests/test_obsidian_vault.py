"""Temp-repo tests for the Obsidian_doc vault helper. Never touches the live vault."""

from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest
import urllib.parse

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True

TESTTMP = "/tmp/wujincheng/20261118-171235-112196/testtmp"
os.makedirs(TESTTMP, exist_ok=True)

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "obsidian_vault.py",
)
LIVE_VAULT = os.path.expanduser("~/workplace/project/Obsidian_doc")
SPEC_REL = (
    "10_projects/plan/openclaw/"
    "2026-11-10-pty-bridge-v3-s2-interaction-projector-spec.md"
)
SPEC_STEM = SPEC_REL[: -len(".md")]
ZERO_REL = (
    "0_projects/plan/openclaw/"
    "2026-11-10-pty-bridge-v3-s2-interaction-projector-spec"
)


def assert_vault_allowed(vault: str) -> None:
    """Every --vault passed to the helper must live under the test temp dir."""
    os.makedirs(TESTTMP, exist_ok=True)
    vault_real = os.path.realpath(os.path.expanduser(vault))
    tmp_real = os.path.realpath(TESTTMP)
    if not vault_real.startswith(tmp_real + os.sep):
        raise AssertionError(f"vault is not under testtmp: {vault_real}")
    live_real = os.path.realpath(LIVE_VAULT)
    if vault_real == live_real or vault_real.startswith(live_real + os.sep):
        raise AssertionError(f"refusing live vault: {vault_real}")


def make_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(key, None)
    return env


def run_cmd(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(args, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(
            f"{args} -> {proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return proc


def run_git(repo: str, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", "-C", repo, *args], env)


def write_file(root: str, rel: str, content: str | bytes) -> str:
    path = os.path.join(root, rel)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if isinstance(content, bytes):
        with open(path, "wb") as handle:
            handle.write(content)
    else:
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    return path


def commit(repo: str, env: dict[str, str], message: str) -> None:
    run_git(repo, ["add", "-A"], env)
    run_git(
        repo,
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ],
        env,
    )


def push(repo: str, env: dict[str, str]) -> None:
    run_git(repo, ["push", "origin", "HEAD"], env)


def head_of(repo: str, env: dict[str, str]) -> str:
    return run_git(repo, ["rev-parse", "HEAD"], env).stdout.strip()


def build_repos(root: str, env: dict[str, str], files: dict[str, str]) -> tuple[str, str, str]:
    remote = os.path.join(root, "remote.git")
    seed = os.path.join(root, "seed")
    vault = os.path.join(root, "Obsidian_doc")
    other = os.path.join(root, "other")
    run_cmd(["git", "init", "--bare", "-b", "main", remote], env)
    run_cmd(["git", "init", "-b", "main", seed], env)
    for rel, content in files.items():
        write_file(seed, rel, content)
    commit(seed, env, "init")
    run_git(seed, ["remote", "add", "origin", remote], env)
    run_git(seed, ["push", "-u", "origin", "main"], env)
    run_cmd(["git", "clone", remote, vault], env)
    run_cmd(["git", "clone", remote, other], env)
    assert_vault_allowed(vault)
    return remote, vault, other


def run_helper(vault: str, args: list[str]) -> tuple[int, dict, str]:
    assert_vault_allowed(vault)
    proc = subprocess.run(
        [sys.executable, "-I", "-B", SCRIPT, "--vault", vault, *args],
        capture_output=True,
        text=True,
        env=make_env(),
        check=False,
    )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"stdout is not one JSON object (rc={proc.returncode})\n"
            f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        ) from exc
    if isinstance(data, dict):
        if data.get("vault"):
            assert_vault_allowed(data["vault"])
        refresh = data.get("refresh")
        if isinstance(refresh, dict) and refresh.get("vault"):
            assert_vault_allowed(refresh["vault"])
    return proc.returncode, data, proc.stdout


def worktree_listing(vault: str) -> list[tuple[str, str, bytes | str]]:
    rows: list[tuple[str, str, bytes | str]] = []
    for dirpath, dirnames, filenames in os.walk(vault, followlinks=False):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, vault).replace(os.sep, "/")
            if os.path.islink(full):
                rows.append((rel, "link", os.readlink(full)))
            else:
                with open(full, "rb") as handle:
                    rows.append((rel, "file", handle.read()))
    rows.sort(key=lambda item: item[0])
    return rows


def load_helper():
    spec = importlib.util.spec_from_file_location("obsidian_vault_under_test", SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resolve_fixture_files() -> dict[str, str]:
    nfd_name = unicodedata.normalize("NFD", "caf\u00e9-note.md")
    return {
        SPEC_REL: "UNIQUE_PROJECTOR_TOKEN\nsecond line\n",
        "note.md": "# Heading One\n\n^abc123\n",
        "a+b c.md": "plus-space\n",
        "a b c.md": "decoy-space\n",
        "x+y.md": "plus\n",
        "x y.md": "decoy-plus\n",
        "%25.md": "percent25\n",
        "%.md": "decoy-percent\n",
        "笔记 测试/中文 文档.md": "中文内容\n",
        nfd_name: "nfd-body\n",
        "dir-a/dup.md": "dup\n",
        "dir-b/dup.md": "dup\n",
        "only/unique-leaf.md": "unique\n",
        "tracked.md": "base\n",
    }


class ResolveFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = make_env()
        cls.root = tempfile.mkdtemp(dir=TESTTMP)
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.remote, cls.vault, cls.other = build_repos(cls.root, cls.env, resolve_fixture_files())

    def assert_found(self, code: int, data: dict, rel: str, kind: str) -> None:
        self.assertEqual(code, 0, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "found")
        self.assertEqual(data["kind"], kind)
        self.assertEqual(unicodedata.normalize("NFC", data["rel"]), unicodedata.normalize("NFC", rel))
        self.assertTrue(data["exists"])
        self.assertEqual(
            os.path.realpath(data["path"]),
            os.path.realpath(os.path.join(self.vault, data["rel"])),
        )
        self.assertTrue(data["refresh"]["ok"])

    def test_01_uri_user_example(self) -> None:
        uri = (
            "obsidian://open?vault=Obsidian_doc&file="
            "10_projects%2Fplan%2Fopenclaw%2F"
            "2026-11-10-pty-bridge-v3-s2-interaction-projector-spec"
        )
        code, data, _raw = run_helper(self.vault, ["resolve", uri])
        self.assert_found(code, data, SPEC_REL, "obsidian_uri")
        self.assertEqual(data["input"], uri)
        self.assertIsNone(data["anchor"])
        shorthand = "obsidian://vault/Obsidian_doc/" + SPEC_REL
        code, data, _raw = run_helper(self.vault, ["resolve", shorthand])
        self.assert_found(code, data, SPEC_REL, "obsidian_uri")

    def test_02_literal_zero_projects_is_missing(self) -> None:
        code, data, _raw = run_helper(self.vault, ["resolve", ZERO_REL])
        self.assertEqual(code, 3, data)
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "missing")
        self.assertEqual(data["kind"], "vault_relative")
        self.assertIn(SPEC_REL, data["suggestions"])
        self.assertIsNone(data["path"])
        self.assertNotEqual(data.get("rel"), SPEC_REL)

    def test_03_relative_with_and_without_md(self) -> None:
        code, data, _raw = run_helper(self.vault, ["resolve", SPEC_STEM])
        self.assert_found(code, data, SPEC_REL, "vault_relative")
        code_md, data_md, _raw = run_helper(self.vault, ["resolve", SPEC_REL])
        self.assert_found(code_md, data_md, SPEC_REL, "vault_relative")
        self.assertEqual(os.path.realpath(data["path"]), os.path.realpath(data_md["path"]))

    def test_04_absolute_inside_and_outside(self) -> None:
        inside = os.path.join(self.vault, SPEC_REL)
        code, data, _raw = run_helper(self.vault, ["resolve", inside])
        self.assert_found(code, data, SPEC_REL, "absolute")
        outside = os.path.join(self.root, "outside-note.md")
        write_file(self.root, "outside-note.md", "outside\n")
        code, data, _raw = run_helper(self.vault, ["resolve", outside])
        self.assertEqual(code, 0, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["kind"], "absolute")
        self.assertEqual(data["status"], "outside_vault")
        self.assertTrue(data["exists"])
        self.assertEqual(os.path.realpath(data["path"]), os.path.realpath(outside))
        self.assertIn(
            "explicit location outside default vault; vault defaults not applied",
            data["notes"],
        )
        missing = os.path.join(self.root, "missing-outside.md")
        code, data, _raw = run_helper(self.vault, ["resolve", missing])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "outside_vault")
        self.assertFalse(data["exists"])
        self.assertIn(
            "explicit location outside default vault; vault defaults not applied",
            data["notes"],
        )

    def test_05_other_vault(self) -> None:
        uri = "obsidian://open?vault=Other&file=note"
        code, data, _raw = run_helper(self.vault, ["resolve", uri])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "other_vault")
        self.assertEqual(data["kind"], "obsidian_uri")
        self.assertIsNone(data["path"])
        shorthand = "obsidian://vault/Other/note.md"
        code, data, _raw = run_helper(self.vault, ["resolve", shorthand])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "other_vault")
        self.assertIsNone(data["path"])

    def test_06_plus_and_single_percent_decode(self) -> None:
        cases = {
            "obsidian://open?vault=Obsidian_doc&file=a+b%20c": "a+b c.md",
            "obsidian://open?vault=Obsidian_doc&file=x%2By": "x+y.md",
            "obsidian://open?vault=Obsidian_doc&file=%2525": "%25.md",
        }
        for uri, basename in cases.items():
            code, data, _raw = run_helper(self.vault, ["resolve", uri])
            self.assertEqual(code, 0, data)
            self.assertEqual(data["status"], "found", uri)
            self.assertEqual(os.path.basename(data["path"]), basename)
            self.assertNotEqual(os.path.basename(data["path"]), "%.md")
            self.assertNotEqual(os.path.basename(data["path"]), "a b c.md")

    def test_07_anchors(self) -> None:
        heading = "obsidian://open?vault=Obsidian_doc&file=note%23Heading%20One"
        code, data, _raw = run_helper(self.vault, ["resolve", heading])
        self.assert_found(code, data, "note.md", "obsidian_uri")
        self.assertEqual(data["anchor"], "Heading One")
        self.assertEqual(data["anchor_type"], "heading")
        block = "obsidian://open?vault=Obsidian_doc&file=note%23%5Eabc123"
        code, data, _raw = run_helper(self.vault, ["resolve", block])
        self.assert_found(code, data, "note.md", "obsidian_uri")
        self.assertEqual(data["anchor"], "^abc123")
        self.assertEqual(data["anchor_type"], "block")
        fragment = "obsidian://open?vault=Obsidian_doc&file=note#^abc123"
        code, data, _raw = run_helper(self.vault, ["resolve", fragment])
        self.assert_found(code, data, "note.md", "obsidian_uri")
        self.assertEqual(data["anchor"], "^abc123")
        self.assertEqual(data["anchor_type"], "block")

    def test_08_unicode_spaces_and_nfd(self) -> None:
        rel = "笔记 测试/中文 文档.md"
        encoded = urllib.parse.quote("笔记 测试/中文 文档", safe="")
        uri = f"obsidian://open?vault=Obsidian_doc&file={encoded}"
        code, data, raw = run_helper(self.vault, ["resolve", uri])
        self.assert_found(code, data, rel, "obsidian_uri")
        self.assertIn("中文 文档.md", raw)
        self.assertNotIn("\\u", raw)
        code, data, _raw = run_helper(self.vault, ["resolve", rel])
        self.assert_found(code, data, rel, "vault_relative")
        code, data, _raw = run_helper(self.vault, ["resolve", "笔记 测试/中文 文档"])
        self.assert_found(code, data, rel, "vault_relative")
        nfc_query = unicodedata.normalize("NFC", "caf\u00e9-note")
        code, data, _raw = run_helper(self.vault, ["resolve", nfc_query])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "found")
        self.assertEqual(
            unicodedata.normalize("NFC", os.path.basename(data["rel"])),
            "caf\u00e9-note.md",
        )

    def test_09_ambiguous_and_unique_basename(self) -> None:
        code, data, _raw = run_helper(self.vault, ["resolve", "dup"])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "ambiguous")
        self.assertEqual(data["kind"], "basename")
        self.assertEqual(data["candidates"], ["dir-a/dup.md", "dir-b/dup.md"])
        code, data, _raw = run_helper(self.vault, ["resolve", "unique-leaf"])
        self.assert_found(code, data, "only/unique-leaf.md", "basename")
        self.assertIn("resolved by unique basename", data["notes"])

    def test_10_escape_dotdot_and_symlink(self) -> None:
        outside = write_file(self.root, "outside.md", "outside-secret\n")
        link = os.path.join(self.vault, "linked-outside.md")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(outside, link)
        self.addCleanup(lambda: os.path.lexists(link) and os.unlink(link))
        code, data, _raw = run_helper(self.vault, ["resolve", "../outside.md"])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "escapes_vault")
        self.assertFalse(data["ok"])
        code, data, _raw = run_helper(self.vault, ["resolve", "linked-outside.md"])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "escapes_vault")
        self.assertNotEqual(data.get("rel"), "outside.md")

    def test_find_path_content_and_limit(self) -> None:
        code, data, _raw = run_helper(self.vault, ["find", "pty-bridge"])
        self.assertEqual(code, 0, data)
        self.assertIn(SPEC_REL, data["results"])
        self.assertFalse(data["truncated"])
        self.assertTrue(data["refresh"]["ok"])
        code, data, _raw = run_helper(
            self.vault, ["find", "UNIQUE_PROJECTOR_TOKEN", "--content"]
        )
        self.assertEqual(code, 0, data)
        self.assertTrue(
            any(
                item["rel"] == SPEC_REL
                and item["line"] == 1
                and "UNIQUE_PROJECTOR_TOKEN" in item["text"]
                for item in data["results"]
            )
        )
        code, data, _raw = run_helper(self.vault, ["find", "md", "--limit", "1"])
        self.assertEqual(code, 0, data)
        self.assertEqual(len(data["results"]), 1)
        self.assertTrue(data["truncated"])

    def test_17_save_path_plans_without_creating(self) -> None:
        before = worktree_listing(self.vault)
        code, data, _raw = run_helper(self.vault, ["save-path", "fresh-topic-slug"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "available")
        self.assertEqual(data["rel"], "fresh-topic-slug.md")
        self.assertEqual(os.path.realpath(os.path.dirname(data["path"])), os.path.realpath(self.vault))
        self.assertEqual(data["notes"], [])
        self.assertFalse(os.path.exists(data["path"]))
        self.assertTrue(data["refresh"]["ok"])

        note_path = os.path.join(self.vault, "note.md")
        with open(note_path, "rb") as handle:
            note_bytes = handle.read()
        code, data, _raw = run_helper(self.vault, ["save-path", "note"])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "exists")
        with open(note_path, "rb") as handle:
            self.assertEqual(handle.read(), note_bytes)

        code, data, _raw = run_helper(
            self.vault, ["save-path", "openclaw-note", "--dir", "10_projects/plan"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "available")
        self.assertEqual(data["rel"], "10_projects/plan/openclaw-note.md")
        self.assertFalse(os.path.exists(data["path"]))

        code, data, _raw = run_helper(self.vault, ["save-path", "nope", "--dir", "../x"])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "escapes_vault")
        self.assertFalse(os.path.exists(os.path.join(self.root, "x")))

        code, data, _raw = run_helper(self.vault, ["save-path", "My Note"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "available")
        self.assertTrue(any("naming rule" in note.lower() for note in data["notes"]))
        self.assertFalse(os.path.exists(data["path"]))

        code, data, _raw = run_helper(self.vault, ["save-path", "topic-slug", "--dir", self.root])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "outside_vault")
        self.assertTrue(any("caller" in note for note in data["notes"]))
        self.assertFalse(os.path.exists(os.path.join(self.root, "topic-slug.md")))

        code, data, _raw = run_helper(self.vault, ["save-path", "a/b"])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "bad_name")
        self.assertEqual(worktree_listing(self.vault), before)

    def test_open_without_vault_param_assumes_default(self) -> None:
        code, data, _raw = run_helper(self.vault, ["resolve", "obsidian://open?file=note"])
        self.assert_found(code, data, "note.md", "obsidian_uri")
        self.assertIn("vault parameter missing; assumed default vault", data["notes"])

    def test_unsupported_action(self) -> None:
        code, data, _raw = run_helper(self.vault, ["resolve", "obsidian://search?query=note"])
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "unsupported_action")


class RefreshCases(unittest.TestCase):
    def setUp(self) -> None:
        self.env = make_env()
        self.root = tempfile.mkdtemp(dir=TESTTMP)
        self.addCleanup(shutil.rmtree, self.root, True)
        files = {
            "tracked.md": "base\n",
            SPEC_REL: "interaction projector token\n",
        }
        self.remote, self.vault, self.other = build_repos(self.root, self.env, files)

    def test_11_fast_forward_and_resolve_refreshes_again(self) -> None:
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "up_to_date")
        self.assertEqual(data["ahead"], 0)
        self.assertEqual(data["behind"], 0)
        self.assertFalse(data["dirty"])
        self.assertEqual(data["branch"], "main")
        self.assertEqual(data["upstream"], "origin/main")
        write_file(self.other, "from-remote-a.md", "a\n")
        commit(self.other, self.env, "add a")
        push(self.other, self.env)
        remote_head = head_of(self.other, self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 0, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "fast_forwarded")
        self.assertEqual(data["head_after"], remote_head)
        self.assertNotEqual(data["head_before"], data["head_after"])
        self.assertEqual(head_of(self.vault, self.env), remote_head)
        self.assertTrue(os.path.isfile(os.path.join(self.vault, "from-remote-a.md")))
        write_file(self.other, "from-remote-b.md", "b\n")
        commit(self.other, self.env, "add b")
        push(self.other, self.env)
        remote_head = head_of(self.other, self.env)
        code, data, _raw = run_helper(self.vault, ["resolve", "from-remote-b.md"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "found")
        self.assertEqual(data["refresh"]["status"], "fast_forwarded")
        self.assertEqual(data["refresh"]["head_after"], remote_head)
        self.assertTrue(os.path.isfile(os.path.join(self.vault, "from-remote-b.md")))

    def test_12_dirty_behind_preserves_bytes_and_stale_gate(self) -> None:
        tracked = os.path.join(self.vault, "tracked.md")
        with open(tracked, "wb") as handle:
            handle.write(b"local-edit\n")
        with open(tracked, "rb") as handle:
            before_bytes = handle.read()
        before_head = head_of(self.vault, self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "up_to_date")
        self.assertTrue(data["dirty"])
        self.assertIn("uncommitted", data["note"].lower())
        self.assertEqual(head_of(self.vault, self.env), before_head)
        write_file(self.other, "from-remote.md", "remote\n")
        commit(self.other, self.env, "remote edit")
        push(self.other, self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 2, data)
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "dirty_behind")
        self.assertEqual(head_of(self.vault, self.env), before_head)
        self.assertEqual(data["head_after"], before_head)
        with open(tracked, "rb") as handle:
            self.assertEqual(handle.read(), before_bytes)
        self.assertFalse(os.path.exists(os.path.join(self.vault, "from-remote.md")))
        code, data, _raw = run_helper(self.vault, ["resolve", "tracked.md"])
        self.assertEqual(code, 2, data)
        self.assertEqual(data["status"], "stale_refused")
        self.assertFalse(data["ok"])
        self.assertNotIn("path", data)
        self.assertNotIn("results", data)
        code, data, _raw = run_helper(self.vault, ["resolve", "tracked.md", "--allow-stale"])
        self.assertEqual(code, 0, data)
        self.assertIs(data["stale"], True)
        self.assertEqual(data["status"], "found")
        self.assertEqual(data["refresh"]["status"], "dirty_behind")
        self.assertFalse(data["refresh"]["ok"])
        with open(tracked, "rb") as handle:
            self.assertEqual(handle.read(), before_bytes)

    def test_13_diverged_leaves_head(self) -> None:
        write_file(self.vault, "tracked.md", "local-commit\n")
        commit(self.vault, self.env, "local commit")
        local_head = head_of(self.vault, self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "up_to_date")
        self.assertGreaterEqual(data["ahead"], 1)
        self.assertEqual(data["behind"], 0)
        write_file(self.other, "remote-diverge.md", "remote\n")
        commit(self.other, self.env, "remote commit")
        push(self.other, self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 2, data)
        self.assertEqual(data["status"], "diverged")
        self.assertFalse(data["ok"])
        self.assertEqual(head_of(self.vault, self.env), local_head)
        self.assertEqual(data["head_after"], local_head)
        self.assertFalse(os.path.exists(os.path.join(self.vault, "remote-diverge.md")))
        with open(os.path.join(self.vault, "tracked.md"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "local-commit\n")

    def test_14_detached_head(self) -> None:
        before = head_of(self.vault, self.env)
        run_git(self.vault, ["checkout", "--detach"], self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 2, data)
        self.assertEqual(data["status"], "detached_head")
        self.assertEqual(head_of(self.vault, self.env), before)

    def test_14_no_upstream(self) -> None:
        before = head_of(self.vault, self.env)
        run_git(self.vault, ["checkout", "-b", "local-only"], self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 2, data)
        self.assertEqual(data["status"], "no_upstream")
        self.assertEqual(data["branch"], "local-only")
        self.assertIsNone(data["upstream"])
        self.assertEqual(head_of(self.vault, self.env), before)

    def test_15_fetch_failed_when_remote_moves(self) -> None:
        before = head_of(self.vault, self.env)
        moved = self.remote + ".away"
        os.rename(self.remote, moved)
        try:
            code, data, _raw = run_helper(self.vault, ["refresh"])
        finally:
            os.rename(moved, self.remote)
        self.assertEqual(code, 2, data)
        self.assertEqual(data["status"], "fetch_failed")
        self.assertFalse(data["ok"])
        self.assertEqual(head_of(self.vault, self.env), before)
        self.assertEqual(data["head_before"], before)
        self.assertEqual(data["head_after"], before)
        if "stderr" in data:
            self.assertNotIn("://", data["stderr"])

    def test_16_untracked_collision_merge_failed(self) -> None:
        before = head_of(self.vault, self.env)
        write_file(self.other, "collide.md", "from-remote\n")
        commit(self.other, self.env, "incoming")
        push(self.other, self.env)
        local = os.path.join(self.vault, "collide.md")
        with open(local, "wb") as handle:
            handle.write(b"local-untracked\n")
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 2, data)
        self.assertEqual(data["status"], "merge_failed")
        self.assertEqual(head_of(self.vault, self.env), before)
        self.assertEqual(data["head_after"], before)
        with open(local, "rb") as handle:
            self.assertEqual(handle.read(), b"local-untracked\n")

    def test_16_untracked_without_collision_fast_forwards(self) -> None:
        local = os.path.join(self.vault, "keep-local.md")
        with open(local, "wb") as handle:
            handle.write(b"keep\n")
        write_file(self.other, "remote-only.md", "remote\n")
        commit(self.other, self.env, "remote only")
        push(self.other, self.env)
        remote_head = head_of(self.other, self.env)
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "fast_forwarded")
        self.assertEqual(data["head_after"], remote_head)
        with open(local, "rb") as handle:
            self.assertEqual(handle.read(), b"keep\n")
        with open(os.path.join(self.vault, "remote-only.md"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "remote\n")
        self.assertGreaterEqual(data["untracked_count"], 1)

    def test_in_progress_operation(self) -> None:
        before = head_of(self.vault, self.env)
        git_dir = run_git(self.vault, ["rev-parse", "--absolute-git-dir"], self.env).stdout.strip()
        with open(os.path.join(git_dir, "MERGE_HEAD"), "w", encoding="utf-8") as handle:
            handle.write(before + "\n")
        code, data, _raw = run_helper(self.vault, ["refresh"])
        self.assertEqual(code, 2, data)
        self.assertEqual(data["status"], "in_progress_operation")
        self.assertEqual(head_of(self.vault, self.env), before)


class TestSanitizeAndGuard(unittest.TestCase):
    def test_15_stderr_sanitizer(self) -> None:
        module = load_helper()
        self.assertEqual(
            module.sanitize_git_stderr("https://user:tok@host/x"),
            "https://***@host/x",
        )
        self.assertEqual(
            module.sanitize_git_stderr("fatal: https://user:tok@host/x failed"),
            "fatal: https://***@host/x failed",
        )
        self.assertEqual(module.sanitize_git_stderr("https://host/x"), "https://host/x")
        self.assertTrue(module.NAMING_RE.fullmatch("2026-11-16-topic-slug.zh.md"))
        self.assertTrue(module.NAMING_RE.fullmatch("topic-slug.en.md"))
        self.assertFalse(module.NAMING_RE.fullmatch("My Note.md"))

    def test_18_guard_rejects_live_vault_before_helper_runs(self) -> None:
        with self.assertRaises(AssertionError):
            assert_vault_allowed(LIVE_VAULT)
        with self.assertRaises(AssertionError):
            assert_vault_allowed("/")
        with self.assertRaises(AssertionError):
            run_helper(LIVE_VAULT, ["refresh"])


INDEX_FIXTURE = """\
**Updated:** 2026-07-07 · Full file listing (test)

## 10_projects

### plan/openclaw

- [[10_projects/x/y z|Y Z]]: spaced target

## 20_domains

### engineering/tech

- [[20_domains/engineering/tech/domain-note|Domain]]: domain note
- [[x|x]]: y## Refactor Log (2026-07-07)
"""

OPENCLAW_README = """\
---
status: the map of this folder; update it when a note is added, moved or deleted
---

# openclaw

## Notes

| Note | Summary |
| --- | --- |

## Deleted

| When | Notes | Where the text is |
| --- | --- | --- |
"""

LINK_FORMS = (
    "[[10_projects/x/y z|alias]]",
    "[[y z]]",
    "[[10_projects/x/y z#Heading]]",
    "[t](../x/y%20z.md)",
)


def rules_fixture_files() -> dict[str, str]:
    return {
        "naming-rules.md": (
            "# Naming rules\n\n"
            "Folders are kebab-case. Notes are topic-slug.md or YYYY-MM-DD-topic-slug.md.\n"
        ),
        "INDEX.md": INDEX_FIXTURE,
        "10_projects/plan/openclaw/README.md": OPENCLAW_README,
        "10_projects/plan/openclaw/unindexed-note.md": "# Unindexed\n\nNot in the index.\n",
        "10_projects/plan/links.md": "\n".join(LINK_FORMS) + "\n",
        "10_projects/x/y z.md": "# Y Z\n\nTarget note.\n",
        "20_domains/engineering/tech/domain-note.md": "# Domain\n\nA domain note.\n",
        "50_archive/legacy/.gitkeep": "",
        "50_archive/misc/.gitkeep": "",
    }


def tree_digest(vault: str) -> str:
    digest = hashlib.sha256()
    for rel, kind, payload in worktree_listing(vault):
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update(kind.encode())
        digest.update(b"\0")
        if isinstance(payload, str):
            digest.update(payload.encode())
        else:
            digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


class VaultRulesCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = make_env()
        cls.root = tempfile.mkdtemp(dir=TESTTMP)
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.remote, cls.vault, cls.other = build_repos(cls.root, cls.env, rules_fixture_files())

    def index_lines(self) -> list[str]:
        with open(os.path.join(self.vault, "INDEX.md"), encoding="utf-8") as handle:
            return handle.read().splitlines()

    def test_01_rules_lists_sources_and_parses_index(self) -> None:
        code, data, _raw = run_helper(self.vault, ["rules"])
        self.assertEqual(code, 0, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["rule_files"][0], {"rel": "naming-rules.md", "exists": True})
        self.assertEqual(data["rule_files"][1], {"rel": "INDEX.md", "exists": True})
        self.assertEqual(data["index"]["updated"], "2026-07-07")
        self.assertEqual(
            [(item["level"], item["title"], item["line"]) for item in data["index"]["sections"]],
            [
                (2, "10_projects", 3),
                (3, "plan/openclaw", 5),
                (2, "20_domains", 9),
                (3, "engineering/tech", 11),
            ],
        )
        self.assertEqual(data["index"]["entry_count"], 3)
        self.assertFalse(data["index"]["has_refactor_log"])
        self.assertFalse(any("Refactor Log" in item["title"] for item in data["index"]["sections"]))
        self.assertTrue(data["refresh"]["ok"])

    def test_02_plan_add_existing_section(self) -> None:
        code, data, _raw = run_helper(
            self.vault,
            [
                "plan-add",
                "10_projects/plan/openclaw/new-note",
                "--title",
                "T",
                "--description",
                "D",
            ],
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(
            data["index_entry"],
            "- [[10_projects/plan/openclaw/new-note|T]]: D",
        )
        section = data["index_section"]
        self.assertEqual(section["level"], 3)
        self.assertEqual(section["title"], "plan/openclaw")
        self.assertEqual(section["line"], 5)
        self.assertTrue(section["section_exists"])
        self.assertEqual(section["match"], "exact")
        self.assertNotIn("suggested_heading", section)
        self.assertEqual(section["insert_after_line"], 7)
        self.assertEqual(
            self.index_lines()[6],
            "- [[10_projects/x/y z|Y Z]]: spaced target",
        )
        self.assertEqual(
            data["folder_maps"],
            [{"rel": "10_projects/plan/openclaw/README.md", "has_deleted_table": True}],
        )
        self.assertEqual(data["naming"], {"ok": True, "problems": []})
        self.assertFalse(data["already_indexed"])
        self.assertEqual(data["updated_line"]["line"], 1)
        self.assertEqual(data["updated_line"]["date"], datetime.date.today().isoformat())
        self.assertFalse(os.path.exists(os.path.join(self.vault, "10_projects/plan/openclaw/new-note.md")))

    def test_03_plan_add_uses_ancestor_heading(self) -> None:
        code, data, _raw = run_helper(
            self.vault, ["plan-add", "20_domains/engineering/tech/LLM/x"]
        )
        self.assertEqual(code, 0, data)
        section = data["index_section"]
        self.assertTrue(section["section_exists"])
        self.assertEqual(section["match"], "ancestor")
        self.assertNotIn("suggested_heading", section)
        self.assertEqual(section["level"], 3)
        self.assertEqual(section["title"], "engineering/tech")
        self.assertEqual(section["line"], 11)
        self.assertEqual(section["insert_after_line"], 14)
        self.assertIn("[[x|x]]", self.index_lines()[13])

    def test_04_plan_add_naming(self) -> None:
        code, data, _raw = run_helper(
            self.vault, ["plan-add", "10_projects/plan/openclaw/My Note"]
        )
        self.assertEqual(code, 0, data)
        self.assertFalse(data["naming"]["ok"])
        self.assertTrue(data["naming"]["problems"])
        code, data, _raw = run_helper(
            self.vault, ["plan-add", "10_projects/plan/openclaw/2026-11-18-topic.zh"]
        )
        self.assertEqual(code, 0, data)
        self.assertTrue(data["naming"]["ok"])
        self.assertEqual(data["naming"]["problems"], [])
        self.assertEqual(data["rel"], "10_projects/plan/openclaw/2026-11-18-topic.zh.md")

    def test_05_plan_remove_links_archive_and_commit(self) -> None:
        code, data, _raw = run_helper(self.vault, ["plan-remove", "10_projects/x/y z.md"])
        self.assertEqual(code, 0, data)
        self.assertTrue(any("10_projects/x/y z" in item["text"] for item in data["index_lines"]))
        blob = "\n".join(item["text"] for item in data["backlinks"])
        for form in LINK_FORMS:
            self.assertIn(form, blob)
        self.assertEqual(data["archive_options"], ["legacy", "misc"])
        logged = run_git(
            self.vault,
            ["log", "-1", "--format=%H", "--", "10_projects/x/y z.md"],
            self.env,
        ).stdout.strip()
        self.assertEqual(data["last_commit"], logged)
        self.assertEqual(data["last_commit"], head_of(self.vault, self.env))
        self.assertTrue(data["last_commit"])
        missing_code, missing, _raw = run_helper(self.vault, ["plan-remove", "10_projects/no-such-note"])
        self.assertEqual(missing_code, 3, missing)
        self.assertEqual(missing["status"], "missing")

    def test_06_plan_move_exists_and_new_path(self) -> None:
        code, data, _raw = run_helper(
            self.vault,
            [
                "plan-move",
                "10_projects/x/y z.md",
                "20_domains/engineering/tech/domain-note",
            ],
        )
        self.assertEqual(code, 3, data)
        self.assertEqual(data["status"], "exists")
        self.assertFalse(data["ok"])
        self.assertTrue(os.path.isfile(os.path.join(self.vault, "20_domains/engineering/tech/domain-note.md")))

        code, data, _raw = run_helper(
            self.vault,
            ["plan-move", "10_projects/x/y z", "20_domains/engineering/tech/moved-note"],
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["new_rel"], "20_domains/engineering/tech/moved-note.md")
        self.assertEqual(
            data["new_index_entry"],
            "- [[20_domains/engineering/tech/moved-note|moved-note]]: TODO: one-line description",
        )
        self.assertEqual(data["new_index_section"]["title"], "engineering/tech")
        self.assertEqual(data["new_index_section"]["level"], 3)
        self.assertTrue(data["new_index_section"]["section_exists"])
        self.assertEqual(data["new_index_section"]["match"], "exact")
        self.assertTrue(data["naming"]["ok"])
        blob = "\n".join(item["text"] for item in data["backlinks"])
        for form in LINK_FORMS:
            self.assertIn(form, blob)
        self.assertFalse(
            os.path.exists(os.path.join(self.vault, "20_domains/engineering/tech/moved-note.md"))
        )

        code, data, _raw = run_helper(
            self.vault,
            [
                "plan-move",
                "10_projects/plan/openclaw/unindexed-note.md",
                "20_domains/engineering/tech/from-openclaw",
            ],
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(
            data["folder_maps"],
            [{"rel": "10_projects/plan/openclaw/README.md", "has_deleted_table": True}],
        )

    def test_07_index_check_missing_and_dead(self) -> None:
        code, data, _raw = run_helper(self.vault, ["index-check"])
        self.assertEqual(code, 0, data)
        rels = [item["rel"] for item in data["missing_from_index"]]
        self.assertEqual(
            rels,
            [
                "10_projects/plan/links.md",
                "10_projects/plan/openclaw/README.md",
                "10_projects/plan/openclaw/unindexed-note.md",
            ],
        )
        self.assertEqual(data["missing_from_index_total"], 3)
        self.assertEqual(data["dead_index_links_total"], 1)
        self.assertEqual(data["dead_index_links"][0]["target"], "x")
        self.assertIn("## Refactor Log", data["dead_index_links"][0]["text"])
        self.assertNotIn("naming-rules.md", rels)
        self.assertNotIn("10_projects/x/y z.md", rels)
        self.assertNotIn("20_domains/engineering/tech/domain-note.md", rels)

    def test_08_readonly_and_freshness_gate(self) -> None:
        before = tree_digest(self.vault)
        commands = [
            ["rules"],
            ["plan-add", "10_projects/plan/openclaw/new-note", "--title", "T", "--description", "D"],
            ["plan-add", "20_domains/engineering/tech/LLM/x"],
            ["plan-add", "10_projects/plan/openclaw/My Note"],
            ["plan-remove", "10_projects/x/y z.md"],
            ["plan-move", "10_projects/x/y z.md", "20_domains/engineering/tech/domain-note.md"],
            ["plan-move", "10_projects/x/y z.md", "20_domains/engineering/tech/moved-note"],
            ["index-check"],
        ]
        for args in commands:
            code, data, _raw = run_helper(self.vault, args)
            self.assertIn(code, (0, 3), data)
            self.assertEqual(tree_digest(self.vault), before, args)

        root = tempfile.mkdtemp(dir=TESTTMP)
        self.addCleanup(shutil.rmtree, root, True)
        _remote, vault, other = build_repos(
            root,
            self.env,
            {"tracked.md": "base\n", "INDEX.md": "**Updated:** 2026-07-07\n"},
        )
        tracked = os.path.join(vault, "tracked.md")
        with open(tracked, "wb") as handle:
            handle.write(b"local-edit\n")
        write_file(other, "remote.md", "remote\n")
        commit(other, self.env, "remote edit")
        push(other, self.env)
        before_head = head_of(vault, self.env)
        for args in (
            ["rules"],
            ["plan-add", "topic"],
            ["plan-remove", "tracked.md"],
            ["plan-move", "tracked.md", "moved.md"],
            ["index-check"],
        ):
            code, data, _raw = run_helper(vault, args)
            self.assertEqual(code, 2, (args, data))
            self.assertEqual(data["status"], "stale_refused")
            self.assertFalse(data["ok"])
            self.assertEqual(data["refresh"]["status"], "dirty_behind")
        self.assertEqual(head_of(vault, self.env), before_head)
        with open(tracked, "rb") as handle:
            self.assertEqual(handle.read(), b"local-edit\n")
        self.assertFalse(os.path.exists(os.path.join(vault, "remote.md")))


ANCESTOR_INDEX = """\
**Updated:** 2026-07-07 · ancestor section fixture

## 10_projects

### claude-generated

- [[10_projects/claude-generated/a|A]]: generated

### plan

- [[10_projects/plan/a|A]]: plan root
- [[10_projects/plan/openclaw/b|B]]: openclaw
- [[10_projects/plan/openclaw/working/c|C]]: working

## 20_domains

### engineering/tech

- [[20_domains/engineering/tech/domain-note|Domain]]: domain

### engineering/tech/LLM

- [[20_domains/engineering/tech/LLM/existing|Existing]]: llm

## 30_references

### tools

- [[30_references/languages/python/p|P]]: python

## Refactor Log

- archived a placeholder
"""


class AncestorHeadingCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = make_env()
        cls.root = tempfile.mkdtemp(dir=TESTTMP)
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.remote, cls.vault, cls.other = build_repos(
            cls.root,
            cls.env,
            {
                "naming-rules.md": "# Naming rules\n\nFolders are kebab-case.\n",
                "INDEX.md": ANCESTOR_INDEX,
            },
        )

    def index_lines(self) -> list[str]:
        with open(os.path.join(self.vault, "INDEX.md"), encoding="utf-8") as handle:
            return handle.read().splitlines()

    def line_eq(self, text: str) -> int:
        matches = [number for number, line in enumerate(self.index_lines(), 1) if line == text]
        self.assertEqual(len(matches), 1, text)
        return matches[0]

    def entry_line(self, snippet: str) -> int:
        matches = [
            number
            for number, line in enumerate(self.index_lines(), 1)
            if line.startswith("- [[") and snippet in line
        ]
        self.assertEqual(len(matches), 1, snippet)
        return matches[0]

    def plan(self, rel: str) -> dict:
        before = self.index_lines()
        code, data, _raw = run_helper(self.vault, ["plan-add", rel])
        self.assertEqual(code, 0, data)
        self.assertEqual(self.index_lines(), before)
        return data["index_section"]

    def test_01_ancestor_plan_heading(self) -> None:
        section = self.plan("10_projects/plan/openclaw/x")
        self.assertTrue(section["section_exists"])
        self.assertEqual(section["match"], "ancestor")
        self.assertEqual(section["level"], 3)
        self.assertEqual(section["title"], "plan")
        self.assertEqual(section["line"], self.line_eq("### plan"))
        self.assertEqual(section["insert_after_line"], self.entry_line("openclaw/working/c"))
        self.assertNotIn("suggested_heading", section)

        folded = self.plan("10_projects/PLAN/OpenClaw/x")
        self.assertEqual(folded["match"], "ancestor")
        self.assertEqual(folded["title"], "plan")
        self.assertEqual(folded["insert_after_line"], section["insert_after_line"])

    def test_02_exact_deepest_heading_wins(self) -> None:
        section = self.plan("20_domains/engineering/tech/LLM/y")
        self.assertTrue(section["section_exists"])
        self.assertEqual(section["match"], "exact")
        self.assertEqual(section["level"], 3)
        self.assertEqual(section["title"], "engineering/tech/LLM")
        self.assertEqual(section["line"], self.line_eq("### engineering/tech/LLM"))
        self.assertEqual(
            section["insert_after_line"],
            self.entry_line("engineering/tech/LLM/existing"),
        )
        self.assertNotIn("suggested_heading", section)

    def test_03_missing_subheading_appends_to_top(self) -> None:
        section = self.plan("10_projects/newfolder/z")
        self.assertFalse(section["section_exists"])
        self.assertEqual(section["match"], "none")
        self.assertEqual(section["suggested_heading"], "### newfolder")
        self.assertEqual(section["level"], 2)
        self.assertEqual(section["title"], "10_projects")
        self.assertEqual(section["line"], self.line_eq("## 10_projects"))
        projects = self.line_eq("## 10_projects")
        domains = self.line_eq("## 20_domains")
        last = max(
            number
            for number, line in enumerate(self.index_lines(), 1)
            if projects < number < domains and line.startswith("- [[")
        )
        self.assertEqual(section["insert_after_line"], last)
        self.assertEqual(last, self.entry_line("openclaw/working/c"))

    def test_04_note_directly_under_top(self) -> None:
        section = self.plan("10_projects/top-note")
        self.assertTrue(section["section_exists"])
        self.assertEqual(section["match"], "top")
        self.assertEqual(section["level"], 2)
        self.assertEqual(section["title"], "10_projects")
        self.assertEqual(section["line"], self.line_eq("## 10_projects"))
        self.assertEqual(section["insert_after_line"], self.line_eq("## 10_projects"))
        self.assertNotIn("suggested_heading", section)

    def test_05_siblings_reuse_heading(self) -> None:
        section = self.plan("30_references/languages/python/q")
        self.assertTrue(section["section_exists"])
        self.assertEqual(section["match"], "by_siblings")
        self.assertEqual(section["level"], 3)
        self.assertEqual(section["title"], "tools")
        self.assertEqual(section["line"], self.line_eq("### tools"))
        self.assertEqual(section["insert_after_line"], self.entry_line("languages/python/p"))
        self.assertNotIn("suggested_heading", section)

    def test_06_missing_top_inserts_before_refactor_log(self) -> None:
        section = self.plan("60_new/n")
        self.assertFalse(section["section_exists"])
        self.assertEqual(section["match"], "none")
        self.assertEqual(section["suggested_heading"], "## 60_new")
        self.assertIsNone(section["level"])
        self.assertIsNone(section["title"])
        self.assertIsNone(section["line"])
        self.assertEqual(section["insert_after_line"], self.line_eq("## Refactor Log") - 1)


class SectionSelectionUnit(unittest.TestCase):
    def section(self, text: str, rel: str) -> dict:
        module = load_helper()
        return module.plan_section(module.parse_index(text), rel)

    def test_ancestor_beats_deeper_entries_in_another_heading(self) -> None:
        text = """\
## 10_projects

### plan

- [[10_projects/other/a|A]]: other

### tools

- [[10_projects/plan/openclaw/b|B]]: nested
"""
        section = self.section(text, "10_projects/plan/openclaw/x.md")
        self.assertEqual(section["match"], "ancestor")
        self.assertEqual(section["title"], "plan")
        self.assertEqual(section["insert_after_line"], 5)

    def test_empty_ancestor_inserts_on_the_heading(self) -> None:
        text = """\
## 10_projects

### plan

### other

- [[10_projects/other/a|A]]: other
"""
        section = self.section(text, "10_projects/plan/openclaw/x.md")
        self.assertEqual(section["match"], "ancestor")
        self.assertEqual(section["title"], "plan")
        self.assertEqual(section["insert_after_line"], section["line"])

    def test_sibling_majority_descendant_and_direct_h2(self) -> None:
        majority = """\
## 30_references

### tools

- [[30_references/languages/python/p|P]]: p

### other

- [[30_references/languages/python/a|A]]: a
- [[30_references/languages/python/pkg/b|B]]: deeper
"""
        section = self.section(majority, "30_references/languages/python/q.md")
        self.assertEqual(section["match"], "by_siblings")
        self.assertEqual(section["title"], "other")
        self.assertEqual(section["level"], 3)
        self.assertEqual(section["insert_after_line"], 10)

        direct = """\
## 30_references

- [[30_references/languages/python/p|P]]: p

### tools

- [[30_references/languages/go/g|G]]: go
"""
        section = self.section(direct, "30_references/languages/python/q.md")
        self.assertEqual(section["match"], "by_siblings")
        self.assertEqual(section["level"], 2)
        self.assertEqual(section["title"], "30_references")
        self.assertEqual(section["insert_after_line"], 3)

        parent_only = """\
## 30_references

### tools

- [[30_references/languages/p|P]]: parent folder
"""
        section = self.section(parent_only, "30_references/languages/python/q.md")
        self.assertEqual(section["match"], "none")
        self.assertFalse(section["section_exists"])
        self.assertEqual(section["suggested_heading"], "### languages/python")
        self.assertEqual(section["title"], "30_references")
        self.assertEqual(section["insert_after_line"], 5)

    def test_casefold_nfc_and_longer_heading_in_either_order(self) -> None:
        module = load_helper()
        earlier = """\
## 20_domains

### Engineering/Tech/LLM

- [[20_domains/engineering/tech/LLM/e|E]]: e

### engineering/tech

- [[20_domains/engineering/tech/d|D]]: d
"""
        section = self.section(earlier, "20_domains/engineering/tech/llm/y.md")
        self.assertEqual(section["match"], "exact")
        self.assertEqual(section["title"], "Engineering/Tech/LLM")

        nfd = unicodedata.normalize("NFD", "caf\u00e9")
        nfc_name = unicodedata.normalize("NFC", "caf\u00e9")
        text = f"## 10_projects\n\n### {nfd}/nested\n\n- [[{nfd}/nested/a|A]]: a\n"
        info = module.parse_index(text)
        section = module.plan_section(info, f"10_projects/{nfc_name}/nested/deeper/note.md")
        self.assertEqual(section["match"], "ancestor")
        self.assertEqual(section["title"], f"{nfd}/nested")

    def test_missing_top_uses_level2_refactor_log_or_last_line(self) -> None:
        module = load_helper()
        dated = "## Keep\n\n## Refactor Log (2026-07-07)\n\n- done\n"
        info = module.parse_index(dated)
        section = module.plan_section(info, "60_new/deeper/n.md")
        refactor = next(item["line"] for item in info["sections"] if item["level"] == 2 and item["line"] > 1)
        self.assertEqual(section["suggested_heading"], "## 60_new")
        self.assertEqual(section["match"], "none")
        self.assertFalse(section["section_exists"])
        self.assertEqual(section["insert_after_line"], refactor - 1)

        no_log = "## 10_projects\n\n- [[10_projects/a|A]]: a\n"
        info = module.parse_index(no_log)
        section = module.plan_section(info, "60_new/n.md")
        self.assertEqual(section["insert_after_line"], info["line_count"])
        self.assertEqual(section["suggested_heading"], "## 60_new")

        nested_log = "## 10_projects\n\n### Refactor Log\n\n- [[10_projects/a|A]]: a\n"
        info = module.parse_index(nested_log)
        section = module.plan_section(info, "60_new/n.md")
        self.assertEqual(section["insert_after_line"], info["line_count"])


class RootCommandCases(unittest.TestCase):
    def test_root_without_git_repo(self) -> None:
        root = tempfile.mkdtemp(dir=TESTTMP)
        self.addCleanup(shutil.rmtree, root, True)
        vault = os.path.join(root, "plain-vault")
        os.mkdir(vault)
        bindir = os.path.join(root, "bin")
        os.mkdir(bindir)
        marker = os.path.join(root, "git-called")
        git = os.path.join(bindir, "git")
        with open(git, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                f"open({marker!r}, 'a', encoding='utf-8').write(' '.join(sys.argv) + '\\n')\n"
                "raise SystemExit(1)\n"
            )
        os.chmod(git, 0o755)
        env = make_env()
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        code, data, raw = run_helper(vault, ["root"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(os.path.realpath(data["vault"]), os.path.realpath(vault))
        self.assertEqual(data["vault_name"], "plain-vault")
        self.assertEqual(data, {"status": "ok", "vault": data["vault"], "vault_name": "plain-vault"})
        self.assertEqual(raw.count("\n"), 1)
        self.assertFalse(os.path.exists(marker))
        proc = subprocess.run(
            [sys.executable, "-I", "-B", SCRIPT, "--vault", vault, "root"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertFalse(os.path.exists(marker))

    def test_root_missing_directory(self) -> None:
        root = tempfile.mkdtemp(dir=TESTTMP)
        self.addCleanup(shutil.rmtree, root, True)
        missing = os.path.join(root, "no-such-vault")
        assert_vault_allowed(os.path.dirname(missing))
        proc = subprocess.run(
            [sys.executable, "-I", "-B", SCRIPT, "--vault", missing, "root"],
            capture_output=True,
            text=True,
            env=make_env(),
            check=False,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 1, data)
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["error"], "vault not found")
        self.assertEqual(os.path.realpath(data["vault"]), os.path.realpath(missing))
        self.assertEqual(proc.stdout.count("\n"), 1)

    def test_root_vault_name_override(self) -> None:
        root = tempfile.mkdtemp(dir=TESTTMP)
        self.addCleanup(shutil.rmtree, root, True)
        vault = os.path.join(root, "plain-vault")
        os.mkdir(vault)
        code, data, _raw = run_helper(vault, ["--vault-name", "CustomName", "root"])
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["vault_name"], "CustomName")
        self.assertEqual(os.path.realpath(data["vault"]), os.path.realpath(vault))

    def test_vault_root_function_has_no_side_effects(self) -> None:
        module = load_helper()
        root = tempfile.mkdtemp(dir=TESTTMP)
        self.addCleanup(shutil.rmtree, root, True)
        vault = os.path.join(root, "named")
        os.mkdir(vault)
        self.assertEqual(module.vault_root(vault), os.path.realpath(vault))
        missing = os.path.join(root, "absent")
        self.assertEqual(module.vault_root(missing), os.path.realpath(missing))
        self.assertFalse(os.path.exists(missing))
        tilde = os.path.join("~", "no-touch-vault-root-test")
        self.assertEqual(
            module.vault_root(tilde),
            os.path.realpath(os.path.expanduser(tilde)),
        )


if __name__ == "__main__":
    unittest.main()
