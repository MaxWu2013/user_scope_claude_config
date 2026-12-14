#!/usr/bin/env python3
"""Tests for scripts/meeting_config.py. No network. Copies/fixtures only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPT = SKILL / "scripts" / "meeting_config.py"
FIXTURES = SKILL / "tests" / "fixtures"
VAULT_CFG = (
    Path.home()
    / "workplace"
    / "project"
    / "Obsidian_doc"
    / "SharedPlan"
    / "MeetingConfiguration"
)
TEMPLATE_SRC = VAULT_CFG / "Template --- Sprint Grooming Meeting.md"
EXAMPLE_SRC = VAULT_CFG / "Example - Sprint Grooming Meeting.md"


def run_mc(args: list[str], *, env: dict[str, str] | None = None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-I", str(SCRIPT), *args]
    return subprocess.run(
        cmd,
        input=stdin,
        text=True,
        capture_output=True,
        env=env or os.environ.copy(),
        check=False,
    )


def git_init(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
    (path / "README").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


def write_example(path: Path, *, host_ws: str, app_ws: str, server_ws: str, h5_ws: str, save: str = "no") -> None:
    path.write_text(
        f"""
## 1. Topic

- **Feature:** Room levels
    
- **Objective:** Groom the sprint
    
- **Sprint:** (Optional)
    
- **Date:** (Optional)
    
- **PRD Reference:** (Optional)
    
- **Save Minutes to Vault:** {save}
    

## 2. Attendance

### Host — PRD Peer

- **Workspace:** `{host_ws}`
    
- **Branch:** `main`
    
- **Responsibility:** (Optional)
    

### Attendee 1 — APP Peer

- **Workspace:** `{app_ws}`
    
- **Branch:** `main`
    
- **Responsibility:** (Optional)
    

### Attendee 2 — Server Peer

- **Workspace:** `{server_ws}`
    
- **Branches:** `[main, branch1, branch2]`
    
- **Responsibility:** (Optional)
    

### Attendee 3 — H5 Peer

- **Workspace:** `{h5_ws}`
    
- **Branches:** `[main]`
    
- **Responsibility:** (Optional)
    

## 3. Agenda (Optional)

## 4. Discussion (Optional)

## 5. Decisions (Optional)

## 6. Action Items (Optional)

## 7. Conclusion (Optional)

## 8. Meeting Rules

- Each peer must analyse its assigned workspace and branch.
    
