import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from integrations.activity import claude_activity as ca
from integrations.activity import install as activity_install

ANSWER = {
    "sessions": [
        {
            "id": "s1",
            "agent": "codex",
            "match": "subject",
            "matched_at": "2026-12-04T12:00:00Z",
            "turn_state": "completed",
            "state_at": "2026-12-04T12:01:00Z",
            "subject_event": {"text": "Фонарь"},
        }
    ]
}


def fake_stealthbox(root, exit_code=0):
    """Record argv and stdin, answer like `work-memory --read-only sessions`."""
    path = root / "stealthbox"
    path.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "open(sys.argv[0] + '.argv', 'w').write(json.dumps(sys.argv[1:]))\n"
        "open(sys.argv[0] + '.stdin', 'w').write(sys.stdin.read())\n"
        f"print({json.dumps(json.dumps(ANSWER))})\n"
        f"sys.exit({exit_code})\n"
    )
    path.chmod(0o755)
    return path


def recorded(path):
    return json.loads(Path(str(path) + ".argv").read_text())


class MacLookupTest(unittest.TestCase):
    def test_stealthbox_workmem_form_calls_workmem_without_a_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = fake_stealthbox(Path(tmp))
            cfg = {"stealthbox_workmem": {"executable": str(sb), "config": "/vm/sb.json"}}
            self.assertEqual(ca.lookup_mac(cfg, "что с фонарём"), ANSWER)
            self.assertEqual(
                recorded(sb),
                [
                    "workmem", "--config", "/vm/sb.json", "--timeout", "12s", "--",
                    "--read-only", "sessions", "--limit", "4", "--", "что с фонарём",
                ],
            )
            self.assertEqual(Path(str(sb) + ".stdin").read_text(), "")

    def test_legacy_mac_runner_form_still_uses_the_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = fake_stealthbox(Path(tmp))
            cfg = {
                "mac_runner": {
                    "executable": str(sb),
                    "config": "/vm/sb.json",
                    "checkout": "my/reader",
                    "cli": "/Users/o/.local/bin/work-memory",
                }
            }
            self.assertEqual(ca.lookup_mac(cfg, "q"), ANSWER)
            self.assertEqual(
                recorded(sb),
                [
                    "run", "--config", "/vm/sb.json", "--runner", "local", "--path", "my/reader", "--",
                    "/Users/o/.local/bin/work-memory", "--read-only", "sessions", "--limit", "4", "--", "q",
                ],
            )

    def test_new_form_wins_when_both_are_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = fake_stealthbox(Path(tmp))
            cfg = {
                "stealthbox_workmem": {"executable": str(sb), "config": "/new.json"},
                "mac_runner": {"executable": "/missing", "config": "/old.json", "checkout": "x", "cli": "y"},
            }
            ca.lookup_mac(cfg, "q")
            self.assertEqual(recorded(sb)[:3], ["workmem", "--config", "/new.json"])

    def test_status_question_reaches_mac_through_new_form_and_reports_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            cfg = {
                "roots": [str(project)],
                "transcripts": str(root / "t"),
                "state": str(root / "state"),
                "enabled_at": "2026-12-01T00:00:00Z",
                "stealthbox_workmem": {"executable": str(fake_stealthbox(root)), "config": "/c"},
            }
            event = {"hook_event_name": "UserPromptSubmit", "cwd": str(project), "session_id": "s"}
            with mock.patch.object(ca, "status_request", return_value=True):
                ok = ca.handle(cfg, {**event, "prompt": "что с задачей"})
                self.assertIn('"id": "s1"', ok["hookSpecificOutput"]["additionalContext"])
                # Exit 69: the bridge or the Mac is unavailable.
                cfg["stealthbox_workmem"]["executable"] = str(fake_stealthbox(root, 69))
                failed = ca.handle(cfg, {**event, "prompt": "что с задачей"})
            self.assertIn("Состояние неизвестно", failed["hookSpecificOutput"]["additionalContext"])


class InstallMacLookupTest(unittest.TestCase):
    def install(self, home, **kwargs):
        project = home / "project"
        project.mkdir(exist_ok=True)
        env = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude")}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout"):
            activity_install.install([project], **kwargs)
        return json.loads((home / ".config/work-memory/activity.json").read_text())

    def test_installer_writes_new_form_and_replaces_the_legacy_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            legacy = {"executable": "/sb", "config": "/c", "checkout": "my/reader", "cli": "/wm"}
            self.assertEqual(self.install(home, runner=legacy)["mac_runner"], legacy)
            cfg = self.install(home, workmem={"executable": "/sb", "config": "/c"})
            self.assertEqual(cfg["stealthbox_workmem"], {"executable": "/sb", "config": "/c"})
            self.assertNotIn("mac_runner", cfg)
            # Switching back leaves only the legacy form, so the hook follows it.
            cfg = self.install(home, runner=legacy)
            self.assertEqual(cfg["mac_runner"], legacy)
            self.assertNotIn("stealthbox_workmem", cfg)

    def test_reinstall_without_lookup_flags_keeps_the_configured_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            workmem = {"executable": "/sb", "config": "/c"}
            self.install(home, workmem=workmem)
            cfg = self.install(home)
            self.assertEqual(cfg["stealthbox_workmem"], workmem)
            self.assertNotIn("mac_runner", cfg)

    def test_command_line_flags_are_exclusive(self):
        script = Path(activity_install.__file__)
        proc = subprocess.run(
            [sys.executable, str(script), "--root", "/tmp",
             "--mac-runner", "a", "b", "c", "d", "--stealthbox-workmem", "a", "b"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not allowed with", proc.stderr)
