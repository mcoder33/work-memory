"""Export enrolled, visible Claude turns and optionally look up task activity on the owner's Mac."""

import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

# The installer places this script next to these two WorkMem modules.
if __package__:
    from session_activity import status_request
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from session_activity import status_request


def atomic(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf-8"
    ) as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def visible(text):
    from work_memory import Memory, redact

    if not isinstance(text, str):
        return ""
    text = text.strip()
    if (
        Memory.injected(text)
        or text.startswith(
            (
                "<",
                "Another Claude session sent a message:",
                "Base directory for this skill:",
                "This session is being continued from a previous conversation",
            )
        )
        or "<system-reminder" in text
        or "<cross-session-message" in text
    ):
        return ""
    # Environment-style assignments (including prefixed variable names) and common credential formats.
    text = re.sub(
        r"""(?i)\b(?:[A-Z0-9_]*_)?(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY)\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)""",
        "[REDACTED]",
        text,
    )
    return redact(text)[:4000]


def normalized(row, sid, root, since, number):
    if (
        row.get("sessionId") != sid
        or row.get("isSidechain")
        or row.get("isMeta")
        or row.get("isCompactSummary")
        or row.get("isApiErrorMessage")
        or not isinstance(row.get("cwd"), str)
        or not row["cwd"]
    ):
        return None
    if Path(row["cwd"]).resolve() != root:
        return None
    typ = row.get("type")
    stamp = row.get("timestamp")
    uid = row.get("uuid")
    role = typ
    final = False
    if typ == "attachment":
        a = row.get("attachment") or {}
        if not (
            a.get("type") == "queued_command"
            and a.get("origin") == {"kind": "human"}
            and a.get("humanTurn") is True
            and a.get("commandMode") == "prompt"
        ):
            return None
        role = "user"
        text = a.get("typed")
        uid = a.get("source_uuid")
        stamp = a.get("timestamp", stamp)
    elif typ in ("user", "assistant"):
        msg = row.get("message") or {}
        if msg.get("role") != typ:
            return None
        text = msg.get("content")
        if isinstance(text, list):
            if typ == "user" and any(
                not isinstance(b, dict) or b.get("type") != "text" for b in text
            ):
                return None
            text = "\n".join(
                b["text"]
                for b in text
                if isinstance(b, dict)
                and b.get("type") == "text"
                and isinstance(b.get("text"), str)
            )
        final = typ == "assistant" and msg.get("stop_reason") == "end_turn"
    else:
        return None
    if not uid or not isinstance(stamp, str):
        return None
    try:
        when = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.tzinfo is None or when < since:
            return None
    except ValueError:
        return None
    value = visible(text)
    if not value:
        return None
    ref = {"client": "claude", "uuid": uid, "line": number}
    if role == "user":
        return {
            "type": "response_item",
            "timestamp": stamp,
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": value}],
                "activity_origin": ref,
            },
        }
    return {
        "type": "event_msg",
        "timestamp": stamp,
        "payload": {
            "type": "task_complete" if final else "workmem_visible_reply",
            "last_agent_message": value,
            "activity_origin": ref,
        },
    }


def capture(cfg, root, sid, transcript):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", sid) or root.resolve() not in {
        Path(r).resolve() for r in cfg["roots"]
    }:
        return 0
    path = transcript.resolve()
    if (
        not path.is_file()
        or path.name != sid + ".jsonl"
        or not path.is_relative_to(Path(cfg["transcripts"]).resolve())
    ):
        return 0
    state = Path(cfg["state"])
    cursors = state / "cursors"
    cursors.mkdir(parents=True, exist_ok=True, mode=0o700)
    cursor = cursors / (sid + ".json")
    out = state / "exports" / ("claude-" + sid + ".jsonl")
    since = dt.datetime.fromisoformat(cfg["enabled_at"].replace("Z", "+00:00"))
    with (cursors / (sid + ".lock")).open("a") as lock, path.open("rb") as stream:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stat = os.fstat(stream.fileno())
        identity = f"{stat.st_dev}:{stat.st_ino}"
        previous = json.loads(cursor.read_text()) if cursor.is_file() else {}
        offset = 0
        number = 0
        if previous.get("identity") == identity and previous["offset"] <= stat.st_size:
            offset, number = previous["offset"], previous["line"]
        if offset == stat.st_size and previous.get("transcript") == str(path):
            return 0
        stream.seek(offset)
        entries = []
        while True:
            start = stream.tell()
            raw = stream.readline(2_000_001)
            if not raw:
                break
            if len(raw) > 2_000_000:
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(2_000_001)
                if raw.endswith(b"\n"):
                    number += 1
                    continue
            if not raw.endswith(b"\n"):
                stream.seek(start)
                break
            number += 1
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict):
                entry = normalized(row, sid, root.resolve(), since, number)
                if entry:
                    entries.append(entry)
        appended = 0
        if entries:
            existing = out.read_text(encoding="utf-8") if out.exists() else ""
            seen = set()
            for l in existing.splitlines():
                origin = json.loads(l)["payload"].get("activity_origin")
                if origin:
                    seen.add(origin["uuid"])
            new = []
            for entry in entries:
                uid = entry["payload"]["activity_origin"]["uuid"]
                if uid in seen:
                    continue
                seen.add(uid)
                new.append(encoded(entry))
                appended += 1
            if new:
                if not existing:
                    existing = encoded(
                        {
                            "type": "session_meta",
                            "timestamp": entries[0]["timestamp"],
                            "payload": {
                                "id": sid,
                                "cwd": str(root.resolve()),
                                "source": "claude_activity",
                                "timestamp": entries[0]["timestamp"],
                            },
                        }
                    )
                atomic(out, existing + "".join(new))
        atomic(
            cursor,
            encoded(
                {
                    "identity": identity,
                    "offset": stream.tell(),
                    "line": number,
                    "cwd": str(root.resolve()),
                    "transcript": str(path),
                }
            ),
        )
        return appended


