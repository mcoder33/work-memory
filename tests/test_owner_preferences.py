from itertools import permutations
import json
import sqlite3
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

    def test_multiword_project_scope_stays_private_in_global_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {"store": str(root/"store"), "cache": str(root/"cache"), "enabled_at": "2020-01-01"}
            payload = {"hook_event_name": "UserPromptSubmit", "session_id": "codex-1", "turn_id": "turn-1",
                       "prompt": "Запомни, я предпочитаю полевые отчёты в этом учебном проекте"}
            self.assertEqual(prefs.hook(cfg, "codex", payload), {})
            self.assertEqual(prefs.exchange(root/"store", []), [])
            self.assertIsNone(prefs.preference("Запомни для всех: для нашего учебного проекта используй акт"))
            self.assertIsNotNone(prefs.preference("Запомни, я предпочитаю короткие отчёты в небольшой команде"))

    def test_suppresses_legacy_project_preference_in_authority_and_offline_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root/"store"
            records = prefs.exchange(store, [{"client": "codex", "session": "codex-1", "source_id": "native-1",
                "timestamp": "2026-12-04T08:00:00Z", "quote": "Запомни, я предпочитаю полевые отчёты"}])
            records[0]["quote"] += " в этом учебном проекте"
            with sqlite3.connect(store/"state/memory.sqlite3") as db:
                payload = json.loads(db.execute("SELECT payload FROM knowledge").fetchone()[0])
                payload["owner_source"] = records[0]
                db.execute("UPDATE knowledge SET payload=?", (json.dumps(payload),))
            self.assertEqual(prefs.exchange(store, []), [])
            cache = root/"cache"
            cache.mkdir()
            (cache/"current.json").write_text(json.dumps(records))
            cfg = {"ssh_host": "owner", "cache": str(cache), "enabled_at": "2020-01-01"}
            with patch.object(prefs.subprocess, "run", side_effect=OSError("offline")):
                out = prefs.hook(cfg, "codex", {"hook_event_name": "SessionStart", "session_id": "new-reader"})
            ctx = out["hookSpecificOutput"]["additionalContext"]
            self.assertIn("недоступен", ctx)
            self.assertNotIn("полевые отчёты", ctx)

    def test_claude_native_prompt_is_recorded_once_when_its_transcript_arrives(self):
        for native_timestamp in ("2026-12-04T08:59:59Z", "2026-12-04T09:00:01Z"):
            with self.subTest(native_timestamp=native_timestamp), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sid = "claude-native-a"
                log = root/"projects"/"example"/(sid+".jsonl")
                log.parent.mkdir(parents=True)
                cfg = {"store": str(root/"store"), "cache": str(root/"cache"), "enabled_at": "2020-01-01",
                       "transcript_root": str(root/"projects")}
                quote = "Запомни, когда я говорю пряность, я имею в виду кардамон"
                event = {"hook_event_name": "UserPromptSubmit", "session_id": sid, "transcript_path": str(log),
                         "prompt": quote, "preference_timestamp": "2026-12-04T09:00:00Z"}
                prefs.hook(cfg, "claude", event)
                reader = {"hook_event_name": "SessionStart", "session_id": "new-codex-reader"}
                early = prefs.hook(cfg, "codex", reader)["hookSpecificOutput"]["additionalContext"]
                self.assertIn("кардамон [WorkMem claude/pending:", early)
                with sqlite3.connect(root/"store/state/memory.sqlite3") as db:
                    [(original_id,)] = db.execute("SELECT id FROM events").fetchall()
                row = {"sessionId": sid, "uuid": "native-uuid-1", "timestamp": native_timestamp,
                       "type": "user", "message": {"role": "user", "content": quote}}
                log.write_text(json.dumps(row))
                stop = dict(event, hook_event_name="Stop")
                prefs.hook(cfg, "claude", stop)
                [pending] = prefs.exchange(root/"store", [])
                self.assertTrue(pending["source_id"].startswith("pending:"))
                with log.open("a") as f:
                    f.write("\n")
                prefs.hook(cfg, "claude", stop)
                prefs.hook(cfg, "claude", stop)
                active = prefs.exchange(root/"store", [])
                self.assertEqual([r["source_id"] for r in active], ["native-uuid-1"])
                late = prefs.hook(cfg, "codex", dict(reader, session_id="other-clean-reader"))["hookSpecificOutput"]["additionalContext"]
                self.assertIn("кардамон [WorkMem claude/native-uuid-1]", late)
                self.assertNotIn("pending:", late)
                with sqlite3.connect(root/"store/state/memory.sqlite3") as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM knowledge_history").fetchone()[0], 0)
                    [(event_id, source, line)] = db.execute("SELECT id,source,line FROM events").fetchall()
                    self.assertEqual(event_id, original_id)
                    self.assertEqual(json.loads(Path(source).read_text().splitlines()[line-1])["source_id"], "native-uuid-1")
                    self.assertEqual(len(Path(source).read_text().splitlines()), 1)

    def test_antigravity_uses_step_order_for_equal_times_in_one_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {"store": str(root/"store"), "cache": str(root/"cache"), "enabled_at": "2020-01-01"}
            payload = {"hookEventName": "PreInvocation", "conversationId": "antigravity-123",
                       "preference_timestamp": "2026-12-04T09:00:00Z"}
            # Exercise the legacy single-step wire format as well as numeric ordering.
            prefs.hook(cfg, "antigravity", dict(payload, preference_id="step:9",
                       lastUserInput="Запомни, когда я говорю пряность, я имею в виду кардамон"))
            newer = dict(payload, preference_id="step:10",
                         lastUserInput="Исправляю, когда я говорю пряность, я имею в виду куркуму")
            prefs.hook(cfg, "antigravity", newer)
            prefs.hook(cfg, "antigravity", newer)
            out = prefs.hook(cfg, "codex", {"hook_event_name": "SessionStart", "session_id": "new-reader"})
            self.assertIn("куркуму [WorkMem antigravity/step:10]", out["hookSpecificOutput"]["additionalContext"])
            with sqlite3.connect(root/"store/state/memory.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM knowledge_history").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_tied_owner_events_choose_same_winner_in_every_delivery_order(self):
        base = {"client": "antigravity", "session": "reader-alpha", "timestamp": "2026-12-04T09:00:00Z"}
        a9 = dict(base, source_id="step:9", quote="Запомни, когда я говорю пряность, я имею в виду кардамон")
        a10 = dict(base, source_id="step:10", quote="Исправляю, когда я говорю пряность, я имею в виду куркуму")
        b2 = dict(base, session="reader-bravo", source_id="step:2",
                  quote="Исправляю, когда я говорю пряность, я имею в виду паприку")
        codex = dict(b2, client="codex", session="codex-001", source_id="01a21720-65fe-463a-b396-dc473503daf1")
        newer_a9 = dict(a9, timestamp="2026-12-04T09:00:00.000001Z")
        for events, winner in (((a9, a10, b2), b2), ((a9, a10, codex), codex), ((newer_a9, a10, b2), newer_a9)):
            for arrival in permutations(events):
                with (self.subTest(winner=winner["source_id"], arrival=[e["source_id"] for e in arrival]),
                      tempfile.TemporaryDirectory() as tmp):
                    root = Path(tmp)
                    for event in arrival:
                        prefs.exchange(root, [event])
                    _, expected = prefs.validate(winner)
                    self.assertEqual(prefs.exchange(root, []), [expected])
                    self.assertEqual(prefs.exchange(root, list(reversed(arrival))), [expected])

    def test_tied_deferred_candidates_settle_to_same_winner_in_mirror(self):
        quote = "Запомни, когда я говорю пряность, я имею в виду кардамон"
        pending = {"client": "claude", "session": "claude-001", "timestamp": "2026-12-04T09:00:01Z",
                   "source_id": "pending:0123456789abcdef0123456789abcdef", "quote": quote}
        native = dict(pending, source_id="claude-a", timestamp="2026-12-04T08:59:59Z",
                      provisional_source_id=pending["source_id"])
        base = {"client": "antigravity", "session": "reader-alpha", "timestamp": "2026-12-04T09:00:00Z"}
        a9 = dict(base, source_id="step:9", quote="Исправляю, когда я говорю пряность, я имею в виду гвоздику")
        a10 = dict(base, source_id="step:10", quote="Исправляю, когда я говорю пряность, я имею в виду куркуму")
        b2 = dict(base, session="reader-bravo", source_id="step:2",
                  quote="Исправляю, когда я говорю пряность, я имею в виду паприку")
        for arrival in permutations((a9, a10, b2)):
            with self.subTest(arrival=[e["source_id"] for e in arrival]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                vault = root/"mirror-vault"
                vault.mkdir()
                mirror_cfg = {"vault": str(vault), "state": str(root/"mirror-state"), "sources": [], "since": "1970-01-01"}
                config_file = root/"mirror.json"
                config_file.write_text(json.dumps(mirror_cfg))
                cfg = {"store": str(root/"authority"), "cache": str(root/"cache"), "mirror": str(config_file)}
                prefs.refresh(cfg, [pending])
                for event in arrival:
                    self.assertEqual(prefs.refresh(cfg, [event])[0]["source_id"], pending["source_id"])
                _, expected = prefs.validate(b2)
                self.assertEqual(prefs.refresh(cfg, [native]), [expected])
                self.assertEqual(prefs.refresh(cfg, list(reversed(arrival))), [expected])
                mirror = prefs.Memory.read_snapshot(mirror_cfg)
                try:
                    self.assertEqual(prefs.active(mirror.db), [expected])
                finally:
                    mirror.close()

    def test_claude_native_and_provisional_can_arrive_in_either_outbox_order(self):
        for native_first in (True, False):
            with self.subTest(native_first=native_first), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pending = {"client": "claude", "session": "claude-001",
                           "source_id": "pending:0123456789abcdef0123456789abcdef",
                           "timestamp": "2026-12-04T09:00:01Z",
                           "quote": "Запомни, когда я говорю пряность, я имею в виду кардамон"}
                native = dict(pending, source_id="native-001", timestamp="2026-12-04T09:00:00Z",
                              provisional_source_id=pending["source_id"])
                batch = [native, pending] if native_first else [pending, native]
                confirmed = prefs.exchange(root, batch)
                self.assertEqual([r["source_id"] for r in confirmed], ["native-001"])
                self.assertEqual(prefs.exchange(root, batch), confirmed)
                with sqlite3.connect(root/"state/memory.sqlite3") as db:
                    [(source, line)] = db.execute("SELECT source,line FROM events").fetchall()
                    self.assertEqual(json.loads(Path(source).read_text().splitlines()[line-1])["source_id"], "native-001")
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM knowledge_history").fetchone()[0], 0)

    def test_claude_binding_does_not_replace_a_newer_active_preference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending = {"client": "claude", "session": "claude-001",
                       "source_id": "pending:0123456789abcdef0123456789abcdef",
                       "timestamp": "2026-12-04T09:00:01Z",
                       "quote": "Запомни, когда я говорю пряность, я имею в виду кардамон"}
            native = dict(pending, source_id="native-001", timestamp="2026-12-04T09:00:00Z",
                          provisional_source_id=pending["source_id"])
            newer = {"client": "codex", "session": "codex-001", "source_id": "codex-correction-001",
                     "timestamp": "2026-12-04T09:01:00Z",
                     "quote": "Исправляю, когда я говорю пряность, я имею в виду куркуму"}
            prefs.exchange(root, [pending])
            expected = prefs.exchange(root, [newer])
            self.assertEqual(prefs.exchange(root, [native]), expected)
            with sqlite3.connect(root/"state/memory.sqlite3") as db:
                [(history,)] = db.execute("SELECT payload FROM knowledge_history").fetchall()
                item = json.loads(history)
                self.assertEqual(item["owner_source"]["source_id"], "native-001")
                [(source, line)] = db.execute("SELECT source,line FROM events WHERE id=?",
                                              (item["evidence"][0]["event_id"],)).fetchall()
                self.assertEqual(json.loads(Path(source).read_text().splitlines()[line-1])["source_id"], "native-001")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_claude_binding_uses_native_order_regardless_of_competing_delivery(self):
        for native_second, submitted_second, expected in ((0, 2, "codex-b"), (2, 0, "claude-a")):
            for before_binding in (True, False):
                with self.subTest(native_second=native_second, before_binding=before_binding), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    quote = "Запомни, когда я говорю пряность, я имею в виду кардамон"
                    pending = {"client": "claude", "session": "claude-001", "quote": quote,
                               "source_id": "pending:0123456789abcdef0123456789abcdef",
                               "timestamp": f"2026-12-04T09:00:0{submitted_second}Z"}
                    native = dict(pending, source_id="claude-a", timestamp=f"2026-12-04T09:00:0{native_second}Z",
                                  provisional_source_id=pending["source_id"])
                    competitor = {"client": "codex", "session": "codex-001", "source_id": "codex-b",
                                  "timestamp": "2026-12-04T09:00:01Z",
                                  "quote": "Исправляю, когда я говорю пряность, я имею в виду куркуму"}
                    self.assertEqual(prefs.exchange(root, [pending])[0]["source_id"], pending["source_id"])
                    with sqlite3.connect(root/"state/memory.sqlite3") as db:
                        [(original_id,)] = db.execute("SELECT id FROM events").fetchall()
                    for event in (competitor, native) if before_binding else (native, competitor):
                        prefs.exchange(root, [event])
                    self.assertEqual([e["source_id"] for e in prefs.exchange(root, [])], [expected])
                    with sqlite3.connect(root/"state/memory.sqlite3") as db:
                        source, line = db.execute("SELECT source,line FROM events WHERE id=?", (original_id,)).fetchone()
                        self.assertEqual(json.loads(Path(source).read_text().splitlines()[line-1])["source_id"], "claude-a")

    def test_two_pending_claude_sessions_and_codex_converge_after_both_native_rows(self):
        for native_seconds, expected in (((1, 4), "claude-b"), ((0, 1), "codex-c")):
            for arrival in permutations(("A", "B", "C")):
                with self.subTest(native_seconds=native_seconds, arrival=arrival), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    base = {"client": "claude", "timestamp": "2026-12-04T09:00:05Z"}
                    first = dict(base, session="claude-001", source_id="pending:0123456789abcdef0123456789abcdef",
                                 quote="Запомни, когда я говорю пряность, я имею в виду кардамон")
                    second = dict(base, session="claude-002", source_id="pending:1123456789abcdef0123456789abcdef",
                                  quote="Исправляю, когда я говорю пряность, я имею в виду паприку")
                    reactions = {"A": dict(first, source_id="claude-a", provisional_source_id=first["source_id"],
                                           timestamp=f"2026-12-04T09:00:0{native_seconds[0]}Z"),
                                 "B": dict(second, source_id="claude-b", provisional_source_id=second["source_id"],
                                           timestamp=f"2026-12-04T09:00:0{native_seconds[1]}Z"),
                                 "C": {"client": "codex", "session": "codex-001", "source_id": "codex-c",
                                       "timestamp": "2026-12-04T09:00:02Z",
                                       "quote": "Исправляю, когда я говорю пряность, я имею в виду куркуму"}}
                    for pending in (first, second):
                        self.assertEqual(prefs.exchange(root, [pending])[0]["source_id"], pending["source_id"])
                    with sqlite3.connect(root/"state/memory.sqlite3") as db:
                        published = {session: event_id for session, event_id in db.execute("SELECT session,id FROM events")}
                    for name in arrival:
                        prefs.exchange(root, [reactions[name]])
                    self.assertEqual(prefs.exchange(root, [reactions[n] for n in reversed(arrival)])[0]["source_id"], expected)
                    with sqlite3.connect(root/"state/memory.sqlite3") as db:
                        bound = {}
                        for session, event_id, source, line in db.execute("SELECT session,id,source,line FROM events"):
                            if session in published:
                                evidence = json.loads(Path(source).read_text().splitlines()[line-1])
                                bound[evidence["source_id"]] = event_id
                        self.assertEqual(set(bound), {"claude-a", "claude-b"})
                        self.assertEqual(set(bound.values()), set(published.values()))

    def test_mirror_uses_authoritative_winner_after_provisional_clock_moves_back(self):
        for previously_seen in (True, False):
            with self.subTest(previously_seen=previously_seen), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                vault = root/"mirror-vault"
                vault.mkdir()
                mirror_cfg = {"vault": str(vault), "state": str(root/"mirror-state"), "sources": [], "since": "1970-01-01"}
                config_file = root/"mirror.json"
                config_file.write_text(json.dumps(mirror_cfg))
                cfg = {"store": str(root/"authority"), "cache": str(root/"cache"), "mirror": str(config_file)}
                pending = {"client": "claude", "session": "claude-001", "timestamp": "2026-12-04T09:00:02Z",
                           "source_id": "pending:0123456789abcdef0123456789abcdef",
                           "quote": "Запомни, когда я говорю пряность, я имею в виду кардамон"}
                native = dict(pending, source_id="claude-a", timestamp="2026-12-04T09:00:00Z",
                              provisional_source_id=pending["source_id"])
                newer = {"client": "codex", "session": "codex-001", "source_id": "codex-b",
                         "timestamp": "2026-12-04T09:00:01Z",
                         "quote": "Исправляю, когда я говорю пряность, я имею в виду куркуму"}
                if previously_seen:
                    prefs.refresh(cfg, [newer])
                self.assertEqual(prefs.refresh(cfg, [pending])[0]["source_id"], pending["source_id"])
                if not previously_seen:
                    self.assertEqual(prefs.refresh(cfg, [newer])[0]["source_id"], pending["source_id"])
                authority = prefs.refresh(cfg, [native])
                self.assertEqual(authority[0]["source_id"], "codex-b")
                mirror = prefs.Memory.read_snapshot(mirror_cfg)
                try:
                    self.assertEqual(prefs.active(mirror.db), authority)
                finally:
                    mirror.close()

    def test_provisional_retains_only_the_best_confirmed_competitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending = {"client": "claude", "session": "claude-001", "timestamp": "2026-12-04T09:00:05Z",
                       "source_id": "pending:0123456789abcdef0123456789abcdef",
                       "quote": "Запомни, когда я говорю пряность, я имею в виду кардамон"}
            native = dict(pending, source_id="claude-a", timestamp="2026-12-04T09:00:00Z",
                          provisional_source_id=pending["source_id"])
            prefs.exchange(root, [pending])
            for second, spice in ((2, "куркуму"), (3, "паприку"), (1, "гвоздику")):
                competitor = {"client": "codex", "session": "codex-001", "source_id": f"codex-{second}",
                              "timestamp": f"2026-12-04T09:00:0{second}Z",
                              "quote": f"Исправляю, когда я говорю пряность, я имею в виду {spice}"}
                self.assertEqual(prefs.exchange(root, [competitor])[0]["source_id"], pending["source_id"])
            with sqlite3.connect(root/"state/memory.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM owner_deferred_preferences").fetchone()[0], 1)
            self.assertEqual(prefs.exchange(root, [native])[0]["source_id"], "codex-3")
            with sqlite3.connect(root/"state/memory.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM owner_deferred_preferences").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)
