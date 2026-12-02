"""Run the shared recall pilot against this checkout, using synthetic data only."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class RecallPilotTest(unittest.TestCase):
    def test_fresh_reader_receives_correction_with_source_and_scope_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wrapper = root / "work-memory"
            wrapper.write_text(
                f"#!{sys.executable}\nimport runpy, sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                f"runpy.run_path({str(ROOT / 'work_memory.py')!r}, run_name='__main__')\n")
            wrapper.chmod(0o700)
            result = subprocess.run(
                [sys.executable, str(ROOT / "pilots/recall/check_recall.py"),
                 "--cli", str(wrapper), "--run-dir", str(root / "evidence")],
                capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["active_key"], "recall-route-current")
            self.assertEqual(report["previous_status"], "superseded")
            self.assertEqual(report["source_session"], "writer-correction")
            self.assertEqual(report["scope"]["fresh_allowlisted_profile"], "distractor events not ingested")
            # Project navigation is not an authorization boundary in one owner's DB.
            self.assertEqual(report["scope"]["same_database_show_by_id"], "distractor readable")


if __name__ == "__main__":
    unittest.main()
