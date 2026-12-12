import argparse
from contextlib import closing
import json
import unittest

import test_memory
from work_memory import Memory
import handoff


class HandoffTest(unittest.TestCase):
    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user
    result = test_memory.MemoryTest.result

    def run_command(self, *argv, memory=None):
        parser = argparse.ArgumentParser()
        handoff.register(parser.add_subparsers(dest='command'))
        return handoff.run(memory or self.memory, parser.parse_args(argv))

    def test_bookmark_is_idempotent_and_handoff_only_contains_selected_sources(self):
        self.user('Секретный шум не выбирать')
        self.user('Важное решение с основанием')
        self.memory.consolidate(self.result())
        events = self.memory.session_events('session-0001')
        first = self.run_command('bookmark', events[1]['id'])
        self.assertEqual(first, self.run_command('bookmark', events[1]['id']))
        self.assertEqual(self.memory.db.execute('SELECT COUNT(*) FROM bookmarks').fetchone()[0], 1)
        preview = self.run_command('handoff', 'session-0001')
        self.assertTrue(preview['preview'])
        self.assertEqual([x['id'] for x in preview['events']], [events[1]['id']])
        self.assertNotIn('Секретный шум', json.dumps(preview, ensure_ascii=False))
        self.assertEqual(preview['summary']['goal'], 'Восстановить доставку')
        selected = self.run_command('handoff', 'session-0001', '--selected-only', '--include', events[0]['id'])
        self.assertIsNone(selected['summary'])
        self.assertEqual([x['id'] for x in selected['events']], [events[0]['id']])
        self.run_command('bookmark', events[1]['id'], '--remove')
        self.assertEqual(self.run_command('handoff', 'session-0001')['events'], [])
        self.assertEqual(len(self.run_command('handoff', 'session-0001', '--include', events[0]['id'])['events']), 1)

    def test_handoff_redacts_fields_before_json_encoding(self):
        self.user('Проверить token=synthetic-secret')
        self.memory.sync()
        event = self.memory.session_events('session-0001')[0]
        preview = self.run_command('handoff', 'session-0001', '--include', event['id'])
        encoded = json.dumps(preview, ensure_ascii=False)
        self.assertNotIn('synthetic-secret', encoded)
        self.assertIn('token=[REDACTED]', preview['events'][0]['text'])
        self.assertEqual(json.loads(encoded), preview)

    def test_read_only_old_database_has_no_bookmarks_and_handoff_writes_nothing(self):
        self.user('Задача')
        self.memory.sync()
        before = {p: p.read_bytes() for p in self.vault.rglob('*') if p.is_file()}
        with closing(Memory.read_snapshot(self.config)) as reader:
            preview = self.run_command('handoff', 'session-0001', memory=reader)
            self.assertEqual(preview['events'], [])
            self.assertIsNone(preview['summary'])
            self.assertEqual(preview['quality']['summary_state'], 'missing')
            self.assertFalse(reader.db.execute("SELECT 1 FROM sqlite_master WHERE name='bookmarks'").fetchone())
        self.assertEqual(before, {p: p.read_bytes() for p in self.vault.rglob('*') if p.is_file()})

    def test_scope_and_budget_preserve_selected_identifiers_and_freshness(self):
        self.user('Отчёт ' * 3000)
        self.memory.consolidate(self.result())
        event = self.memory.session_events('session-0001')[0]
        self.user('Новое условие')
        self.memory.sync()
        preview = self.run_command('handoff', 'session-0001', '--include', event['id'], '--chars', '1800')
        self.assertLessEqual(len(json.dumps(preview, ensure_ascii=False, indent=2)) + 1, 1800)
        self.assertEqual(preview['events'][0]['id'], event['id'])
        self.assertTrue(preview['quality']['stale'])
        self.assertTrue(preview['truncated'])
        self.assertIn('source', preview['events'][0])
        self.log = self.source / 'rollout-2026-10-15-other.jsonl'
        self.write('session_meta', {'id': 'session-0002', 'cwd': '/projects/pilot', 'timestamp': '2026-10-15T00:00:00Z'})
        self.user('Другая сессия')
        self.memory.sync()
        foreign = self.memory.session_events('session-0002')[0]
        with self.assertRaisesRegex(ValueError, 'сессии'):
            self.run_command('handoff', 'session-0001', '--include', foreign['id'])
        self.memory.config['include_projects'] = ['other']
        with self.assertRaisesRegex(ValueError, 'области'):
            self.run_command('handoff', 'session-0001')


if __name__ == '__main__':
    unittest.main()
