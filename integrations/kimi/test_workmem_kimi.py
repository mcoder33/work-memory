import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = Path(__file__).with_name("workmem_kimi.py")
INSTALLER = Path(__file__).with_name("install.py")
SID = "session-kimi-test-0001"


class KimiIntegrationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="workmem-kimi-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.vault = self.root / "vault"
        self.state = self.root / "state"
        for directory in (self.home, self.vault):
            directory.mkdir()
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "version": 1,
            "since": "2026-12-01",
            "state": str(self.state),
            "vault": str(self.vault),
            "sources": [],
            "projects": {},
            "include_projects": [],
            "event_chars": 6000,
        }))

    def hook(self, event, **extra):
        payload = {
            "hook_event_name": event,
            "session_id": SID,
            "cwd": str(self.root),
            **extra,
        }
        result = subprocess.run(
            [sys.executable, str(BRIDGE), "--config", str(self.config),
             "--delegate", str(ROOT / "memory_hooks.py")],
            input=json.dumps(payload, ensure_ascii=False), text=True,
            capture_output=True, check=True, timeout=30,
        )
        return json.loads(result.stdout)

    def receipt(self, event):
        return json.loads((self.state / "kimi-hook-status" / f"{event}.json").read_text())

    def test_content_parts_stop_and_deduplication(self):
        settings = json.loads(self.config.read_text())
        settings["sources"] = [str(self.state / "kimi-sessions")]
        self.config.write_text(json.dumps(settings))
        startup = self.hook("SessionStart", source="startup")
        self.assertIn("additionalContext", startup["hookSpecificOutput"])
        prompt = [{"type": "text", "text": "Первая часть"}, {"type": "text", "text": "Вторая часть"}]
        answer = [{"type": "text", "text": "Готовый ответ"}]
        submitted = self.hook("UserPromptSubmit", prompt=prompt)
        self.assertIn("additionalContext", submitted["hookSpecificOutput"])
        self.assertTrue(self.receipt("UserPromptSubmit")["exported"])
        self.assertEqual(self.hook("Stop", response_text=answer, turn_id="turn-1", stop_hook_active=False), {})
        stopped = self.receipt("Stop")
        self.assertTrue(stopped["exported"])
        self.assertIsNone(stopped["warning"])
        self.assertNotIn("reason", stopped)
        with sqlite3.connect(self.state / "memory.sqlite3") as database:
            events = database.execute(
                "SELECT role, text FROM events WHERE session=? ORDER BY seq", (SID,)
            ).fetchall()
            state = database.execute("SELECT state FROM sessions WHERE id=?", (SID,)).fetchone()[0]
        self.assertEqual(events, [("user", "Первая часть\n\nВторая часть"), ("assistant", "Готовый ответ")])
        self.assertEqual(state, "completed")

        self.hook("Stop", response_text=answer, turn_id="turn-1", stop_hook_active=False)
        self.assertEqual(self.receipt("Stop")["reason"], "duplicate_turn")
        self.hook("Stop", response_text=answer, turn_id="turn-2", stop_hook_active=True)
        self.assertEqual(self.receipt("Stop")["reason"], "continuation")
        self.hook("Stop", response_text=None, turn_id="turn-3", stop_hook_active=False)
        self.assertEqual(self.receipt("Stop")["reason"], "empty_response")
        with sqlite3.connect(self.state / "memory.sqlite3") as database:
            count = database.execute("SELECT COUNT(*) FROM events WHERE session=?", (SID,)).fetchone()[0]
        self.assertEqual(count, 2)

    def test_install_is_independent_idempotent_and_preserves_other_hooks(self):
        kimi_config = self.home / ".kimi-code/config.toml"
        kimi_config.parent.mkdir(parents=True)
        old_command = shlex.join(["python3", str(self.home / "old/workmem_kimi.py"),
                                  "--config", str(self.config)])
        kimi_config.write_text(
            'default_model = "existing/model"\n\n'
            '[[hooks]]\nevent = "SessionStart"\ncommand = "printf existing"\ntimeout = 10\n\n'
            f'[[hooks]]\nevent = "Stop"\ncommand = {json.dumps(old_command)}\ntimeout = 25\n'
        )
        env = dict(os.environ, HOME=str(self.home))
        command = [sys.executable, str(INSTALLER), "--config", str(self.config)]
        subprocess.run(command, env=env, check=True, capture_output=True, timeout=30)
        first = kimi_config.read_bytes()
        subprocess.run(command, env=env, check=True, capture_output=True, timeout=30)
        self.assertEqual(kimi_config.read_bytes(), first)

        document = tomllib.loads(first.decode())
        self.assertEqual(document["default_model"], "existing/model")
        self.assertEqual(sum(hook.get("command") == "printf existing" for hook in document["hooks"]), 1)
        managed = [hook for hook in document["hooks"] if "workmem_kimi.py" in hook["command"]]
        self.assertEqual({hook["event"] for hook in managed}, {"SessionStart", "UserPromptSubmit", "Stop"})
        self.assertEqual(len(managed), 3)
        self.assertNotIn(str(self.home / "old/workmem_kimi.py"), first.decode())
        self.assertFalse((self.home / ".codex").exists())
        settings = json.loads(self.config.read_text())
        self.assertEqual(settings["sources"], [str(self.state / "kimi-sessions")])
        self.assertTrue(list(self.state.glob("config-before-kimi-*.json")))
        self.assertTrue(list(self.state.glob("kimi-hooks-before-*.toml")))

        registered = next(hook for hook in managed if hook["event"] == "SessionStart")
        result = subprocess.run(
            shlex.split(registered["command"]), env=env, text=True, capture_output=True, check=True,
            input=json.dumps({"hook_event_name": "SessionStart", "session_id": SID, "cwd": str(self.root)}),
            timeout=30,
        )
        self.assertIn("additionalContext", json.loads(result.stdout)["hookSpecificOutput"])


if __name__ == "__main__":
    unittest.main()
