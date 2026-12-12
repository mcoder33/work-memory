"""Source-grounded local recall. File relations are mentions, never edit evidence."""
import json
import posixpath
import re


ROLES = "('user','assistant','interaction')"
STOPS = {'да', 'нет', 'ок', 'готово', 'спасибо', 'давай', 'все', 'всё', 'это', 'как', 'что', 'для', 'the', 'and'}
PATH = re.compile(r"(?<![\w./])(?:/?(?:[\w.~-]+/)+\.?[\w~-]+(?:\.[\w~-]+)*|/\.?[\w~-]+(?:\.[\w~-]+)*|\.[\w~-]+(?:\.[\w~-]+)*|[\w~-]+(?:\.[\w~-]+)+)")
QUOTED = re.compile(r"(?P<quote>[\"'`])(?P<path>[^\n]*?)(?P=quote)")


def terms(query):
    return [t for t in dict.fromkeys(re.findall(r'[\w-]{2,}', query.casefold())) if t not in STOPS][:20]


def expression(words):
    return ' OR '.join('"' + word.replace('"', '""') + '"*' for word in words)


def index_events(memory, rebuild=False):
    """One transactional backfill; triggers maintain later writes in the same transaction."""
    exists = memory.db.execute("SELECT 1 FROM sqlite_schema WHERE name='event_search'").fetchone()
    if exists and not rebuild:
        return
    if not memory.db.in_transaction:
        memory.db.execute("BEGIN")
    memory.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS event_search USING fts5(text, tokenize='unicode61')")
    statements = (
        """CREATE TRIGGER IF NOT EXISTS event_search_insert AFTER INSERT ON events
        WHEN new.role IN ('user','assistant','interaction') BEGIN
          INSERT INTO event_search(rowid,text) VALUES(new.seq,new.text); END""",
        """CREATE TRIGGER IF NOT EXISTS event_search_delete AFTER DELETE ON events BEGIN
          DELETE FROM event_search WHERE rowid=old.seq; END""",
        """CREATE TRIGGER IF NOT EXISTS event_search_update AFTER UPDATE OF text,role ON events BEGIN
          DELETE FROM event_search WHERE rowid=old.seq;
          INSERT INTO event_search(rowid,text) SELECT new.seq,new.text
            WHERE new.role IN ('user','assistant','interaction'); END""",
    )
    for statement in statements:
        memory.db.execute(statement)
    memory.db.execute('DELETE FROM event_search')
    memory.db.execute('INSERT INTO event_search(rowid,text) SELECT seq,text FROM events WHERE role IN ' + ROLES)


def scope(memory, project):
    clause, params = '', []
    if project:
        clause += ' AND s.project=?'
        params.append(project)
    allowed = memory.config.get('include_projects', [])
    if allowed:
        clause += ' AND s.project IN (' + ','.join('?' for _ in allowed) + ')'
        params.extend(allowed)
    return clause, params


def safe_excerpt(text, words=(), limit=600):
    from work_memory import redact
    clean = redact(text)
    positions = [clean.casefold().find(w.casefold()) for w in words]
    positions = [p for p in positions if p >= 0]
    start = max(0, min(positions, default=0) - 120)
    return ('… ' if start else '') + clean[start:start + limit] + (' …' if len(clean) > start + limit else '')


def event_hit(memory, row, words=()):
    hit = {key: row[key] for key in ('session', 'role', 'project', 'source', 'line', 'timestamp')}
    hit.update(event_id=row['id'], path=memory.session_path(row['session']), kind='event',
               status='observed', excerpt=safe_excerpt(row['text'], words), score=row['score'])
    if row['role'] == 'interaction':
        data = json.loads(row['text'])
        hit.update(kind='interaction', status=data['kind'], origin=data['origin'])
        hit['excerpt'] = safe_excerpt(json.dumps(data.get('questions') or data.get('answers') or [], ensure_ascii=False), words)
    return hit


