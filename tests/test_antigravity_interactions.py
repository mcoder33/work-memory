import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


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
