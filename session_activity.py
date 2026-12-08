"""Owner-scoped activity search. A recorded turn state is not a process heartbeat."""

import datetime as dt
import json
import sqlite3
import tempfile
from types import SimpleNamespace
from pathlib import Path
import re
import unicodedata


TRANS = str.maketrans(
    dict(
        zip(
            "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
            (
                "a",
                "b",
                "v",
                "g",
                "d",
                "e",
                "e",
                "zh",
                "z",
                "i",
                "i",
                "k",
                "l",
                "m",
                "n",
                "o",
                "p",
                "r",
                "s",
                "t",
                "u",
                "f",
                "h",
                "ts",
                "ch",
                "sh",
                "sch",
                "",
                "y",
                "",
                "e",
                "yu",
                "ya",
            ),
        )
    )
)
NOISE = set(
    "нужно пойти в на по про для с там тут здесь сейчас уже еще что как чем кто где есть ли над этим этом проекте проект проектом репозитории репозиторий сессия сессии сессий агенты агент кодекс кодексе кодекса клод клода гугл google codex claude antigravity кими kimi глянь покажи посмотри проверь работает работают работал делал делает делается занимается занят статус состояние работа работы делами".split()
)
JS_TOKEN = re.compile(
    r"""//[^\n]*|/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\])*"|'
                        (?:\\.|[^'\\])*'|\x60(?:\\.|[^\x60\\])*\x60|[\w$]+|[^\s]""",
    re.S | re.X,
)
STATUS_INTENT = re.compile(
    r"кодекс|codex|клод|claude|агент|сесси|antigravity|гугл|кими|kimi", re.I
)
ACTION = re.compile(
    r"работ|статус|состоян|дела|дел[аеи]|занят|глянь|посмотр|найди|найти|покажи|progress|status|working",
    re.I,
)


def status_request(text):
    return bool(STATUS_INTENT.search(text) and ACTION.search(text))


def publish_snapshot(memory):
    """Publish a sealed, reduced database. Never use immutable mode on the live WAL."""
    from work_memory import digest, now, sync_directory

    target = memory.state / "activity-snapshot.sqlite3"
    allowed = sorted(memory.config.get("include_projects", []))
    with (
        memory.lock(),
        tempfile.NamedTemporaryFile(dir=memory.state, delete=False) as marker,
    ):
        tmp = Path(marker.name)
        try:
            db = sqlite3.connect(tmp.resolve().as_uri(), uri=True)
            try:
                db.execute(
                    "ATTACH DATABASE ? AS src",
                    (
                        (memory.state / "memory.sqlite3").resolve().as_uri()
                        + "?mode=ro",
                    ),
                )
                db.execute("BEGIN")
                # Visible event payloads are append-only. A role migration changes the seq aggregate.
                signature = digest(
                    [
                        3,
                        allowed,
                        db.execute(
                            "SELECT count(*),max(seq),sum(seq) FROM src.events WHERE role IN ('user','assistant')"
                        ).fetchone(),
                        db.execute(
                            "SELECT id,project,cwd,source,updated,state FROM src.sessions ORDER BY id"
                        ).fetchall(),
                        db.execute(
                            "SELECT session,subject,at,line FROM src.activity_dirs ORDER BY session,subject"
                        ).fetchall(),
                        db.execute(
                            "SELECT session,line,kind FROM src.activity_markers ORDER BY session,line"
                        ).fetchall(),
                        db.execute(
                            "SELECT session,title FROM src.activity_titles ORDER BY session"
                        ).fetchall(),
                    ]
                )
                if target.is_file():
                    old = sqlite3.connect(
                        target.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
                    )
                    try:
                        columns = {
                            r[1] for r in old.execute("PRAGMA table_info(snapshot)")
                        }
                        if "signature" in columns and old.execute(
                            "SELECT signature FROM snapshot"
                        ).fetchone() == (signature,):
                            return
                    finally:
                        old.close()
                scope = (
                    " AND project IN (" + ",".join("?" for _ in allowed) + ")"
                    if allowed
                    else ""
                )
                db.execute(
                    "CREATE TABLE sessions AS SELECT id,project,cwd,source,updated,state FROM src.sessions "
                    "WHERE id NOT GLOB 'owner-*'" + scope,
                    allowed,
                )
                db.execute("CREATE UNIQUE INDEX visible_sessions ON sessions(id)")
                db.execute(
                    "CREATE TABLE events AS SELECT seq,e.id,session,role,timestamp,e.source,line,substr(text,1,4000) AS text, "
                    "length(text)>4000 AS truncated "
                    "FROM src.events e JOIN sessions s ON e.session=s.id WHERE role IN ('user','assistant')"
                )
                db.execute("CREATE INDEX visible_events ON events(session,seq)")
                for table in ("activity_dirs", "activity_markers", "activity_titles"):
                    db.execute(
                        f"CREATE TABLE {table} AS SELECT a.* FROM src.{table} a JOIN sessions s ON s.id=a.session"
                    )
                    db.execute(f"CREATE INDEX ix_{table} ON {table}(session)")
                db.execute(
                    "CREATE TABLE snapshot(created TEXT, scope TEXT, signature TEXT)"
                )
                db.execute(
                    "INSERT INTO snapshot VALUES(?,?,?)",
                    (now(), json.dumps(allowed), signature),
                )
                db.commit()
            finally:
                db.close()
            tmp.replace(target)
            sync_directory(target.parent)
        finally:
            tmp.unlink(missing_ok=True)


