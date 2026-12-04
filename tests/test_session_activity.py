import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_memory
import session_activity as activity


class ActivityTest(unittest.TestCase):
    def test_published_snapshot_is_complete_atomic_and_owner_scoped(self):
        import sqlite3

        self.user("Обсуди papaya-go")
        self.final("Первый вывод")
        self.memory.sync()
        activity.publish_snapshot(self.memory)
        with patch.object(
            type(self.memory),
            "read_snapshot",
            side_effect=sqlite3.OperationalError("unable to open database file"),
        ):
            old = activity.open_reader(self.config)
            try:
                self.final("Новый вывод")
                self.memory.sync()
                activity.publish_snapshot(self.memory)
                self.assertEqual(
                    activity.lookup(old, "papaya go")[0]["last_event"]["text"],
                    "Первый вывод",
                )
                reader = activity.open_reader(self.config)
                try:
                    self.assertTrue(reader.activity_snapshot_at)
                    item = activity.lookup(reader, "papaya go")[0]
                    self.assertEqual(
                        activity.published_item(reader, item["last_event"]["id"])[
                            "text"
                        ],
                        "Новый вывод",
                    )
                    self.assertEqual(
                        activity.published_item(reader, item["id"])["type"], "session"
                    )
                    with self.assertRaises(ValueError):
                        activity.published_item(reader, "unrelated-private-knowledge")
                    self.assertEqual(
                        activity.lookup(reader, "papaya go")[0]["last_event"]["text"],
                        "Новый вывод",
                    )
                    self.assertFalse(
                        reader.db.execute(
                            "SELECT 1 FROM sqlite_schema WHERE name='knowledge'"
                        ).fetchone()
                    )
                finally:
                    reader.db.close()
            finally:
                old.db.close()
            self.config["include_projects"] = ["other"]
            activity.publish_snapshot(self.memory)
            restricted = activity.open_reader(self.config)
            try:
                self.assertEqual(
                    restricted.db.execute("SELECT count(*) FROM sessions").fetchone()[
                        0
                    ],
                    0,
                )
            finally:
                restricted.db.close()

    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user
    final = test_memory.MemoryTest.final

    def test_keyless_lookup_matches_command_directory_and_keeps_scope(self):
        self.user("Проверь релиз")
        self.write(
            "response_item",
            {
                "type": "custom_tool_call",
                "name": "exec",
                "input": 'await tools.exec_command({workdir:"/tmp/kaktus-go/.worktree/qa",cmd:"irrelevant"})',
            },
        )
        self.final("Проверено")
        self.memory.sync()
        result = activity.lookup(
            self.memory, "нужно пойти в кактус го, глянь кодекс там работает"
        )
        self.assertEqual([x["id"] for x in result], ["session-0001"])
        self.assertEqual(result[0]["match"], "workdir")
        self.assertEqual(result[0]["last_event"]["text"], "Проверено")
        self.assertEqual(result[0]["turn_state"], "completed")
        self.assertEqual(
            activity.lookup(self.memory, "кактус го", project="elsewhere"), []
        )
        self.config["include_projects"] = ["elsewhere"]
        self.assertEqual(activity.lookup(self.memory, "кактус го"), [])

    def test_backfills_a_previously_imported_session(self):
        self.user("Сверь результат")
        self.write(
            "response_item",
            {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps(
                    {"workdir": "/tmp/berry-go", "cmd": "whatever"}
                ),
            },
        )
        self.memory.sync()
        with self.memory.db:
            self.memory.db.execute("DELETE FROM activity_dirs")
        activity.backfill(self.memory)
        self.assertEqual(
            activity.lookup(self.memory, "berry go")[0]["match"], "workdir"
        )

    def test_workdir_example_inside_code_or_shell_text_is_not_activity(self):
        self.user("Проверь справку")
        body = (
            "const example = "
            + json.dumps('tools.exec_command({workdir:"/tmp/fake-go"})')
            + "; await tools.exec_command({cmd:"
            + json.dumps("echo 'workdir:\"/tmp/other-go\"'")
            + ',workdir:"/tmp/real-go"}) /* tools.exec_command({workdir:"/tmp/comment-go"}) */'
        )
        self.write(
            "response_item", {"type": "custom_tool_call", "name": "exec", "input": body}
        )
        self.memory.sync()
        self.assertEqual(activity.lookup(self.memory, "fake-go"), [])
        self.assertEqual(activity.lookup(self.memory, "other-go"), [])
        self.assertEqual(activity.lookup(self.memory, "comment-go"), [])
        self.assertEqual(activity.lookup(self.memory, "real-go")[0]["match"], "workdir")

    def test_titles_mentions_and_unrelated_turns(self):
        self.user("Проверь расчёт")
        self.write(
            "response_item",
            {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps({"workdir": "/tmp/citrus-go"}),
            },
        )
        self.final("Расчёт проверен")
        self.user("Теперь обсудим планшет")
        self.final("Ответ про экран планшета")
        self.memory.sync()
        candidate = activity.lookup(self.memory, "citrus go")[0]
        self.assertEqual(candidate["subject_event"]["text"], "Расчёт проверен")
        self.assertEqual(candidate["last_event"]["text"], "Ответ про экран планшета")

    def test_archived_session_keeps_event_id_cursor_and_source(self):
        archive = self.root / "archived_sessions"
        archive.mkdir()
        self.config["sources"].append(str(archive))
        self.user("Check the release")
        self.write("response_item", {
            "type": "function_call", "name": "exec_command",
            "arguments": json.dumps({"workdir": "/tmp/citrus-go"}),
        })
        self.final("Release verified")
        self.memory.sync()
        original_source = self.log
        original = self.memory.show(activity.lookup(self.memory, "citrus go")[0]["subject_event"]["id"])
        old_cursor = tuple(self.memory.db.execute("SELECT * FROM cursors WHERE path=?", (str(original_source),)).fetchone())
        self.log = original_source.rename(archive / original_source.name)
        self.assertEqual(self.memory.sync()["added_events"], 0)
        relocated = self.memory.show(original["id"])
        self.assertEqual(relocated, {**original, "source": str(self.log)})
        raw = json.loads(self.log.read_text().splitlines()[relocated["line"] - 1])
        self.assertEqual(raw["payload"]["last_agent_message"], relocated["text"])
        self.assertEqual(activity.lookup(self.memory, "citrus go")[0]["subject_event"]["id"], original["id"])
        with patch.object(Path, "open", side_effect=Path.open, autospec=True) as opener:
            self.assertEqual(self.memory.sync()["added_events"], 0)
        self.assertFalse(any(call.args[0] == self.log for call in opener.call_args_list))

        # Legacy sync knew the archive path but kept the events at the old path.
        with self.memory.db:
            self.memory.db.execute("UPDATE events SET source=? WHERE session=?", (str(original_source), original["session"]))
            self.memory.db.execute("INSERT INTO cursors VALUES(?,?,?,?,?,?,?)", old_cursor)
        self.assertEqual(self.memory.sync()["added_events"], 0)
        self.assertEqual(self.memory.show(original["id"]), relocated)

        self.user("Next subject")
        self.final("Next result")
        self.assertEqual(self.memory.sync()["added_events"], 2)
        session = activity.lookup(self.memory, "citrus go")[0]
        self.assertEqual(session["subject_event"]["id"], original["id"])
        self.assertEqual(session["last_event"]["text"], "Next result")

    def test_archive_copy_preserves_known_source_until_original_disappears(self):
        archive = self.root / "archived_sessions"
        archive.mkdir()
        self.config["sources"].append(str(archive))
        self.user("Source is visible")
        self.memory.sync()
        original = self.memory.session_events("session-0001")[0]
        copy = archive / self.log.name
        copy.write_bytes(self.log.read_bytes())
        self.assertNotEqual(self.log.stat().st_ino, copy.stat().st_ino)
        self.assertEqual(self.memory.sync()["added_events"], 0)
        self.assertEqual(self.memory.show(original["id"])["source"], str(self.log))
        self.log.unlink()
        self.assertEqual(self.memory.sync()["added_events"], 0)
        self.assertEqual(self.memory.show(original["id"]), {"type": "event", **dict(original), "source": str(copy)})

    def test_native_turn_context_before_and_after_user_matches_that_turn(self):
        import sqlite3

        self.write("event_msg", {"type": "task_started"})
        self.write("turn_context", {"cwd": "/tmp/first-go"})
        self.user("First request")
        self.final("First outcome")
        self.write("event_msg", {"type": "task_started"})
        self.write("turn_context", {"cwd": "/tmp/before-go"})
        self.user("Second request")
        self.write("turn_context", {"cwd": "/tmp/after-go"})
        self.memory.sync()
        for target, answer in (("first go", "First outcome"), ("before go", "Second request"), ("after go", "Second request")):
            with self.subTest(target=target):
                item = activity.lookup(self.memory, target)[0]
                self.assertEqual(item["subject_event"]["text"], answer)

        self.final("Second outcome")
        self.write("event_msg", {"type": "task_started"})
        self.user("Third request")
        self.final("Third outcome")
        self.memory.sync()
        for target, answer in (("first go", "First outcome"), ("before go", "Second outcome"), ("after go", "Second outcome")):
            with self.subTest(target=target):
                item = activity.lookup(self.memory, target)[0]
                self.assertEqual(item["subject_event"]["text"], answer)
                self.assertEqual(item["last_event"]["text"], "Third outcome")

        activity.publish_snapshot(self.memory)
        with patch.object(type(self.memory), "read_snapshot", side_effect=sqlite3.OperationalError("unable to open database file")):
            reader = activity.open_reader(self.config)
            try:
                self.assertEqual(activity.lookup(reader, "before go")[0]["subject_event"]["text"], "Second outcome")
            finally:
                reader.db.close()

    def test_workdir_evidence_stops_at_aborted_and_service_turns(self):
        self.user("Old request")
        self.final("Old result")
        self.write("event_msg", {"type": "task_started"})
        self.write("turn_context", {"cwd": "/tmp/aborted-go"})
        self.write("event_msg", {"type": "turn_aborted"})
        self.write("event_msg", {"type": "task_started"})
        self.user("Good request")
        self.write("response_item", {
            "type": "function_call", "name": "exec_command",
            "arguments": json.dumps({"workdir": "/tmp/active-go"}),
        })
        self.write("event_msg", {"type": "turn_aborted"})
        self.write("event_msg", {"type": "task_started"})
        self.write("turn_context", {"cwd": "/tmp/service-go"})
        self.user("[work-memory maintenance]")
        self.final("Suppressed result")
        self.write("event_msg", {"type": "task_started"})
        self.user("New unrelated request")
        self.final("New unrelated result")
        self.memory.sync()
        self.assertIsNone(activity.lookup(self.memory, "aborted go")[0]["subject_event"])
        self.assertIsNone(activity.lookup(self.memory, "service go")[0]["subject_event"])
        self.assertEqual(activity.lookup(self.memory, "active go")[0]["subject_event"]["text"], "Good request")

    def test_existing_cursor_rebuilds_turn_evidence_without_rewriting_events(self):
        self.user("First request")
        self.final("First answer")
        self.write("event_msg", {"type": "task_started"})
        self.write("turn_context", {"cwd": "/tmp/migration-go"})
        self.user("Next request")
        self.final("Next answer")
        self.memory.sync()
        original = list(map(dict, self.memory.session_events("session-0001")))
        with self.memory.db:
            self.memory.db.execute("DROP TABLE activity_markers")
        self.memory.close()
        self.memory = test_memory.Memory(self.config)
        self.assertEqual(self.memory.sync()["added_events"], 0)
        self.assertEqual(list(map(dict, self.memory.session_events("session-0001"))), original)
        self.assertEqual(activity.lookup(self.memory, "migration go")[0]["subject_event"]["id"], original[-1]["id"])

    def test_topic_mentions_and_titles(self):
        self.user("Проверка strawberry-kit")
        self.final("готово")
        self.memory.sync()
        self.assertEqual(
            activity.lookup(self.memory, "strawberry kit")[0]["match"], "mention"
        )
        self.assertFalse(activity.lookup(self.memory, "strawberry kittens"))
        with self.memory.db:
            self.memory.db.execute(
                "INSERT OR REPLACE INTO activity_titles VALUES(?,?)",
                ("session-0001", "Приёмка Violet Box"),
            )
        self.assertEqual(
            activity.lookup(self.memory, "violet box")[0]["match"], "title"
        )
