import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import activity_pull


class PullTest(unittest.TestCase):
    def test_failed_refresh_retains_files_and_last_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            mirror = state / "claude-activity" / "work-vm"
            mirror.mkdir(parents=True)
            sample = mirror / "claude-example.jsonl"
            sample.write_text("prior snapshot")
            cfg = {"state": tmp, "sources": [str(mirror)], "activity_host": "work-vm"}
            with patch.object(subprocess, "run") as run:
                ok = activity_pull.refresh(cfg, True)
                argv = run.call_args.args[0]
                self.assertIn(
                    "work-vm:.local/share/work-memory/activity/exports/", argv
                )
                self.assertNotIn("--delete", argv)
                self.assertEqual(ok["status"], "updated")
                run.side_effect = subprocess.TimeoutExpired("rsync", 12)
                failure = activity_pull.refresh(cfg, True)
                self.assertEqual(failure["last_success"], ok["last_success"])
                self.assertEqual(failure["status"], "unavailable")
                self.assertEqual(activity_pull.refresh(cfg)["status"], "unavailable")
                self.assertEqual(run.call_count, 2)
            self.assertEqual(sample.read_text(), "prior snapshot")
            cfg["include_projects"] = ["private"]
            with patch.object(
                subprocess, "run", side_effect=AssertionError("cross-scope pull")
            ):
                self.assertEqual(activity_pull.refresh(cfg)["status"], "disabled")
