"""Enable a personal WorkMem preference store on a host or enrol the owner's clients."""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from work_memory import atomic_write, digest

MODULES = ("owner_preferences.py","work_memory.py","learning.py","skill_reflection.py","project_mail.py","peer_inbox.py","task_history.py","session_activity.py","activity_pull.py")
RULE = """
## Личные предпочтения владельца WorkMem

Личное «запомни, когда я говорю …» и явно общие предпочтения относятся ко всем моим подключённым агентам. Данные проекта остаются в проекте. Когда предпочтения важны и хук их не показал, прочитай действующие записи командой ~/.local/bin/workmem-owner list. Если пользователь просит запомнить личную настройку, проверяй, что запись дошла в общую память. Личная заметка клиента не подтверждает доставку. Предпочтения не расширяют доступ и полномочия.
"""


def put(path, data):
    old = path.read_text() if path.exists() else ""
    if path.is_symlink():
        raise ValueError(f"unexpected symlink: {path}")
    if data == old:
        return
    atomic_write(path, data, expected=digest(old))


def json_text(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def install(args):
    home = Path.home()
    cfg = home / ".config/work-memory/owner.json"
    storage = home / ".local/share/work-memory"
    old = json.loads(cfg.read_text()) if cfg.is_file() else {}
    location = {"ssh_host": args.ssh_host} if args.ssh_host else {"store": str(storage / "owner")}
    if args.ssh_host and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.ssh_host):
        raise ValueError("expected a named SSH host")
    if old and any(old.get(k) != v for k,v in location.items()):
        raise ValueError("existing owner node differs; explicit migration required")
    settings = {**old, **location, "cache": str(storage / "owner-client"),
                "enabled_at": old.get("enabled_at") or dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds"),
                "transcript_root": str(Path(os.environ.get("CLAUDE_CONFIG_DIR",home/".claude"))/"projects")}
    if args.mirror_config:
        mirror = args.mirror_config.resolve(strict=True)
        config = json.loads(mirror.read_text())
        if config.get("include_projects"):
            raise ValueError("use a personal profile, not a project-restricted mirror")
        settings["mirror"] = str(mirror)
    revision = digest([(REPO/f).read_text() for f in MODULES])[:16]
    runtime = storage / "owner-runtime" / revision
    for f in MODULES:
        put(runtime/f, (REPO/f).read_text())
    entry = runtime/"owner_preferences.py"
    wrapper = home/".local/bin/workmem-owner"
    if wrapper.exists() and "owner_preferences.py" not in wrapper.read_text():
        raise ValueError("workmem-owner already exists")
    put(cfg, json_text(settings))
    put(wrapper, "#!/bin/sh\nexec "+shlex.join([sys.executable, str(entry)])+' "$@"\n')
    wrapper.chmod(0o700)
    if args.mirror_config:
        config["owner_preferences"] = str(cfg)
        put(mirror,json_text(config))
    for client in args.clients:
        if client == "antigravity":
            if not args.mirror_config:
                raise ValueError("Antigravity requires its WorkMem config as --mirror-config")
            continue
        is_codex = client == "codex"
        profile = Path(os.environ.get("CODEX_HOME" if is_codex else "CLAUDE_CONFIG_DIR",
                                      home/(".codex" if is_codex else ".claude")))
        path = profile/("hooks.json" if is_codex else "settings.json")
        previous = path.read_text() if path.exists() else "{}"
        doc = json.loads(previous)
        if doc.get("disableAllHooks"):
            raise ValueError("hooks disabled for "+client)
        events = ("SessionStart","UserPromptSubmit") if is_codex else ("SessionStart","UserPromptSubmit","PostToolUse","Stop")
        for event in events:
            groups = doc.setdefault("hooks",{}).setdefault(event,[])
            cmd = shlex.join([sys.executable, str(entry), "--owner-config", str(cfg), "hook", client])
            matches = [h for g in groups for h in g.get("hooks",[]) if
                       any(Path(s).name=="owner_preferences.py" for s in shlex.split(h.get("command","")))]
            if len(matches)>1:
                raise ValueError("ambiguous owner hook in "+event)
            handler = {"type":"command","command":cmd,"timeout":20}
            if matches:
                matches[0].update(handler)
            else:
                groups.append({"hooks":[handler]})
        if json.loads(previous)!=doc:
            put(storage/"owner-backups"/(hashlib.sha256(previous.encode()).hexdigest()[:16]+"-"+path.name),previous)
            if (path.read_text() if path.exists() else "{}") != previous:
                raise ValueError("profile changed during install")
            put(path,json_text(doc))
        instruction = profile/("AGENTS.md" if is_codex else "CLAUDE.md")
        old_rules = instruction.read_text() if instruction.exists() else ""
        if RULE.strip() not in old_rules:
            put(instruction,old_rules.rstrip()+"\n"+RULE)
    print(str(cfg))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--local",action="store_true")
    group.add_argument("--ssh-host")
    p.add_argument("--clients",nargs="+",required=True,choices=["codex","claude","antigravity"])
    p.add_argument("--mirror-config",type=Path)
    install(p.parse_args())
