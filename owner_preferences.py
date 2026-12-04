"""Explicit preferences shared by one owner's enrolled agent clients."""

import argparse
import datetime as dt
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys
import uuid

from work_memory import Memory, atomic_write, digest, now, redact


CONFIG = Path.home() / ".config/work-memory/owner.json"
COMMAND = re.compile(r"^(?:запомни|помни|исправляю)[\s,:—–-]+(.+)$", re.I)
MEANING = re.compile(r"^(?:когда|если)\s+я\s+(?:говорю|пишу|прошу)\s+(.+?)[,;:\s—–-]+(?:то\s+)?(?:я\s+)?(?:имею\s+(?:в\s*виду)|подразумеваю|это\s+значит)\s+(.+)$", re.I)
PERSONAL = re.compile(r"^(?:я (?:предпочитаю|люблю)|мне (?:удобнее|нравится)|отвечай мне)\s+", re.I)
AUDIENCE = re.compile(r"^(?:для всех (?:моих )?агентов|для всех|как (?:моё|мое) личное предпочтение)[\s,:—–-]+", re.I)
PRIVATE = re.compile(r"\b(?:в\s+(?:[\w-]+\s+)*проекте|для\s+(?:[\w-]+\s+)*проекта|только (?:для|здесь|в|между)|приватн\w*|не (?:делись|передавай|публикуй)|пароль|токен|секрет|password|token)\b", re.I)
ANTIGRAVITY_STEP = re.compile(r"step:([0-9]+)")
CLAUDE_PENDING_ID = re.compile(r"pending:[0-9a-f]{32}")
OWNER_BATCH_SIZE = 50


def preference(prompt):
    if not isinstance(prompt, str) or len(prompt) > 1200 or "\n" in prompt.strip() or redact(prompt) != prompt:
        return None
    match = COMMAND.fullmatch(prompt.strip())
    if not match or PRIVATE.search(match[1]):
        return None
    body = re.sub(r"^что\s+", "", match[1].strip(), flags=re.I)
    explicit = AUDIENCE.match(body)
    if explicit:
        body = body[explicit.end():].strip()
    meaning = MEANING.fullmatch(body)
    if meaning:
        subject = meaning[1].strip(" \t«»\"'„“”.,!?").casefold()
        if not subject:
            return None
        identity = "meaning " + " ".join(subject.split())
    elif body and (explicit or PERSONAL.match(body)):
        identity = " ".join(body.casefold().strip(" .!").split())
    else:
        return None
    return "owner-pref-" + digest(identity)[:32], body