def open_reader(config):
    from work_memory import Memory

    try:
        return Memory.read_snapshot(config)
    except sqlite3.OperationalError as exc:
        state = Path(config["state"])
        path = state / "activity-snapshot.sqlite3"
        if not path.is_file() or not any(
            s in str(exc).lower() for s in ("unable to open", "readonly", "read-only")
        ):
            raise
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.row_factory = sqlite3.Row
        meta = db.execute("SELECT created,scope FROM snapshot").fetchone()
        if json.loads(meta["scope"]) != sorted(config.get("include_projects", [])):
            raise ValueError("activity snapshot scope changed; refresh it first")
        return SimpleNamespace(
            db=db, config=config, state=state, activity_snapshot_at=meta["created"]
        )
    except BaseException:
        db.close()
        raise


def published_item(reader, identifier):
    """Only visible evidence that the activity publisher actually included."""
    for table, kind in (("events", "event"), ("sessions", "session")):
        row = reader.db.execute(
            f"SELECT * FROM {table} WHERE id=?", (identifier,)
        ).fetchone()
        if row:
            return {
                "type": kind,
                **dict(row),
                "published_snapshot_at": reader.activity_snapshot_at,
            }
    raise ValueError(
        "ID outside the published activity snapshot; primary database is unavailable"
    )


def words(text):
    return re.findall(
        r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold(), re.UNICODE
    )


def phrase(text):
    return " ".join(words(text.casefold().translate(TRANS)))


def directory_subject(value):
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or len(value) > 2048
        or "\n" in value
    ):
        return ""
    return Path(value.split("/.worktree/", 1)[0]).name


def literal_workdirs(body):
    """Only literal properties of a tools.exec_command argument; no shell/JS evaluation."""
    if "exec_command" not in body or "workdir" not in body:
        return []
    tokens = [
        m[0] for m in JS_TOKEN.finditer(body) if not m[0].startswith(("//", "/*"))
    ]
    found = []
    for i, token in enumerate(tokens):
        if token != "tools" or tokens[i : i + 5] != [
            "tools",
            ".",
            "exec_command",
            "(",
            "{",
        ]:
            continue
        depth = 1
        for j in range(i + 5, len(tokens)):
            t = tokens[j]
            if (
                depth == 1
                and tokens[j - 1] in ("{", ",")
                and t in ("workdir", "'workdir'", '"workdir"')
                and tokens[j + 1 : j + 2] == [":"]
                and j + 2 < len(tokens)
            ):
                val = tokens[j + 2]
                if (
                    len(val) > 2
                    and val[0] in "\"'\x60"
                    and val[-1] == val[0]
                    and "\\" not in val
                    and "$" not in val
                ):
                    found.append(val[1:-1])
            if t in ("{", "[", "("):
                depth += 1
            elif t in ("}", "]", ")"):
                depth -= 1
            if not depth:
                break
    return found


