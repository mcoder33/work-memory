import json
import unittest

import test_memory


class TaskHandoffTest(unittest.TestCase):
    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user
    final = test_memory.MemoryTest.final

    def test_task_finds_older_questions_and_later_decision_by_ticket(self):
        self.log.write_text(self.log.read_text().replace('"vscode"', '"antigravity"'))
        self.user("Оцени DEMO-42A7")
        origin = {"file": "/synthetic/transcript_full.jsonl", "step": 12}
        self.write("event_msg", {"type": "workmem_interaction", "interaction": {
            "kind": "question", "questions": [{"question": "Архив?", "options": ["Кварц", "Янтарь"]}],
            "origin": origin}})
        self.user("Архив исключаем")
        self.final("Итого два часа")
        self.user("Перейти к DEMO-42A71")
        self.final("Совершенно другая задача")
        self.memory.sync()
        result = self.memory.task("demo-42a7")
        self.assertEqual([s["id"] for s in result["sessions"]], ["session-0001"])
        s = result["sessions"][0]
        self.assertIn("Архив исключаем", [e["text"] for e in s["recent"]])
        self.assertEqual(s["interaction"]["origin"], origin)
        self.assertEqual(s["interaction"]["questions"][0]["options"], ["Кварц", "Янтарь"])
        found = self.memory.find("Кварц", project="pilot")
        self.assertTrue(any(e.get("origin") == origin and e.get("event_id") for e in found))
        self.assertEqual(self.memory.task("DEMO-42A7", match="Янтарь")["sessions"][0]["question"]["origin"], origin)
        self.assertNotIn("другая задача", json.dumps(s, ensure_ascii=False))
        self.assertEqual(self.memory.task("DEMO-42A7", after=result["cursor"])["sessions"], [])
        page = self.memory.task("DEMO-42A7", after=0, limit=2)
        self.assertTrue(page["has_more"])
        next_page = self.memory.task("DEMO-42A7", after=page["cursor"], limit=2)
        self.assertFalse(next_page["has_more"])
        self.assertEqual(next_page["cursor"], result["cursor"])
        self.assertEqual(self.memory.task("DEMO-42A7", project="elsewhere")["sessions"], [])
        self.config["include_projects"] = ["elsewhere"]
        self.assertEqual(self.memory.task("DEMO-42A7")["sessions"], [])

    def test_project_mail_receipt_and_retry(self):
        from project_mail import ProjectMail
        self.config["mail_peers"] = {"pilot": {"writer": "claude-session", "reader": "codex-session"}}
        box = ProjectMail(self.memory, "pilot")
        sent = box.send("writer", "reader", "run-001", "Проверь отчёт", "reports/test.json")
        self.assertEqual(sent["status"], "queued")
        with self.assertRaises(ValueError):
            box.ack("reader", "run-001")
        self.assertEqual(box.pull("reader")[0]["status"], "delivered")
        self.assertEqual(box.pull("reader")[0]["id"], "run-001")
        with self.assertRaises(ValueError):
            box.ack("writer", "run-001")
        self.assertEqual(box.ack("reader", "run-001")["status"], "acknowledged")
        self.assertEqual(box.send("writer", "reader", "run-001", "Проверь отчёт", "reports/test.json")["status"], "acknowledged")
        self.assertEqual(box.pull("reader"), [])
        with self.assertRaises(ValueError):
            box.send("writer", "reader", "run-001", "Другое поручение", "")
        with self.assertRaises(ValueError):
            box.send("writer", "unknown", "run-002", "hello", "")
        with self.assertRaises(ValueError):
            ProjectMail(self.memory, "other")
        reverse = box.send("reader", "writer", "reply-001", "Проверено", "")
        self.assertEqual(reverse["recipient"], "writer")
