#!/usr/bin/env python3
"""Tests for scripts/meeting_config.py. No network. Copies/fixtures only."""

from __future__ import annotations

import importlib.util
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


def load_meeting_config():
    spec = importlib.util.spec_from_file_location(
        "meeting_config_under_test", SCRIPT
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


MC = load_meeting_config()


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
        self.assertEqual(
            rel,
            "SharedPlan/MeetingRecord/room-levels/discussion-grooming-12141530.md",
        )
        written = vault / rel
        self.assertTrue(written.is_file(), rel)
        body = written.read_text(encoding="utf-8")
        self.assertTrue(body.startswith("---\n"))
        self.assertIn("type: meeting-record", body)
        self.assertIn("feature: room-levels", body)
        self.assertIn("meeting: discussion", body)
        self.assertIn("room: grooming-12141530", body)
        self.assertIn("tags: [meeting-record, discussion]", body)
        self.assertIn(f'config: "{dest}"', body)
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

    def test_adhoc_feature_is_stored(self) -> None:
        r = run_mc(
            [
                "adhoc",
                "--topic",
                "Review pazzy-app PR #1176: a very long topic about proxy pinning",
                "--feature",
                "dev-cn-cf-route",
                "--host",
                f"Dev={self.tmp / 'app'}",
            ]
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertEqual(data["feature"], "dev-cn-cf-route")
        self.assertEqual(
            data["objective"],
            "Review pazzy-app PR #1176: a very long topic about proxy pinning",
        )
        self.assertIsNone(data["source"])
        self.assertFalse(data["save_to_vault"])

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
                "--feature",
                "Room levels",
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
        self.assertEqual(
            data["vault_relative_path"],
            "SharedPlan/MeetingConfiguration/room-levels/sprint-grooming.md",
        )
        body = Path(data["path"]).read_text(encoding="utf-8")
        self.assertIn("type: meeting-configuration", body)
        self.assertIn("feature: room-levels", body)
        self.assertIn("meeting: sprint-grooming", body)
        self.assertIn("Room levels", body)
        self.assertIn("Groom it", body)
        self.assertNotIn("{{feature_name}}", body)
        self.assertNotIn("from-file", body)
        top = list(folder.glob("*.md"))
        self.assertEqual([p.name for p in top], ["Template --- Sprint Grooming Meeting.md"])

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


def _person_roundtrip(person: dict) -> dict:
    return {
        "name": person["name"],
        "workspace": str(Path(person["workspace"]).expanduser()),
        "branches": person["branches"],
        "responsibility": person["responsibility"],
        "kind": person["kind"],
    }


class SaveNoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mc-save-note-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        git_init(self.tmp / "app")
        git_init(self.tmp / "h5")
        git_init(self.tmp / "server" / "pt-room")
        git_init(self.tmp / "server" / "pt-union")
        (self.tmp / "docs").mkdir()
        (self.tmp / "docs" / "note.md").write_text("x\n", encoding="utf-8")
        self.vault = self.tmp / "vault"
        (self.vault / "SharedPlan" / "MeetingConfiguration").mkdir(parents=True)
        self.env = os.environ.copy()
        self.env["OBSIDIAN_VAULT"] = str(self.vault)
        self.kind_paths = {
            "single": [str(self.tmp / "app"), str(self.tmp / "h5")],
            "group": [str(self.tmp / "server")],
            "docs": [str(self.tmp / "docs")],
        }

    def _adapt(self, data: dict) -> dict:
        used = {k: 0 for k in self.kind_paths}
        out = json.loads(json.dumps(data))

        def remap(person: dict) -> dict:
            kind = person.get("kind") or "docs"
            paths = self.kind_paths[kind]
            i = used[kind] % len(paths)
            used[kind] += 1
            person["workspace"] = paths[i]
            return person

        out["host"] = remap(out["host"])
        out["attendees"] = [remap(a) for a in out["attendees"]]
        return out

    def _write_adapted(self, fixture_name: str) -> Path:
        src = FIXTURES / fixture_name
        data = self._adapt(json.loads(src.read_text(encoding="utf-8")))
        dest = self.tmp / fixture_name
        dest.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return dest

    def _payload(self, r: subprocess.CompletedProcess[str]) -> dict:
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return json.loads(r.stdout)

    def _feature_slug(self, data: dict) -> str:
        return MC.resolve_feature_slug(data, None)

    def _assert_roundtrip(self, json_path: Path, note_path: Path) -> None:
        before = json.loads(json_path.read_text(encoding="utf-8"))
        r = run_mc(["parse", str(note_path)], env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        parsed = json.loads(r.stdout)
        self.assertEqual(
            _person_roundtrip(parsed["host"]),
            _person_roundtrip(before["host"]),
        )
        self.assertEqual(len(parsed["attendees"]), len(before["attendees"]))
        for got, want in zip(parsed["attendees"], before["attendees"]):
            self.assertEqual(_person_roundtrip(got), _person_roundtrip(want))
        self.assertEqual(parsed["rules"], before["rules"])
        self.assertEqual(parsed["save_to_vault"], before["save_to_vault"])

    def test_save_note_both_fixtures_path_frontmatter_roundtrip(self) -> None:
        for fixture_name, room in (
            ("noble-glory-12151016.config.json", "noble-glory-12151016"),
            ("pr1176-12151017.config.json", "pr1176-12151017"),
        ):
            with self.subTest(fixture=fixture_name):
                cfg = self._write_adapted(fixture_name)
                data = json.loads(cfg.read_text(encoding="utf-8"))
                feature_slug = self._feature_slug(data)
                r = run_mc(
                    [
                        "save-note",
                        "--config-json",
                        str(cfg),
                        "--room",
                        room,
                    ],
                    env=self.env,
                )
                payload = self._payload(r)
                rel = (
                    f"SharedPlan/MeetingConfiguration/{feature_slug}/pr-review.md"
                )
                self.assertEqual(payload["status"], "wrote")
                self.assertTrue(payload["index_needed"])
                self.assertEqual(payload["path"], rel)
                note = self.vault / rel
                self.assertTrue(note.is_file(), rel)
                self.assertFalse(note.with_name(note.name + ".tmp").exists())
                body = note.read_text(encoding="utf-8")
                self.assertTrue(body.startswith("---\n"))
                self.assertIn("type: meeting-configuration", body)
                self.assertIn(f"feature: {feature_slug}", body)
                self.assertIn("meeting: pr-review", body)
                self.assertIn('template: "adhoc"', body)
                self.assertIn("status: active", body)
                self.assertIn(f"rooms: [{room}]", body)
                self.assertIn("tags: [meeting-configuration, pr-review]", body)
                self.assertNotIn("\nroom: ", body)
                self._assert_roundtrip(cfg, note)
                updated = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(updated["source"], str(note.resolve()))

    def test_save_config_reuses_and_appends_room(self) -> None:
        cfg = self._write_adapted("pr1176-12151017.config.json")
        copy = self.tmp / "pr1176-copy.config.json"
        shutil.copy(cfg, copy)
        r1 = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg),
                "--room",
                "pr1176-12151017",
            ],
            env=self.env,
        )
        first = self._payload(r1)
        self.assertEqual(first["status"], "wrote")
        self.assertTrue(first["index_needed"])
        note = self.vault / first["path"]
        original_body = note.read_text(encoding="utf-8")
        r2 = run_mc(
            [
                "save-config",
                "--config-json",
                str(copy),
                "--room",
                "pr1176-12151099",
            ],
            env=self.env,
        )
        second = self._payload(r2)
        self.assertEqual(second["status"], "reused")
        self.assertFalse(second["index_needed"])
        self.assertEqual(second["path"], first["path"])
        body = note.read_text(encoding="utf-8")
        self.assertIn("rooms: [pr1176-12151017, pr1176-12151099]", body)
        without_rooms_orig = original_body.replace(
            "rooms: [pr1176-12151017]",
            "rooms: [pr1176-12151017, pr1176-12151099]",
        )
        self.assertEqual(body, without_rooms_orig)
        updated = json.loads(copy.read_text(encoding="utf-8"))
        self.assertEqual(updated["source"], str(note.resolve()))
        nested = list(
            (self.vault / "SharedPlan" / "MeetingConfiguration").rglob("*.md")
        )
        self.assertEqual(len(nested), 1)

    def test_save_config_different_writes_dash_2(self) -> None:
        cfg_a = self._write_adapted("pr1176-12151017.config.json")
        cfg_b = self._write_adapted("noble-glory-12151016.config.json")
        data_a = json.loads(cfg_a.read_text(encoding="utf-8"))
        # Same feature slug so they collide on meeting-slug.
        data_b = json.loads(cfg_b.read_text(encoding="utf-8"))
        data_b["feature"] = data_a["feature"]
        data_b["objective"] = data_a["objective"]
        cfg_b.write_text(
            json.dumps(data_b, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        r1 = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg_a),
                "--room",
                "room-a",
            ],
            env=self.env,
        )
        first = self._payload(r1)
        r2 = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg_b),
                "--room",
                "room-b",
            ],
            env=self.env,
        )
        second = self._payload(r2)
        self.assertEqual(second["status"], "wrote")
        self.assertTrue(second["index_needed"])
        self.assertTrue(second["path"].endswith("/pr-review-2.md"), second["path"])
        self.assertNotEqual(second["path"], first["path"])
        self.assertTrue((self.vault / first["path"]).is_file())
        self.assertTrue((self.vault / second["path"]).is_file())

    def test_save_config_force_overwrites_base(self) -> None:
        cfg_a = self._write_adapted("pr1176-12151017.config.json")
        cfg_b = self._write_adapted("noble-glory-12151016.config.json")
        data_a = json.loads(cfg_a.read_text(encoding="utf-8"))
        data_b = json.loads(cfg_b.read_text(encoding="utf-8"))
        data_b["feature"] = data_a["feature"]
        data_b["objective"] = data_a["objective"]
        cfg_b.write_text(
            json.dumps(data_b, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        r1 = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg_a),
                "--room",
                "room-a",
            ],
            env=self.env,
        )
        first = self._payload(r1)
        note = self.vault / first["path"]
        r2 = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg_b),
                "--room",
                "room-b",
                "--force",
            ],
            env=self.env,
        )
        second = self._payload(r2)
        self.assertEqual(second["status"], "wrote")
        self.assertEqual(second["path"], first["path"])
        body = note.read_text(encoding="utf-8")
        self.assertIn("rooms: [room-b]", body)
        self.assertNotIn("room-a", body)
        self.assertFalse((note.parent / "pr-review-2.md").exists())

    def test_save_config_source_note_left_in_place(self) -> None:
        example = (
            self.vault
            / "SharedPlan"
            / "MeetingConfiguration"
            / "Example - Sprint Grooming Meeting.md"
        )
        marker = "DO-NOT-COPY-OR-MOVE"
        example.write_text(f"# {marker}\n", encoding="utf-8")
        cfg = self._write_adapted("pr1176-12151017.config.json")
        data = json.loads(cfg.read_text(encoding="utf-8"))
        data["source"] = str(example)
        cfg.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        r = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg),
                "--room",
                "from-example",
            ],
            env=self.env,
        )
        payload = self._payload(r)
        self.assertEqual(payload["status"], "source")
        self.assertFalse(payload["index_needed"])
        self.assertEqual(
            payload["path"],
            "SharedPlan/MeetingConfiguration/Example - Sprint Grooming Meeting.md",
        )
        self.assertEqual(example.read_text(encoding="utf-8"), f"# {marker}\n")
        nested = [
            p
            for p in (self.vault / "SharedPlan" / "MeetingConfiguration").rglob(
                "*.md"
            )
            if p.parent != self.vault / "SharedPlan" / "MeetingConfiguration"
        ]
        self.assertEqual(nested, [])
        updated = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(updated["source"], str(example))

    def test_save_config_explicit_feature_wins(self) -> None:
        cfg = self._write_adapted("pr1176-12151017.config.json")
        r = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg),
                "--room",
                "pr1176-12151017",
                "--feature",
                "dev-cn-cf-route",
            ],
            env=self.env,
        )
        payload = self._payload(r)
        self.assertEqual(payload["status"], "wrote")
        self.assertEqual(
            payload["path"],
            "SharedPlan/MeetingConfiguration/dev-cn-cf-route/pr-review.md",
        )
        self.assertTrue((self.vault / payload["path"]).is_file())

    def test_save_config_derived_feature_first_clause(self) -> None:
        cfg = self._write_adapted("pr1176-12151017.config.json")
        r = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg),
                "--room",
                "pr1176-12151017",
            ],
            env=self.env,
        )
        payload = self._payload(r)
        self.assertEqual(
            payload["path"],
            "SharedPlan/MeetingConfiguration/review-pazzy-app-pr-1176/pr-review.md",
        )
        cfg2 = self._write_adapted("noble-glory-12151016.config.json")
        r2 = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg2),
                "--room",
                "noble-glory-12151016",
            ],
            env=self.env,
        )
        payload2 = self._payload(r2)
        self.assertEqual(
            payload2["path"],
            "SharedPlan/MeetingConfiguration/review-pazzy-app-pr-1158/pr-review.md",
        )

    def test_save_config_stale_source_outside_vault_ignored(self) -> None:
        outside = self.tmp / "scratch-vault" / "old.md"
        outside.parent.mkdir()
        outside.write_text("# leftover\n", encoding="utf-8")
        cfg = self._write_adapted("noble-glory-12151016.config.json")
        data = json.loads(cfg.read_text(encoding="utf-8"))
        data["source"] = str(outside)
        cfg.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        r = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg),
                "--room",
                "noble-glory-12151016",
            ],
            env=self.env,
        )
        payload = self._payload(r)
        self.assertEqual(payload["status"], "wrote")
        self.assertTrue(payload["index_needed"])
        self.assertTrue((self.vault / payload["path"]).is_file())
        self.assertEqual(outside.read_text(encoding="utf-8"), "# leftover\n")
        nested = [
            p
            for p in (self.vault / "SharedPlan" / "MeetingConfiguration").rglob(
                "*.md"
            )
            if p.is_file()
        ]
        self.assertEqual(len(nested), 1)

    def test_save_note_dry_run_writes_nothing(self) -> None:
        cfg = self._write_adapted("noble-glory-12151016.config.json")
        r = run_mc(
            [
                "save-note",
                "--config-json",
                str(cfg),
                "--room",
                "noble-glory-12151016",
                "--dry-run",
            ],
            env=self.env,
        )
        payload = self._payload(r)
        self.assertEqual(payload["status"], "wrote")
        self.assertTrue(payload["index_needed"])
        self.assertTrue(payload["dry_run"])
        self.assertTrue(
            payload["path"].startswith("SharedPlan/MeetingConfiguration/")
        )
        self.assertTrue(payload["path"].endswith("/pr-review.md"))
        self.assertFalse((self.vault / payload["path"]).exists())
        data = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertIsNone(data["source"])
        leftovers = list(
            (self.vault / "SharedPlan" / "MeetingConfiguration").rglob("*.tmp")
        )
        self.assertEqual(leftovers, [])

    def test_save_note_tilde_workspace_form(self) -> None:
        home = self.tmp / "home"
        proj = home / "proj"
        git_init(proj)
        env = self.env.copy()
        env["HOME"] = str(home)
        cfg_data = json.loads(
            (FIXTURES / "pr1176-12151017.config.json").read_text(encoding="utf-8")
        )
        cfg_data = self._adapt(cfg_data)
        cfg_data["host"]["workspace"] = str(proj)
        cfg_data["host"]["kind"] = "single"
        cfg = self.tmp / "tilde.config.json"
        cfg.write_text(
            json.dumps(cfg_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        r = run_mc(
            [
                "save-note",
                "--config-json",
                str(cfg),
                "--room",
                "tilde-room",
            ],
            env=env,
        )
        payload = self._payload(r)
        body = (self.vault / payload["path"]).read_text(encoding="utf-8")
        self.assertIn("- **Workspace:** `~/proj`", body)
        host_block = body.split("### Host", 1)[1].split("### Attendee", 1)[0]
        self.assertNotIn(str(home), host_block)
        r2 = run_mc(["parse", str(self.vault / payload["path"])], env=env)
        self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
        parsed = json.loads(r2.stdout)
        self.assertEqual(parsed["host"]["workspace"], str(proj))
        self.assertEqual(parsed["host"]["kind"], "single")

    def test_configs_listing(self) -> None:
        cfg = self._write_adapted("pr1176-12151017.config.json")
        r = run_mc(
            [
                "save-config",
                "--config-json",
                str(cfg),
                "--room",
                "pr1176-12151017",
            ],
            env=self.env,
        )
        written = self._payload(r)
        listed = self._payload(run_mc(["configs"], env=self.env))
        self.assertEqual(len(listed["configs"]), 1)
        row = listed["configs"][0]
        data = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(row["feature"], self._feature_slug(data))
        self.assertEqual(row["file"], "pr-review.md")
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["rooms"], ["pr1176-12151017"])
        self.assertTrue(row["created"])
        filtered = self._payload(
            run_mc(
                ["configs", "--feature", self._feature_slug(data)],
                env=self.env,
            )
        )
        self.assertEqual(len(filtered["configs"]), 1)
        empty = self._payload(
            run_mc(["configs", "--feature", "no-such-feature"], env=self.env)
        )
        self.assertEqual(empty["configs"], [])
        self.assertTrue(written["path"].endswith("/pr-review.md"))


class SaveLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mc-save-log-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.vault = self.tmp / "vault"
        self.feat = (
            self.vault / "SharedPlan" / "MeetingConfiguration" / "feat"
        )
        self.feat.mkdir(parents=True)
        self.env = os.environ.copy()
        self.env["OBSIDIAN_VAULT"] = str(self.vault)
        self.note = self.feat / "sprint-grooming.md"
        self.note.write_text(
            "---\n"
            "type: meeting-configuration\n"
            "feature: feat\n"
            "meeting: sprint-grooming\n"
            "rooms: [old-room]\n"
            "---\n"
            "\n"
            "# Sprint Grooming\n",
            encoding="utf-8",
        )
        self.trans = self.tmp / "host.log"

    def _run(self, extra: list[str] | None = None, **kwargs) -> subprocess.CompletedProcess[str]:
        args = [
            "save-log",
            "--config",
            str(self.note),
            "--room",
            "grooming-12141530",
            "--transcript",
            str(self.trans),
            *(extra or []),
        ]
        return run_mc(args, env=kwargs.get("env", self.env))

    def test_writes_next_to_note_with_frontmatter_fence_and_rooms(self) -> None:
        self.trans.write_text(
            "line one\n"
            "has ```` ticks\n"
            "and ``` three\n",
            encoding="utf-8",
        )
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        payload = json.loads(r.stdout)
        rel = "SharedPlan/MeetingConfiguration/feat/logs/grooming-12141530.md"
        self.assertEqual(payload["status"], "wrote")
        self.assertEqual(payload["path"], rel)
        self.assertNotIn("dry_run", payload)
        log = self.vault / rel
        self.assertTrue(log.is_file(), rel)
        self.assertFalse(log.with_name(log.name + ".tmp").exists())
        body = log.read_text(encoding="utf-8")
        self.assertTrue(body.startswith("---\n"))
        self.assertIn("type: meeting-log", body)
        self.assertIn("room: grooming-12141530", body)
        self.assertIn(
            'config: "SharedPlan/MeetingConfiguration/feat/sprint-grooming.md"',
            body,
        )
        self.assertIn(f"created: {MC.today_local()}", body)
        self.assertIn("tags: [meeting-log]", body)
        self.assertIn("# Transcript — grooming-12141530", body)
        self.assertIn("\n`````\n", body)
        self.assertIn("has ```` ticks\n", body)
        self.assertIn("and ``` three\n", body)
        note = self.note.read_text(encoding="utf-8")
        self.assertIn("rooms: [old-room, grooming-12141530]", note)
        self.assertIn("# Sprint Grooming\n", note)

    def test_note_without_frontmatter_is_not_modified(self) -> None:
        original = "# Example - Sprint Grooming Meeting\n\n- **Feature:** X\n"
        self.note.write_text(original, encoding="utf-8")
        self.trans.write_text("hello\n", encoding="utf-8")
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.note.read_text(encoding="utf-8"), original)
        rel = json.loads(r.stdout)["path"]
        self.assertTrue((self.vault / rel).is_file())

    def test_frontmatter_without_rooms_is_not_modified(self) -> None:
        original = (
            "---\n"
            "type: meeting-configuration\n"
            "feature: feat\n"
            "---\n"
            "\n"
            "# No rooms key\n"
        )
        self.note.write_text(original, encoding="utf-8")
        self.trans.write_text("hello\n", encoding="utf-8")
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.note.read_text(encoding="utf-8"), original)

    def test_outside_vault_exits_2(self) -> None:
        outside = self.tmp / "outside.md"
        outside.write_text("# leftover\n", encoding="utf-8")
        self.trans.write_text("hello\n", encoding="utf-8")
        r = run_mc(
            [
                "save-log",
                "--config",
                str(outside),
                "--room",
                "grooming-12141530",
                "--transcript",
                str(self.trans),
            ],
            env=self.env,
        )
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("not inside the vault", r.stderr)
        logs = list(self.feat.glob("logs/*"))
        self.assertEqual(logs, [])

    def test_force_overwrites_existing(self) -> None:
        self.trans.write_text("first\n", encoding="utf-8")
        r1 = self._run()
        self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
        rel = json.loads(r1.stdout)["path"]
        log = self.vault / rel
        first_body = log.read_text(encoding="utf-8")
        self.assertIn("first\n", first_body)
        r2 = self._run()
        self.assertEqual(r2.returncode, 2, r2.stdout)
        self.assertIn("exists", r2.stderr)
        self.assertEqual(log.read_text(encoding="utf-8"), first_body)
        self.trans.write_text("second\n", encoding="utf-8")
        r3 = self._run(["--force"])
        self.assertEqual(r3.returncode, 0, r3.stderr + r3.stdout)
        body = log.read_text(encoding="utf-8")
        self.assertIn("second\n", body)
        self.assertNotIn("first\n", body)

    def test_dry_run_writes_nothing(self) -> None:
        self.trans.write_text("hello\n", encoding="utf-8")
        original = self.note.read_text(encoding="utf-8")
        r = self._run(["--dry-run"])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        payload = json.loads(r.stdout)
        self.assertEqual(payload["status"], "wrote")
        self.assertTrue(payload["dry_run"])
        self.assertEqual(
            payload["path"],
            "SharedPlan/MeetingConfiguration/feat/logs/grooming-12141530.md",
        )
        self.assertFalse((self.vault / payload["path"]).exists())
        self.assertFalse((self.feat / "logs").exists())
        self.assertEqual(self.note.read_text(encoding="utf-8"), original)
        leftovers = list(self.feat.rglob("*.tmp"))
        self.assertEqual(leftovers, [])


