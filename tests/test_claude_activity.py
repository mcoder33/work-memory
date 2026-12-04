import json
from pathlib import Path
import tempfile
import unittest

from integrations.activity import claude_activity as ca


class ClaudeExportTest(unittest.TestCase):
    def test_only_visible_owner_rows_repeatably_from_enrolled_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "projects"
            project.mkdir()
            sid = "session-123"
            trans = root / "transcripts" / "project" / (sid + ".jsonl")
            trans.parent.mkdir(parents=True)
            cfg = {
                "roots": [str(project)],
                "transcripts": str(root / "transcripts"),
                "state": str(root / "state"),
                "enabled_at": "2026-12-01T00:00:00Z",
            }

            def append(kind, uid, content, **extra):
                row = {
                    "type": kind,
                    "uuid": uid,
                    "sessionId": sid,
                    "cwd": str(project),
                    "timestamp": "2026-12-04T12:00:00Z",
                    "message": {
                        "role": kind,
                        "content": content,
                        "stop_reason": "end_turn",
                    },
                    **extra,
                }
                with trans.open("a") as stream:
                    stream.write(json.dumps(row) + "\n")

            append("user", "u1", "Проверь фонарь")
            append(
                "user",
                "u2",
                [{"type": "tool_result", "content": "DO_NOT_EXPORT_SECRET"}],
            )
            append(
                "assistant",
                "a1",
                [
                    {"type": "thinking", "thinking": "DO_NOT_EXPORT_THOUGHT"},
                    {"type": "tool_use", "input": {"value": "DO_NOT_EXPORT_ARGS"}},
                    {"type": "text", "text": "Готово"},
                ],
            )
            append("user", "u3", "DO_NOT_EXPORT_FOREIGN", cwd=str(root / "other"))
            append("api-request-blob", "u4", "DO_NOT_EXPORT_BLOB")
            append("user", "u5", "DO_NOT_EXPORT_SIDE", isSidechain=True)
            append("user", "u6", "DO_NOT_EXPORT_OLD", timestamp="2026-11-20T00:00:00Z")
            append(
                "user",
                "u7",
                "Another Claude session sent a message: DO_NOT_EXPORT_AGENT",
            )
            self.assertEqual(ca.capture(cfg, project, sid, trans), 2)
            self.assertEqual(ca.capture(cfg, project, sid, trans), 0)
            out = Path(cfg["state"]) / "exports" / ("claude-" + sid + ".jsonl")
            text = out.read_text()
            self.assertNotIn("DO_NOT_EXPORT", text)
            rows = [json.loads(l) for l in text.splitlines()]
            self.assertEqual(rows[0]["payload"]["source"], "claude_activity")
            self.assertEqual(rows[-1]["payload"]["last_agent_message"], "Готово")
            # A retry after a lost cursor must leave the same export bytes.
            (Path(cfg["state"]) / "cursors" / (sid + ".json")).unlink()
            ca.capture(cfg, project, sid, trans)
            self.assertEqual(out.read_text(), text)
            append(
                "attachment",
                "queued",
                "",
                attachment={
                    "type": "queued_command",
                    "origin": {"kind": "human"},
                    "humanTurn": True,
                    "commandMode": "prompt",
                    "typed": "Новая просьба",
                    "source_uuid": "original-uuid",
                },
            )
            self.assertEqual(ca.capture(cfg, project, sid, trans), 1)
            self.assertIn("original-uuid", out.read_text())
            # Claude may write its final visible message after the Stop callback already returned.
            append(
                "assistant",
                "late-final",
                [{"type": "text", "text": "Финал после Stop"}],
            )
            self.assertNotIn("late-final", out.read_text())
            self.assertEqual(ca.flush(cfg), 1)
            self.assertIn("late-final", out.read_text())
            self.assertEqual(ca.flush(cfg), 0)
