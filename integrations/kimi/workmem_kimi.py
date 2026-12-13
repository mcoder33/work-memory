#!/usr/bin/env python3
"""Adapt Kimi Code lifecycle hooks to the installed WorkMem runtime."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

EVENTS = {"SessionStart", "UserPromptSubmit", "Stop"}
SESSION_ID = re.compile(r"[a-zA-Z0-9_-]{8,80}")
DEFAULT_CONFIG = Path.home() / ".config/work-memory/config.json"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def append_record(path, record):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def load_state(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def text_content(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [text for item in value if (text := text_content(item))]
        return "\n\n".join(parts) if parts else None
    if isinstance(value, dict):
        for key in ("text", "content"):
            if key in value and (text := text_content(value[key])):
                return text
    return None


def export_event(payload, config):
    sid = payload["session_id"]
    state_root = Path(config["state"]).expanduser()
    transcript = state_root / "kimi-sessions" / f"{sid}.jsonl"
    lock_root = state_root / "kimi-hook-state"
    lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (lock_root / f"{sid}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = lock_root / f"{sid}.json"
        state = load_state(state_path)
        stamp = now()
        if not transcript.exists() or transcript.stat().st_size == 0:
            append_record(transcript, {
                "type": "session_meta",
                "timestamp": stamp,
                "payload": {
                    "id": sid,
                    "cwd": payload["cwd"],
                    "source": "kimi",
                    "timestamp": stamp,
                },
            })
        event = payload["hook_event_name"]
        exported = False
        reason = None
        if event == "UserPromptSubmit":
            prompt = payload.get("prompt")
            if isinstance(prompt, str) and prompt.strip():
                append_record(transcript, {
                    "type": "response_item",
                    "timestamp": stamp,
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": prompt}],
                    },
                })
                append_record(transcript, {
                    "type": "event_msg",
                    "timestamp": stamp,
                    "payload": {"type": "task_started"},
                })
                exported = True
            else:
                reason = "empty_prompt"
        elif event == "Stop":
            if payload.get("stop_hook_active"):
                reason = "continuation"
            else:
                response = payload.get("response_text")
                turn_id = payload.get("turn_id")
                recorded = state.get("recorded_turns", [])
                if not isinstance(response, str) or not response.strip():
                    reason = "empty_response"
                elif turn_id and turn_id in recorded:
                    reason = "duplicate_turn"
                else:
                    append_record(transcript, {
                        "type": "event_msg",
                        "timestamp": stamp,
                        "payload": {"type": "task_complete", "last_agent_message": response},
                    })
                    if isinstance(turn_id, str) and turn_id:
                        state["recorded_turns"] = (recorded + [turn_id])[-200:]
                        atomic_json(state_path, state)
                    exported = True
        return transcript, exported, reason


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--delegate", type=Path, default=Path(__file__).with_name("memory_hooks.py"))
    args = parser.parse_args()
    raw = sys.stdin.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("Hook payload exceeds 1 MB")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in EVENTS:
        raise ValueError("Unsupported Kimi hook event")
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
        raise ValueError("Invalid session_id")
    if not isinstance(payload.get("cwd"), str) or not payload["cwd"]:
        raise ValueError("Missing cwd")
    if payload.get("agent_id") or payload.get("agent_type"):
        print("{}")
        return
    if (prompt := text_content(payload.get("prompt"))) is not None:
        payload["prompt"] = prompt
    if (response := text_content(payload.get("response_text"))) is not None:
        payload["response_text"] = response
    config_path = args.config.expanduser().resolve(strict=True)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    transcript, exported, reason = export_event(payload, config)
    forwarded = dict(payload)
    forwarded["transcript_path"] = str(transcript)
    delegate = args.delegate.expanduser().resolve(strict=True)
    result = subprocess.run(
        [sys.executable, str(delegate), "--config", str(config_path), "--synchronous"],
        input=json.dumps(forwarded, ensure_ascii=False),
        text=True,
        capture_output=True,
        timeout=23,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError("WorkMem delegate failed")
    reply = json.loads(result.stdout)
    if not isinstance(reply, dict):
        raise ValueError("WorkMem delegate returned invalid output")
    status_root = Path(config["state"]).expanduser() / "kimi-hook-status"
    status = {
        "at": now(),
        "session": sid,
        "event": payload["hook_event_name"],
        "exported": exported,
        "context": "hookSpecificOutput" in reply,
        "warning": reply.get("systemMessage"),
    }
    if reason:
        status["reason"] = reason
    atomic_json(status_root / f"{payload['hook_event_name']}.json", status)
    print(json.dumps(reply, ensure_ascii=False))


def main():
    try:
        run()
    except Exception as exc:
        print(json.dumps({
            "systemMessage": f"work-memory Kimi hook: {type(exc).__name__}; сохранение повторится при следующем событии"
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
