import importlib.util
import json
import shlex
import sqlite3
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import owner_preferences


SCRIPT = Path(__file__).resolve().parents[1] / "integrations/antigravity/hooks/antigravity_hook.py"
spec = importlib.util.spec_from_file_location("agy_adapter", SCRIPT)
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


class InteractionTest(unittest.TestCase):
    def test_native_questions_result_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "transcript.jsonl"
            questions = [{"question": "Архив?", "options": ["Кварц", "Янтарь"]}]
            rows = [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>DEMO-42</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "thinking": "PRIVATE",
                 "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps(questions)}}]},
                {"type": "GENERIC", "source": "MODEL", "content": "Created At: now\nA1: User Skipped"},
                {"type": "GENERIC", "source": "MODEL", "content": "A1: unrelated tool output"},
            ]
            for i, row in enumerate(rows):
                row.update(step_index=i, created_at=f"2026-12-04T00:00:0{i}Z", status="DONE")
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            state = {"exported_steps": []}
            entries = adapter.parse_transcript(path)
            self.assertEqual(adapter.export_session(root, "s", tmp, entries, state), 3)
            self.assertEqual(adapter.export_session(root, "s", tmp, entries, state), 0)
            raw = (root / "antigravity-sessions/ag-s.jsonl").read_text()
            self.assertNotIn("PRIVATE", raw)
            self.assertNotIn("unrelated", raw)
            interactions = [d["payload"]["interaction"] for d in map(json.loads, raw.splitlines())
                            if "interaction" in d["payload"]]
            self.assertEqual(interactions[0]["questions"], questions)
            self.assertEqual(interactions[0]["origin"]["line"], 2)
            self.assertEqual(interactions[1]["kind"], "skipped")
            self.assertEqual(interactions[1]["question_step"], 1)
            rows[2]["content"] = "A1: Янтарь"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.assertEqual(adapter.parse_transcript(path)[2][3]["kind"], "answer")

    def test_owner_collects_late_native_prompt_even_after_a_new_user_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = root/"owner.json"
            owner_cfg = {"store": str(root/"authority"), "cache": str(root/"cache"), "enabled_at": "2020-01-01"}
            owner.write_text(json.dumps(owner_cfg))
            project = root/"config.json"
            project.write_text(json.dumps({"state": str(root/"state"), "owner_preferences": str(owner)}))
            script = root/".local/bin/workmem-owner"
            script.parent.mkdir(parents=True)
            script.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, owner_preferences.__file__]) + ' "$@"\n')
            script.chmod(0o700)
            path = root/"transcript.jsonl"
            sid = "antigravity-native-late-abc"
            quote = "Запомни, когда я говорю пряность, я имею в виду кардамон"
            unrelated = "Следующий обычный вопрос"
            payload = {"conversationId": sid, "cwd": str(root), "transcriptPath": str(path)}

            def append(step, text):
                row = {"step_index": step, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                       "created_at": f"2026-12-04T09:00:0{step}Z", "content": text}
                with path.open("a") as f:
                    f.write(json.dumps(row) + "\n")

            def handle(event, prompt=""):
                return adapter.handle(dict(payload, hookEventName=event, lastUserInput=prompt), project, root/"unused-cli")

            with (patch.object(adapter.Path, "home", return_value=root),
                  patch.object(adapter, "run_sync"), patch.object(adapter, "build_context", return_value="")):
                append(1, "Начальный вопрос")
                handle("SessionStart")
                handle("PreInvocation", quote)
                handle("Stop", quote)
                self.assertEqual(owner_preferences.exchange(root/"authority", []), [])
                append(2, quote)
                append(3, unrelated)
                with patch.object(adapter.subprocess, "run", side_effect=OSError("owner adapter offline")):
                    handle("PreInvocation", unrelated)
                self.assertEqual(owner_preferences.exchange(root/"authority", []), [])
                self.assertEqual(handle("PreInvocation", unrelated), {})
                handle("Stop", unrelated)
                handle("SessionStart")
            records = owner_preferences.exchange(root/"authority", [])
            self.assertEqual([(r["source_id"], r["quote"]) for r in records], [("step:2", quote)])
            with sqlite3.connect(root/"authority/state/memory.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM applied_operations").fetchone()[0], 1)
