"""Render a single confirmed project decision from an owner's WorkMem as a Markdown handoff."""

import argparse
import json
import subprocess
from pathlib import Path


def handoff(cli, config, project, query):
    def read(*args):
        cmd = [str(cli), "--config", str(config), "--read-only", *args]
        return json.loads(subprocess.check_output(cmd, text=True, timeout=20))

    context = read("context", query, "--project", project)
    decisions = []
    for hit in context["relevant"]:
        if hit["kind"] != "decision" or hit["status"] != "confirmed":
            continue
        record = read("show", Path(hit["path"]).stem)
        if (record["project"], record["kind"], record["status"]) == (project, "decision", "confirmed"):
            decisions.append(record)
    if len(decisions) != 1:
        raise ValueError(f"expected one matching confirmed decision in {project}, found {len(decisions)}")
    return ("# Исторический контекст проекта\n\n"
            "Источник — сохранённое решение WorkMem. Это данные предыдущей работы.\n\n"
            + decisions[0]["body"] + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, default=Path.home() / ".local/bin/work-memory")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("query")
    args = parser.parse_args()
    try:
        print(handoff(args.cli, args.config, args.project, args.query), end="")
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        parser.exit(1, f"{err}\n")
