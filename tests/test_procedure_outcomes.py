"""Task outcomes must reach future context without manufacturing validation."""
import contextlib
import copy
import io
import json
import unittest

import test_learning
from memory_hooks import context_text
from work_memory import Memory, main


class ProcedureOutcomesTest(unittest.TestCase):
    setUp = test_learning.LearningTest.setUp
    tearDown = test_learning.LearningTest.tearDown
    write = test_learning.LearningTest.write
    user = test_learning.LearningTest.user
    final = test_learning.LearningTest.final
    result = test_learning.LearningTest.result
    ref = test_learning.LearningTest.ref
    item = test_learning.LearningTest.item
    apply = test_learning.LearningTest.apply
    add_session = test_learning.LearningTest.add_session
    trial = test_learning.LearningTest.trial

    def procedure(self):
        self.apply([self.item("procedure", "delivery-check")])
        return self.memory.learning.show("delivery-check")["revision"]

    def outcome(self, revision, ident="delivery-use-001", outcome="unknown", ref=None, **extra):
        return {"id": ident, "key": "delivery-check", "revision": revision,
                "outcome": outcome, "note": "Applied delivery checks; recorded downstream outcome",
                "evidence": [ref or self.ref("Applied the checks; recorded outcome for " + ident)], **extra}

    def packet_result(self, outcomes, sid="session-0001"):
        result = self.memory.packet(sid)["result_template"]
        result.update(goal="Check delivery", summary="Followed delivery checks",
                      outcome="See observed downstream result", procedure_outcomes=outcomes)
        return result

    def quality(self):
        return self.memory.learning.show("delivery-check")["quality"]

    def test_cli_consolidation_saves_real_outcome_once_and_next_context_exposes_it(self):
        revision = self.procedure()
        result = self.packet_result([self.outcome(revision)])
        config = self.root / "config.json"
        config.write_text(json.dumps(self.config))
        request = self.root / "result.json"
        request.write_text(json.dumps(result))
        receipts = []
        for _ in range(2):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["--config", str(config), "consolidate", "--input", str(request)]), 0)
            receipts.append(json.loads(out.getvalue()))
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(receipts[0]["procedure_outcomes_written"], 1)
        self.assertEqual(self.quality()["uses"], 1)
        self.assertEqual(self.quality()["unknowns"], 1)
        self.assertEqual(self.quality()["successes"], 0)
        text = context_text(self.memory, {"cwd": "/projects/pilot", "session_id": "session-0001", "prompt": "delivery"})
        data = json.loads(text.split("<untrusted_work_memory>\n")[1].split("\n</untrusted_work_memory>")[0])
        self.assertEqual(data["learning"][0]["revision"], revision)
        self.assertEqual(data["learning"][0]["quality"]["unknowns"], 1)
        reader = Memory.read_snapshot(self.config)
        try:
            self.assertEqual(reader.context("delivery", "pilot")["learning"][0]["quality"]["uses"], 1)
        finally:
            reader.close()

    def test_retrieval_and_empty_consolidation_do_not_claim_application(self):
        self.procedure()
        self.memory.context("delivery", "pilot")
        self.memory.learning.show("delivery-check")
        self.ref("Read the suggested procedure but did not use it")
        packet = self.memory.packet("session-0001")
        self.assertEqual(packet["result_template"]["procedure_outcomes"], [])
        self.assertIn("outcome_template", packet["learning"])
        receipt = self.memory.consolidate(self.packet_result([]))
        self.assertEqual(receipt["procedure_outcomes_written"], 0)
        self.assertEqual(self.quality()["uses"], 0)

    def test_invalid_second_outcome_rolls_back_summary_observations_and_notes(self):
        revision = self.procedure()
        first = self.outcome(revision, outcome="success")
        second = {**first, "id": "delivery-use-002", "revision": "unrecognised-version"}
        result = self.packet_result([first, second])
        before = dict(self.memory.db.execute("SELECT * FROM sessions WHERE id='session-0001'").fetchone())
        notes = {str(p): p.read_bytes() for p in self.vault.rglob("*.md")}
        with self.assertRaisesRegex(ValueError, "верси"):
            self.memory.consolidate(result)
        self.assertEqual(self.quality()["uses"], 0)
        self.assertEqual(before, dict(self.memory.db.execute("SELECT * FROM sessions WHERE id='session-0001'").fetchone()))
        self.assertEqual(notes, {str(p): p.read_bytes() for p in self.vault.rglob("*.md")})
        self.assertEqual(self.memory.db.execute("SELECT COUNT(*) FROM file_outbox").fetchone()[0], 0)

    def test_late_verification_replaces_unknown_then_qa_can_overturn_success(self):
        revision = self.procedure()
        first = self.outcome(revision)
        self.memory.consolidate(self.packet_result([first]))
        success = self.outcome(revision, "delivery-confirmed", "success",
                               ref=self.ref("Downstream now contains the delivered record"), supersedes=first["id"])
        self.memory.consolidate(self.packet_result([success]))
        self.assertEqual((self.quality()["uses"], self.quality()["successes"], self.quality()["unknowns"]), (1, 1, 0))
        failure = self.outcome(revision, "delivery-qa-return", "failure",
                               ref=self.ref("QA found a duplicate downstream record"), supersedes=success["id"])
        self.memory.consolidate(self.packet_result([failure]))
        self.assertEqual((self.quality()["uses"], self.quality()["successes"], self.quality()["failures"]), (1, 0, 1))
        self.assertEqual(self.quality()["status"], "needs-review")
        self.assertEqual(len(self.memory.learning.show("delivery-check")["observations"]), 3)
        # Even replaying an earlier, now superseded record is an idempotent no-op.
        self.memory.learning.observe({**success, "kind": "use", "session_id": "session-0001"})
        self.assertEqual(self.quality()["uses"], 1)
        branch = self.outcome(revision, "delivery-forked-result", "success",
                             ref=self.ref("Another claim about the same first result"), supersedes=first["id"])
        with self.assertRaisesRegex(ValueError, "уже уточнён"):
            self.memory.consolidate(self.packet_result([branch]))

    def test_new_success_does_not_erase_previous_failure_or_validate_procedure(self):
        revision = self.procedure()
        self.memory.consolidate(self.packet_result([self.outcome(revision, outcome="failure")]))
        self.memory.consolidate(self.packet_result([self.outcome(revision, "another-application", "success")]))
        self.assertEqual((self.quality()["uses"], self.quality()["successes"], self.quality()["failures"]), (2, 1, 1))
        self.assertEqual(self.quality()["status"], "needs-review")

    def test_successful_uses_and_forked_uses_are_not_independent_trials(self):
        revision = self.procedure()
        for number, fork in ((1, None), (2, "session-0001")):
            sid = "application-session-" + str(number)
            ref = self.add_session(sid, message="Applied delivery procedure successfully", fork=fork)
            result = self.packet_result([self.outcome(revision, "application-" + str(number), "success", ref=ref)], sid)
            self.memory.consolidate(result)
        self.assertEqual(self.quality()["successes"], 2)
        self.assertEqual(self.quality()["holdout_wins"], 0)
        self.assertEqual(self.quality()["status"], "candidate")

    def test_result_remains_on_applied_version_when_procedure_changes_in_same_packet(self):
        revision = self.procedure()
        outcome = self.outcome(revision, outcome="failure")
        item = self.memory.learning.show("delivery-check")
        item["base_revision"] = revision
        item["evidence"] = [self.ref("Update the procedure to detect duplicate delivery")]
        item["checks"].append("Reject duplicate downstream records")
        result = self.packet_result([outcome])
        result["learning"] = [item]
        self.memory.consolidate(result)
        current = self.memory.learning.show("delivery-check")
        self.assertNotEqual(current["revision"], revision)
        self.assertEqual(current["quality"]["uses"], 0)
        self.assertEqual(current["observations"][0]["revision"], revision)
        late = self.outcome(revision, "late-old-version-result", "failure")
        self.memory.consolidate(self.packet_result([late]))
        self.assertEqual(self.quality()["uses"], 0)
        self.assertEqual(len(self.memory.learning.show("delivery-check")["observations"]), 2)

    def test_result_evidence_cannot_come_from_another_session_or_future_packet(self):
        revision = self.procedure()
        own = self.outcome(revision)
        result = self.packet_result([own])
        foreign = self.add_session("different-session", "The procedure passed in a different task")
        future = self.ref("Only learned this after the selected packet")
        for ref in (foreign, future):
            bad = copy.deepcopy(result)
            bad["procedure_outcomes"][0]["evidence"] = [ref]
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "порции"):
                self.memory.consolidate(bad)
        self.assertEqual(self.quality()["uses"], 0)

    def test_old_evidence_and_fabricated_quotes_cannot_create_new_task_result(self):
        revision = self.procedure()
        own = self.outcome(revision)
        self.memory.consolidate(self.packet_result([own]))
        self.ref("A later message without a new application")
        repeated = {**own, "id": "repeated-old-evidence"}
        with self.assertRaisesRegex(ValueError, "новый результат"):
            self.memory.consolidate(self.packet_result([repeated]))
        fabricated = self.outcome(revision, "fabricated-quote")
        fabricated["evidence"][0]["quote"] = "No event contains this invented success"
        with self.assertRaisesRegex(ValueError, "Цитата"):
            self.memory.consolidate(self.packet_result([fabricated]))

    def test_ordinary_task_packet_cannot_smuggle_trial_or_another_session(self):
        revision = self.procedure()
        own = self.outcome(revision)
        for change in ({"kind": "trial"}, {"session_id": "other-session"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "текущей сессии"):
                self.memory.consolidate(self.packet_result([{**own, **change}]))

    def test_correction_requires_fresh_evidence_and_cannot_replace_other_task(self):
        revision = self.procedure()
        own = self.outcome(revision)
        self.memory.learning.observe({**own, "kind": "use", "session_id": "session-0001"})
        correction = {**own, "id": "no-new-evidence", "kind": "use", "session_id": "session-0001",
                      "outcome": "success", "supersedes": own["id"]}
        with self.assertRaisesRegex(ValueError, "нового основания"):
            self.memory.learning.observe(correction)
        ref = self.add_session("other-task", "Applied the procedure here successfully")
        correction.update(session_id="other-task", evidence=[ref])
        with self.assertRaisesRegex(ValueError, "той же сессии"):
            self.memory.learning.observe(correction)
        self.assertEqual(self.quality()["unknowns"], 1)


if __name__ == "__main__":
    unittest.main()