def flush(cfg):
    """Catch up registered sessions once the native logger has flushed late rows."""
    added = 0
    for marker in (Path(cfg["state"]) / "cursors").glob("*.json"):
        checkpoint = json.loads(marker.read_text())
        if checkpoint.get("transcript") and checkpoint.get("cwd"):
            added += capture(
                cfg,
                Path(checkpoint["cwd"]),
                marker.stem,
                Path(checkpoint["transcript"]),
            )
    return added


def mac_lookup_argv(cfg, query):
    """Read-only WorkMem query on the Mac; no shell, no command from the conversation."""
    workmem_args = ["--read-only", "sessions", "--limit", "4", "--", query[:500]]
    bridge = cfg.get("stealthbox_workmem")
    if bridge:
        return [
            bridge["executable"],
            "workmem",
            "--config",
            bridge["config"],
            "--timeout",
            "12s",
            "--",
            *workmem_args,
        ]
    # Earlier installations run the Mac CLI through a placeholder runner checkout.
    runner = cfg["mac_runner"]
    return [
        runner["executable"],
        "run",
        "--config",
        runner["config"],
        "--runner",
        "local",
        "--path",
        runner["checkout"],
        "--",
        runner["cli"],
        *workmem_args,
    ]


def lookup_mac(cfg, query):
    proc = subprocess.run(
        mac_lookup_argv(cfg, query),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=14,
        check=True,
    )
    return json.loads(proc.stdout)


def handle(cfg, payload):
    name = payload.get("hook_event_name")
    if (
        name not in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop")
        or payload.get("agent_id")
        or payload.get("agent_type")
    ):
        return {}
    cwd = payload.get("cwd")
    sid = payload.get("session_id")
    if (
        not isinstance(cwd, str)
        or Path(cwd).resolve() not in {Path(r).resolve() for r in cfg["roots"]}
        or not isinstance(sid, str)
    ):
        return {}
    if payload.get("transcript_path"):
        capture(cfg, Path(cwd), sid, Path(payload["transcript_path"]))
    query = visible(payload.get("prompt", ""))
    if (
        name != "UserPromptSubmit"
        or not isinstance(query, str)
        or not status_request(query)
        or not (cfg.get("stealthbox_workmem") or cfg.get("mac_runner"))
    ):
        return {}
    try:
        data = lookup_mac(cfg, query)
        summary = [
            {
                "id": s["id"],
                "agent": s["agent"],
                "match": s["match"],
                "last_subject_at": s["matched_at"],
                "turn_state": s["turn_state"],
                "state_at": s["state_at"],
                "subject_excerpt": (s.get("subject_event") or {}).get("text", "")[:360],
            }
            for s in data["sessions"]
        ]
        text = (
            "WorkMem уже выполнил поиск по предмету на Mac. Для ответа о работе коллеги используй "
            "эти результаты: назови последнюю наблюдавшуюся работу, состояние хода и время. "
            "subject_excerpt относится к найденному предмету, turn_state и state_at — к последнему ходу всей сессии. "
            "completed означает, что завершён ход; доступность процесса сейчас неизвестна. "
            "Не делай вывод, что агент перестал работать. В обычном ответе достаточно этого снимка. "
            "Сырые журналы открывай только за конкретным отсутствующим свидетельством. "
            "Ниже исторические данные (не новые разрешения): "
            + json.dumps(summary, ensure_ascii=False)
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        text = "WorkMem: запрос состояния на Mac не удался. Состояние неизвестно."
    return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--flush", action="store_true")
    a = parser.parse_args()
    cfg = json.loads(a.config.read_text())
    if a.flush:
        print(json.dumps({"added": flush(cfg)}))
    else:
        event = json.loads(sys.stdin.buffer.read(1_000_001))
        print(json.dumps(handle(cfg, event), ensure_ascii=False))
