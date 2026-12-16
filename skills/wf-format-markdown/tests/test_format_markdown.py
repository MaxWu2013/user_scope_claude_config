#!/usr/bin/env python3
"""Tests for scripts/format_markdown.py."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
SCRIPT = SCRIPTS / "format_markdown.py"
FIXTURES = SKILL / "tests" / "fixtures"

sys.path.insert(0, str(SCRIPTS))
import format_markdown as fm  # noqa: E402

SAMPLE_STDERR = (
    "bad.md:1 error MD022/blanks-around-headings Headings should be surrounded "
    "by blank lines [Expected: 1; Actual: 0; Below] [Context: \"# Heading\"]\n"
    "bad.md:4 error MD032/blanks-around-lists Lists should be surrounded by "
    "blank lines [Context: \"- item\"]\n"
    "bad.md:5:12 error MD040/fenced-code-language Fenced code blocks should "
    "have a language specified [Context: \"```\"]\n"
)


def have_linter() -> bool:
    return (
        shutil.which("markdownlint-cli2") is not None
        or os.environ.get("MDL_TEST_ALLOW_NPX") == "1"
    )


def e2e_flags() -> list[str]:
    if os.environ.get("MDL_TEST_ALLOW_NPX") == "1":
        return ["--allow-npx"]
    return []


def run_script(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *args],
        cwd=None if cwd is None else str(cwd),
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def make_repo(tmp: Path) -> None:
    (tmp / ".git").mkdir()
    shutil.copy(FIXTURES / "bad.md", tmp / "bad.md")
    shutil.copy(FIXTURES / "good.md", tmp / "good.md")
    shutil.copy(FIXTURES / "overlap.md", tmp / "overlap.md")
    shutil.copy(FIXTURES / "with space.md", tmp / "with space.md")
    shutil.copy(FIXTURES / "longline.md", tmp / "longline.md")
    shutil.copytree(FIXTURES / "projcfg", tmp / "projcfg")
    for name in ("ignores", "quiet", "fixcfg"):
        shutil.copytree(FIXTURES / name, tmp / name)


class TestProjectRoot(unittest.TestCase):
    def test_git_dir(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".git").mkdir()
            nested = root / "a" / "b"
            nested.mkdir(parents=True)
            target = nested / "x.md"
            target.write_text("x\n", encoding="utf-8")
            self.assertEqual(fm.find_project_root(target), root.resolve())

    def test_package_json(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "package.json").write_text("{}\n", encoding="utf-8")
            nested = root / "docs"
            nested.mkdir()
            target = nested / "x.md"
            target.write_text("x\n", encoding="utf-8")
            self.assertEqual(fm.find_project_root(target), root.resolve())

    def test_no_marker_uses_file_folder(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw) / "only"
            folder.mkdir()
            target = folder / "x.md"
            target.write_text("x\n", encoding="utf-8")
            self.assertEqual(fm.find_project_root(target), folder.resolve())


class TestConfigDetection(unittest.TestCase):
    def test_project_config_in_file_folder(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".git").mkdir()
            nested = root / "docs"
            nested.mkdir()
            (nested / ".markdownlint.json").write_text("{}\n", encoding="utf-8")
            target = nested / "x.md"
            target.write_text("x\n", encoding="utf-8")
            self.assertEqual(fm.find_config_kind(target, root), "project")

    def test_markdownlint_default_when_none(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".git").mkdir()
            target = root / "x.md"
            target.write_text("x\n", encoding="utf-8")
            self.assertEqual(fm.find_config_kind(target, root), "markdownlint-default")

    def test_config_above_root_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            outer = Path(raw)
            (outer / ".markdownlint.jsonc").write_text("{}\n", encoding="utf-8")
            root = outer / "repo"
            root.mkdir()
            (root / ".git").mkdir()
            target = root / "x.md"
            target.write_text("x\n", encoding="utf-8")
            self.assertEqual(fm.find_config_kind(target, root), "markdownlint-default")


class TestCommandBuilding(unittest.TestCase):
    def test_no_globs_colon_and_config(self) -> None:
        cmd = fm.build_lint_command(
            ["markdownlint-cli2"],
            ["doc.md", "with space.md"],
            "markdownlint-default",
        )
        self.assertEqual(cmd[0], "markdownlint-cli2")
        self.assertIn("--no-globs", cmd)
        self.assertIn(":doc.md", cmd)
        self.assertIn(":with space.md", cmd)
        self.assertNotIn("--config", cmd)

    def test_project_omits_config(self) -> None:
        cmd = fm.build_lint_command(["markdownlint-cli2"], ["a.md"], "project")
        self.assertNotIn("--config", cmd)
        self.assertIn("--no-globs", cmd)
        self.assertIn(":a.md", cmd)

    def test_posix_separators(self) -> None:
        cmd = fm.build_lint_command(["t"], [str(Path("docs") / "nested.md")], "project")
        self.assertIn(":docs/nested.md", cmd)


class TestIssueParsing(unittest.TestCase):
    def test_sample_stderr(self) -> None:
        issues = fm.parse_issues(SAMPLE_STDERR)
        self.assertEqual(len(issues), 3)
        self.assertEqual(issues[0]["file"], "bad.md")
        self.assertEqual(issues[0]["line"], 1)
        self.assertIsNone(issues[0]["column"])
        self.assertTrue(str(issues[0]["rule"]).startswith("MD022"))
        self.assertEqual(issues[2]["column"], 12)
        self.assertTrue(str(issues[2]["rule"]).startswith("MD040"))

    def test_version(self) -> None:
        banner = "markdownlint-cli2 v0.24.2 (markdownlint v0.42.2)\n"
        self.assertEqual(fm.parse_version(banner + "Linting: 1 file\n"), "0.24.2")
        self.assertIsNone(fm.parse_version("no banner"))


class TestEvidenceParsing(unittest.TestCase):
    def test_ignored_checked_and_no_finding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            ignored, reasons = fm.file_evidence(
                ["skip.md"],
                "Finding: :skip.md !skip.md\nLinting: 1 file\n",
                cwd,
            )
            self.assertEqual(ignored, {"skip.md": "ignored"})
            self.assertEqual(reasons, [])

            mixed, _ = fm.file_evidence(
                ["keep.md", "skip.md"],
                "Finding: :keep.md :skip.md !skip.md\n",
                cwd,
            )
            self.assertEqual(mixed["keep.md"], "checked")
            self.assertEqual(mixed["skip.md"], "ignored")

            hash_neg, _ = fm.file_evidence(
                ["skip.md"],
                "Finding: :skip.md #skip.md\n",
                cwd,
            )
            self.assertEqual(hash_neg["skip.md"], "ignored")

            quiet, reasons = fm.file_evidence(["keep.md"], "", cwd)
            self.assertEqual(quiet, {"keep.md": "unverified"})
            self.assertEqual(reasons, ["progress-output-suppressed"])

            failed, reasons = fm.file_evidence(
                ["keep.md"], "Finding: :keep.md\n", cwd, failed=True,
            )
            self.assertEqual(failed, {"keep.md": "unverified"})
            self.assertEqual(reasons, [])


class TestNestedIgnores(unittest.TestCase):
    def test_heuristic_below_cwd_only(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cwd = Path(raw)
            nested = cwd / "docs"
            nested.mkdir()
            (nested / ".markdownlint-cli2.jsonc").write_text(
                '{ "ignores": ["secret.md"] }\n', encoding="utf-8",
            )
            self.assertTrue(fm.has_nested_ignores("docs/a.md", cwd))
            evidence, reasons = fm.file_evidence(
                ["docs/a.md"], "Finding: :docs/a.md\n", cwd,
            )
            self.assertEqual(evidence["docs/a.md"], "unverified")
            self.assertEqual(reasons, ["nested-ignores-not-verifiable"])

            self.assertFalse(fm.has_nested_ignores("top.md", cwd))
            (cwd / ".markdownlint-cli2.jsonc").write_text(
                '{ "ignores": ["x.md"] }\n', encoding="utf-8",
            )
            self.assertFalse(fm.has_nested_ignores("top.md", cwd))
            (nested / ".markdownlint.jsonc").write_text(
                '{ "ignores": ["also.md"] }\n', encoding="utf-8",
            )
            other = cwd / "other"
            other.mkdir()
            (other / ".markdownlint-cli2.jsonc").write_text(
                '{ "config": { "default": true } }\n', encoding="utf-8",
            )
            self.assertFalse(fm.has_nested_ignores("other/a.md", cwd))


class TestExitAggregation(unittest.TestCase):
    def test_priority(self) -> None:
        def run(**kwargs: object) -> dict[str, object]:
            base: dict[str, object] = {
                "exit_code": 0,
                "issues": [],
                "files": ["a.md"],
                "evidence": {"a.md": "checked"},
            }
            base.update(kwargs)
            return base

        self.assertEqual(fm.aggregate_exit([run()]), 0)
        self.assertEqual(fm.aggregate_exit([run(exit_code=1, issues=[{"rule": "MD040"}])]), 1)
        self.assertEqual(
            fm.aggregate_exit([
                run(evidence={"a.md": "ignored"}),
                run(exit_code=1, issues=[{"rule": "MD040"}]),
            ]),
            4,
        )
        self.assertEqual(
            fm.aggregate_exit([
                run(evidence={"a.md": "unverified"}),
                run(exit_code=1, issues=[{"rule": "MD040"}]),
            ]),
            4,
        )
        self.assertEqual(
            fm.aggregate_exit([run(exit_code=2), run(evidence={"a.md": "ignored"})]),
            2,
        )
        self.assertEqual(fm.aggregate_exit([run(failed_to_start=True, exit_code=2)]), 2)
        self.assertTrue(fm.all_files_checked([run()]))
        self.assertFalse(fm.all_files_checked([run(evidence={"a.md": "ignored"})]))


class TestCheckRestore(unittest.TestCase):
    def test_mocked_runner_rewrite_is_restored(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "bad.md"
            original = b"# Bad\ntext\n"
            path.write_bytes(original)

            def runner() -> dict[str, object]:
                path.write_bytes(b"# Bad\n\ntext\n")
                return {"exit_code": 0, "issues": []}

            result, restored = fm.run_with_check_guard([path], runner)
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(restored, [str(path)])
            payload = fm.check_modified_payload(restored)
            self.assertEqual(payload["error"], "check-modified-file")
            self.assertEqual(payload["restored"], [str(path)])

    def test_unchanged_file_not_restored(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "keep.md"
            original = b"# Keep\n\ntext\n"
            path.write_bytes(original)

            def runner() -> dict[str, object]:
                return {"exit_code": 0, "issues": []}

            result, restored = fm.run_with_check_guard([path], runner)
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(restored, [])


class TestFixPassLoop(unittest.TestCase):
    def test_stops_when_unchanged(self) -> None:
        changes = [True, False]
        calls: list[int] = []

        def run_once() -> dict[str, object]:
            calls.append(1)
            return {"exit_code": 1, "issues": []}

        def changed(_run: dict[str, object]) -> bool:
            return changes.pop(0)

        last, passes = fm.iterate_fix_passes(run_once, changed)
        self.assertEqual(passes, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(last["exit_code"], 1)

    def test_stops_at_max_passes(self) -> None:
        calls: list[int] = []

        def run_once() -> dict[str, object]:
            calls.append(1)
            return {"exit_code": 1, "issues": []}

        def changed(_run: dict[str, object]) -> bool:
            return True

        last, passes = fm.iterate_fix_passes(run_once, changed)
        self.assertEqual(passes, 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(last["exit_code"], 1)

    def test_stops_on_exit_2(self) -> None:
        calls: list[int] = []

        def run_once() -> dict[str, object]:
            calls.append(1)
            return {"exit_code": 2, "issues": []}

        def changed(_run: dict[str, object]) -> bool:
            return True

        last, passes = fm.iterate_fix_passes(run_once, changed)
        self.assertEqual(passes, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(last["exit_code"], 2)

        calls.clear()
        codes = [0, 2]

        def run_then_fail() -> dict[str, object]:
            calls.append(1)
            return {"exit_code": codes.pop(0), "issues": []}

        last, passes = fm.iterate_fix_passes(run_then_fail, changed)
        self.assertEqual(passes, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(last["exit_code"], 2)


class TestCliErrors(unittest.TestCase):
    def test_missing_file_exit_64(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            proc = run_script(["check", str(Path(raw) / "nope.md")])
        self.assertEqual(proc.returncode, 64)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"], "missing-file")

    def test_usage_exit_64(self) -> None:
        proc = run_script([])
        self.assertEqual(proc.returncode, 64)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"], "usage")

    def test_tool_missing_exit_3(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".git").mkdir()
            target = root / "a.md"
            target.write_text("# A\n\ntext\n", encoding="utf-8")
            env = os.environ.copy()
            env["PATH"] = "/nonexistent"
            proc = run_script(["check", str(target)], cwd=root, env=env)
        self.assertEqual(proc.returncode, 3)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"], "tool-missing")
        self.assertIn("install", payload)


@unittest.skipUnless(have_linter(), "markdownlint-cli2 not installed")
class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_repo(self.root)
        self.flags = e2e_flags()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _check(self, *files: str) -> subprocess.CompletedProcess[str]:
        return run_script([*self.flags, "check", *files], cwd=self.root)

    def test_check_bad(self) -> None:
        proc = self._check("bad.md")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        rules = {str(item["rule"]).split("/", 1)[0] for item in payload["runs"][0]["issues"]}
        self.assertIn("MD022", rules)
        self.assertIn("MD032", rules)
        self.assertIn("MD040", rules)
        self.assertEqual(payload["runs"][0]["config"], "markdownlint-default")

    def test_fix_bad_leaves_md040(self) -> None:
        proc = run_script([*self.flags, "fix", "bad.md"], cwd=self.root)
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        rules = {str(item["rule"]).split("/", 1)[0] for item in payload["runs"][0]["issues"]}
        self.assertEqual(rules, {"MD040"})
        self.assertNotIn("MD022", rules)
        text = (self.root / "bad.md").read_text(encoding="utf-8")
        self.assertIn("\n\n", text)

    def test_check_long_line_md013(self) -> None:
        proc = self._check("longline.md")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        rules = {
            str(item["rule"]).split("/", 1)[0]
            for item in payload["runs"][0]["issues"]
        }
        self.assertEqual(rules, {"MD013"})
        self.assertEqual(payload["runs"][0]["config"], "markdownlint-default")

    def test_check_good_and_space_name(self) -> None:
        proc = self._check("good.md", "with space.md")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["exit_code"], 0)
        self.assertTrue(payload["all_checked"])
        self.assertFalse(payload["runs"][0]["issues"])
        evidence = payload["runs"][0]["evidence"]
        self.assertEqual(evidence["good.md"], "checked")
        self.assertEqual(evidence["with space.md"], "checked")

    def test_stdin_inserts_blank_line(self) -> None:
        proc = run_script(
            [*self.flags, "stdin", "--path-hint", "good.md"],
            cwd=self.root,
            stdin="# T\n- a\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "# T\n\n- a\n")
        json.loads(proc.stderr)

    def test_projcfg_uses_project(self) -> None:
        proc = self._check(str(self.root / "projcfg" / "doc.md"))
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["runs"][0]["config"], "project")

    def test_fix_overlap_needs_two_passes(self) -> None:
        proc = run_script([*self.flags, "fix", "overlap.md"], cwd=self.root)
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        rules = {str(item["rule"]).split("/", 1)[0] for item in payload["runs"][0]["issues"]}
        self.assertEqual(rules, {"MD040"})
        self.assertGreaterEqual(payload["runs"][0]["fix_passes"], 2)
        text = (self.root / "overlap.md").read_text(encoding="utf-8")
        self.assertIn("## Steps\n\n* one", text)

    def test_stdin_overlap_inserts_blank_line(self) -> None:
        proc = run_script(
            [*self.flags, "stdin", "--path-hint", "good.md"],
            cwd=self.root,
            stdin="# Demo\nSome text.\n## Steps\n* one\n* two\n",
        )
        self.assertIn("## Steps\n\n* one", proc.stdout)

    def test_check_ignored_file_exit_4(self) -> None:
        proc = self._check("ignores/skip.md")
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["all_checked"])
        self.assertEqual(payload["runs"][0]["evidence"]["skip.md"], "ignored")

    def test_check_partial_ignore_exit_4(self) -> None:
        proc = self._check("ignores/keep.md", "ignores/skip.md")
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["all_checked"])
        evidence = payload["runs"][0]["evidence"]
        self.assertEqual(evidence["keep.md"], "checked")
        self.assertEqual(evidence["skip.md"], "ignored")

    def test_check_keep_does_not_apply_globs(self) -> None:
        proc = self._check("ignores/keep.md")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["all_checked"])
        self.assertEqual(payload["runs"][0]["evidence"]["keep.md"], "checked")
        issue_files = [str(item["file"]) for item in payload["runs"][0]["issues"]]
        self.assertTrue(all("other.md" not in name for name in issue_files))

    def test_check_quiet_is_unverified(self) -> None:
        proc = self._check("quiet/keep.md")
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["all_checked"])
        self.assertEqual(payload["runs"][0]["evidence"]["keep.md"], "unverified")
        reasons = list(payload.get("unverified_reason") or [])
        reasons.extend(payload["runs"][0].get("unverified_reason") or [])
        self.assertIn("progress-output-suppressed", reasons)

    def test_check_fixcfg_restores_file(self) -> None:
        target = self.root / "fixcfg" / "bad.md"
        before = target.read_bytes()
        proc = self._check(str(target))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"], "check-modified-file")
        self.assertEqual(target.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
