"""A rejected shot changes the plan, but independent reviews can finish together."""
import unittest
from pathlib import Path

from manju_agent.director import Director
from manju_agent.human_review import valid_report
from manju_agent.util import AgentError, digest, write_json
from manju_agent.workbench import Workbench
from test_director import Harness, PASS, fake_visual
from test_pipeline import temporary_workspace


class ReviewQueueTests(unittest.TestCase):
    def setUp(self):
        workspace = temporary_workspace(prefix="queue-")
        self.addCleanup(workspace.cleanup)
        h = self.h = Harness(Path(workspace.name))
        self.addCleanup(h.close)

        def review(context, frames, refs):
            if context["stage"] == "clip":
                return fake_visual(context, {**PASS, "decision": "rework", "identity_passed": False,
                    "issues": [{"code": "identity_mismatch", "expected": "locked face",
                                "evidence": "synthetic conflicting observations"}]})
            return h.review(context, frames, refs)

        h.d.review_provider = review
        self.assertEqual(h.run()["result_state"], "needs_review")
        self.app = Workbench(h.root)
        self.original = self.app._plan()
        self.first, self.second = self.app.snapshot()["human_reviews"]
        self.assertTrue(self.first["can_decide"] and self.second["can_decide"])
        self.before = len(h.generations)

    def submit(self, item, decision):
        self.app.command("human-review", {"review_id": item["review_id"], "decision": decision})

    def test_reject_then_pass_survives_restart_and_preserves_unrelated_shot(self):
        self.submit(self.first, "reject")
        self.app = Workbench(self.h.root)
        view = self.app.snapshot()
        self.assertFalse(view["director_current"])
        self.assertIsNone(view["review_preview"])
        self.assertFalse(view["output"])
        rejected, pending = view["human_reviews"]
        self.assertEqual(rejected["status"], "rejected")
        self.assertFalse(rejected["can_decide"])
        self.assertEqual(pending["review_id"], self.second["review_id"])
        self.assertTrue(pending["can_decide"])
        with self.assertRaises(AgentError):
            self.submit(self.first, "pass")
        self.submit(self.second, "pass")
        self.assertEqual(self.app.snapshot()["human_reviews"][1]["status"], "passed")
        h = self.h
        h.plan = self.app._plan()
        self.assertEqual(h.plan.shots[1], self.original.shots[1])
        self.assertEqual(len(h.generations), self.before)
        h.d = Director(h.p, decide_provider=h.decide, review_provider=h.review)
        self.assertEqual(h.run()["result_state"], "delivered")
        self.assertEqual(len(h.generations), self.before + 1)
        self.assertEqual(h.d.report["human_resolutions"]["s2"]["clip"]["status"], "accepted_manual")

    def test_reject_two_separately_never_restores_stale_approval(self):
        self.submit(self.first, "reject")
        self.submit(self.second, "reject")
        for old, new in zip(self.original.shots, self.app._plan().shots):
            self.assertEqual(new.generation, old.generation + 1)
        self.assertEqual(len(self.h.generations), self.before)
        for item in (self.first, self.second):
            with self.assertRaises(AgentError):
                self.submit(item, "pass")
        self.assertEqual([v["status"] for v in self.app.snapshot()["human_reviews"]], ["rejected", "rejected"])

    def test_batch_validates_every_item_before_saving_and_never_passes_in_bulk(self):
        selected = [{"review_id": i["review_id"], "note": i["shot_id"]} for i in (self.first, self.second)]
        payload = {"decision": "reject", "reviews": selected}
        for invalid in ({"decision": "pass", "reviews": selected},
                        {**payload, "reviews": selected[:1] * 2},
                        {**payload, "reviews": [selected[0], {"review_id": "stale"}]},
                        {**payload, "reviews": [selected[0], {**selected[1], "note": "x"*1001}]}):
            with self.assertRaises(AgentError):
                self.app.command("human-review", invalid)
            self.assertEqual(self.app._plan(), self.original)
            self.assertFalse(list(self.h.root.glob("projects/*/human-reviews/*.json")))
        self.app.command("human-review", payload)
        self.assertEqual(len(self.h.generations), self.before)
        self.assertEqual([i["note"] for i in self.app.snapshot()["human_reviews"]], ["s1","s2"])
        records = list(self.h.root.glob("projects/*/human-reviews/*.json"))
        self.assertEqual(len(records), 2)
        self.assertFalse(any(valid_report(self.h.p.store.assessment(p.stem)) for p in records))
        with self.assertRaises(AgentError):
            self.app.command("human-review", payload)

    def test_queue_refuses_plan_setting_or_candidate_changes(self):
        self.submit(self.first, "reject")
        before = self.app._plan()
        self.app.settings.media.fps += 1
        self.assertFalse(self.app.snapshot()["human_reviews"])
        with self.assertRaises(AgentError):
            self.submit(self.second, "pass")

        self.app.settings.media.fps -= 1
        altered = before.model_copy(deep=True)
        altered.shots[0].positive_prompt += " unrelated manual change"
        path = Path(self.app.project.plan_path)
        write_json(path, altered.model_dump())
        self.assertFalse(self.app.snapshot()["human_reviews"])
        with self.assertRaises(AgentError):
            self.submit(self.second, "pass")
        write_json(path, before.model_dump())
        self.assertEqual(digest(self.app._plan().model_dump()), digest(before.model_dump()))
        frame = Path(self.second["frames"][0]["path"])
        frame.write_bytes(frame.read_bytes() + b"changed")
        with self.assertRaises(AgentError):
            self.submit(self.second, "pass")

    def test_revision_increment_without_rejection_receipt_cannot_open_a_batch(self):
        from manju_agent.human_review import queue_rejections
        altered = self.original.model_copy(deep=True)
        queue_rejections(altered, {self.first["shot_id"]})
        self.app._save_plan(altered)
        self.assertFalse(self.app.snapshot()["human_reviews"])
        with self.assertRaises(AgentError):
            self.submit(self.second, "pass")
