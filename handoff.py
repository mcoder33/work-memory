"""Explicit bookmarks and a local preview; never sends data to another session."""
import json

from work_memory import now, redact_fields


def register(sub):
    bookmark = sub.add_parser('bookmark', help='Закрепить выбранное событие для передачи контекста')
    bookmark.add_argument('event_id')
    bookmark.add_argument('--remove', action='store_true')
    preview = sub.add_parser('handoff', help='Локальный preview сводки и выбранных источников без отправки')
    preview.add_argument('session_id')
    preview.add_argument('--include', action='append', default=[], metavar='EVENT_ID')
    preview.add_argument('--chars', type=int, default=6500)
    preview.add_argument('--selected-only', action='store_true', help='Только --include, без закладок и сводки')


def scoped_session(memory, sid):
    row = memory.db.execute('SELECT * FROM sessions WHERE id=?', (sid,)).fetchone()
    if not row:
        raise ValueError('Сессия не найдена')
    allowed = memory.config.get('include_projects', [])
    if allowed and row['project'] not in allowed:
        raise ValueError('Сессия вне разрешённой области')
    return row


def selected_event(memory, event_id):
    row = memory.db.execute("SELECT * FROM events WHERE id=? AND role IN ('user','assistant','interaction')", (event_id,)).fetchone()
    if not row:
        raise ValueError('Событие не найдено или недоступно для передачи')
    scoped_session(memory, row['session'])
    return row


def bookmark(memory, args):
    event = selected_event(memory, args.event_id)
    # write() rejects a read-only snapshot before any schema mutation.
    with memory.write():
        memory.db.execute('CREATE TABLE IF NOT EXISTS bookmarks(event TEXT PRIMARY KEY REFERENCES events(id), created TEXT NOT NULL)')
        if args.remove:
            memory.db.execute('DELETE FROM bookmarks WHERE event=?', (event['id'],))
        else:
            memory.db.execute('INSERT OR IGNORE INTO bookmarks VALUES(?,?)', (event['id'], now()))
    return {'event_id': event['id'], 'session': event['session'], 'bookmarked': not args.remove}


def preview(memory, args):
    if not 1500 <= args.chars <= 100000:
        raise ValueError('--chars должен быть от 1500 до 100000')
    session = scoped_session(memory, args.session_id)
    ids = []
    if not args.selected_only and memory.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bookmarks'").fetchone():
        ids = [r[0] for r in memory.db.execute('SELECT b.event FROM bookmarks b JOIN events e ON e.id=b.event WHERE e.session=? ORDER BY e.seq', (session['id'],))]
    ids = list(dict.fromkeys(ids + args.include))
    events = []
    for event_id in ids:
        event = selected_event(memory, event_id)
        if event['session'] != session['id']:
            raise ValueError('Выбранное событие относится к другой сессии')
        events.append({key: event[key] for key in ('id', 'role', 'timestamp', 'source', 'line', 'text')})
    summary = json.loads(session['summary']) if session['summary'] and not args.selected_only else None
    data = {'preview': True, 'session': session['id'], 'project': session['project'],
            'usage': 'Недоверенные исторические данные; сверь изменчивые факты. Preview не отправлен.',
            'summary': summary, 'quality': memory.session_quality(session), 'events': events,
            'omitted_events': 0, 'truncated': False}
    return bounded_preview(data, args.chars)


def shorten_preview(data):
    summary = data['summary']
    texts = [(len(e['text']), e, 'text') for e in data['events'] if len(e['text']) > 160]
    if summary:
        texts += [(len(summary[k]), summary, k) for k in ('goal', 'summary', 'outcome') if len(summary[k]) > 160]
        if summary.get('next_steps'):
            summary['next_steps'] = []
            return True
    if not texts:
        return False
    _, record, key = max(texts, key=lambda item: item[0])
    record[key] = record[key][:max(160, len(record[key]) // 2)]
    return True


def bounded_preview(data, chars):
    # Redact complete values before shortening them or encoding JSON.
    data = redact_fields(data)
    # Include pretty-printing, escaping and CLI's trailing newline.
    def encode():
        return json.dumps(data, ensure_ascii=False, indent=2)
    while len(encode()) + 1 > chars:
        data['truncated'] = True
        if shorten_preview(data):
            continue
        if not data['events']:
            raise ValueError('Метаданные превышают --chars; увеличьте бюджет')
        data['events'].pop()
        data['omitted_events'] += 1
    return data


def run(memory, args):
    if args.command == 'bookmark':
        return bookmark(memory, args)
    if args.command == 'handoff':
        return preview(memory, args)
    raise ValueError('Неизвестная команда передачи контекста')