def record(db, sid, row, stamp, line):
    p = row.get("payload") or {}
    typ = row.get("type")
    kind = p.get("type") if typ == "event_msg" else typ
    if (
        (line == 1 and typ == "session_meta")
        or typ == "turn_context"
        or (typ == "event_msg" and kind in ("task_started", "task_complete", "turn_aborted"))
    ):
        db.execute(
            "INSERT OR REPLACE INTO activity_markers VALUES(?,?,?)", (sid, line, kind)
        )
    dirs = []
    if typ == "turn_context":
        dirs = [p.get("cwd")]
    elif (
        typ == "response_item"
        and p.get("type") == "function_call"
        and p.get("name", "").split(".")[-1] == "exec_command"
    ):
        try:
            args = json.loads(p.get("arguments", ""))
        except (TypeError, ValueError):
            return
        if isinstance(args, dict):
            dirs = [args.get("workdir")]
    elif (
        typ == "response_item"
        and p.get("type") == "custom_tool_call"
        and p.get("name", "").split(".")[-1] == "exec"
    ):
        body = p.get("input")
        if isinstance(body, str):
            dirs = literal_workdirs(body)
    elif typ == "event_msg" and p.get("type") == "thread_name_updated":
        title = p.get("thread_name")
        if isinstance(title, str) and title.strip():
            from work_memory import redact

            db.execute(
                "INSERT OR REPLACE INTO activity_titles VALUES(?,?)",
                (sid, redact(title)[:240]),
            )
    for subject in set(filter(None, map(directory_subject, dirs))):
        db.execute(
            "INSERT INTO activity_dirs(session,subject,at,line) VALUES(?,?,?,?) "
            "ON CONFLICT(session,subject) DO UPDATE SET at=excluded.at,line=excluded.line "
            "WHERE julianday(excluded.at)>=julianday(activity_dirs.at)",
            (sid, subject, stamp, line),
        )


def backfill(memory, days=None, titles=None):
    """Index only scope-checked known sessions. Never evaluate command text."""
    if days is not None and days < 1:
        raise ValueError("--days must be positive")
    cutoff = (
        (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).timestamp()
        if days is not None
        else 0
    )
    roots = [Path(r).expanduser().resolve() for r in memory.config["sources"]]
    allowed = memory.config.get("include_projects", [])
    known = {
        r["id"]: r
        for r in memory.db.execute("SELECT id,source,project FROM sessions")
        if not allowed or r["project"] in allowed
    }
    count = 0
    from work_memory import MAX_LINE, redact

    for sid, row in known.items():
        path = Path(row["source"])
        if (
            not path.is_file()
            or path.is_symlink()
            or not any(path.resolve().is_relative_to(r) for r in roots)
        ):
            continue
        if path.stat().st_mtime < cutoff:
            continue
        with path.open("rb") as f, memory.lock(), memory.db:
            try:
                meta = json.loads(f.readline(MAX_LINE + 1))
            except ValueError:
                continue
            payload = meta.get("payload", {})
            if (
                meta.get("type") != "session_meta"
                or payload.get("id") != sid
                or payload.get("cwd") is None
            ):
                continue
            memory.db.execute("DELETE FROM activity_dirs WHERE session=?", (sid,))
            memory.db.execute("DELETE FROM activity_markers WHERE session=?", (sid,))
            record(memory.db, sid, meta, payload.get("timestamp", ""), 1)
            num = 1
            while True:
                raw = f.readline(MAX_LINE + 1)
                if not raw:
                    break
                num += 1
                if len(raw) > MAX_LINE:
                    while raw and not raw.endswith(b"\n"):
                        raw = f.readline(MAX_LINE + 1)
                    continue
                if not raw.endswith(b"\n") or not any(
                    k in raw
                    for k in (
                        b"workdir", b"turn_context", b"thread_name_updated",
                        b"task_started", b"task_complete", b"turn_aborted",
                    )
                ):
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict):
                    record(
                        memory.db,
                        sid,
                        event,
                        event.get("timestamp", payload.get("timestamp", "")),
                        num,
                    )
        count += 1
    if titles:
        with Path(titles).open(encoding="utf-8") as stream, memory.lock(), memory.db:
            for line in stream:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if (
                    isinstance(r, dict)
                    and r.get("id") in known
                    and isinstance(r.get("thread_name"), str)
                ):
                    memory.db.execute(
                        "INSERT OR REPLACE INTO activity_titles VALUES(?,?)",
                        (r["id"], redact(r["thread_name"])[:240]),
                    )
    return {"files_checked": count}


