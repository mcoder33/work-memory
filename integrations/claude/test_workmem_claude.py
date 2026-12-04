"""Integration checks with this checkout or an explicitly selected WorkMem CLI."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
BRIDGE = Path(__file__).with_name("workmem_claude.py")
PROJECT = "claude-hook-test"
FIRST = "Запомни Ящик контрольной доставки: Лотос"
FIX = "Исправляю ящик контрольной доставки: Верба"


class ClaudeToWorkMem(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="workmem-claude-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cli = Path(os.environ.get("WORKMEM_TEST_CLI", self.root / "work-memory"))
        if not os.environ.get("WORKMEM_TEST_CLI"):
            self.cli.write_text(
                f"#!{sys.executable}\nimport runpy, sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                f"runpy.run_path({str(ROOT / 'work_memory.py')!r}, run_name='__main__')\n")
            self.cli.chmod(0o700)
        self.project, self.transcripts, self.vault = (self.root / name for name in ("project", "projects", "vault"))
        for directory in (self.project, self.transcripts, self.vault):
            directory.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "vault": str(self.vault), "state": str(self.state), "since": "2026-12-01",
            "sources": [str(self.state / "claude-events")], "projects": {str(self.project): PROJECT},
            "include_projects": [PROJECT],
        }))
        self.sid = str(uuid4())

    def run_cli(self, *args):
        return json.loads(subprocess.check_output(
            [str(self.cli), "--config", str(self.config), "--read-only", *args], text=True
        ))

    def hook(self, event, prompt=None, sid=None, cwd=None, transcript=None, cli=None):
        sid = sid or self.sid
        payload = {
            "hook_event_name": event, "cwd": str(cwd or self.project), "session_id": sid,
            "transcript_path": str(transcript or self.transcripts / f"{sid}.jsonl"), "prompt": prompt,
        }
        result = subprocess.run(
            [sys.executable, str(BRIDGE), "--config", str(self.config), "--project-root", str(self.project),
             "--transcript-root", str(self.transcripts), "--cli", str(cli or self.cli), "hook"],
            input=json.dumps(payload), capture_output=True, text=True, check=True, cwd=self.root, timeout=30,
        )
        return json.loads(result.stdout), result.stderr

    def append(self, text, sid=None, clock="2026-12-02T11:00:00.123Z", cwd=None, **fields):
        sid = sid or self.sid
        uid = str(uuid4())
        item = {
            "type": "user", "sessionId": sid, "uuid": uid, "cwd": str(cwd or self.project),
            "timestamp": clock, "message": {"role": "user", "content": text}, **fields,
        }
        with (self.transcripts / f"{sid}.jsonl").open("a") as stream:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")
        return uid

    def submit(self, text, sid=None, clock="2026-12-02T11:00:00.123Z"):
        self.hook("UserPromptSubmit", text, sid=sid)
        return self.append(text, sid=sid, clock=clock)

    def decisions(self):
        found = self.run_cli("search", "decision", "--project", PROJECT)
        return [self.run_cli("show", Path(item["path"]).stem) for item in found if item["kind"] == "decision"]

    def test_install_preserves_hooks_repeats_and_runs_the_registered_peer(self):
        home = self.root / "private-home"
        settings = home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "printf existing"}]}]}, "language": "ru"}))
        env = dict(os.environ, HOME=str(home))
        env.pop("CLAUDE_CONFIG_DIR", None)
        cmd = [sys.executable, str(BRIDGE.with_name("install.py")), "--project", PROJECT,
               "--project-root", str(self.project), "--cli", str(self.cli)]
        subprocess.run(cmd, env=env, check=True, capture_output=True, timeout=30)
        first = settings.read_bytes()
        subprocess.run(cmd, env=env, check=True, capture_output=True, timeout=30)
        self.assertEqual(first, settings.read_bytes())
        doc = json.loads(first)
        self.assertEqual(doc["language"], "ru")
        self.assertEqual([len(doc["hooks"][key]) for key in ("SessionStart", "UserPromptSubmit", "Stop")], [2, 1, 1])
        peer = home / ".local/bin/workmem-stealthbox"
        result = subprocess.run([str(peer), "hook", PROJECT], env=env, text=True, capture_output=True,
                                input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(self.project),
                                                  "session_id": self.sid}), check=True, timeout=30)
        self.assertIn("Запомни", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
        other = self.root / "other-project"
        other.mkdir()
        rejected = subprocess.run([*cmd[:-4], "--project-root", str(other), "--cli", str(self.cli)],
                                  env=env, text=True, capture_output=True, timeout=30)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(first, settings.read_bytes())

    def test_old_session_route_cannot_collect_or_confirm_new_sessions_mail(self):
        from peer_inbox import hook_inbox, peer_command
        from argparse import Namespace

        old, new = str(uuid4()), str(uuid4())
        env = dict(os.environ, HOME=str(self.root), CLAUDE_CONFIG_DIR=str(self.root / ".claude"))
        subprocess.run([sys.executable, str(BRIDGE.with_name("install.py")), "--project", PROJECT,
                        "--project-root", str(self.project), "--cli", str(self.cli),
                        "--mail-peer", f"reader={new}", "--mail-peer", f"writer={self.sid}"],
                       env=env, check=True, capture_output=True)
        wrapper = str(self.root / ".local/bin/workmem-stealthbox")
        run = subprocess.run
        run([wrapper, "send", PROJECT, "writer", "reader", "parcel", "new session only"],
            env=env, capture_output=True, check=True)
        route = {"host": "test-vm", "project": PROJECT, "name": "reader"}
        config = {"remote_inboxes": {PROJECT: {old: route, new: route}}}

        def transport(argv, **kwargs):
            return run([wrapper, *shlex.split(argv[-1])[1:]], env=env, **kwargs)

        def ack(sid):
            return peer_command(config, Namespace(project=PROJECT, session=sid, operation="ack", id="parcel"))

        with patch("peer_inbox.subprocess.run", side_effect=transport):
            self.assertNotIn("new session only", hook_inbox(config, PROJECT, old))
            self.assertIn("new session only", hook_inbox(config, PROJECT, new))
            with self.assertRaises(ValueError):
                ack(old)
            self.assertEqual(ack(new)["status"], "acknowledged")
            send_args = Namespace(project=PROJECT, session=new, operation="send", recipient="writer",
                                  id="cli-example", text="--help", artifact="")
            self.assertEqual(peer_command(config, send_args)["text"], "--help")

    def test_write_correction_retry_and_real_repeated_message(self):
        startup, stderr = self.hook("SessionStart")
        self.assertEqual(stderr, "")
        empty_context = startup["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Запомни <тема>:", empty_context)
        self.assertIn("Исправляю <тема>:", empty_context)
        self.assertNotIn("Лотос", empty_context)
        self.hook("UserPromptSubmit", FIRST)
        first_uuid = self.submit(FIRST)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: self.hook("Stop"), range(3)))
        self.assertEqual(self.run_cli("status")["events"], 1)
        self.submit(FIRST)
        self.hook("Stop")
        self.assertEqual(self.run_cli("status")["events"], 2)
        self.assertFalse(self.decisions()[0]["history"])

        other_sid = str(uuid4())
        self.submit(FIX, sid=other_sid, clock="2026-12-02T12:00:00Z")
        self.hook("Stop", sid=other_sid)
        decision = self.decisions()[0]
        self.assertEqual(decision["body"], "Верба")
        self.assertEqual(len(decision["history"]), 1)
        evidence = self.run_cli("show", decision["evidence"][0]["event_id"])
        self.assertEqual((evidence["role"], evidence["session"], evidence["text"]), ("user", other_sid, FIX))
        first_file = self.state / "claude-events" / f"claude-{self.sid}.jsonl"
        normalized = json.loads(first_file.read_text().splitlines()[1])["payload"]
        self.assertEqual((normalized["claude_uuid"], normalized["claude_line"]), (first_uuid, 1))
        hook_output, stderr = self.hook("SessionStart", sid=str(uuid4()))
        self.assertEqual(stderr, "")
        context = hook_output["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Верба", context)
        self.assertNotIn("Лотос", context)

    def test_scope_canceled_prompt_and_non_commands(self):
        other = self.root / "same-name" / self.project.name
        other.mkdir(parents=True)
        self.hook("UserPromptSubmit", FIRST, cwd=other)
        self.hook("Stop", cwd=other)
        self.hook("UserPromptSubmit", FIRST, transcript=self.root / f"{self.sid}.jsonl")
        self.hook("Stop", transcript=self.root / f"{self.sid}.jsonl")
        self.assertFalse(self.state.exists())

        self.append(FIRST)  # Old history is outside the submitted turn.
        self.hook("UserPromptSubmit", FIRST)
        self.hook("UserPromptSubmit", "Что делать дальше?")
        self.append("Что делать дальше?")
        self.hook("Stop")
        self.assertFalse((self.state / "memory.sqlite3").exists())

        self.hook("UserPromptSubmit", FIRST)
        self.append(FIRST, cwd=other)
        self.hook("Stop")
        self.assertFalse((self.state / "memory.sqlite3").exists())

    def test_late_stop_cannot_reinstate_older_decision(self):
        self.submit(FIRST, clock="2026-12-02T10:00:00Z")
        self.hook("Stop")
        old_sid, new_sid = str(uuid4()), str(uuid4())
        self.submit("Исправляю Ящик контрольной доставки: Сосна", old_sid, "2026-12-02T11:00:00Z")
        self.submit(FIX, new_sid, "2026-12-02T12:00:00Z")
        self.hook("Stop", sid=new_sid)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda sid: self.hook("Stop", sid=sid), (new_sid, old_sid)))
        self.assertEqual(self.decisions()[0]["body"], "Верба")
        self.assertEqual(self.run_cli("status")["events"], 3)

    def test_retry_after_consolidation_was_committed(self):
        shim = self.root / "cli-disconnect-after-write"
        shim.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            f"result = subprocess.run([{str(self.cli)!r}, *sys.argv[1:]])\n"
            "sys.exit(result.returncode or (9 if 'consolidate' in sys.argv else 0))\n"
        )
        shim.chmod(0o700)
        self.submit(FIRST)
        _, stderr = self.hook("Stop", cli=shim)
        self.assertIn("CalledProcessError", stderr)
        self.assertTrue((self.state / "claude-pending" / f"{self.sid}.json").is_file())
        self.hook("Stop")
        self.assertFalse((self.state / "claude-pending" / f"{self.sid}.json").exists())
        self.assertEqual(self.run_cli("status")["events"], 1)
        self.assertEqual(self.decisions()[0]["body"], "Лотос")
        self.assertFalse(self.decisions()[0]["history"])
        answer = subprocess.check_output(
            [sys.executable, str(BRIDGE), "--config", str(self.config), "--project-root", str(self.project),
             "--cli", str(self.cli), "context"], cwd=self.root, text=True,
        )
        self.assertIn("Ящик контрольной доставки: Лотос", answer)


if __name__ == "__main__":
    unittest.main()