- No source code modification during the meeting.
""",
        encoding="utf-8",
    )


class MeetingConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mc-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        git_init(self.tmp / "app")
        git_init(self.tmp / "h5")
        git_init(self.tmp / "server" / "pt-room")
        git_init(self.tmp / "server" / "pt-union")
        (self.tmp / "docs").mkdir()
        (self.tmp / "docs" / "note.md").write_text("x\n", encoding="utf-8")

    def test_template_unfilled_placeholder(self) -> None:
        dest = self.tmp / "template.md"
        if TEMPLATE_SRC.is_file():
            shutil.copy(TEMPLATE_SRC, dest)
        else:
            dest.write_text(
                "- **Feature:** {{feature_name}}\n\n### Host — {{host_name}}\n\n"
                "- **Workspace:** {{host_workspace}}\n",
                encoding="utf-8",
            )
        r = run_mc(["parse", str(dest)])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("unfilled placeholder", r.stderr)
        self.assertIn("{{", r.stderr)

    def test_example_copy(self) -> None:
        dest = self.tmp / "example.md"
        if EXAMPLE_SRC.is_file():
            shutil.copy(EXAMPLE_SRC, dest)
            text = dest.read_text(encoding="utf-8")
            text = text.replace("~/workplace/OlaChat/PRD/pt-prd", str(self.tmp / "docs"))
            text = text.replace("~/workplace/OlaChat/pazzy-app", str(self.tmp / "app"))
            text = text.replace(
                "~/workplace/OlaChat/Partying_server_repos", str(self.tmp / "server")
            )
            text = text.replace("~/workplace/OlaChat/H5_repo", str(self.tmp / "h5"))
            dest.write_text(text, encoding="utf-8")
        else:
            write_example(
                dest,
                host_ws=str(self.tmp / "docs"),
                app_ws=str(self.tmp / "app"),
                server_ws=str(self.tmp / "server"),
                h5_ws=str(self.tmp / "h5"),
            )
        r = run_mc(["parse", str(dest)])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        people = [data["host"], *data["attendees"]]
        self.assertEqual(len(people), 4)
        self.assertFalse(data["save_to_vault"])
        server = next(p for p in people if "server" in p["role"] or p["name"].lower().startswith("server"))
        self.assertEqual(server["branches"], ["main", "branch1", "branch2"])
        host = data["host"]
        self.assertEqual(host["branches"], ["main"])
        roles = [p["role"] for p in people]
        self.assertEqual(len(roles), len(set(roles)))
        self.assertEqual(host["kind"], "docs")
        self.assertEqual(server["kind"], "group")
        app = next(p for p in people if "app" in p["role"])
        self.assertEqual(app["kind"], "single")
        self.assertIn("workspace and branch", data["rules"])

    def test_toggle_yes_fixture(self) -> None:
        dest = self.tmp / "toggle-yes.md"
        write_example(
            dest,
            host_ws=str(self.tmp / "docs"),
            app_ws=str(self.tmp / "app"),
            server_ws=str(self.tmp / "server"),
            h5_ws=str(self.tmp / "h5"),
            save="yes",
        )
        r = run_mc(["parse", str(dest)])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["save_to_vault"])

    def test_missing_workspace(self) -> None:
        dest = self.tmp / "missing.md"
        write_example(
            dest,
            host_ws="/no/such/workspace/or-host-chat-room",
            app_ws=str(self.tmp / "app"),
            server_ws=str(self.tmp / "server"),
            h5_ws=str(self.tmp / "h5"),
        )
        r = run_mc(["parse", str(dest)])
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("does not exist", r.stderr)

    def test_record_temp_vault(self) -> None:
        dest = self.tmp / "filled.md"
        write_example(
            dest,
            host_ws=str(self.tmp / "docs"),
            app_ws=str(self.tmp / "app"),
            server_ws=str(self.tmp / "server"),
            h5_ws=str(self.tmp / "h5"),
            save="yes",
        )
        vault = self.tmp / "vault"
        (vault / "SharedPlan" / "MeetingRecord").mkdir(parents=True)
        env = os.environ.copy()
        env["OBSIDIAN_VAULT"] = str(vault)
        minutes = json.dumps(
            {
                "agenda": "Go through the PRD",
                "discussion": "Server needs two extra fields",
                "decisions": "Ship behind a flag",
                "action_items": ["APP: add banner", "Server: add API"],
                "conclusion": "Ready to implement",
            }
        )
        r = run_mc(
            ["record", "--config", str(dest), "--room", "grooming-12141530", "--minutes", "-"],
            env=env,
            stdin=minutes,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        rel = r.stdout.strip().splitlines()[0]
        self.assertTrue(rel.startswith("SharedPlan/MeetingRecord/"))
        written = vault / rel
        self.assertTrue(written.is_file(), rel)
        body = written.read_text(encoding="utf-8")
        self.assertIn("Go through the PRD", body)
        self.assertIn("Ship behind a flag", body)
        self.assertIn("Ready to implement", body)
        r2 = run_mc(
            ["record", "--config", str(dest), "--room", "grooming-12141530", "--minutes", "-"],
            env=env,
            stdin=minutes,
        )
        self.assertEqual(r2.returncode, 2)
        self.assertIn("exists", r2.stderr)

    def test_role_dedupe(self) -> None:
        dest = self.tmp / "dup.md"
        dest.write_text(
            f"""## 1. Topic
- **Feature:** Dup
- **Objective:** x
- **Save Minutes to Vault:** no

## 2. Attendance

### Host — Server

- **Workspace:** `{self.tmp / "docs"}`
- **Branches:** []

### Attendee 1 — Server

- **Workspace:** `{self.tmp / "app"}`
- **Branch:** main

## 8. Meeting Rules

