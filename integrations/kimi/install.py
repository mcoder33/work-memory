#!/usr/bin/env python3
"""Install WorkMem native hooks for Kimi Code without requiring Codex."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import tomllib

EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from work_memory import CORE_MODULES

MODULES = (*CORE_MODULES, "memory_hooks.py", "hook_jobs.py")


def put(path, data, mode=0o600):
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink: {path}")
    if path.exists() and path.read_bytes() == data:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.chmod(temporary, mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()[:16]


def managed_command(command, config):
    try:
        words = shlex.split(command)
    except (AttributeError, ValueError):
        return False
    if not any(Path(word).name == "workmem_kimi.py" for word in words) or "--config" not in words:
        return False
    index = words.index("--config")
    if index + 1 >= len(words):
        return False
    try:
        return Path(words[index + 1]).expanduser().resolve() == config
    except OSError:
        return False


def merge_hooks(text, command, config):
    document = tomllib.loads(text) if text.strip() else {}
    if not isinstance(document.get("hooks", []), list):
        raise ValueError("Kimi hooks must be an array of tables")
    lines = text.splitlines(keepends=True)
    starts = [index for index, line in enumerate(lines) if line.strip() == "[[hooks]]"]
    remove = set()
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        for index in range(start + 1, end):
            if re.match(r"^\s*\[", lines[index]):
                end = index
                break
        entry = tomllib.loads("".join(lines[start:end])).get("hooks", [])
        if (len(entry) == 1 and entry[0].get("event") in EVENTS
                and managed_command(entry[0].get("command"), config)):
            remove.update(range(start, end))
    merged = "".join(line for index, line in enumerate(lines) if index not in remove)
    merged = merged.rstrip() + "\n\n" if merged.strip() else ""
    for event in EVENTS:
        merged += f'[[hooks]]\nevent = {json.dumps(event)}\ncommand = {json.dumps(command, ensure_ascii=False)}\ntimeout = 25\n\n'
    result = tomllib.loads(merged)
    managed = [hook for hook in result.get("hooks", [])
               if hook.get("event") in EVENTS and managed_command(hook.get("command"), config)]
    if len(managed) != 3 or {hook["event"] for hook in managed} != set(EVENTS):
        raise ValueError("failed to register exactly three Kimi WorkMem hooks")
    return merged


def install(config, kimi_config):
    config = config.expanduser().resolve(strict=True)
    original_config = config.read_bytes()
    settings = json.loads(original_config)
    state = Path(settings["state"]).expanduser().resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "kimi-install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        module_data = {name: (ROOT / name).read_bytes() for name in MODULES}
        adapter = Path(__file__).with_name("workmem_kimi.py").read_bytes()
        version = hashlib.sha256(b"".join([*module_data.values(), adapter])).hexdigest()[:16]
        runtime = state / "runtime" / version
        for name, data in module_data.items():
            put(runtime / name, data)
        put(runtime / "workmem_kimi.py", adapter, 0o700)
        source = state / "kimi-sessions"
        source.mkdir(mode=0o700, parents=True, exist_ok=True)
        sources = settings.get("sources")
        if not isinstance(sources, list):
            raise ValueError("WorkMem sources must be a list")
        if str(source) not in sources:
            put(state / f"config-before-kimi-{digest(original_config)}.json", original_config)
            if config.read_bytes() != original_config:
                raise ValueError("WorkMem config changed during installation; rerun")
            settings["sources"] = [*sources, str(source)]
            put(config, encoded(settings))
        command = shlex.join([sys.executable, str(runtime / "workmem_kimi.py"), "--config", str(config)])
        original_kimi = kimi_config.read_bytes() if kimi_config.exists() else None
        text = original_kimi.decode() if original_kimi is not None else ""
        merged = merge_hooks(text, command, config)
        if original_kimi is not None:
            put(state / f"kimi-hooks-before-{digest(original_kimi)}.toml", original_kimi)
        current = kimi_config.read_bytes() if kimi_config.exists() else None
        if current != original_kimi:
            raise ValueError("Kimi config changed during installation; rerun")
        put(kimi_config, merged.encode())
    return {"config": config, "kimi_config": kimi_config, "runtime": runtime, "source": source}


def main():
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=home / ".config/work-memory/config.json")
    parser.add_argument("--kimi-config", type=Path, default=home / ".kimi-code/config.toml")
    args = parser.parse_args()
    result = install(args.config, args.kimi_config)
    print(json.dumps({key: str(value) for key, value in result.items()}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, tomllib.TOMLDecodeError) as error:
        print(f"WorkMem Kimi installation: {error}", file=sys.stderr)
        raise SystemExit(1)
