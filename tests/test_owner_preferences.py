import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import owner_preferences as prefs


class OwnerPreferencesTest(unittest.TestCase):
    def test_syncs_new_and_existing_owner_sessions_with_openable_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            event = {"client":"claude","session":"native-abc","source_id":"event-01",
                     "quote":"Запомни, я предпочитаю зелёный цвет","timestamp":"2026-12-04T10:00:00Z"}
            prefs.exchange(root,[event])
            cfg = {"state":str(root/"state"),"vault":str(root/"vault"),"sources":[],"since":"1970-01-01"}
            memory = prefs.Memory(cfg)
            try:
                memory.sync()
                row = memory.db.execute("SELECT id,source,line FROM events").fetchone()
                self.assertEqual(json.loads(Path(row["source"]).read_text().splitlines()[row["line"]-1])["source_id"],"event-01")
                with memory.db:
                    memory.db.execute("UPDATE sessions SET source='claude:native-abc/event-01'")
                    memory.db.execute("UPDATE events SET source='claude:native-abc/event-01',line=1")
            finally:
                memory.close()
            memory = prefs.Memory(cfg)
            try:
                memory.sync()
                fixed=memory.show(row["id"])
                self.assertTrue(Path(fixed["source"]).is_file())
                self.assertEqual(fixed["text"],event["quote"])
                self.assertEqual(len(Path(fixed["source"]).read_text().splitlines()),1)
            finally:
                memory.close()

    def test_pending_write_is_retried_after_disconnection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {"cache": str(root/"cache"), "ssh_host": "owner", "enabled_at":"2020-01-01"}
            event = {"client":"codex","session":"test-123","quote":"Запомни, я предпочитаю короткие отчёты",
                     "source_id":"source-1","timestamp":"2026-12-04T09:00:00Z"}
            with patch.object(prefs.subprocess, "run", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    prefs.refresh(cfg,[event])
            self.assertEqual(len(list((root/"cache/pending").glob("*.json"))), 1)
            def exchange_on_owner(argv, **kwargs):
                self.assertNotIn(event["quote"], " ".join(argv))
                return SimpleNamespace(stdout=json.dumps(prefs.exchange(root/"authority", json.loads(kwargs["input"]))))
            with patch.object(prefs.subprocess, "run", side_effect=exchange_on_owner):
                self.assertEqual(prefs.refresh(cfg,[])[0]["source_id"], "source-1")
            self.assertFalse(list((root/"cache/pending").glob("*.json")))

    def test_clients_receive_same_owner_event_and_project_prompt_stays_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {"store": str(root/"authority"), "cache": str(root/"cache"), "enabled_at":"2020-01-01",
                   "transcript_root": str(root/"projects")}
            prompt = "запомни когда я говорю вымышленный маяк я имею в виду абрикос"
            human = {"hook_event_name":"UserPromptSubmit","session_id":"synthetic-author","prompt":prompt,
                     "preference_timestamp":"2026-12-04T12:00:00Z","preference_id":"event-88"}
            prefs.hook(cfg,"claude",human)
            for client in ("claude","codex","antigravity"):
                payload = {"hookEventName":"SessionStart","conversationId":"different-reader"}
                out = json.dumps(prefs.hook(cfg, client, payload), ensure_ascii=False)
                self.assertIn("абрикос",out)
                self.assertIn("event-88",out)
            prefs.hook(cfg,"codex",dict(human,prompt="Запомни Ящик проекта: другой"))
            prefs.hook(cfg,"codex",dict(human,prompt="запомни для всех: другая настройка",agent_id="child"))
            self.assertEqual(len(prefs.exchange(root/"authority",[])),1)

    def test_explicit_personal_meaning_and_private_negatives(self):
        rule = prefs.preference("запомни когда я говорю северный мост я имею ввиду черновой расчёт")
        self.assertTrue(rule)
        key, body = rule
        self.assertIn("черновой расчёт", body)
        self.assertEqual(key, prefs.preference("Запомни, когда я говорю «северный мост», я имею в виду другое")[0])
        self.assertIsNotNone(prefs.preference("Запомни, я предпочитаю короткие ответы"))
        for text in ["Запомни Ящик проекта: карта", "запомни что прод на vm", "Друг сказал: запомни, я люблю яблоки",
                     "Запомни для себя в этом проекте маршрут", "запомни когда я говорю порт, пароль: secret",
                     "Запомни: в этом проекте я предпочитаю тестовый ключ", "вот цитата:\nзапомни для всех: тест"]:
            self.assertIsNone(prefs.preference(text), text)

    def test_newer_correction_wins_and_retries_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = {"client":"claude","session":"sample-001","timestamp":"2026-12-04T10:00:00Z",
                     "quote":"запомни когда я говорю проверка я имею ввиду компиляцию"}
            later = dict(first, timestamp="2026-12-04T11:00:00Z",
                         quote="Запомни, когда я говорю проверка, я имею в виду тесты")
            prefs.exchange(root, [first])
            current = prefs.exchange(root, [later, first])
            self.assertEqual([r["quote"] for r in current], [later["quote"]])
            self.assertEqual(prefs.exchange(root, [later]), current)
            self.assertEqual(prefs.exchange(root, []), current)

    def test_queued_human_input_and_tool_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp); sid = "claude-test-123"; root = home/"projects"/"example"; root.mkdir(parents=True)
            path = root/(sid+".jsonl"); quote = "Запомни когда я говорю привет я имею в виду начало"
            attachment = dict(type="queued_command", origin={"kind":"human"}, humanTurn=True, commandMode="prompt",
                              typed=quote, source_uuid="native-human-1", timestamp="2026-12-04T10:00:00Z")
            base = dict(sessionId=sid, isSidechain=False)
            path.write_text("\n".join(json.dumps(x) for x in [
                dict(base,type="user",message={"role":"user","content":[{"type":"tool_result","content":quote}]}),
                dict(base,type="attachment",attachment=dict(attachment,origin={"kind":"agent"})),
                dict(base,type="attachment",attachment=attachment)])+"\n")
            rows, end = prefs.claude_rows(path, sid, 0, home/"projects")
            self.assertEqual([r["source_id"] for r in rows], ["native-human-1"])
            self.assertEqual(rows[0]["quote"], quote)
            self.assertEqual(prefs.claude_rows(path, sid, end, home/"projects")[0], [])