- be kind
""",
            encoding="utf-8",
        )
        r = run_mc(["parse", str(dest)])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        roles = [data["host"]["role"], data["attendees"][0]["role"]]
        self.assertEqual(len(set(roles)), 2)
        self.assertTrue(any(r.endswith("-2") or r.endswith("2") for r in roles) or roles[0] != roles[1])

    def test_parse_out_writes_file_and_prints_wrote(self) -> None:
        dest = self.tmp / "filled.md"
        write_example(
            dest,
            host_ws=str(self.tmp / "docs"),
            app_ws=str(self.tmp / "app"),
            server_ws=str(self.tmp / "server"),
            h5_ws=str(self.tmp / "h5"),
        )
        out = self.tmp / "nested" / "room.config.json"
        r = run_mc(["parse", str(dest), "--out", str(out)])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(r.stdout.strip(), f"wrote {out}")
        self.assertNotIn("{", r.stdout)
        self.assertTrue(out.is_file(), out)
        self.assertFalse(out.with_name(out.name + ".tmp").exists())
        data = json.loads(out.read_text(encoding="utf-8"))
        r2 = run_mc(["parse", str(dest)])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(data, json.loads(r2.stdout))

    def test_adhoc_json_shape_default_rules_and_branches(self) -> None:
        r = run_mc(
            [
                "adhoc",
                "--topic",
                "Groom the sprint",
                "--host",
                f"PRD Peer={self.tmp / 'docs'}",
                "--attendee",
                f"APP Peer={self.tmp / 'app'}@main",
                "--attendee",
                f"Server Peer={self.tmp / 'server'}@main,branch1,branch2",
            ]
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        for key in (
            "feature",
            "objective",
            "sprint",
            "date",
            "prd_reference",
            "save_to_vault",
            "host",
            "attendees",
            "rules",
            "source",
        ):
            self.assertIn(key, data)
        for key in ("name", "role", "workspace", "branches", "responsibility", "kind"):
            self.assertIn(key, data["host"])
        self.assertFalse(data["save_to_vault"])
        self.assertIsNone(data["source"])
        self.assertEqual(data["feature"], "Groom the sprint")
        self.assertEqual(data["objective"], "Groom the sprint")
        self.assertEqual(data["host"]["kind"], "docs")
        self.assertEqual(data["host"]["branches"], [])
        self.assertEqual(data["host"]["name"], "PRD Peer")
        self.assertEqual(len(data["attendees"]), 2)
        self.assertEqual(data["attendees"][0]["kind"], "single")
        self.assertEqual(data["attendees"][0]["branches"], ["main"])
        self.assertEqual(data["attendees"][1]["kind"], "group")
        self.assertEqual(data["attendees"][1]["branches"], ["main", "branch1", "branch2"])
        for needle in (
            "analyse its assigned workspace and branch",
            "verify its actual Git branch",
            "verified facts rather than assumptions",
            "raise questions",
            "No source code modification",
            "coordinating the meeting and summarising the outcomes",
        ):
            self.assertIn(needle, data["rules"])

    def test_adhoc_git_defaults_to_main(self) -> None:
        r = run_mc(
            [
                "adhoc",
                "--topic",
                "t",
                "--host",
                f"Dev={self.tmp / 'app'}",
            ]
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["host"]["kind"], "single")
        self.assertEqual(data["host"]["branches"], ["main"])

    def test_adhoc_missing_workspace(self) -> None:
        r = run_mc(
            [
                "adhoc",
                "--topic",
                "t",
                "--host",
                "Dev=/no/such/workspace/or-host-chat-room",
            ]
        )
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("does not exist", r.stderr)

    def test_adhoc_out_writes_file(self) -> None:
        out = self.tmp / "nested" / "adhoc.config.json"
        r = run_mc(
            [
                "adhoc",
                "--topic",
                "t",
                "--host",
                f"Dev={self.tmp / 'app'}",
                "--out",
                str(out),
            ]
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(r.stdout.strip(), f"wrote {out}")
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertFalse(data["save_to_vault"])
        self.assertIsNone(data["source"])

    def test_record_appends_transcript(self) -> None:
        dest = self.tmp / "filled.md"
        write_example(
            dest,
            host_ws=str(self.tmp / "docs"),
            app_ws=str(self.tmp / "app"),
            server_ws=str(self.tmp / "server"),
            h5_ws=str(self.tmp / "h5"),
            save="yes",
        )
        vault = self.tmp / "vault"
        (vault / "SharedPlan" / "MeetingRecord").mkdir(parents=True)
        env = os.environ.copy()
        env["OBSIDIAN_VAULT"] = str(vault)
        transcript = self.tmp / "transcript-20261214-182536.log"
        transcript.write_text("chat log\n", encoding="utf-8")
        minutes = json.dumps({"agenda": "Go", "conclusion": "Done"})
        r = run_mc(
            [
                "record",
                "--config",
                str(dest),
                "--room",
                "grooming-12141530",
                "--minutes",
                "-",
                "--transcript",
                str(transcript),
            ],
            env=env,
            stdin=minutes,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        rel = r.stdout.strip().splitlines()[0]
        body = (vault / rel).read_text(encoding="utf-8")
        self.assertIn("## Transcript", body)
        self.assertIn(str(transcript), body)

    def _vault_for_record(self) -> tuple[Path, Path, dict[str, str]]:
        dest = self.tmp / "filled.md"
        write_example(
            dest,
            host_ws=str(self.tmp / "docs"),
            app_ws=str(self.tmp / "app"),
            server_ws=str(self.tmp / "server"),
            h5_ws=str(self.tmp / "h5"),
            save="yes",
        )
        vault = self.tmp / "vault"
        (vault / "SharedPlan" / "MeetingRecord").mkdir(parents=True)
        env = os.environ.copy()
        env["OBSIDIAN_VAULT"] = str(vault)
        return dest, vault, env

    def test_record_from_transcript_multiline(self) -> None:
        dest, vault, env = self._vault_for_record()
        src = FIXTURES / "transcript-adhoc-multiline.log"
        transcript = self.tmp / src.name
        shutil.copy(src, transcript)
        r = run_mc(
            [
                "record",
                "--config",
                str(dest),
                "--room",
                "adhoc-12141849",
                "--from-transcript",
                str(transcript),
            ],
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        rel = r.stdout.strip().splitlines()[0]
        body = (vault / rel).read_text(encoding="utf-8")
        self.assertIn("每个 peer 报告", body)
        self.assertIn("PORT=8081", body)
        self.assertIn("互不冲突", body)
        self.assertIn("待 moderator 宣布房间关闭", body)
        self.assertIn("PORT 分别为 8081、8082、9090", body)
        self.assertIn("## Transcript", body)
        self.assertIn(str(transcript), body)

    def test_record_from_transcript_pipe(self) -> None:
        dest, vault, env = self._vault_for_record()
        src = FIXTURES / "transcript-smoke-pipe.log"
        transcript = self.tmp / src.name
        shutil.copy(src, transcript)
        r = run_mc(
            [
                "record",
                "--config",
                str(dest),
                "--room",
                "smoke-12141829",
                "--from-transcript",
                str(transcript),
            ],
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        rel = r.stdout.strip().splitlines()[0]
        body = (vault / rel).read_text(encoding="utf-8")
        self.assertIn("each peer reports PORT", body)
        self.assertIn("alpha/main @ce787da PORT=8081", body)
        self.assertIn("none required; objective met", body)
        self.assertIn("Action Items", body)
        self.assertIn("smoke test passed", body)
        self.assertIn("## Transcript", body)
        self.assertIn(str(transcript), body)

    def test_record_from_transcript_no_summary_exits_3(self) -> None:
        dest, vault, env = self._vault_for_record()
        src = FIXTURES / "transcript-no-summary.log"
        transcript = self.tmp / src.name
        shutil.copy(src, transcript)
        r = run_mc(
            [
                "record",
                "--config",
                str(dest),
                "--room",
                "nosum-12140000",
                "--from-transcript",
                str(transcript),
            ],
            env=env,
        )
        self.assertEqual(r.returncode, 3, r.stderr + r.stdout)
        self.assertIn("no SUMMARY", r.stderr)
        records = list((vault / "SharedPlan" / "MeetingRecord").rglob("*.md"))
        self.assertEqual(records, [])

    def test_render_set(self) -> None:
        vault = self.tmp / "vault"
        folder = vault / "SharedPlan" / "MeetingConfiguration"
        folder.mkdir(parents=True)
        (folder / "Template --- Sprint Grooming Meeting.md").write_text(
            "- **Feature:** {{feature_name}}\n- **Objective:** {{meeting_objective}}\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["OBSIDIAN_VAULT"] = str(vault)
        values_file = self.tmp / "values.json"
        values_file.write_text(
            json.dumps({"feature_name": "from-file", "meeting_objective": "from-file"}),
            encoding="utf-8",
        )
        r = run_mc(
            [
                "render",
                "--template",
                "Sprint Grooming Meeting",
                "--name",
                "From Set",
                "--values",
                str(values_file),
                "--set",
                "feature_name=Room levels",
                "--set",
                "meeting_objective=Groom it",
            ],
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        body = Path(data["path"]).read_text(encoding="utf-8")
        self.assertIn("Room levels", body)
        self.assertIn("Groom it", body)
        self.assertNotIn("{{feature_name}}", body)
        self.assertNotIn("from-file", body)

    def test_out_creates_missing_parent_dir(self) -> None:
        dest = self.tmp / "filled.md"
        write_example(
            dest,
            host_ws=str(self.tmp / "docs"),
            app_ws=str(self.tmp / "app"),
            server_ws=str(self.tmp / "server"),
            h5_ws=str(self.tmp / "h5"),
        )
        parent = self.tmp / "missing" / "nested" / "dir"
        self.assertFalse(parent.exists())
        out = parent / "room.config.json"
        r = run_mc(["parse", str(dest), "--out", str(out)])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(out.is_file(), out)
        self.assertEqual(r.stdout.strip(), f"wrote {out}")


if __name__ == "__main__":
    unittest.main()
