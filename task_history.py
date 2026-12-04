"""Read the task-related parts of owner-visible sessions, including earlier interactions."""

import json
import re
from collections import deque


TICKET = re.compile(r"(?<![\w-])[A-Z][A-Z0-9]*(?:-[A-Z][A-Z0-9]*)*-[0-9][A-Z0-9]*(?![\w-])", re.I | re.ASCII)


def history(memory, key, project=None, after=None, limit=8, match=None):
    key = key.upper()
    if len(key) > 80 or not TICKET.fullmatch(key) or (after is not None and after < 0):
        raise ValueError("Expected a task key such as DEMO-42 and a nonnegative cursor")
    allowed = memory.config.get("include_projects", [])
    result = {"key": key, "cursor": after or 0, "sessions": [], "has_more": False}
    changes = []
    where = ["EXISTS (SELECT 1 FROM events e WHERE e.session=s.id AND e.role='user' AND instr(upper(e.text),?)>0)"]
    args = [key]
    if allowed:
        where.append("s.project IN (" + ",".join("?" for _ in allowed) + ")")
        args.extend(allowed)
    if project:
        where.append("s.project=?")
        args.append(project)
    rows = memory.db.execute("SELECT s.id,s.project,s.state AS session_state FROM sessions s WHERE " + " AND ".join(where), args)
    for session in rows:
        active = False
        recent = deque(maxlen=limit)
        interaction = None
        question = None
        for row in memory.db.execute(
                "SELECT seq,id,role,timestamp,text FROM events WHERE session=? AND role!='system' "
                "ORDER BY julianday(timestamp),seq", (session["id"],)):
            if row["role"] == "user":
                keys = TICKET.findall(row["text"])
                if keys:
                    active = key in (k.upper() for k in keys)
            if not active or row["seq"] <= (after or 0):
                continue
            if match and match.casefold() not in row["text"].casefold():
                continue
            item = dict(row)
            if item["role"] == "interaction":
                info = json.loads(item["text"])
                interaction = {**info, "event_id": item["id"], "timestamp": item["timestamp"]}
                if info["kind"] == "question":
                    question = interaction
            item["text"] = item["text"][:1000]
            if after is not None:
                changes.append((item["seq"], dict(session), item,
                                interaction if item["role"] == "interaction" else None))
                continue
            recent.append(item)
            result["cursor"] = max(result["cursor"], item["seq"])
        if recent:
            result["sessions"].append({**dict(session), "last_at": recent[-1]["timestamp"],
                                       "recent": list(recent), "question": question, "interaction": interaction})
    if after is not None:
        groups = {}
        changes.sort(key=lambda change: change[0])
        result["has_more"] = len(changes) > limit
        for seq, session, item, detail in changes[:limit]:
            group = groups.setdefault(session["id"], {**session, "recent": [], "question": None, "interaction": None})
            group["recent"].append(item)
            group["last_at"] = item["timestamp"]
            if detail:
                group["interaction"] = detail
                if detail["kind"] == "question":
                    group["question"] = detail
            result["cursor"] = seq
        result["sessions"] = list(groups.values())
    result["sessions"].sort(key=lambda s: (s["last_at"], s["id"]), reverse=True)
    return result
