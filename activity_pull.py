"""Import only the enrolled Claude export, never the native transcript directory."""

import fcntl
import json
from pathlib import Path
import re
import subprocess
import time


def refresh(config, force=False):
    host = config.get("activity_host")
    if not host:
        return None
    if config.get("include_projects"):
        return {"status": "disabled", "reason": "restricted project profile"}
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", host):
        raise ValueError(
            "activity import requires an owner profile and a named SSH host"
        )
    from work_memory import atomic_write, now

    state = Path(config["state"])
    destination = state / "claude-activity" / host
    if str(destination) not in config["sources"]:
        raise ValueError("activity spool must be an enrolled WorkMem source")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt = state / ("activity-" + host + ".json")
    with (state / ("activity-" + host + ".lock")).open("a") as lock:
        previous = json.loads(receipt.read_text()) if receipt.exists() else {}
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**previous, "status": "updating"}
        if (
            not force
            and receipt.exists()
            and time.time() - receipt.stat().st_mtime < 45
        ):
            return previous
        args = [
            "rsync",
            "-rt",
            "--include=claude-*.jsonl",
            "--exclude=*",
            "-e",
            "ssh -T -o BatchMode=yes -o ConnectTimeout=6",
            host + ":.local/share/work-memory/activity/exports/",
            str(destination) + "/",
        ]
        try:
            deadline = time.monotonic() + 18
            subprocess.run(
                [
                    "ssh",
                    "-T",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=6",
                    host,
                    '"$HOME"/.local/bin/workmem-activity-flush',
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=9,
                check=True,
            )
            subprocess.run(
                args,
                capture_output=True,
                timeout=max(1, deadline - time.monotonic()),
                check=True,
            )
            report = {"status": "updated", "last_success": now()}
        except (OSError, subprocess.SubprocessError) as exc:
            report = {
                "status": "unavailable",
                "checked_at": now(),
                "last_success": previous.get("last_success"),
                "error": type(exc).__name__,
            }
        atomic_write(receipt, json.dumps(report))
        return report