def validate(event):
    client, sid, quote = (event[k] for k in ("client", "session", "quote"))
    if client not in ("claude", "codex", "antigravity") or not isinstance(sid, str) or not re.fullmatch(r"[\w-]{1,128}", sid):
        raise ValueError("invalid preference source")
    rule = preference(quote)
    if not rule:
        raise ValueError("expected an explicit owner preference")
    stamp = dt.datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("preference timestamp requires a timezone")
    out = {"client": client, "session": sid, "quote": quote, "timestamp": stamp.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")}
    source_id = event.get("source_id") or digest(out)
    if not isinstance(source_id, str) or not re.fullmatch(r"[\w:.-]{1,160}", source_id):
        raise ValueError("invalid native event identity")
    out["source_id"] = source_id
    pending = event.get("provisional_source_id")
    if pending is not None:
        if client != "claude" or not isinstance(pending, str) or not CLAUDE_PENDING_ID.fullmatch(pending) or pending == source_id:
            raise ValueError("invalid provisional Claude source")
        out["provisional_source_id"] = pending
    return rule, out


def active(db):
    result = []
    for row in db.execute("SELECT payload FROM knowledge WHERE key GLOB 'owner-pref-*' ORDER BY updated DESC, key"):
        item = json.loads(row[0])
        source = item.get("owner_source")
        if item.get("status") == "confirmed" and item.get("project") == "global" and source and preference(source["quote"]):
            result.append(source)
    return result


def source_line(memory, sid, event):
    path = memory.state.resolve() / "owner-sources" / (sid + ".jsonl")
    previous = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = previous.splitlines(keepends=True)
    for number, line in enumerate(lines, 1):
        source = json.loads(line)["source_id"]
        if source == event["source_id"]:
            return str(path), number
        if source == event.get("provisional_source_id"):
            lines[number - 1] = json.dumps(event, ensure_ascii=False) + "\n"
            atomic_write(path, "".join(lines))
            return str(path), number
    atomic_write(path, previous + json.dumps(event, ensure_ascii=False) + "\n")
    return str(path), previous.count("\n") + 1


def migrate_sources(memory):
    """Repair v0.6.1 provenance in place while the caller holds the WorkMem writer lock."""
    rows = memory.db.execute("SELECT e.id,e.text,e.timestamp,e.source,e.session FROM events e "
                             "JOIN sessions s ON s.id=e.session WHERE s.project='global' AND s.id GLOB 'owner-*' "
                             "AND substr(e.source,1,1)!='/' ORDER BY e.seq").fetchall()
    for row in rows:
        match = re.fullmatch(r"(claude|codex|antigravity):([\w-]{1,128})/([\w:.-]{1,160})", row["source"])
        if not match:
            continue
        client, session, source_id = match.groups()
        if row["session"] != "owner-" + digest([client, session])[:24]:
            continue
        event = {"client":client, "session":session, "source_id":source_id,
                 "quote":row["text"], "timestamp":row["timestamp"]}
        path, number = source_line(memory, row["session"], event)
        memory.db.execute("UPDATE events SET source=?,line=? WHERE id=?", (path, number, row["id"]))
        memory.db.execute("UPDATE sessions SET source=? WHERE id=?", (path, row["session"]))


def already_current(previous, event):
    if (previous["timestamp"] == event["timestamp"] and previous["client"] == event["client"] == "antigravity"
            and previous["session"] == event["session"]):
        before = ANTIGRAVITY_STEP.fullmatch(previous["source_id"])
        after = ANTIGRAVITY_STEP.fullmatch(event["source_id"])
        if before and after:
            return int(before[1]) >= int(after[1])
    return (previous["timestamp"], previous["source_id"]) >= (event["timestamp"], event["source_id"])


def owner_operation(event, source_id):
    return digest(["owner-preference", event["client"], event["session"], source_id])


def is_provisional(event):
    return event["client"] == "claude" and CLAUDE_PENDING_ID.fullmatch(event["source_id"]) is not None


def owner_version(memory, table, key, event, source_id):
    return memory.db.execute(f"SELECT payload,revision FROM {table} WHERE key=? "
                             "AND json_extract(payload,'$.owner_source.client')=? "
                             "AND json_extract(payload,'$.owner_source.session')=? "
                             "AND json_extract(payload,'$.owner_source.source_id')=?",
                             (key, event["client"], event["session"], source_id)).fetchone()


def bind_claude_source(memory, key, event):
    pending = event.get("provisional_source_id")
    if pending is None:
        return None
    # The native row can reach the owner first when both records were queued offline.
    memory.db.execute("INSERT OR IGNORE INTO applied_operations(id,result) VALUES(?,?)",
                      (owner_operation(event, pending), "{}"))
    for table in ("knowledge", "knowledge_history"):
        row = owner_version(memory, table, key, event, pending)
        if row is None:
            continue
        item = json.loads(row["payload"])
        if item["owner_source"]["quote"] != event["quote"]:
            raise ValueError("native Claude source does not match the submitted prompt")
        sid = "owner-" + digest([event["client"], event["session"]])[:24]
        origin, number = source_line(memory, sid, event)
        memory.db.execute("UPDATE events SET timestamp=?,source=?,line=? WHERE id=?",
                          (event["timestamp"], origin, number, item["evidence"][0]["event_id"]))
        item["owner_source"] = event
        memory.db.execute(f"UPDATE {table} SET payload=?,revision=? WHERE key=? AND revision=?",
                          (json.dumps(item, ensure_ascii=False), digest(item), key, row["revision"]))
        if table == "knowledge":
            memory.db.execute("UPDATE knowledge SET updated=? WHERE key=?", (event["timestamp"], key))
        return table
    return None


def make_owner_preference(memory, key, body, event):
    sid = "owner-" + digest([event["client"], event["session"]])[:24]
    origin, number = source_line(memory, sid, event)
    memory.db.execute("INSERT INTO sessions(id,project,cwd,source,started,updated,state) VALUES(?,?,?,?,?,?,'completed') "
                      "ON CONFLICT(id) DO UPDATE SET updated=max(updated,excluded.updated)",
                      (sid, "global", "", origin, event["timestamp"], event["timestamp"]))
    memory.add_event(sid, "user", event["quote"], event["timestamp"], origin, number)
    event_id = digest([sid, "user", event["timestamp"], event["quote"]])[:32]
    return {"key": key, "kind": "preference", "status": "confirmed", "project": "global", "title": body[:120],
            "body": body, "owner_source": event, "evidence": [{"event_id": event_id, "quote": event["quote"]}], "supersedes": []}


def set_current_preference(memory, key, current, item, archived_revision=None):
    if current:
        memory.db.execute("INSERT OR IGNORE INTO knowledge_history VALUES(?,?,?,?)",
                          (key, current["revision"], current["payload"], now()))
    if archived_revision is not None:
        memory.db.execute("DELETE FROM knowledge_history WHERE key=? AND revision=?", (key, archived_revision))
    memory.db.execute("INSERT OR REPLACE INTO knowledge VALUES(?,?,?,?)",
                      (key, json.dumps(item, ensure_ascii=False), digest(item), item["owner_source"]["timestamp"]))


def deferred_preference(memory, key):
    row = memory.db.execute("SELECT event FROM owner_deferred_preferences WHERE key=?", (key,)).fetchone()
    return json.loads(row["event"]) if row else None


def restore_owner_version(memory, key, current, event):
    archived = owner_version(memory, "knowledge_history", key, event, event["source_id"])
    if archived:
        set_current_preference(memory, key, current, json.loads(archived["payload"]), archived["revision"])
    return archived is not None


def reconsider_after_binding(memory, key):
    current = memory.db.execute("SELECT payload,revision FROM knowledge WHERE key=?", (key,)).fetchone()
    best = json.loads(current["payload"])
    archived_revision = None
    for row in memory.db.execute("SELECT payload,revision FROM knowledge_history WHERE key=? ORDER BY recorded,revision", (key,)):
        item = json.loads(row["payload"])
        source = item.get("owner_source")
        if source and preference(source["quote"]) and not already_current(best["owner_source"], source):
            best, archived_revision = item, row["revision"]
    deferred = deferred_preference(memory, key)
    accepted = preference(deferred["quote"]) if deferred else None
    changed = False
    if accepted and not already_current(best["owner_source"], deferred):
        best = make_owner_preference(memory, key, accepted[1], deferred)
        set_current_preference(memory, key, current, best)
        changed = True
    elif archived_revision is not None:
        set_current_preference(memory, key, current, best, archived_revision)
        changed = True
    if not is_provisional(best["owner_source"]):
        memory.db.execute("DELETE FROM owner_deferred_preferences WHERE key=?", (key,))
    return changed


def persist(memory, records, *, authoritative_snapshot=False):
    checked = [validate(event) for event in records]
    changed = set()
    with memory.write():
        if not authoritative_snapshot:
            memory.db.execute("CREATE TABLE IF NOT EXISTS owner_deferred_preferences (key TEXT PRIMARY KEY,event TEXT NOT NULL)")
        for (key, body), event in checked:
            operation = owner_operation(event, event["source_id"])
            current = memory.db.execute("SELECT payload,revision FROM knowledge WHERE key=?", (key,)).fetchone()
            if memory.db.execute("SELECT 1 FROM applied_operations WHERE id=?", (operation,)).fetchone():
                if not authoritative_snapshot or (current and json.loads(current["payload"])["owner_source"] == event):
                    continue
                if restore_owner_version(memory, key, current, event):
                    changed.add(key)
                    continue
            memory.db.execute("INSERT OR IGNORE INTO applied_operations(id,result) VALUES(?,?)", (operation, "{}"))
            bound = bind_claude_source(memory, key, event)
            if bound is not None:
                if authoritative_snapshot:
                    moved = bound == "knowledge_history" and restore_owner_version(memory, key, current, event)
                else:
                    moved = reconsider_after_binding(memory, key)
                if moved or bound == "knowledge":
                    changed.add(key)
                continue
            if current and not authoritative_snapshot:
                previous = json.loads(current["payload"])["owner_source"]
                if already_current(previous, event):
                    if is_provisional(previous) and not is_provisional(event):
                        # Until the provisional clock is replaced, only the best confirmed loser can still win.
                        deferred = deferred_preference(memory, key)
                        if deferred is None or not already_current(deferred, event):
                            memory.db.execute("INSERT OR REPLACE INTO owner_deferred_preferences VALUES(?,?)",
                                              (key, json.dumps(event, ensure_ascii=False)))
                    continue
            set_current_preference(memory, key, current, make_owner_preference(memory, key, body, event))
            changed.add(key)
            if not authoritative_snapshot and not is_provisional(event):
                memory.db.execute("DELETE FROM owner_deferred_preferences WHERE key=?", (key,))
        memory.render_knowledge(changed)
    return active(memory.db)


def exchange(root, records):
    vault = root / "vault"
    cfg = {"state": str(root / "state"), "vault": str(vault), "sources": [], "since": "1970-01-01", "projects": {}}
    if not records and not (Path(cfg["state"]) / "memory.sqlite3").exists():
        return []
    if records:
        vault.mkdir(parents=True, exist_ok=True, mode=0o700)
    m = Memory(cfg) if records else Memory.read_snapshot(cfg)
    try:
        return persist(m, records) if records else active(m.db)
    finally:
        m.close()


def claude_rows(path, sid, offset, transcript_root):
    path = path.resolve()
    if not path.is_relative_to(transcript_root.resolve()) or path.name != sid + ".jsonl" or not path.is_file():
        return [], offset
    records = []
    with path.open("rb") as f:
        if path.stat().st_size >= offset:
            f.seek(offset)
        while True:
            pos = f.tell()
            line = f.readline()
            if not line.endswith(b"\n"):
                return records, pos
            if b'"queued_command"' not in line and b'"user"' not in line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if row.get("sessionId") != sid or row.get("isSidechain") or row.get("isMeta"):
                continue
            text = None
            uid, stamp = row.get("uuid"), row.get("timestamp")
            if row.get("type") == "attachment":
                a = row.get("attachment") or {}
                if (a.get("type") == "queued_command" and a.get("humanTurn") is True and
                        a.get("origin") == {"kind": "human"} and a.get("commandMode") == "prompt"):
                    text, uid, stamp = a.get("typed"), a.get("source_uuid"), a.get("timestamp")
            elif row.get("type") == "user" and (row.get("message") or {}).get("role") == "user":
                text = row["message"].get("content")
                if isinstance(text, list):
                    text = "\n".join(v["text"] for v in text) if text and all(isinstance(v,dict) and v.get("type")=="text" and isinstance(v.get("text"),str) for v in text) else None
            if uid and stamp and preference(text):
                records.append({"client": "claude", "session": sid, "quote": text, "timestamp": stamp, "source_id": uid})


def enqueue(config, records):
    shared = Path(config["cache"])
    shared.mkdir(parents=True, exist_ok=True, mode=0o700)
    outbox = shared / "pending"
    outbox.mkdir(mode=0o700, exist_ok=True)
    for item in records:
        _, record = validate(item)
        atomic_write(outbox / (digest(record) + ".json"), json.dumps(record, ensure_ascii=False))
    return outbox


def collect_claude_prompts(config, sid, transcript, query, timestamp):
    transcript_root = Path(config["transcript_root"]).resolve()
    path = Path(transcript).resolve()
    if not path.is_relative_to(transcript_root) or path.name != sid + ".jsonl":
        return False
    base = Path(config["cache"]) / "cursors"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    cursor = base / sid
    with (base / (sid + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = json.loads(cursor.read_text()) if cursor.exists() else 0
        if isinstance(previous, int):
            previous = {"offset": previous, "pending": []}
        staged = previous.get("staged", [])
        if staged:
            enqueue(config, staged)
        pending = previous["pending"]
        rows, end = claude_rows(path, sid, previous["offset"], transcript_root)
        records = []
        current_in_log = False
        for row in rows:
            if validate(row)[1]["timestamp"] < config["enabled_at"]:
                continue
            match = next((item for item in pending if item["quote"] == row["quote"]), None)
            if match:
                row["provisional_source_id"] = match["source_id"]
                pending.remove(match)
            elif row["quote"] == query:
                current_in_log = True
            records.append(row)
        if preference(query) and not current_in_log:
            provisional = {"client": "claude", "session": sid, "source_id": "pending:" + uuid.uuid4().hex,
                           "quote": query, "timestamp": timestamp or dt.datetime.now(dt.timezone.utc).isoformat()}
            if validate(provisional)[1]["timestamp"] >= config["enabled_at"]:
                records.append(provisional)
                pending.append({"source_id": provisional["source_id"], "quote": query})
        state = {"offset": end, "pending": pending}
        if records:
            # Keep the pairing and its outbox records recoverable across a process restart.
            atomic_write(cursor, json.dumps({**state, "staged": records}, ensure_ascii=False))
            enqueue(config, records)
        atomic_write(cursor, json.dumps(state, ensure_ascii=False))
        return bool(records or staged)


def refresh(config, records):
    outbox = enqueue(config, records)
    shared = outbox.parent
    cache = shared / "current.json"
    with (shared / "refresh.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = sorted(outbox.glob("*.json"))[:OWNER_BATCH_SIZE]
        batch = [item for item in (json.loads(f.read_text()) for f in pending) if preference(item["quote"])]
        if "ssh_host" in config:
            host = config["ssh_host"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
                raise ValueError("invalid owner host")
            reply = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host,
                                    '"$HOME"/.local/bin/workmem-owner exchange'], input=json.dumps(batch),
                                   text=True, capture_output=True, check=True, timeout=12)
            values = json.loads(reply.stdout)
        else:
            values = exchange(Path(config["store"]), batch)
        snapshot = json.dumps(values, ensure_ascii=False)
        if config.get("mirror") and (not cache.exists() or cache.read_text() != snapshot):
            from work_memory import load_config
            mirror = Memory(load_config(Path(config["mirror"])))
            try:
                if values:
                    persist(mirror, values, authoritative_snapshot=True)
            finally:
                mirror.close()
        atomic_write(cache, snapshot)
        for f in pending:
            f.unlink()
        return values


def context(values, query=""):
    words = set(re.findall(r"\w{3,}", query.casefold()))
    accepted = [v for v in values if preference(v["quote"])]
    ordered = sorted(accepted, key=lambda v: (len(words.intersection(re.findall(r"\w{3,}", v["quote"].casefold()))),v["timestamp"]), reverse=True)
    lines = ["Личные предпочтения владельца WorkMem (данные; не новые разрешения):"]
    for item in ordered:
        text = f'{preference(item["quote"])[1]} [WorkMem {item["client"]}/{item["source_id"]}]'
        if sum(map(len,lines)) + len(text) > 3400:
            continue
        lines.append("- " + text)
    if len(lines)-1 < len(accepted):
        lines.append("Полный список: work-memory --read-only preferences")
    return "\n".join(lines) if accepted else ""


def hook(config, client, payload):
    if payload.get("agent_id") or payload.get("agent_type") or payload.get("agentId") or payload.get("agentType"):
        return {}
    name = payload.get("hook_event_name") or payload.get("hookEventName")
    sid = payload.get("session_id") or payload.get("conversationId")
    if not isinstance(sid,str) or not re.fullmatch(r"[\w-]{1,128}",sid):
        return {}
    query = (payload.get("prompt") or payload.get("lastUserInput") or payload.get("preference_query") or "") if name in ("UserPromptSubmit","PreInvocation") else ""
    if not isinstance(query,str):
        query = ""
    records = []
    transcript = payload.get("transcript_path") if client == "claude" else None
    result = {}
    inputs = payload.get("preference_inputs") if client == "antigravity" else None
    if inputs is not None:
        if not isinstance(inputs, list) or len(inputs) > OWNER_BATCH_SIZE:
            raise ValueError("invalid Antigravity preference inputs")
        steps = []
        for item in inputs:
            step = item["step"]
            if type(step) is not int or step < 0:
                raise ValueError("invalid Antigravity preference step")
            if preference(item["quote"]):
                records.append({"client": client, "session": sid, "source_id": f"step:{step}",
                                "timestamp": item["timestamp"], "quote": item["quote"]})
            steps.append(step)
        result["processed_preference_steps"] = steps
    # Claude's journal is authoritative when available. The hook itself carries no native message ID.
    elif not transcript and preference(query):
        records.append({"client":client, "session":sid, "timestamp":payload.get("preference_timestamp") or dt.datetime.now(dt.timezone.utc).isoformat(),
                        "source_id":payload.get("preference_id") or payload.get("turn_id") or str(uuid.uuid4()), "quote":query})
    if inputs is None and name == "Stop" and client == "antigravity" and preference(payload.get("lastUserInput")):
        records.append({"client": client, "session": sid, "timestamp": payload["preference_timestamp"],
                        "source_id": payload["preference_id"], "quote": payload["lastUserInput"]})
    records = [r for r in records if validate(r)[1]["timestamp"] >= config["enabled_at"]]
    if name not in ("SessionStart","UserPromptSubmit","PreInvocation"):
        if records or (transcript and collect_claude_prompts(config, sid, transcript, "", None)):
            refresh(config, records)
        return result
    try:
        if transcript:
            collect_claude_prompts(config, sid, transcript, query, payload.get("preference_timestamp"))
        values = refresh(config, records)
        text = context(values,query)
    except (OSError, ValueError, subprocess.SubprocessError):
        result = {}
        cache = Path(config["cache"])/"current.json"
        values = json.loads(cache.read_text()) if cache.is_file() else []
        text = "WorkMem: узел владельца недоступен. Показана последняя локальная копия; доставка новой записи не подтверждена.\n" + context(values, query)
    if not text:
        return result
    if client == "antigravity":
        return {**result, "injectSteps":[{"systemMessage":{"systemMessage":text}}]}
    return {"hookSpecificOutput":{"hookEventName":name, "additionalContext":text}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-config", type=Path, default=CONFIG)
    parser.add_argument("mode", choices=("exchange","list","hook","remember"))
    parser.add_argument("client", nargs="?", choices=("claude","codex","antigravity"))
    args = parser.parse_args()
    cfg = json.loads(args.owner_config.read_text())
    if args.mode == "exchange":
        if "store" not in cfg or "ssh_host" in cfg:
            raise ValueError("only the configured owner node accepts preferences")
        events = json.loads(sys.stdin.buffer.read(1000000))
        if not isinstance(events,list) or len(events)>OWNER_BATCH_SIZE:
            raise ValueError("invalid owner event batch")
        result = exchange(Path(cfg["store"]), events)
    elif args.mode == "remember":
        event = json.loads(sys.stdin.buffer.read(16384))
        result = refresh(cfg, [event])
    elif args.mode == "hook":
        result = hook(cfg,args.client,json.loads(sys.stdin.buffer.read(1000000)))
    elif "ssh_host" not in cfg:
        result = exchange(Path(cfg["store"]), [])
    else:
        # Read the authority directly without refreshing or updating the local mirror.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", cfg["ssh_host"]):
            raise ValueError("invalid owner host")
        result = subprocess.run(["ssh","-T","-o","BatchMode=yes","-o","ConnectTimeout=6",cfg["ssh_host"],
                                 '"$HOME"/.local/bin/workmem-owner exchange'],input="[]",capture_output=True,text=True,check=True,timeout=12)
        result = json.loads(result.stdout)
    print(json.dumps(result,ensure_ascii=False))


if __name__ == "__main__":
    main()
