"""Real CLI coverage: hooks must return while the application writer is busy."""
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

import test_memory


class AsyncHookTest(unittest.TestCase):
    setUp = test_memory.MemoryTest.setUp
    tearDown = test_memory.MemoryTest.tearDown
    write = test_memory.MemoryTest.write
    user = test_memory.MemoryTest.user

    def cli(self, event, timeout=2):
        config = self.root / 'config.json'
        config.write_text(json.dumps(self.config))
        return subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'memory_hooks.py'),
                               '--config', str(config)], input=json.dumps(event),
                              text=True, capture_output=True, timeout=timeout)

    def test_all_events_return_under_writer_lock_and_stop_recovers(self):
        self.user('Сохрани задачу')
        self.memory.sync()
        lock = (self.memory.state / 'writer.lock').open('a')
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            for name in ('SessionStart', 'UserPromptSubmit', 'Stop'):
                event = {'hook_event_name': name, 'session_id': 'session-0001',
                         'cwd': '/projects/pilot', 'prompt': 'задача',
                         'last_assistant_message': 'Надёжный итог после lock'}
                started = time.monotonic()
                result = self.cli(event)
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(result.returncode, 0, result.stderr)
                out = json.loads(result.stdout)
                if name != 'Stop':
                    self.assertIn('hookSpecificOutput', out)
                else:
                    self.assertEqual(out, {})
            self.assertTrue(list((self.memory.state / 'hook-queue').glob('*.json')))
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            rows = self.memory.session_events('session-0001')
            if any('Надёжный итог после lock' in row['text'] for row in rows):
                break
            time.sleep(.05)
        self.assertTrue(any('Надёжный итог после lock' in row['text'] for row in rows))
        self.wait_collected()

    def hold_collector(self):
        import contextlib
        @contextlib.contextmanager
        def held():
            lock = (self.memory.state / 'hook-worker.lock').open('a')
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
        return held()

    def wait_collected(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not list((self.memory.state / 'hook-queue').glob('*.json')):
                with (self.memory.state / 'hook-worker.lock').open('a') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return
                    except BlockingIOError:
                        pass
            time.sleep(.05)
        self.fail('collector did not finish')

    def event(self, name='Stop', **extra):
        return {'hook_event_name': name, 'session_id': 'session-0001',
                'cwd': '/projects/pilot', 'last_assistant_message': 'Итог', **extra}

    def worker_cli(self):
        return subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'hook_jobs.py'),
                               '--config', str(self.root / 'config.json')], capture_output=True,
                              text=True, timeout=10)

    def test_missing_source_keeps_queue_until_real_cli_recovers(self):
        original = self.log.read_bytes()
        self.log.unlink()
        with self.hold_collector():
            self.assertEqual(json.loads(self.cli(self.event()).stdout), {})
        self.assertEqual(self.worker_cli().returncode, 0)
        self.assertEqual(len(list((self.memory.state / 'hook-queue').glob('*.json'))), 1)
        self.log.write_bytes(original)
        self.assertEqual(self.worker_cli().returncode, 0)
        self.assertEqual(list((self.memory.state / 'hook-queue').glob('*.json')), [])
        self.assertEqual(sum('Итог' in x['text'] for x in self.memory.session_events('session-0001')), 1)

    def test_scope_transcript_child_and_maintenance_never_spool_answers(self):
        self.memory.sync()
        cases = [self.event(agent_id='child'), self.event(agent_type='worker'),
                 self.event(stop_hook_active=True), self.event(transcript_path=str(self.root / 'foreign.jsonl'))]
        with self.hold_collector():
            for event in cases:
                self.assertEqual(json.loads(self.cli(event).stdout), {})
            self.config['include_projects'] = ['other']
            self.assertEqual(json.loads(self.cli(self.event()).stdout), {})
        self.assertEqual(list((self.memory.state / 'hook-queue').glob('*.json')), [])

    def test_queue_redacts_secrets_and_preserves_stop_order(self):
        self.user('Порядок')
        self.memory.sync()
        with self.hold_collector():
            for message in ('Первый password=private-token', 'Второй'):
                self.assertEqual(json.loads(self.cli(self.event(last_assistant_message=message)).stdout), {})
            paths = sorted((self.memory.state / 'hook-queue').glob('*.json'))
            self.assertEqual(len(paths), 2)
            self.assertNotIn('private-token', ''.join(p.read_text() for p in paths))
            self.assertIn('Первый', paths[0].read_text())
        self.worker_cli()
        self.wait_collected()
        texts = [x['text'] for x in self.memory.session_events('session-0001')]
        self.assertLess(next(i for i, text in enumerate(texts) if 'Первый' in text),
                        next(i for i, text in enumerate(texts) if 'Второй' in text))

    def test_replay_after_commit_before_ack_is_idempotent(self):
        from unittest.mock import patch
        import hook_jobs
        self.user('Сохрани')
        self.memory.sync()
        path = hook_jobs.enqueue(self.config, self.event())
        original = hook_jobs.process
        def crash(memory, event):
            original(memory, event)
            raise RuntimeError('crash after commit')
        with patch.object(hook_jobs, 'process', side_effect=crash):
            hook_jobs.run(self.config)
        self.assertTrue(path.exists())
        hook_jobs.run(self.config)
        self.assertFalse(path.exists())
        self.assertEqual(sum('Итог' in x['text'] for x in self.memory.session_events('session-0001')), 1)

    def test_enqueue_while_worker_releases_election_is_not_stranded(self):
        from unittest.mock import patch
        import hook_jobs
        self.user('Гонка')
        hook_jobs.enqueue(self.config, self.event())
        original = fcntl.flock
        injected = []
        def release(lock, operation):
            if operation == fcntl.LOCK_UN and Path(lock.name).name == 'hook-worker.lock' and not injected:
                injected.append(hook_jobs.enqueue(self.config, self.event(last_assistant_message='Поздний итог')))
                # The new hook's competing worker loses election before this one exits.
                config = self.root / 'config.json'
                config.write_text(json.dumps(self.config))
                self.assertEqual(self.worker_cli().returncode, 0)
            return original(lock, operation)
        with patch.object(hook_jobs.fcntl, 'flock', side_effect=release):
            hook_jobs.run(self.config)
        self.assertFalse(injected[0].exists())
        self.assertTrue(any('Поздний итог' in x['text'] for x in self.memory.session_events('session-0001')))

    def test_ready_context_does_not_read_vault_or_start_sync(self):
        from unittest.mock import patch
        from memory_hooks import handle
        from work_memory import Memory
        self.user('Готовый контекст')
        self.memory.sync()
        reader = Memory.read_snapshot(self.config, copy=False)
        try:
            with patch.object(Path, 'rglob', side_effect=AssertionError('vault scan')), \
                 patch.object(Memory, 'sync', side_effect=AssertionError('sync')), \
                 patch.object(Memory, 'recover', side_effect=AssertionError('recover')), \
                 patch.object(Path, 'read_text', side_effect=AssertionError('note read')):
                text = handle(reader, self.event('UserPromptSubmit', prompt='контекст'))['hookSpecificOutput']['additionalContext']
            self.assertIn('Готовый контекст', text)
        finally:
            reader.close()

    def test_background_index_skips_dataless_and_retains_existing_document(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        note = self.vault / 'offline.md'
        note.write_text('---\nproject: pilot\n---\nСтарый индекс')
        self.memory.sync()
        original_stat, original_read = Path.stat, Path.read_text
        def metadata(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path == note:
                return SimpleNamespace(st_mode=result.st_mode, st_size=result.st_size, st_flags=0x40000000)
            return result
        def read(path, *args, **kwargs):
            if path == note:
                raise AssertionError('must not hydrate offline note')
            return original_read(path, *args, **kwargs)
        self.memory.skip_dataless = True
        with patch.object(Path, 'stat', metadata), patch.object(Path, 'read_text', read):
            with self.memory.db:
                self.memory.index()
        self.assertIn('Старый индекс', self.memory.db.execute("SELECT body FROM documents WHERE path='offline.md'").fetchone()[0])
        # Explicit/manual indexing still reads the file rather than hiding edits.
        self.memory.skip_dataless = False
        note.write_text('---\nproject: pilot\n---\nНовый индекс')
        with patch.object(Path, 'stat', metadata), self.memory.db:
            self.memory.index()
        self.assertIn('Новый индекс', self.memory.db.execute("SELECT body FROM documents WHERE path='offline.md'").fetchone()[0])

    def test_cached_peer_inbox_is_redacted_and_scoped_to_route_project_and_session(self):
        from unittest.mock import patch
        from hook_jobs import cached_inbox, process
        self.user('Входящие')
        self.memory.sync()
        route = {'host': 'example', 'project': 'pilot', 'name': 'reader'}
        self.config['remote_inboxes'] = {'pilot': {'session-0001': route}}
        with patch('peer_inbox.hook_inbox', return_value='Сообщение password=peer-secret') as remote:
            self.assertTrue(process(self.memory, self.event('SessionStart')))
            remote.assert_called_once()
        text = cached_inbox(self.config, 'pilot', 'session-0001')
        self.assertIn('Сообщение', text)
        self.assertNotIn('peer-secret', text)
        self.assertEqual(cached_inbox(self.config, 'other', 'session-0001'), '')
        self.assertEqual(cached_inbox(self.config, 'pilot', 'other-session'), '')
        route['host'] = 'changed-host'
        self.assertNotIn('Сообщение', cached_inbox(self.config, 'pilot', 'session-0001'))

    def test_worker_does_not_recreate_missing_vault_or_ack_answer(self):
        import hook_jobs
        import shutil
        path = hook_jobs.enqueue(self.config, self.event())
        shutil.rmtree(self.vault)
        self.config['state'] = str(self.memory.state)
        config = self.root / 'config.json'
        config.write_text(json.dumps(self.config))
        self.worker_cli()
        self.assertFalse(self.vault.exists())
        self.assertTrue(path.exists())
        self.assertIn('Vault', (self.memory.state / 'hook-status/worker-error.json').read_text())

    def test_worker_crash_waiting_for_writer_is_recovered_by_real_cli(self):
        self.user('После падения')
        self.memory.sync()
        with self.hold_collector():
            self.cli(self.event(last_assistant_message='Ответ пережил падение'))
            # Give the detached election contender time to exit while held.
            time.sleep(.15)
        writer = (self.memory.state / 'writer.lock').open('a')
        fcntl.flock(writer, fcntl.LOCK_EX)
        worker = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parents[1] / 'hook_jobs.py'),
                                   '--config', str(self.root / 'config.json')],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(.2)
            self.assertIsNone(worker.poll())
            worker.kill()
            worker.wait(timeout=2)
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=2)
            fcntl.flock(writer, fcntl.LOCK_UN)
            writer.close()
        self.assertTrue(list((self.memory.state / 'hook-queue').glob('*.json')))
        self.worker_cli()
        self.wait_collected()
        self.assertEqual(sum('Ответ пережил падение' in x['text'] for x in self.memory.session_events('session-0001')), 1)

    def test_large_stop_retains_entire_answer_across_idempotent_replay(self):
        import hook_jobs
        self.user('Большой ответ')
        message = 'Начало-' + 'Ѯ' * 410000 + '-конец'
        event = self.event(last_assistant_message=message)
        for _ in range(2):
            hook_jobs.enqueue(self.config, event)
            hook_jobs.run(self.config)
            answers = [x['text'] for x in self.memory.session_events('session-0001') if x['role'] == 'assistant']
            self.assertEqual(sum(text.count('Ѯ') for text in answers), 410000)
            self.assertIn('Начало-', answers[0])
            self.assertIn('-конец', answers[-1])
        self.assertEqual(list((self.memory.state / 'hook-queue').glob('*.json')), [])
