"""Enrol exact Claude working directories in the owner's WorkMem activity export."""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shlex
import sys

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from work_memory import atomic_write, digest, durable_directory


def install(roots, runner=None, workmem=None):
    home = Path.home()
    state = home / ".local/share/work-memory/activity"
    config = home / ".config/work-memory/activity.json"
    profile = Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude"))
    settings = profile / "settings.json"
    before = settings.read_text() if settings.exists() else "{}"
    doc = json.loads(before)
    if doc.get("disableAllHooks"):
        raise ValueError("Claude hooks disabled in this profile")
    old = config.read_text() if config.exists() else ""
    cfg = (
        json.loads(old)
        if old
        else {"enabled_at": dt.datetime.now(dt.timezone.utc).isoformat(), "roots": []}
    )
    selected = [p.resolve(strict=True) for p in roots]
    if any(not p.is_dir() for p in selected):
        raise ValueError("expected project directories")
    cfg.update(
        state=str(state),
        transcripts=str(profile / "projects"),
        roots=sorted(set(cfg["roots"]) | {str(p) for p in selected}),
    )
    if workmem:
        # `stealthbox workmem` supersedes the placeholder runner checkout.
        cfg["stealthbox_workmem"] = workmem
        cfg.pop("mac_runner", None)
    elif runner:
        # Each switch leaves exactly one lookup form for the hook to follow.
        cfg["mac_runner"] = runner
        cfg.pop("stealthbox_workmem", None)

    files = [
        Path(__file__).with_name("claude_activity.py"),
        REPO / "session_activity.py",
        REPO / "work_memory.py",
    ]
    runtime = state / "runtime" / digest([f.read_text() for f in files])[:16]
    for f in files:
        atomic_write(runtime / f.name, f.read_text())
    durable_directory(state / "exports")
    atomic_write(
        config,
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
        expected=digest(old),
    )
    command = shlex.join(
        [sys.executable, str(runtime / "claude_activity.py"), "--config", str(config)]
    )
    flusher = home / ".local/bin/workmem-activity-flush"
    if flusher.exists() and "claude_activity.py" not in flusher.read_text():
        raise ValueError("activity command path already in use")
    atomic_write(flusher, "#!/bin/sh\nexec " + command + " --flush\n")
    flusher.chmod(0o700)
    for event in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"):
        groups = doc.setdefault("hooks", {}).setdefault(event, [])
        matches = [
            h
            for g in groups
            for h in g.get("hooks", [])
            if any(
                Path(v).name == "claude_activity.py"
                for v in shlex.split(h.get("command", ""))
            )
        ]
        if len(matches) > 1:
            raise ValueError("duplicate activity hooks")
        handler = {"type": "command", "command": command, "timeout": 22}
        if matches:
            matches[0].update(handler)
        else:
            groups.append({"hooks": [handler]})
    if doc != json.loads(before):
        if settings.exists():
            atomic_write(
                state / ("settings-before-" + digest(before)[:16] + ".json"), before
            )
        atomic_write(
            settings,
            json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
            expected=digest(before if settings.exists() else ""),
        )
    print(config)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", action="append", type=Path, required=True)
    lookup = p.add_mutually_exclusive_group()
    lookup.add_argument(
        "--stealthbox-workmem",
        nargs=2,
        metavar=("STEALTHBOX", "CONFIG"),
        help="query WorkMem on the Mac with `stealthbox workmem`",
    )
    lookup.add_argument(
        "--mac-runner",
        nargs=4,
        metavar=("STEALTHBOX", "CONFIG", "CHECKOUT", "MAC_WORKMEM"),
        help="earlier form: run the Mac CLI through a runner checkout",
    )
    a = p.parse_args()
    runner = (
        dict(zip(("executable", "config", "checkout", "cli"), a.mac_runner))
        if a.mac_runner
        else None
    )
    workmem = (
        dict(zip(("executable", "config"), a.stealthbox_workmem))
        if a.stealthbox_workmem
        else None
    )
    install(a.root, runner, workmem)
