"""Connect an explicitly selected local project to WorkMem in the usual Claude Code profile."""

import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile


def put(path, data, mode=0o600):
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink: {path}")
    if path.exists() and path.read_bytes() == data:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.chmod(tmp, mode)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def install(project, root, cli, peers=(), task_instructions=False):
    home = Path.home()
    root = root.resolve(strict=True)
    cli = cli.resolve(strict=True)
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", project) or project == "global" or not root.is_dir():
        raise ValueError("provide a project directory and a unique project name")
    subprocess.run([cli, "--version"], check=True, timeout=10)
    store = home / ".local/share/work-memory/claude"
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (store / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = store / "projects" / project / "state"
        vault = state.parent / "vault"
        source = state / "claude-events"
        config_dir = home / ".config/work-memory/claude-projects"
        config = config_dir / (project + ".json")
        for entry in config_dir.glob("*.json"):
            mapped = json.loads(entry.read_bytes())["projects"]
            if (entry == config and mapped != {str(root): project}) or (entry != config and str(root) in mapped):
                raise ValueError(f"conflicting project registration: {entry}")
        wrapper = home / ".local/bin/workmem-stealthbox"
        script = f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(store / 'peer.py'))} \"$@\"\n".encode()
        if wrapper.exists() and wrapper.read_bytes() != script:
            raise ValueError(f"command already exists: {wrapper}")
        settings = Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")) / "settings.json"
        original = settings.read_bytes() if settings.exists() else None
        doc = json.loads(original) if original is not None else {}
        if doc.get("disableAllHooks"):
            raise ValueError("Claude hooks are disabled in this profile")
        cmd = shlex.join([str(wrapper), "hook", project])
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            entries = doc.setdefault("hooks", {}).setdefault(event, [])
            if not any(h.get("command") == cmd for group in entries for h in group["hooks"]):
                entries.append({"hooks": [{"type": "command", "command": cmd, "timeout": 30}]})
        for path in (vault, source):
            path.mkdir(parents=True, mode=0o700, exist_ok=True)
        for name in ("workmem_claude.py", "peer.py"):
            put(store / name, Path(__file__).with_name(name).read_bytes())
        cfg = json.loads(config.read_bytes()) if config.exists() else {
            "version": 1, "since": datetime.date.today().isoformat(), "state": str(state),
            "vault": str(vault), "sources": [str(source)], "projects": {str(root): project},
            "include_projects": [project], "event_chars": 6000}
        cfg["claude_workmem_cli"] = str(cli)
        if peers:
            registry = dict(cfg.get("mail_peers", {}).get(project, {}))
            for value in peers:
                name, separator, session = value.partition("=")
                if not separator or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", session):
                    raise ValueError("expected --mail-peer NAME=SESSION_ID")
                registry[name] = session
            if len(set(registry.values())) != len(registry):
                raise ValueError("two names cannot refer to the same session")
            cfg["mail_peers"] = {project: registry}
        put(config, encoded(cfg))
        subprocess.run([cli, "--config", config, "sync"], check=True, stdout=subprocess.DEVNULL, timeout=30)
        put(wrapper, script, 0o700)
        if original is None or json.loads(original) != doc:
            if original is not None:
                put(store / ("settings-before-" + hashlib.sha256(original).hexdigest()[:16] + ".json"), original)
            if (settings.read_bytes() if settings.exists() else None) != original:
                raise ValueError("Claude settings changed during installation; rerun")
            put(settings, encoded(doc))
        if task_instructions:
            instructions = settings.parent / "CLAUDE.md"
            old = instructions.read_text() if instructions.exists() else ""
            heading = "## WorkMem: поиск сессий по ключу задачи"
            if heading not in old:
                rule = ("Если спрашивают о работе другого агента по ключу задачи, первым источником "
                        "используй `work-memory --read-only task КЛЮЧ` на машине, где хранится память. "
                        "В StealthBox для памяти на Mac используй штатный разрешённый Mac runner. "
                        "Для новых событий передай --after с полученным cursor. Исходное подтверждение "
                        "вопроса или ответа смотри по file/step в origin.\n")
                if old:
                    put(store / ("instructions-before-" + hashlib.sha256(old.encode()).hexdigest()[:16] + ".md"), old.encode())
                put(instructions, (old.rstrip() + "\n\n" + heading + "\n\n" + rule).lstrip("\n").encode())
    print(config)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project", required=True)
    p.add_argument("--project-root", required=True, type=Path)
    p.add_argument("--cli", type=Path, default=Path.home() / ".local/bin/work-memory")
    p.add_argument("--mail-peer", action="append", default=[], help="enrol a local or remote owner session NAME=SESSION_ID")
    p.add_argument("--task-instructions", action="store_true", help="Add task lookup to the user's Claude instructions")
    a = p.parse_args()
    install(a.project, a.project_root, a.cli, a.mail_peer, a.task_instructions)
