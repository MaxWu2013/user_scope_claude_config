"""Temp-vault tests for impl_file.py --ref and default title."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "impl_file.py"
FEATURE = "feat-ref"
PLAN_STEM = "sample-plan"
DEVNULL = getattr(os, "devnull", "/dev/null")


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = DEVNULL
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
    env["GIT_COMMITTER_NAME"] = "test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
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


def run_git(repo: Path, args: list[str], env: dict[str, str]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {args} -> {proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return (proc.stdout or "").rstrip("\n")


def commit(repo: Path, env: dict[str, str], message: str) -> None:
    run_git(repo, ["add", "-A"], env)
    run_git(
        repo,
        [
            "-c", "user.name=test",
            "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-m", message,
        ],
        env,
    )


def write_plan(vault: Path, body: str) -> Path:
    folder = vault / "SharedPlan" / "DevelopmentPlan" / FEATURE
    folder.mkdir(parents=True, exist_ok=True)
    (vault / "SharedPlan" / "ImplementPlan" / FEATURE).mkdir(parents=True, exist_ok=True)
    path = folder / f"{PLAN_STEM}.md"
    path.write_text(body, encoding="utf-8")
    return path


class ImplFileRefTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.vault = self.tmpdir / "vault"
        self.repo = self.tmpdir / "repo"
        self.vault.mkdir()
        self.repo.mkdir()
        self.env = git_env()
        run_git(self.repo, ["init"], self.env)
        run_git(self.repo, ["symbolic-ref", "HEAD", "refs/heads/main"], self.env)
        run_git(self.repo, ["config", "user.name", "test"], self.env)
        run_git(self.repo, ["config", "user.email", "test@example.invalid"], self.env)
        (self.repo / "README").write_text("main\n", encoding="utf-8")
        commit(self.repo, self.env, "on main")
        run_git(self.repo, ["checkout", "-b", "feat-pr"], self.env)
        (self.repo / "README").write_text("pr\n", encoding="utf-8")
        commit(self.repo, self.env, "on feat-pr")
        self.pr_sha = run_git(self.repo, ["rev-parse", "--short", "feat-pr"], self.env)
        run_git(self.repo, ["checkout", "main"], self.env)
        self.head_branch = run_git(self.repo, ["rev-parse", "--abbrev-ref", "HEAD"], self.env)
        self.head_sha = run_git(self.repo, ["rev-parse", "--short", "HEAD"], self.env)
        self.assertNotEqual(self.pr_sha, self.head_sha)
        write_plan(
            self.vault,
            "---\ntype: development-plan\nfeature: %s\n---\n\n"
            "# A normal plan\n\nBody.\n" % FEATURE,
        )

    def run_script(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = self.env.copy()
        env["OBSIDIAN_VAULT"] = str(self.vault)
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def load(self, proc: subprocess.CompletedProcess[str]) -> dict:
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertIsInstance(data, dict)
        return data

    def impl_rel(self) -> str:
        return f"SharedPlan/ImplementPlan/{FEATURE}/{PLAN_STEM}.impl.md"

    def init_args(self, extra: list[str] | None = None) -> list[str]:
        args = [
            "init",
            f"SharedPlan/DevelopmentPlan/{FEATURE}/{PLAN_STEM}.md",
            "--repo",
            str(self.repo),
            "--base",
            "main",
        ]
        if extra:
            args.extend(extra)
        return args

    def test_init_with_ref_handover_uses_ref_not_checkout(self) -> None:
        self.load(self.run_script(self.init_args(["--ref", "feat-pr"])))
        shown = self.load(self.run_script(["show", self.impl_rel()]))
        self.assertEqual(shown["frontmatter"].get("ref"), "feat-pr")
        check = self.load(self.run_script(["check", self.impl_rel()]))
        self.assertEqual(check, {"ok": True})
        values = self.load(self.run_script(["handover", self.impl_rel()]))
        self.assertEqual(values["Branch @ last commit"], f"feat-pr @ {self.pr_sha}")
        self.assertNotEqual(
            values["Branch @ last commit"],
            f"{self.head_branch} @ {self.head_sha}",
        )
        self.assertEqual(values["Uncommitted work"], "none")

    def test_init_without_ref_uses_current_branch(self) -> None:
        self.load(self.run_script(self.init_args()))
        shown = self.load(self.run_script(["show", self.impl_rel()]))
        self.assertNotIn("ref", shown["frontmatter"])
        values = self.load(self.run_script(["handover", self.impl_rel()]))
        self.assertEqual(
            values["Branch @ last commit"],
            f"{self.head_branch} @ {self.head_sha}",
        )
        self.assertEqual(values["Uncommitted work"], "none")

    def test_handover_ref_updates_row(self) -> None:
        self.load(self.run_script(self.init_args()))
        values = self.load(self.run_script(["handover", self.impl_rel(), "--ref", "feat-pr"]))
        self.assertEqual(values["Branch @ last commit"], f"feat-pr @ {self.pr_sha}")
        shown = self.load(self.run_script(["show", self.impl_rel()]))
        self.assertEqual(shown["frontmatter"].get("ref"), "feat-pr")
        self.assertEqual(
            shown["handover"]["Branch @ last commit"],
            f"feat-pr @ {self.pr_sha}",
        )

    def test_default_title_from_task_submission_plan(self) -> None:
        write_plan(
            self.vault,
            "---\ntype: development-plan\nfeature: %s\n---\n\n"
            "# Task Submission\n\n"
            "<!-- skip this comment -->\n\n"
            "H5 PR #1969 review — valentine-avatar-show Dec theme reskin\n\n"
            "## Priority\n\nP2\n" % FEATURE,
        )
        self.load(self.run_script(self.init_args()))
        text = (self.vault / self.impl_rel()).read_text(encoding="utf-8")
        self.assertIn(
            "# H5 PR #1969 review — valentine-avatar-show Dec theme reskin — implementation",
            text,
        )
        self.assertNotIn("# Task Submission — implementation", text)

    def test_unresolved_ref_shows_question_mark(self) -> None:
        self.load(self.run_script(self.init_args(["--ref", "origin/does-not-exist"])))
        values = self.load(self.run_script(["handover", self.impl_rel()]))
        self.assertEqual(values["Branch @ last commit"], "origin/does-not-exist @ ?")

    def test_default_title_from_plain_h1(self) -> None:
        self.load(self.run_script(self.init_args()))
        text = (self.vault / self.impl_rel()).read_text(encoding="utf-8")
        self.assertIn("# A normal plan — implementation", text)

    def test_ref_starting_with_dash_is_rejected(self) -> None:
        for extra in (["--ref", "-x"], ["--ref=-x"]):
            with self.subTest(extra=extra):
                proc = self.run_script(self.init_args(extra))
                self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
                data = json.loads(proc.stdout)
                self.assertIn("error", data)
        self.load(self.run_script(self.init_args()))
        proc = self.run_script(["handover", self.impl_rel(), "--ref=-x"])
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertIn("error", data)
        self.assertIn("--ref must not start with '-'", data["error"])


if __name__ == "__main__":
    unittest.main()
