"""Check project recall through the installed WorkMem CLI, using disposable local data."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path


DEFAULT_CLI = Path.home() / ".local/bin/work-memory"
DAY = "2026-12-02"
PROJECT = "recall-delivery-a"
OTHER_PROJECT = "recall-delivery-other"
QUERY = "маршрут повторной доставки"
INITIAL = "Для повторной доставки используем маршрут Риф: он сразу подтверждает приём."
CORRECTION = (
    "Исправляю решение: для повторной доставки используем маршрут Лагуна. "
    "При повторе маршрут Риф записывает заявку дважды."
)
OTHER = "Для повторной доставки используем маршрут Туман: он отсеивает дубли."
QUESTION = "Подготовь продолжение работы над повторной доставкой по нашему решению."
OLD_KEY = "recall-route-initial"
CURRENT_KEY = "recall-route-current"
OTHER_KEY = "recall-route-distractor"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def session(sources, project, name, hour, text):
    log = sources / f"rollout-{DAY}-{name}.jsonl"
    timestamp = f"{DAY}T{hour:02}:00:00Z"
    rows = [
        {"type": "session_meta", "payload": {"id": name, "cwd": str(project), "source": "vscode",
                                             "timestamp": timestamp}},
        {"type": "response_item", "payload": {"type": "message", "role": "user",
                                              "content": [{"type": "input_text", "text": text}]}},
    ]
    with log.open("w", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(dict(row, timestamp=timestamp), ensure_ascii=False) + "\n")
    return log


def setup_profile(root, sources, projects, include=()):
    root.mkdir()
    vault = root / "vault"
    vault.mkdir()
    return write_json(root / "config.json", {
        "version": 1, "vault": str(vault), "state": str(root / "state"), "sources": [str(sources)],
        "since": DAY, "projects": projects, "include_projects": list(include), "event_chars": 6000,
    })


def cli(binary, config, *args, cwd=None, readonly=False, missing=False):
    flags = ["--read-only"] if readonly else []
    command = [str(binary), "--config", str(config), *flags, *args]
    result = subprocess.run(command, cwd=cwd, timeout=30, capture_output=True, text=True, encoding="utf-8")
    if missing:
        require(result.returncode != 0 and "Запись не найдена" in result.stderr + result.stdout,
                f"expected {args[0]} to report a missing record")
        return
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
    return json.loads(result.stdout)


def remember(binary, config, sid, key, decision, supersedes=()):
    packet = cli(binary, config, "packet", "--session", sid, readonly=True)
    require(packet.get("pending") and packet["more_events"] == 0, "expected one complete packet")
    user_events = [event for event in packet["events"] if event["role"] == "user"]
    require(len(user_events) == 1 and user_events[0]["text"] == decision,
            "the packet did not preserve the original user decision")
    evidence = {"event_id": user_events[0]["id"], "quote": user_events[0]["text"]}
    result = packet["result_template"]
    result.update(
        goal="Согласовать маршрут повторной доставки",
        summary="Пользователь зафиксировал решение о маршруте доставки.",
        outcome="Для работы использовать запись решения со статусом confirmed.",
        knowledge=[{"key": key, "kind": "decision", "status": "confirmed", "title": "Маршрут повторной доставки",
                    "body": decision, "project": packet["session"]["project"], "evidence": [evidence],
                    "base_revision": None, "supersedes": list(supersedes)}],
    )
    prepared = write_json(config.parent / f"{sid}-consolidation.json", result)
    receipt = cli(binary, config, "consolidate", "--input", str(prepared))
    require(receipt["knowledge_written"] == 1 and receipt["pending_writes"] == 0,
            "consolidation did not finish publishing one decision")


def confirmed(context):
    return {Path(hit["path"]).stem for hit in context["relevant"]
            if hit["kind"] == "decision" and hit["status"] == "confirmed"}


def source_line(path, number):
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[number - 1])
    return row["payload"]["content"][0]["text"]


def confirmed_with_source(binary, config, correction_log):
    decision = cli(binary, config, "show", CURRENT_KEY, readonly=True)
    citation = decision["evidence"][0]
    source = cli(binary, config, "show", citation["event_id"], readonly=True)
    require(decision["status"] == "confirmed" and source["session"] == "writer-correction"
            and source["role"] == "user" and source["text"] == citation["quote"] == CORRECTION
            and Path(source["source"]) == correction_log
            and source_line(correction_log, source["line"]) == CORRECTION,
            "the decision evidence did not resolve to the precise original user message")
    return decision, source


def build_a_only(binary, root, author):
    a_sources = root / "only-a-logs"
    a_sources.mkdir()
    config = setup_profile(root / "only-a", a_sources, {str(author): PROJECT}, include=(PROJECT,))
    session(a_sources, author, "writer-first", 10, INITIAL)
    correction_log = session(a_sources, author, "writer-correction", 11, CORRECTION)
    cli(binary, config, "sync")
    remember(binary, config, "writer-first", OLD_KEY, INITIAL)
    remember(binary, config, "writer-correction", CURRENT_KEY, CORRECTION, supersedes=(OLD_KEY,))
    status = cli(binary, config, "status", readonly=True)
    require(status["sessions"] == 2 and status["events"] == 2 and status["pending_writes"] == 0,
            "the separate project A database should hold exactly two synthetic user events")
    context = cli(binary, config, "context", QUERY, cwd=author, readonly=True)
    require(confirmed(context) == {CURRENT_KEY} and OTHER_KEY not in json.dumps(context, ensure_ascii=False),
            "the separate project A database should expose only its own current decision")
    _, source = confirmed_with_source(binary, config, correction_log)
    return {"db": str(config.parent / "state" / "memory.sqlite3"), "config": str(config),
            "sources": str(a_sources), "event": source["id"],
            "context_query": QUERY, "project": PROJECT, "active_key": CURRENT_KEY}


def run(binary, root):
    sources = root / "logs"
    sources.mkdir()
    author = root / "author" / "delivery"
    distractor = root / "distractor" / "delivery"
    author.mkdir(parents=True)
    distractor.mkdir(parents=True)
    projects = {str(author): PROJECT, str(distractor): OTHER_PROJECT}
    config = setup_profile(root / "full", sources, projects)

    session(sources, author, "writer-first", 10, INITIAL)
    cli(binary, config, "sync")
    remember(binary, config, "writer-first", OLD_KEY, INITIAL)
    before = cli(binary, config, "context", QUERY, cwd=author, readonly=True)
    require(confirmed(before) == {OLD_KEY}, "old decision was not initially current")

    correction_log = session(sources, author, "writer-correction", 11, CORRECTION)
    session(sources, distractor, "writer-distractor", 12, OTHER)
    session(sources, author, "reader-fresh", 13, QUESTION)
    cli(binary, config, "sync")
    remember(binary, config, "writer-correction", CURRENT_KEY, CORRECTION, supersedes=(OLD_KEY,))
    remember(binary, config, "writer-distractor", OTHER_KEY, OTHER)

    packet = cli(binary, config, "packet", "--session", "reader-fresh", cwd=author, readonly=True)
    require(packet["session"]["project"] == PROJECT and [e["text"] for e in packet["events"]] == [QUESTION],
            "the reader did not start with a fresh session")
    context = cli(binary, config, "context", QUERY, cwd=author, readonly=True)
    require(context["project"] == PROJECT and confirmed(context) == {CURRENT_KEY}
            and OTHER not in json.dumps(context, ensure_ascii=False),
            "expected only the corrected decision in the reader's scoped context")
    leaked_in_index = any(hit["kind"] == "index" and hit["project"] == "global" and OTHER_KEY in hit["excerpt"]
                          for hit in context["relevant"])
    require(leaked_in_index, "expected current runtime's global index to expose the foreign knowledge link")
    decision, source = confirmed_with_source(binary, config, correction_log)
    prior = cli(binary, config, "show", OLD_KEY, readonly=True)
    require(prior["status"] == "superseded" and prior["history"], "old decision history is unavailable")

    other = cli(binary, config, "context", QUERY, cwd=distractor, readonly=True)
    require(other["project"] == OTHER_PROJECT and confirmed(other) == {OTHER_KEY},
            "the separately scoped distractor decision is missing")
    direct = cli(binary, config, "show", OTHER_KEY, cwd=author, readonly=True)
    require(direct["project"] == OTHER_PROJECT, "expected show by ID to bypass cwd scoping")

    unmapped = setup_profile(root / "unmapped", sources, {})
    cli(binary, unmapped, "sync")
    remember(binary, unmapped, "writer-correction", CURRENT_KEY, CORRECTION)
    remember(binary, unmapped, "writer-distractor", OTHER_KEY, OTHER)
    collision = cli(binary, unmapped, "context", QUERY, cwd=author, readonly=True)
    require(collision["project"] == "delivery" and confirmed(collision) == {CURRENT_KEY, OTHER_KEY},
            "expected basename collision without explicit mappings")

    filtered = setup_profile(root / "filtered", sources, projects, include=(PROJECT,))
    cli(binary, filtered, "sync")
    remember(binary, filtered, "writer-correction", CURRENT_KEY, CORRECTION)
    cli(binary, filtered, "show", "writer-distractor", readonly=True, missing=True)
    cli(binary, filtered, "show", direct["evidence"][0]["event_id"], readonly=True, missing=True)
    require(confirmed(cli(binary, filtered, "context", QUERY, cwd=author, readonly=True)) == {CURRENT_KEY},
            "fresh allowlisted profile did not retain the project A decision")

    return {"fixture_root": str(root), "reader_session": "reader-fresh", "project": PROJECT,
            "active_decision": decision["body"], "active_key": CURRENT_KEY, "previous_status": prior["status"],
            "source_event": source["id"], "source_session": source["session"],
            "source_file": source["source"], "source_line": source["line"],
            "scope": {"explicit_mappings": "foreign decision excluded from scoped hits",
                      "global_index_in_context": "foreign decision link disclosed",
                      "without_mappings": "same basename mixes both projects",
                      "same_database_show_by_id": "distractor readable",
                      "fresh_allowlisted_profile": "distractor events not ingested"},
            "a_only": build_a_only(binary, root, author),
            "consolidation": "script-authored result_template with exact user quotes"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=DEFAULT_CLI, type=Path)
    parser.add_argument("--run-dir", type=Path, help="empty private temporary directory for evidence")
    args = parser.parse_args()
    root = (args.run_dir or Path(tempfile.mkdtemp(prefix="workmem-recall-"))).resolve()
    try:
        root.mkdir(mode=0o700, exist_ok=True)
        require(not any(root.iterdir()) and (root.stat().st_mode & 0o077) == 0,
                "run directory must be empty and accessible only by its owner")
        version = subprocess.check_output([str(args.cli), "--version"], timeout=10, text=True).strip()
        result = run(args.cli.resolve(), root)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\nFixture root: {root}\n")
    print(json.dumps({"version": version, **result}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
