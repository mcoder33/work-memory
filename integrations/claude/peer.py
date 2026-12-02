"""Read a registered project's WorkMem or deliver a Claude Code hook."""

import argparse
import json
import os
from pathlib import Path
import re
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("context", "hook"))
    parser.add_argument("project")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", args.project):
        parser.error("invalid project name")
    config = Path.home() / ".config/work-memory/claude-projects" / (args.project + ".json")
    settings = json.loads(config.read_text())
    roots = settings["projects"]
    if len(roots) != 1 or list(roots.values()) != [args.project]:
        parser.error("invalid project registration")
    adapter = Path(__file__).resolve().with_name("workmem_claude.py")
    os.execv(sys.executable, [sys.executable, "-I", str(adapter), "--config", str(config),
                             "--cli", settings["claude_workmem_cli"], "--project-root",
                             next(iter(roots)), args.mode])


if __name__ == "__main__":
    main()
