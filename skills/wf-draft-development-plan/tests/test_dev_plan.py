"""Temp-vault tests for dev_plan.py --values stdin. Never touches the live vault."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "dev_plan.py"
LIVE_VAULT = Path.home() / "workplace" / "project" / "Obsidian_doc"

TEMPLATE = """\
---
type: template
template_for: test-kind
---

# {{TITLE}}

Hello {{NAME}}.

## Optional extra

Drop this {{EXTRA}}.

## Keep

Kept {{KEEP}}.

## Filled-in examples

This example is stripped.
"""

VALUES = {
    "TITLE": "Plan Title",
    "NAME": "Ada",
    "EXTRA": "gone",
    "KEEP": "yes",
}


def assert_vault_allowed(vault: Path) -> None:
    vault_real = vault.resolve()
    live_real = LIVE_VAULT.resolve()
    if vault_real == live_real or live_real in vault_real.parents:
        raise AssertionError(f"refusing live vault: {vault_real}")


def plan_files(vault: Path) -> set[Path]:
    root = vault / "SharedPlan" / "DevelopmentPlan"
    if not root.is_dir():
        return set()
    return {p for p in root.rglob("*") if p.is_file()}


class DevPlanStdinValuesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.vault = self.tmpdir / "vault"
        assert_vault_allowed(self.vault)
        shared = self.vault / "SharedPlan"
        shared.mkdir(parents=True)
        (shared / "DevelopmentPlan").mkdir()
        (shared / "Template - Test Kind.md").write_text(TEMPLATE, encoding="utf-8")
        self.values_path = self.tmpdir / "values.json"
        self.values_json = json.dumps(VALUES, ensure_ascii=False)
        self.values_path.write_text(self.values_json, encoding="utf-8")

    def run_script(
        self,
        args: list[str],
        *,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert_vault_allowed(self.vault)
        env = os.environ.copy()
        env["OBSIDIAN_VAULT"] = str(self.vault)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
        )

    def render_args(self, extra: list[str]) -> list[str]:
        return [
            "render",
            "--template",
            "Test Kind",
            "--feature",
            "feat",
            "--plan",
            "the-plan",
            *extra,
        ]

    def test_stdin_matches_file_dry_run_and_real_render(self) -> None:
        extra = ["--drop-section", "Optional extra"]
        file_dry = self.run_script(
            self.render_args(["--values", str(self.values_path), *extra, "--dry-run"])
        )
        stdin_dry = self.run_script(
            self.render_args(["--values", "-", *extra, "--dry-run"]),
            stdin=self.values_json,
        )
        self.assertEqual(file_dry.returncode, 0, file_dry.stderr)
        self.assertEqual(stdin_dry.returncode, 0, stdin_dry.stderr)
        self.assertEqual(stdin_dry.stdout.encode("utf-8"), file_dry.stdout.encode("utf-8"))
        self.assertFalse(plan_files(self.vault))

        stdin_real = self.run_script(
            self.render_args(["--values", "-", *extra]),
            stdin=self.values_json,
        )
        self.assertEqual(stdin_real.returncode, 0, stdin_real.stderr)
        written = plan_files(self.vault)
        self.assertEqual(len(written), 1)
        stdin_bytes = next(iter(written)).read_bytes()

        file_real = self.run_script(
            self.render_args(["--values", str(self.values_path), *extra, "--force"])
        )
        self.assertEqual(file_real.returncode, 0, file_real.stderr)
        self.assertEqual(next(iter(plan_files(self.vault))).read_bytes(), stdin_bytes)
        self.assertEqual(file_real.stdout.encode("utf-8"), stdin_real.stdout.encode("utf-8"))

        dry_payload = json.loads(stdin_dry.stdout)
        self.assertFalse(dry_payload["written"])
        self.assertEqual(dry_payload["unfilled"], [])
        self.assertEqual(dry_payload["dropped_sections"], ["Optional extra"])
        real_payload = json.loads(stdin_real.stdout)
        self.assertTrue(real_payload["written"])
        self.assertNotIn("Drop this", stdin_bytes.decode("utf-8"))
        self.assertIn("Hello Ada.", stdin_bytes.decode("utf-8"))

    def test_empty_invalid_and_array_stdin_error_and_write_nothing(self) -> None:
        cases = [
            ("", "empty"),
            ("{not json", None),
            ("[1, 2]", "object"),
        ]
        for payload, needle in cases:
            with self.subTest(payload=payload):
                before = plan_files(self.vault)
                proc = self.run_script(
                    self.render_args(["--values", "-"]),
                    stdin=payload,
                )
                self.assertNotEqual(proc.returncode, 0)
                data = json.loads(proc.stdout)
                self.assertIn("error", data)
                self.assertTrue(
                    str(data["error"]).startswith("values from stdin:"),
                    data["error"],
                )
                if needle:
                    self.assertIn(needle, str(data["error"]))
                self.assertEqual(plan_files(self.vault), before)

    def test_dry_run_stdin_reports_unfilled(self) -> None:
        partial = json.dumps({"TITLE": "Only title", "KEEP": "yes"})
        proc = self.run_script(
            self.render_args(["--values", "-", "--dry-run"]),
            stdin=partial,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertFalse(data["written"])
        self.assertIn("NAME", data["unfilled"])
        self.assertIn("EXTRA", data["unfilled"])
        self.assertNotIn("TITLE", data["unfilled"])
        self.assertFalse(plan_files(self.vault))

    def test_default_plan_name_has_no_date_prefix(self) -> None:
        proc = self.run_script(
            [
                "render",
                "--template",
                "Test Kind",
                "--feature",
                "feat",
                "--values",
                "-",
            ],
            stdin=self.values_json,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["written"])
        name = Path(data["path"]).name
        self.assertEqual(name, "test-kind.md")
        self.assertIsNone(re.match(r"^\d{4}-\d{2}-\d{2}-", name))
        self.assertNotIn("note", data)
        written = plan_files(self.vault)
        self.assertEqual(len(written), 1)
        text = next(iter(written)).read_text(encoding="utf-8")
        self.assertRegex(text, re.compile(r"^created: \d{4}-\d{2}-\d{2}$", re.M))

    def test_supplied_date_prefix_is_stripped_and_noted(self) -> None:
        proc = self.run_script(
            [
                "render",
                "--template",
                "Test Kind",
                "--feature",
                "feat",
                "--plan",
                "2026-12-09-avoid-collection-equality-checks",
                "--values",
                "-",
            ],
            stdin=self.values_json,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["written"])
        self.assertEqual(
            Path(data["path"]).name, "avoid-collection-equality-checks.md"
        )
        self.assertIn("note", data)
        self.assertIn("stripped", str(data["note"]).lower())
        text = next(iter(plan_files(self.vault))).read_text(encoding="utf-8")
        self.assertRegex(text, re.compile(r"^created: \d{4}-\d{2}-\d{2}$", re.M))
        self.assertNotRegex(
            Path(data["path"]).name, r"^\d{4}-\d{2}-\d{2}-"
        )

    def test_existing_target_refuses_without_force_and_hints_distinct_name(self) -> None:
        first = self.run_script(
            self.render_args(["--values", "-"]),
            stdin=self.values_json,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        before = plan_files(self.vault)
        self.assertEqual(len(before), 1)
        second = self.run_script(
            self.render_args(["--values", "-"]),
            stdin=self.values_json,
        )
        self.assertNotEqual(second.returncode, 0)
        data = json.loads(second.stdout)
        self.assertIn("error", data)
        err = str(data["error"])
        self.assertIn("target exists", err)
        self.assertIn("distinct", err.lower())
        self.assertEqual(plan_files(self.vault), before)


if __name__ == "__main__":
    unittest.main()