def workdir_turn(db, session, line):
    """Evidence from the turn which actually supplied the matching workdir."""
    sid = session["id"]
    previous = db.execute(
        "SELECT MAX(line) FROM activity_markers WHERE session=? AND line<? AND kind!='turn_context'",
        (sid, line),
    ).fetchone()[0]
    following = db.execute(
        "SELECT line,kind FROM activity_markers WHERE session=? AND line>? AND kind!='turn_context' "
        "ORDER BY line LIMIT 1", (sid, line),
    ).fetchone()
    if previous is None:
        return None  # No native markers indexed for this session yet.
    # task_complete may contain the turn's final answer on the same line.
    end = following["line"] + (following["kind"] == "task_complete") if following else 2**63 - 1
    args = (sid, session["source"])
    user_events = "SELECT id,timestamp,role,text,line FROM events WHERE session=? AND source=? AND role='user'"
    user = db.execute(
        user_events + " AND line>? AND line<=? ORDER BY line DESC LIMIT 1",
        (*args, previous, line),
    ).fetchone()
    if not user and db.execute(
        "SELECT 1 FROM activity_markers WHERE session=? AND line=? AND kind='turn_context'",
        (sid, line),
    ).fetchone():
        # Codex may record context before the user message of an already started turn.
        user = db.execute(
            user_events + " AND line>? AND line<? ORDER BY line LIMIT 1", (*args, line, end),
        ).fetchone()
    if not user:
        return None
    next_user = db.execute(
        "SELECT MIN(line) FROM events WHERE session=? AND source=? AND role='user' AND line>?",
        (*args, user["line"]),
    ).fetchone()[0]
    answer = db.execute(
        "SELECT id,timestamp,role,text FROM events WHERE session=? AND source=? "
        "AND line>? AND line<? AND role='assistant' ORDER BY line DESC LIMIT 1",
        (*args, max(user["line"], line), min(end, next_user) if next_user is not None else end),
    ).fetchone()
    return dict(answer) if answer else {key: user[key] for key in ("id", "timestamp", "role", "text")}


