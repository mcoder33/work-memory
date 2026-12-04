"""An opt-in mailbox for named sessions belonging to the same owner."""

import re

from work_memory import now, redact


def add_mail_commands(sub):
    for operation in ("send", "pull", "ack", "status"):
        parser = sub.add_parser("mail-" + operation)
        parser.add_argument("--project", required=True)
        parser.add_argument("--binding", nargs=2, metavar=("NAME", "SESSION"))
        if operation == "send":
            parser.add_argument("--from", dest="sender", required=True)
            parser.add_argument("--to", dest="recipient", required=True)
            parser.add_argument("--text", required=True)
            parser.add_argument("--artifact", default="")
        if operation in ("pull", "ack"):
            parser.add_argument("--as", dest="peer", required=True)
        if operation != "pull":
            parser.add_argument("--id", required=True, dest="message_id")


def dispatch(memory, args):
    mail = ProjectMail(memory, args.project)
    if args.binding:
        name, session = args.binding
        actor = getattr(args, "sender", getattr(args, "peer", name))
        if name != actor or mail.session(name) != session:
            raise ValueError("Mailbox registration changed for this session")
    if args.command == "mail-send":
        return mail.send(args.sender, args.recipient, args.message_id, args.text, args.artifact)
    if args.command == "mail-pull":
        return mail.pull(args.peer)
    if args.command == "mail-ack":
        return mail.ack(args.peer, args.message_id)
    return mail.status(args.message_id)


class ProjectMail:
    def __init__(self, memory, project):
        self.m = memory
        self.project = project
        self.peers = memory.config.get("mail_peers", {}).get(project)
        allowed = memory.config.get("include_projects", [])
        if not self.peers or (allowed and project not in allowed):
            raise ValueError("No registered mail peers for this project")
        if len(set(self.peers.values())) != len(self.peers):
            raise ValueError("Each mail peer must have a distinct session id")

    def session(self, peer):
        sid = self.peers.get(peer)
        if not isinstance(sid, str) or not sid:
            raise ValueError("Unregistered mail peer")
        return sid

    def status(self, message_id):
        row = self.m.db.execute("SELECT * FROM project_messages WHERE project=? AND id=?",
                                (self.project, message_id)).fetchone()
        if not row:
            raise ValueError("Unknown message")
        return dict(row)

    def send(self, sender, recipient, message_id, text, artifact=""):
        src, dst = self.session(sender), self.session(recipient)
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", message_id):
            raise ValueError("Expected a stable message id of 1–128 characters")
        if not text.strip() or len(text) > 8000 or len(artifact) > 2000:
            raise ValueError("Message or artifact reference exceeds the allowed size or text is empty")
        values = (sender, src, recipient, dst, redact(text), redact(artifact))
        with self.m.lock(), self.m.db:
            self.m.db.execute(
                "INSERT INTO project_messages(project,id,sender,sender_session,recipient,recipient_session,"
                "text,artifact,queued_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(project,id) DO NOTHING",
                (self.project, message_id, *values, now()))
            record = self.status(message_id)
            fields = ("sender", "sender_session", "recipient", "recipient_session", "text", "artifact")
            if tuple(record[f] for f in fields) != values:
                raise ValueError("Message id already used for another delivery")
            return record

    def pull(self, peer):
        sid = self.session(peer)
        with self.m.lock(), self.m.db:
            ids = self.m.db.execute(
                "SELECT id FROM project_messages WHERE project=? AND recipient=? AND recipient_session=? "
                "AND status!='acknowledged' ORDER BY rowid LIMIT 20", (self.project, peer, sid)).fetchall()
            for row in ids:
                self.m.db.execute("UPDATE project_messages SET status='delivered', delivered_at=? "
                                  "WHERE project=? AND id=? AND status='queued'", (now(), self.project, row["id"]))
            return [self.status(row["id"]) for row in ids]

    def ack(self, peer, message_id):
        sid = self.session(peer)
        with self.m.lock(), self.m.db:
            record = self.status(message_id)
            if (record["recipient"], record["recipient_session"]) != (peer, sid) or record["status"] == "queued":
                raise ValueError("Only the registered receiving session can acknowledge a pulled message")
            if record["status"] == "delivered":
                self.m.db.execute("UPDATE project_messages SET status='acknowledged', acknowledged_at=? "
                                  "WHERE project=? AND id=?", (now(), self.project, message_id))
            return self.status(message_id)