def event_rows(memory, project, words=()):
    clause, params = scope(memory, project)
    indexed = memory.db.execute("SELECT 1 FROM sqlite_schema WHERE name='event_search'").fetchone()
    if indexed and words:
        return memory.db.execute('SELECT e.*,s.project,s.cwd,bm25(event_search) AS score FROM event_search '
                                 'JOIN events e ON e.seq=event_search.rowid JOIN sessions s ON s.id=e.session '
                                 'WHERE event_search MATCH ? AND e.role IN ' + ROLES + clause +
                                 ' ORDER BY score,e.seq DESC', [expression(words), *params])
    # Compatibility with old read-only snapshots: Python casefold supports Cyrillic too.
    return memory.db.execute('SELECT e.*,s.project,s.cwd,0 AS score FROM events e '
                             'JOIN sessions s ON s.id=e.session WHERE e.role IN ' + ROLES + clause +
                             ' ORDER BY e.seq DESC', params)


def event_search(memory, query, project=None, limit=8):
    words = terms(query)
    if not words or limit <= 0:
        return []
    hits = []
    for row in event_rows(memory, project, words):
        if any(word in row['text'].casefold() for word in words):
            hits.append(event_hit(memory, row, words))
            if len(hits) >= limit:
                break
    return hits


def document_search(memory, query, project=None, limit=8, statuses=None,
                    exclude_statuses=('superseded', 'archived')):
    words = terms(query)
    if not words or limit <= 0:
        return []
    params = [expression(words)]
    clause = ''
    if project:
        clause += " AND d.project IN (?, 'global')"
        params.append(project)
    allowed = memory.config.get('include_projects', [])
    if allowed:
        clause += ' AND d.project IN (' + ','.join('?' for _ in allowed) + ", 'global')"
        params.extend(allowed)
    if statuses is not None:
        if not statuses:
            return []
        clause += ' AND d.status IN (' + ','.join('?' for _ in statuses) + ')'
        params.extend(statuses)
    if exclude_statuses:
        clause += ' AND d.status NOT IN (' + ','.join('?' for _ in exclude_statuses) + ')'
        params.extend(exclude_statuses)
    params.append(limit)
    return [dict(row) for row in memory.db.execute(
        "SELECT s.path,d.project,d.kind,d.status,snippet(search,2,'','', ' … ',40) AS excerpt,"
        "bm25(search) AS score FROM search s JOIN documents d ON d.path=s.path "
        "WHERE search MATCH ?" + clause + " ORDER BY bm25(search) LIMIT ?", params)]


def normalized_path(path, cwd):
    return posixpath.normpath(path if path.startswith('/') else posixpath.join(cwd, path))


def mentioned_paths(text, basename):
    # Consume quoted spans whole so "other/my file.py" cannot yield "file.py".
    paths = []

    def quoted(match):
        paths.append(re.sub(r':\d+(?::\d+)?$', '', match['path']))
        return ' ' * len(match.group())

    unquoted = QUOTED.sub(quoted, text)
    paths.extend(match.group() for match in PATH.finditer(unquoted))
    if '.' not in basename and re.search(r'(?<![\w./])' + re.escape(basename) + r'(?![\w./])', unquoted):
        paths.append(basename)
    return paths


def file_search(memory, file, project=None, limit=8):
    if not project:
        raise ValueError('Поиск по файлу требует --project для изоляции сессий')
    if limit <= 0:
        return []
    hits = []
    for row in event_rows(memory, project, terms(posixpath.basename(file))):
        target = normalized_path(file, row['cwd'])
        paths = mentioned_paths(row['text'], posixpath.basename(file))
        if any(normalized_path(path, row['cwd']) == target for path in paths):
            hit = event_hit(memory, row, [file])
            hit.update(relation='file_mention', mentioned_file=target)
            hits.append(hit)
            if len(hits) >= limit:
                break
    return hits


def event_candidates(memory, project, limit=256):
    from work_memory import redact
    return [{**event_hit(memory, row), 'text': redact(row['text'])}
            for row in event_rows(memory, project).fetchmany(limit)]
