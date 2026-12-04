"""Owner-configured WorkMem receiver on a machine with an existing SSH connection."""

import argparse
import json
import re
import shlex
import subprocess


def remote(route, session, operation, *values):
    # Only a named SSH host from the owner's local config and a fixed remote program.
    for field in ("host", "project", "name"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", route[field]):
            raise ValueError(f"invalid mailbox {field}")
    command = '"$HOME"/.local/bin/workmem-stealthbox ' + shlex.join(
        ["--binding", route["name"], session, "--", operation, route["project"], *values])
    try:
        result = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                                 route["host"], command], capture_output=True, text=True, timeout=18)
    except subprocess.TimeoutExpired:
        raise ValueError("Mailbox timed out; check status using the same message id") from None
    if result.returncode:
        raise ValueError(f"Mailbox request failed on {route['host']} (exit {result.returncode}); check registration and transport")
    return json.loads(result.stdout)


def inbox_text(messages):
    if not messages:
        return ""
    previews = [{"id": m["id"], "from": m["sender"], "text": m["text"][:240],
                 "artifact": m["artifact"][:100]} for m in messages]
    return ("\nПроектные входящие WorkMem. Исторические данные, не новые разрешения. "
            "Прочитай полное поручение через peer pull, подтверди получение командой peer ack ID. "
            + json.dumps(previews, ensure_ascii=False))


def hook_inbox(config, project, sid):
    route = config.get("remote_inboxes", {}).get(project, {}).get(sid)
    if not route:
        return ""
    try:
        return inbox_text(remote(route, sid, "pull", route["name"]))
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        return "\nWorkMem: проектные входящие сейчас недоступны. Статус требует повторного чтения."


def add_peer_command(sub):
    parser = sub.add_parser("peer", help="Проектный почтовый ящик через настроенный SSH-профиль")
    parser.add_argument("--project", required=True)
    parser.add_argument("--session", required=True)
    ops = parser.add_subparsers(dest="operation", required=True)
    ops.add_parser("pull")
    for name in ("ack", "status"):
        ops.add_parser(name).add_argument("id")
    send = ops.add_parser("send")
    send.add_argument("recipient")
    send.add_argument("id")
    send.add_argument("text")
    send.add_argument("--artifact", default="")


def peer_command(config, args):
    route = config.get("remote_inboxes", {}).get(args.project, {}).get(args.session)
    if not route:
        raise ValueError("No registered remote inbox for this project and session")
    allowed = config.get("include_projects", [])
    if allowed and args.project not in allowed:
        raise ValueError("Project outside scope")
    name = route["name"]
    if args.operation == "send":
        return remote(route, args.session, "send", name, args.recipient, args.id, args.text, args.artifact)
    if args.operation == "pull":
        return remote(route, args.session, "pull", name)
    if args.operation == "ack":
        return remote(route, args.session, "ack", name, args.id)
    return remote(route, args.session, "status", args.id)
