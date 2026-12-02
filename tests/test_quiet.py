import unittest
import test_memory
from work_memory import QUIET_POLICY, trivial_knowledge
from memory_hooks import context_text
from background import Background


class QuietTest(unittest.TestCase):
    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user
    final = test_memory.MemoryTest.final
    result = test_memory.MemoryTest.result
    knowledge = test_memory.MemoryTest.knowledge

    def enable(self):
        self.config['quiet_writes'] = True
        self.user('Используй очередь с ограничением 32 задачи; сервер отклоняет превышение.')

    def test_ack_rejected_without_losing_events_or_advancing_cursor(self):
        self.enable()
        result = self.result()
        item = self.knowledge()
        item['body'] = 'Принято!'
        result['knowledge'] = [item]
        with self.assertRaisesRegex(ValueError, 'подтверждение'):
            self.memory.consolidate(result)
        self.assertEqual(self.memory.db.execute('select through_seq from sessions').fetchone()[0], 0)
        self.assertEqual(len(self.memory.session_events('session-0001')), 1)
        result['knowledge'] = []
        receipt = self.memory.consolidate(result)
        self.assertEqual(receipt, self.memory.consolidate(result))

    def test_exact_duplicate_existing_key_rejected(self):
        self.enable()
        result = self.result()
        item = self.knowledge()
        result['knowledge'] = [item]
        self.memory.consolidate(result)
        self.user('Дополнительное подтверждение того же решения')
        result = self.result()
        duplicate = dict(item, key='other-route')
        duplicate['body'] = '  Выбрали маршрут  '
        result['knowledge'] = [duplicate]
        with self.assertRaisesRegex(ValueError, 'route-decision'):
            self.memory.consolidate(result)
        self.assertEqual(self.memory.db.execute('select count(*) from knowledge').fetchone()[0], 1)

    def test_same_batch_duplicate_and_unique_fact(self):
        self.enable()
        result = self.result()
        item = self.knowledge()
        result['knowledge'] = [item, dict(item, key='other-route')]
        with self.assertRaisesRegex(ValueError, 'Дубль'):
            self.memory.consolidate(result)
        self.assertEqual(self.memory.db.execute('select count(*) from knowledge').fetchone()[0], 0)
        item['body'] = 'Нет, очередь ограничена 32 задачами.'
        result['knowledge'] = [item]
        self.memory.consolidate(result)
        self.assertFalse(trivial_knowledge(item['body']))
        self.user('Различаем регистр идентификаторов')
        result = self.result()
        distinct = dict(item, key='case-sensitive-fact', body='Нет, очередь ограничена 32 ЗАДАЧАМИ.')
        result['knowledge'] = [distinct]
        self.memory.consolidate(result)
        self.assertEqual(self.memory.db.execute('select count(*) from knowledge').fetchone()[0], 2)

    def test_excluded_service_notes_keep_files_and_restore_search(self):
        folder = self.vault / 'Телеметрия'
        folder.mkdir()
        note = folder / 'Дашборд.md'
        note.write_text('Уникальнаятелеметрия 345')
        self.memory.index()
        self.assertIsNotNone(self.memory.db.execute('select path from documents where path=?', ('Телеметрия/Дашборд.md',)).fetchone())
        self.config['exclude_note_paths'] = ['Телеметрия']
        self.memory.index()
        self.memory.index()
        self.assertIsNone(self.memory.db.execute('select path from documents where path=?', ('Телеметрия/Дашборд.md',)).fetchone())
        self.assertEqual(self.memory.db.execute("select count(*) from search where search match 'Уникальнаятелеметрия'").fetchone()[0], 0)
        self.assertEqual(note.read_text(), 'Уникальнаятелеметрия 345')
        self.config['exclude_note_paths'] = []
        self.memory.index()
        self.assertEqual(self.memory.db.execute("select count(*) from search where search match 'Уникальнаятелеметрия'").fetchone()[0], 1)

    def test_policy_on_all_real_entry_points(self):
        self.enable()
        self.memory.sync()
        packet = self.memory.packet()
        self.assertIn(QUIET_POLICY, packet['write_policy'])
        text = context_text(self.memory, {'cwd': '/projects/pilot', 'session_id': 'session-0001'})
        self.assertIn(QUIET_POLICY, text)
        prompt, _ = Background(self.config).prepare(packet, self.memory)
        self.assertIn(QUIET_POLICY, prompt)
