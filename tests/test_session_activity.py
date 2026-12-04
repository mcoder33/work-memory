import json
import unittest

import test_memory
import session_activity as activity


class ActivityTest(unittest.TestCase):
    def test_published_snapshot_is_complete_atomic_and_owner_scoped(self):
        from unittest.mock import patch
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
