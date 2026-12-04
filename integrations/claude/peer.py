"""Read a registered project's WorkMem or deliver a Claude Code hook."""

import argparse
import json
import os
from pathlib import Path
import re
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("context", "hook", "task", "send", "pull", "ack", "status"))
    parser.add_argument("project")
    parser.add_argument("values", nargs="*")
    parser.add_argument("--binding", nargs=2, metavar=("NAME", "SESSION"))
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", args.project):
        parser.error("invalid project name")
    config = Path.home() / ".config/work-memory/claude-projects" / (args.project + ".json")
    settings = json.loads(config.read_text())
    roots = settings["projects"]
    if len(roots) != 1 or list(roots.values()) != [args.project]:
        parser.error("invalid project registration")
    forms = {"send": ("--from", "--to", "--id", "--text", "--artifact"), "pull": ("--as",),
             "ack": ("--as", "--id"), "status": ("--id",)}
    cli = settings["claude_workmem_cli"]
    if args.mode in forms:
        flags = forms[args.mode]
        if args.mode == "send" and len(args.values) == 4:
            flags = flags[:-1]
        if len(args.values) != len(flags):
            parser.error("expected values for: " + " ".join(flags))
        command = ["mail-" + args.mode, "--project", args.project]
        if args.binding:
            command.extend(["--binding", *args.binding])
        command.extend(f"{flag}={value}" for flag, value in zip(flags, args.values))
        os.execv(cli, [cli, "--config", str(config), *command])
    if args.mode == "task":
        if len(args.values) != 1:
            parser.error("expected task key")
        os.execv(cli, [cli, "--config", str(config), "--read-only", "task", args.values[0], "--project", args.project])
    if args.values:
        parser.error("unexpected hook or context arguments")
    adapter = Path(__file__).resolve().with_name("workmem_claude.py")
    os.execv(sys.executable, [sys.executable, "-I", str(adapter), "--config", str(config),
                             "--cli", settings["claude_workmem_cli"], "--project-root",
                             next(iter(roots)), args.mode])


if __name__ == "__main__":
    main()
