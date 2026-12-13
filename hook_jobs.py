"""Durable hook spool and a single, short-lived collector. No model or service."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from work_memory import (Memory, atomic_write, digest, durable_directory, load_config,
                         now, redact, redact_fields, sync_directory)

INDEX_INTERVAL = 60


def enqueue(config, event):
    # No raw prompt is needed for collection. Redact the answer before it touches disk.
    fields = ('hook_event_name', 'session_id', 'cwd', 'transcript_path',
              'agent_id', 'agent_type', 'stop_hook_active', 'last_assistant_message')
    record = redact_fields({key: event[key] for key in fields if key in event})
    path = Path(config['state']) / 'hook-queue' / (str(time.time_ns()).zfill(20) + '-' + uuid.uuid4().hex + '.json')
    atomic_write(path, json.dumps(record, ensure_ascii=False))
    return path


def launch(config_path):
    # Detach all descriptors: a hook caller waiting for pipe EOF must not wait for us.
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                             '--config', str(Path(config_path).absolute())],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def inbox_path(config, project, session):
    return Path(config['state']) / 'hook-inbox' / (digest([project, session]) + '.json')


def cached_inbox(config, project, session):
    route = config.get('remote_inboxes', {}).get(project, {}).get(session)
    if not route:
        return ''
    try:
        record = json.loads(inbox_path(config, project, session).read_text())
        if record['route'] == digest(route):
            return record['text']
    except (OSError, ValueError, KeyError):
        pass
    return '\nWorkMem: проектные входящие обновляются в фоне; для актуального чтения используй peer pull.'


def process(memory, event):
    from memory_hooks import eligible
    if not eligible(memory, event):
        return True
    sid = event['session_id']
    if event['hook_event_name'] == 'Stop':
        if event.get('stop_hook_active'):
            return True
        message = event.get('last_assistant_message')
        if isinstance(message, str) and message.strip():
            if not memory.db.execute('SELECT 1 FROM sessions WHERE id=?', (sid,)).fetchone():
                return False  # Transcript may not have reached disk; retry on the next hook.
            # checkpoint's content-derived identity also covers replay after commit-before-ack.
            if len(message) <= 200000:
                memory.checkpoint(sid, message, [])
            else:
                chunks = [message[start:start + 199900] for start in range(0, len(message), 199900)]
                for index, chunk in enumerate(chunks, 1):
                    memory.checkpoint(sid, f"Ответ Stop {digest(message)[:16]}, часть {index}/{len(chunks)}:\n" + chunk, [])
    else:
        project = memory.project(event['cwd'])
        route = memory.config.get('remote_inboxes', {}).get(project, {}).get(sid)
        if route:
            from peer_inbox import hook_inbox
            text = redact(hook_inbox(memory.config, project, sid))
            atomic_write(inbox_path(memory.config, project, sid),
                         json.dumps({'route': digest(route), 'at': now(), 'text': text}, ensure_ascii=False))
    return True


def collect(config, paths):
    memory = Memory(config, index_notes=False, skip_dataless=True)
    try:
        memory.sync()  # Collect logs and publish; no vault scan on this path.
        records = [(path, json.loads(path.read_text())) for path in paths]
        records.sort(key=lambda item: item[1]['hook_event_name'] != 'Stop')
        for path, event in records:
            try:
                if process(memory, event):
                    path.unlink()
                    sync_directory(path.parent)
            except Exception as exc:
                # Leave the durable input untouched until a later invocation succeeds.
                atomic_write(Path(config['state']) / 'hook-status' / 'worker-error.json',
                             json.dumps({'at': now(), 'request': path.name,
                                         'warning': redact(str(exc))[:500]}, ensure_ascii=False))
        marker = Path(config['state']) / 'hook-status' / 'indexed.json'
        if not marker.exists() or time.time() - marker.stat().st_mtime >= INDEX_INTERVAL:
            with memory.lock(), memory.db:
                memory.index()
            atomic_write(marker, json.dumps({'at': now()}))
    finally:
        memory.close()


def run(config):
    if not Path(config['vault']).is_dir():
        raise ValueError('Vault недоступен; новое хранилище вместо него не создаётся')
    state = Path(config['state'])
    durable_directory(state)
    attempted = set()
    with (state / 'hook-worker.lock').open('a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            try:
                paths = sorted(p for p in (state / 'hook-queue').glob('*.json') if p.name not in attempted)
                if paths:
                    attempted.update(p.name for p in paths)
                    collect(config, paths)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            # Recheck AFTER releasing election lock. A producer whose worker lost
            # election before release is covered here; a later producer can elect.
            if not any(p.name not in attempted for p in (state / 'hook-queue').glob('*.json')):
                return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    config = load_config(args.config, check_vault=False)
    try:
        run(config)
    except Exception as exc:
        atomic_write(Path(config['state']) / 'hook-status' / 'worker-error.json',
                     json.dumps({'at': now(), 'warning': redact(str(exc))[:500]}, ensure_ascii=False))


if __name__ == '__main__':
    main()
