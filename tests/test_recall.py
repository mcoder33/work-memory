import tempfile
import unittest
from pathlib import Path
from work_memory import Memory


class RecallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'vault').mkdir()
        self.config = {'vault': str(root / 'vault'), 'state': str(root / 'state'), 'sources': []}
        self.m = Memory(self.config)
        for sid, project in [('one', 'pilot'), ('two', 'other')]:
            self.m.db.execute('INSERT INTO sessions(id,project,cwd,source,started,updated) VALUES(?,?,?,?,?,?)',
                              (sid, project, '/projects/' + project, 'fixture', '2026', '2026'))
        self.m.db.commit()

    def tearDown(self):
        self.m.close()
        self.tmp.cleanup()

    def add(self, text, sid='one', role='user'):
        with self.m.write():
            self.m.add_event(sid, role, text, '2026-12-12', 'fixture.jsonl', 7)

    def test_raw_events_are_searchable_with_source_ids_and_project_scope(self):
        self.add('Кварцовая доставка в src/worker.py')
        self.add('Кварцовая доставка elsewhere', 'two', 'assistant')
        hits = [h for h in self.m.find('Кварцовая', 'pilot') if h.get('event_id')]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['source'], 'fixture.jsonl')
        self.assertEqual(self.m.show(hits[0]['event_id'])['text'], 'Кварцовая доставка в src/worker.py')

    def test_backlog_is_indexed_and_repeated_index_does_not_duplicate(self):
        self.add('Backlog zirconium')
        self.m.db.execute('DROP TABLE event_search')
        self.m.db.commit()
        self.m.close()
        self.m = Memory(self.config)
        self.m.index()
        self.assertEqual(len([h for h in self.m.find('zirconium', 'pilot') if h.get('event_id')]), 1)

    def test_file_lookup_is_exact_project_scoped_and_labels_mentions(self):
        self.add('Discuss src/worker.py without editing it')
        self.add('Discuss src/worker.py.bak')
        self.add('Discuss src/worker.py', 'two')
        hits = self.m.find('', 'pilot', file='src/worker.py')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['relation'], 'file_mention')
        self.assertEqual(hits[0]['session'], 'one')
        self.assertEqual(self.m.find('', 'pilot', file='other/worker.py'), [])

    def test_old_snapshot_without_event_index_still_reads_events(self):
        self.add('ЦИРКОНИЙ snapshot')
        self.m.db.execute('DROP TABLE event_search')
        self.m.db.commit()
        reader = Memory.read_snapshot(self.config)
        try:
            self.assertTrue(any(h.get('event_id') for h in reader.find('цирконий', 'pilot')))
        finally:
            reader.close()

    def test_fts_updates_follow_source_event_changes(self):
        self.add('zirconium original')
        with self.m.db:
            self.m.db.execute("UPDATE events SET text='rhodium changed' WHERE session='one'")
        self.assertFalse(any(h.get('event_id') for h in self.m.find('zirconium', 'pilot')))
        self.assertTrue(any(h.get('event_id') for h in self.m.find('rhodium', 'pilot')))

    def test_documents_and_original_events_both_fit_saturated_results(self):
        self.add('zirconium source event')
        with self.m.db:
            for i in range(6):
                path = str(i)
                self.m.db.execute('INSERT INTO documents VALUES(?,?,?,?,?,?)',
                                  (path, path, 'pilot', 'decision', 'confirmed', 'zirconium'))
                self.m.db.execute('INSERT INTO search VALUES(?,?,?)', (path, 'pilot', 'zirconium'))
        hits = self.m.find('zirconium', 'pilot', limit=4)
        self.assertEqual(len(hits), 4)
        self.assertTrue(any(hit.get('event_id') for hit in hits))
        self.assertTrue(any(hit.get('kind') == 'decision' for hit in hits))

    def test_file_absolute_equivalence_extensionless_and_no_project(self):
        self.add('Discuss `/projects/pilot/src/Dockerfile:12` and Dockerfile')
        self.assertEqual(len(self.m.find('', 'pilot', file='src/Dockerfile')), 1)
        self.assertEqual(len(self.m.find('', 'pilot', file='Dockerfile')), 1)
        self.assertEqual(self.m.find('', 'pilot', file='other/Dockerfile'), [])
        with self.assertRaises(ValueError):
            self.m.find('', file='src/Dockerfile')

    def test_snippets_redact_secrets_before_limiting(self):
        self.add('zirconium token=' + 'a' * 2000)
        hit = next(h for h in self.m.find('zirconium', 'pilot') if h.get('event_id'))
        self.assertIn('[REDACTED]', hit['excerpt'])
        self.assertNotIn('a' * 10, hit['excerpt'])
        self.assertLessEqual(len(hit['excerpt']), 610)

    def test_index_maintenance_is_transactional_and_reindex_repairs(self):
        from recall import index_events
        self.add('zirconium original')
        with self.assertRaises(RuntimeError):
            with self.m.db:
                self.m.db.execute("UPDATE events SET text='rhodium changed' WHERE session='one'")
                raise RuntimeError('rollback')
        self.assertTrue(any(h.get('event_id') for h in self.m.find('zirconium', 'pilot')))
        with self.m.db:
            self.m.db.execute('DELETE FROM event_search')
            index_events(self.m, rebuild=True)
        self.assertTrue(any(h.get('event_id') for h in self.m.find('zirconium', 'pilot')))

    def test_repeat_open_does_not_scan_event_backlog(self):
        from recall import index_events
        statements = []
        self.m.db.set_trace_callback(statements.append)
        index_events(self.m)
        self.m.db.set_trace_callback(None)
        self.assertEqual(len(statements), 1)
        self.assertIn('sqlite_schema', statements[0])

    def test_migration_ddl_rolls_back_if_backfill_is_interrupted(self):
        from recall import index_events
        from types import SimpleNamespace
        self.m.db.execute('DROP TABLE event_search')
        self.m.db.commit()
        db = self.m.db

        class Interrupted:
            @property
            def in_transaction(self):
                return db.in_transaction

            def execute(self, sql, *args):
                if sql.startswith('INSERT INTO event_search(rowid,text) SELECT seq'):
                    raise RuntimeError('interrupted backfill')
                return db.execute(sql, *args)

        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            with db:
                index_events(SimpleNamespace(db=Interrupted()))
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='event_search'").fetchone())
        with db:
            index_events(self.m)

    def test_allowlist_filters_documents_and_events(self):
        self.add('zirconium elsewhere', 'two')
        with self.m.db:
            self.m.db.execute('INSERT INTO documents VALUES(?,?,?,?,?,?)',
                              ('foreign', 'h', 'other', 'decision', 'confirmed', 'zirconium'))
            self.m.db.execute('INSERT INTO search VALUES(?,?,?)', ('foreign', 'other', 'zirconium'))
        self.m.config['include_projects'] = ['pilot']
        self.assertEqual(self.m.find('zirconium'), [])

    def test_file_dotfiles_relative_absolute_and_not_other_directory(self):
        for text, target in [
            ('Discuss .env', '.env'),
            ('Discuss .gitignore', '.gitignore'),
            ('Discuss /projects/pilot/.env', '.env'),
        ]:
            with self.subTest(text=text):
                self.add(text)
                hits = self.m.find('', 'pilot', file=target)
                self.assertTrue(any(self.m.show(h['event_id'])['text'] == text for h in hits))
        self.assertEqual(self.m.find('', 'pilot', file='other/.env'), [])
        self.assertEqual(self.m.find('', 'pilot', file='.env.local'), [])

    def test_file_quoted_paths_with_spaces_match_whole_path_only(self):
        for quote in ['"', "'", '`']:
            text = 'Discuss ' + quote + 'src/my file.py' + quote
            self.add(text)
            with self.subTest(quote=quote):
                hits = self.m.find('', 'pilot', file='src/my file.py')
                self.assertTrue(any(self.m.show(h['event_id'])['text'] == text for h in hits))
        self.assertEqual(self.m.find('', 'pilot', file='my file.py'), [])
        self.assertEqual(self.m.find('', 'pilot', file='file.py'), [])
        self.assertEqual(self.m.find('', 'pilot', file='other/my file.py'), [])
        self.add('Discuss `other/Dockerfile`')
        self.assertEqual(self.m.find('', 'pilot', file='Dockerfile'), [])