class SlugAndMeetingTypeTests(unittest.TestCase):
    def test_slugify_ascii_cjk_and_empty(self) -> None:
        self.assertEqual(MC.slugify("Hello, World!!!"), "hello-world")
        self.assertEqual(MC.slugify("PZ 地区榜"), "pz-地区榜")
        self.assertEqual(MC.slugify("  --Foo--Bar--  "), "foo-bar")
        self.assertEqual(MC.slugify("Review pazzy-app PR #1176"), "review-pazzy-app-pr-1176")
        with self.assertRaises(MC.AppError):
            MC.slugify("---")

    def test_date_prefix_stripped(self) -> None:
        self.assertEqual(
            MC.without_date_prefix("2026-12-15-sprint-grooming"),
            ("sprint-grooming", True),
        )
        self.assertEqual(
            MC.without_date_prefix("sprint-grooming"),
            ("sprint-grooming", False),
        )
        slug = MC.slugify("2026-12-15-PR Review")
        stripped, changed = MC.without_date_prefix(slug)
        self.assertTrue(changed)
        self.assertEqual(stripped, "pr-review")

    def test_adhoc_meeting_type_pr_review(self) -> None:
        pr1176 = json.loads(
            (FIXTURES / "pr1176-12151017.config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            MC.adhoc_meeting_type(pr1176["objective"]), "pr-review"
        )
        noble = json.loads(
            (FIXTURES / "noble-glory-12151016.config.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(MC.adhoc_meeting_type(noble["objective"]), "pr-review")
        self.assertEqual(
            MC.adhoc_meeting_type("pull request review of the client"),
            "pr-review",
        )
        self.assertEqual(
            MC.adhoc_meeting_type("PRD review for nobility"), "prd-review"
        )
        self.assertEqual(
            MC.adhoc_meeting_type("Talk about the architecture"), "discussion"
        )

    def test_template_kind(self) -> None:
        self.assertEqual(
            MC.meeting_kind_from_template(
                "Template --- Sprint Grooming Meeting.md"
            ),
            "sprint-grooming",
        )

    def test_first_clause_word_boundary(self) -> None:
        long_obj = (
            "Review the client proxy pinning so China testers reach the "
            "dev API faster without changing production"
        )
        clause = MC.first_clause(long_obj, max_len=60)
        self.assertLessEqual(len(clause), 60)
        self.assertFalse(clause.endswith(" "))
        self.assertIn("Review the client proxy pinning", clause)

    def test_first_clause_stops_at_delimiters(self) -> None:
        self.assertEqual(
            MC.first_clause(
                "Review pazzy-app PR #1176: rest of the topic continues"
            ),
            "Review pazzy-app PR #1176",
        )
        self.assertEqual(
            MC.first_clause(
                "Review pazzy-app PR #1158 (noble glory rules): verify"
            ),
            "Review pazzy-app PR #1158",
        )
        self.assertEqual(MC.first_clause("Foo, bar, baz"), "Foo")
        self.assertEqual(MC.first_clause("Hello. World"), "Hello")
        self.assertEqual(MC.first_clause("Alpha — beta gamma"), "Alpha")


if __name__ == "__main__":
    unittest.main()