def lookup(memory, query, project=None, client=None, limit=8):
    if client is None and status_request(query):
        agents = [
            name
            for name, pattern in (
                ("codex", r"\b(?:кодекс\w*|codex)\b"),
                ("claude", r"\b(?:клод\w*|claude)\b"),
                ("antigravity", r"\b(?:гугл\w*|google|antigravity)\b"),
                ("kimi", r"\b(?:кими\w*|kimi\w*)\b"),
            )
            if re.search(pattern, query, re.I)
        ]
        client = agents[0] if len(agents) == 1 else None
    query_words = [w for w in words(query) if w not in NOISE]
    if not query_words:
        return []
    needle = phrase(" ".join(query_words))
    if not needle or len(needle) > 250:
        return []

    def matches(value):
        return " " + needle + " " in " " + phrase(value.casefold()) + " "

    allowed = memory.config.get("include_projects", [])
    where = ["s.id NOT GLOB 'owner-*'"]
    args = []
    if allowed:
        where.append("s.project IN (" + ",".join("?" for _ in allowed) + ")")
        args.extend(allowed)
    if project:
        where.append("s.project=?")
        args.append(project)
    # Existing read-only snapshots can be queried before their first writable migration.
    tables = {
        r[0]
        for r in memory.db.execute(
            "SELECT name FROM sqlite_schema WHERE name IN ('activity_dirs','activity_markers','activity_titles')"
        )
    }
    title_select = (
        "(SELECT title FROM activity_titles WHERE session=s.id)"
        if "activity_titles" in tables
        else "NULL"
    )
    rows = memory.db.execute(
        "SELECT s.*, "
        + title_select
        + " AS title FROM sessions s WHERE "
        + " AND ".join(where),
        args,
    )
    results = []
    for s in rows:
        path = Path(s["source"])
        name = path.name
        agent = (
            "antigravity"
            if name.startswith("ag-")
            else "claude"
            if name.startswith("claude-")
            else "codex"
            if name.startswith("rollout-")
            else "kimi"
            if path.parent.name == "kimi-sessions"
            else "unknown"
        )
        if client and agent != client:
            continue
        match = None
        at = None
        evidence = None
        subject_event = None
        if "activity_dirs" in tables:
            for d in memory.db.execute(
                "SELECT subject,at,line FROM activity_dirs WHERE session=? ORDER BY julianday(at) DESC",
                (s["id"],),
            ):
                if matches(d["subject"]):
                    match = "workdir"
                    at = d["at"]
                    evidence = {"subject": d["subject"], "line": d["line"]}
                    if "activity_markers" in tables:
                        subject_event = workdir_turn(memory.db, s, d["line"])
                    break
        if not match and (
            matches(s["project"]) or matches(directory_subject(s["cwd"]))
        ):
            match = "workspace"
            at = s["updated"]
        if not match and s["title"] and matches(s["title"]):
            match = "title"
            at = s["updated"]
        if not match:
            seed = needle.split()[0]
            original = query_words[0]
            for e in memory.db.execute(
                "SELECT id,timestamp,role,text FROM events WHERE session=? AND role IN ('user','assistant') "
                "AND (instr(lower(text),?) OR instr(text,?) OR instr(text,?) OR instr(text,?)) "
                "ORDER BY julianday(timestamp) DESC,seq DESC",
                (s["id"], seed, original, original.capitalize(), original.upper()),
            ):
                if matches(e["text"]):
                    match = "mention"
                    at = e["timestamp"]
                    evidence = {"event_id": e["id"]}
                    subject_event = dict(e)
                    break
        if not match:
            continue
        latest = memory.db.execute(
            "SELECT id,timestamp,role,text FROM events WHERE session=? AND role IN ('user','assistant') "
            "ORDER BY julianday(timestamp) DESC,seq DESC LIMIT 1",
            (s["id"],),
        ).fetchone()
        last = dict(latest) if latest else None
        if last:
            last["text"] = last["text"][:450]
        if match in ("workspace", "title"):
            subject_event = last
        if subject_event:
            subject_event["text"] = subject_event["text"][:450]
        results.append(
            {
                "id": s["id"],
                "agent": agent,
                "project": s["project"],
                "title": s["title"],
                "match": match,
                "matched_at": at,
                "evidence": evidence,
                "turn_state": s["state"],
                "state_at": s["updated"],
                "last_event": last,
                "subject_event": subject_event,
            }
        )

    # Direct observations outrank conversation mentions. Compare ISO times as instants.
    def instant(s):
        try:
            return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, AttributeError):
            return 0

    results.sort(
        key=lambda r: (
            r["match"] in ("workspace", "workdir"),
            r["match"] == "title",
            instant(r["matched_at"]),
            instant(r["state_at"]),
            r["id"],
        ),
        reverse=True,
    )
    return results[:limit]
