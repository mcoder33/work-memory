import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import install as installer
import work_memory


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home with spaces"
        self.home.mkdir()
        self.vault = self.root / "vault with spaces"
        self.vault.mkdir()
        (self.home / ".codex/sessions").mkdir(parents=True)
        self.config = self.home / ".config/work-memory/config.json"
        self.agents = self.home / ".codex/AGENTS.md"

    def tearDown(self):
        self.tmp.cleanup()

    def run_install(self, *flags, repo=None):
        argv = ["install.py", "--vault", str(self.vault), "--since", "2026-10-16", *flags]
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(Path, "home", return_value=self.home))
            stack.enter_context(patch.object(work_memory, "HOME", self.home))
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            if repo:
                stack.enter_context(patch.object(installer, "__file__", str(repo / "install.py")))
            return installer.install()

    def test_clean_install_creates_rules_without_private_project_aliases(self):
        self.assertEqual(self.run_install("--agent-instructions"), 0)
        settings = json.loads(self.config.read_text())
        self.assertEqual(settings["projects"], {})
        self.assertEqual(settings["vault"], str(self.vault.resolve()))
        self.assertTrue(self.agents.exists())
        self.assertIn("Общая память работы в Obsidian", self.agents.read_text())
        self.assertIn(str(self.vault.resolve()), self.agents.read_text())

    def test_reinstall_preserves_rules_and_existing_settings(self):
        self.agents.write_text("Existing user rule.\n")
        self.run_install("--agent-instructions")
        settings = json.loads(self.config.read_text())
        settings["projects"] = {"/projects/example": "example"}
        self.config.write_text(json.dumps(settings))
        before = self.agents.read_bytes()
        self.run_install("--agent-instructions")
        self.assertEqual(self.agents.read_bytes(), before)
        self.assertTrue(self.agents.read_text().startswith("Existing user rule."))
        self.assertEqual(json.loads(self.config.read_text())["projects"], settings["projects"])
        backups = list((self.home / ".local/share/work-memory").glob("AGENTS-before-memory-*.md"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "Existing user rule.\n")

    def test_runtime_includes_recall_and_transfer_commands(self):
        self.run_install("--runtime-only")
        cli = self.home / ".local/bin/work-memory"
        for command in ("search", "handoff", "bookmark"):
            result = subprocess.run([str(cli), "--config", str(self.config), command, "--help"],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            if command == "search":
                self.assertIn("--file", result.stdout)
                self.assertIn("--semantic", result.stdout)
        runtime, = (self.home / ".local/share/work-memory/runtime").iterdir()
        for name in ("recall.py", "semantic.py", "handoff.py", "hook_jobs.py"):
            self.assertTrue((runtime / name).is_file(), name)

    def test_installed_wrapper_handles_clone_and_home_paths_with_spaces(self):
        repo = self.root / "clone with spaces"
        repo.mkdir()
        for name in work_memory.CORE_MODULES:
            shutil.copyfile(Path(work_memory.__file__).with_name(name), repo / name)
        self.run_install(repo=repo)
        cli = self.home / ".local/bin/work-memory"
        result = subprocess.run([str(cli), "--config", str(self.config), "status"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["pending_writes"], 0)

    def test_installs_antigravity_and_registers_route_without_replacing_sources(self):
        self.run_install("--runtime-only", "--antigravity", "--peer-route", "pilot", "session-001",
                         "test-host", "remote-pilot", "review")
        cfg = json.loads(self.config.read_text())
        self.assertEqual(cfg["remote_inboxes"]["pilot"]["session-001"]["project"], "remote-pilot")
        self.assertIn(str(self.home / ".codex/sessions"), cfg["sources"])
        self.assertIn(str(Path(cfg["state"]) / "antigravity-sessions"), cfg["sources"])
        hooks = self.home / ".gemini/config/plugins/work-memory/hooks.json"
        self.assertIn("PreInvocation", json.loads(hooks.read_text())["work-memory"])
        self.run_install("--runtime-only", "--antigravity")
        self.assertEqual(cfg, json.loads(self.config.read_text()))

    def test_reassigning_mail_route_removes_retired_local_session(self):
        for sid, name in (("session-old", "review"), ("session-other", "writer"), ("session-new", "review")):
            self.run_install("--runtime-only", "--peer-route", "pilot", sid, "test-host", "remote-pilot", name)
        routes = json.loads(self.config.read_text())["remote_inboxes"]["pilot"]
        self.assertEqual(set(routes), {"session-new", "session-other"})

    def test_enrol_activity_creates_only_sanitized_source_idempotently(self):
        for _ in range(2):
            self.run_install("--runtime-only","--activity-host","work-vm","--agent-instructions")
        config=json.loads(self.config.read_text())
        self.assertEqual(config["activity_host"],"work-vm")
        spool=Path(config["state"])/"claude-activity/work-vm"
        self.assertTrue(spool.is_dir())
        self.assertEqual(config["sources"].count(str(spool)),1)
        self.assertEqual(self.agents.read_text().count("## WorkMem: состояние сессий без номера задачи"),1)

    def test_unsupported_service_fails_before_changing_files(self):
        with patch.object(sys, "platform", "linux"):
            with self.assertRaisesRegex(ValueError, "macOS"):
                self.run_install("--service")
        self.assertFalse(self.config.exists())
        self.assertFalse((self.home / ".local/bin/work-memory").exists())

    def test_runtime_only_has_all_modules_and_preserves_hooks_and_settings(self):
        hooks = self.home / '.codex/hooks.json'
        hooks.write_text('{"synthetic":"unchanged"}')
        self.run_install()
        before = self.config.read_bytes()
        self.run_install('--runtime-only')
        cli = self.home / '.local/bin/work-memory'
        self.assertIn('/runtime/', cli.read_text())
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(hooks.read_text(), '{"synthetic":"unchanged"}')
        self.assertFalse(self.agents.exists())
        result = subprocess.run([str(cli), '--config', str(self.config), 'reflection-status'],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['catalog']['status'], 'unknown')

    def test_replaces_old_sessions_guidance_without_duplicate(self):
        old_guidance = (
            "Если назван клиент, сразу передай --agent claude, --agent codex или --agent antigravity "
            "в sessions. Добавляй --project только при явно заданной области WorkMem: "
            "проект работы и каталог старта сессии могут различаться. "
            "Для подробностей открой show по ID события из результата."
        )
        self.agents.write_text(
            "## WorkMem: состояние сессий без номера задачи\n\n"
            + old_guidance
            + "\n\nСуществующий текст.\n"
        )
        self.run_install("--agent-instructions")
        self.run_install("--agent-instructions")
        text = self.agents.read_text()
        self.assertEqual(text.count(old_guidance), 0)
        self.assertEqual(text.count("--agent kimi"), 1)
        self.assertIn("Существующий текст.", text)


if __name__ == "__main__":
    unittest.main()
