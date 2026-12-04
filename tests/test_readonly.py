import contextlib
import fcntl
import io
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import test_memory
from work_memory import Memory, main


class ReadOnlyTest(unittest.TestCase):
    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user
    final = test_memory.MemoryTest.final

    def prepare(self):
        self.user('Проверенный маршрут доставки')
        self.memory.sync()
        self.memory.db.execute('INSERT INTO file_outbox VALUES(?,?,?,?,?,?,?)',
            ('note', 'pending.md', '', 0, 'not yet published', '', ''))
        self.memory.db.commit()
        self.memory.close()
        self.config_file = self.root/'config.json'
        self.config_file.write_text(json.dumps(self.config))

    def inventory(self):
        return {str(p.relative_to(self.root)): (p.read_bytes(),p.stat().st_mtime_ns)
                for p in self.root.rglob('*') if p.is_file() and not p.name.endswith(('-wal','-shm'))}

    def test_snapshot_reads_without_recovery_schema_index_or_source_access(self):
        self.prepare()
        (self.vault/'new.md').write_text('Unindexed new note')
        before=self.inventory()
        with patch.object(Memory,'__init__', side_effect=AssertionError('writer constructor')), \
             patch.object(Memory,'discover', side_effect=AssertionError('raw discovery')):
            reader=Memory.read_snapshot(self.config)
            self.assertEqual(reader.status()['pending_writes'],1)
            self.assertFalse(reader.status()['refreshed'])
            self.assertTrue(reader.packet('session-0001')['pending'])
            self.assertEqual(reader.show('session-0001')['through_seq'],0)
            self.assertTrue(reader.find('маршрут'))
            reader.context('маршрут','pilot')
            with self.assertRaises(sqlite3.OperationalError):
                reader.db.execute('delete from events')
            with self.assertRaisesRegex(ValueError,'Read-only'):
                reader.recover()
            with self.assertRaisesRegex(ValueError,'Read-only'):
                reader.sync()
            reader.close()
        self.assertEqual(before,self.inventory())
        self.assertFalse((self.vault/'pending.md').exists())

    def test_cli_reads_default_to_snapshot_and_do_not_drain_outbox(self):
        self.prepare()
        before=self.inventory()
        for args in (['status'],['search','маршрут'],['context','маршрут','--project','pilot'],
                     ['show','session-0001'],['packet','--session','session-0001'],['curate'],['reflection-status']):
            with self.subTest(args=args),contextlib.redirect_stdout(io.StringIO()), \
                 patch.object(Memory,'__init__',side_effect=AssertionError('writer constructor')):
                self.assertEqual(main(['--config',str(self.config_file),*args]),0)
        self.assertEqual(before,self.inventory())

    def test_readonly_refresh_and_mutations_rejected_before_open(self):
        for args in (['sync'],['recover'],['reindex'],['search','x','--refresh'],['init','--vault','/tmp']):
            with self.subTest(args=args),contextlib.redirect_stderr(io.StringIO()), \
                 patch.object(Memory,'__init__',side_effect=AssertionError('writer constructor')):
                self.assertEqual(main(['--read-only',*args]),1)

    def test_committed_wal_is_read_while_writer_lock_and_transaction_remain_active(self):
        self.user('Начальная запись')
        self.memory.sync()
        # Keep writer connection open: the commit remains in WAL, not the main file.
        with self.memory.lock():
            self.memory.add_event('session-0001','user','Подтверждение из WAL','2026-10-21T12:00:00Z',self.log,3)
            self.memory.db.commit()
            self.assertGreater((Path(self.config['state'])/'memory.sqlite3-wal').stat().st_size,0)
            self.memory.db.execute("UPDATE sessions SET state='running'")  # uncommitted
            reader=Memory.read_snapshot(self.config)
            rows=reader.session_events('session-0001')
            self.assertEqual(rows[-1]['text'],'Подтверждение из WAL')
            self.assertNotEqual(reader.show('session-0001')['state'],'running')
            self.memory.db.commit()
            self.assertNotEqual(reader.show('session-0001')['state'],'running')
            reader.close()

    def test_missing_state_refuses_creation_and_real_sqlite_lock_is_reported(self):
        self.prepare()
        missing={**self.config,'state':str(self.root/'absent')}
        with self.assertRaises(sqlite3.OperationalError):Memory.read_snapshot(missing)
        self.assertFalse((self.root/'absent').exists())
        path=Path(self.config['state'])/'memory.sqlite3'
        writer=sqlite3.connect(path)
        writer.execute('PRAGMA journal_mode=DELETE')
        writer.execute('BEGIN EXCLUSIVE')
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError,'locked'):
                Memory.read_snapshot(self.config,timeout=0.02)
        finally:
            writer.rollback();writer.close()
