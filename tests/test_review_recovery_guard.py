"""Exercise the paid review boundary with a local, deterministic reply."""
import asyncio
import json
import unittest
from pathlib import Path

from manju_agent.judgment import additional_review_count
from manju_agent.offline_guard import forbid_inference
from manju_agent.util import AgentError, UnknownSubmission, read_json, write_json
from test_director import Harness, fake_visual
from test_pipeline import temporary_workspace


class ReviewRecoveryGuardTests(unittest.TestCase):
    def setUp(self):
        blocked = self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse, blocked)
        self.h = h = Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(h.close)
        h.run(keyframes_only=True)
        self.store = h.p.store
        self.project = h.d.plan.project_id
        self.source = h.d.report["stage_results"]["s1"]["image"]["job_id"]
        self.sha = self.store.get(self.source)["result"]["files"][0]["sha256"]
        h.d.budget.policy["max_evidence_reviews"] = 1
        # Use the normal request marker, attempt number, raw reply and budget.
        h.d.review_provider = None
        h.d.original_call = self.synthetic_reply
        self.calls = []

    def synthetic_reply(self, **kwargs):
        parts = kwargs["messages"][1]["content"]
        context = json.loads(next(part["text"] for part in parts if part.get("text", "").startswith("{")))
        self.calls.append(context)
        return {"request_id": "local", "output": {"choices": [{
            "finish_reason": "stop", "message": {"content": json.dumps(fake_visual(context))}}]}}

    def review(self, supplement=1, **extra):
        h = self.h
        _, checked = asyncio.run(h.d.review(h.p, h.d.plan, h.d.plan.shots[0], self.source,
                                           "image", supplement=supplement, context_extra=extra))
        self.owner = checked["evidence"]["review_budget_parent"]
        return self.store.get(checked["evidence"]["review_job"])

    def count(self):
        return additional_review_count(self.store, self.project, self.source, self.sha, "image")

    def test_missing_derived_review_reparses_in_place_at_limit(self):
        job = self.review()
        path = Path(job["result"]["path"])
        before = self.h.d.budget.rows()
        path.unlink()
        # A dependency walk may have already invalidated this review.
        self.assertFalse(self.store.reusable(job["job_id"]))
        recovered = self.review()
        self.assertEqual(recovered["state"], "succeeded")
        self.assertEqual(recovered["attempts"], 1)
        self.assertTrue(path.is_file())
        self.assertEqual(recovered["result"]["verdict"], job["result"]["verdict"])
        self.assertEqual((self.count(), len(self.calls)), (1, 1))
        self.assertEqual(self.h.d.budget.rows(), before)

    def test_lost_derived_and_provider_files_use_only_bound_raw_reply(self):
        job = self.review()
        path = Path(job["result"]["path"])
        path.unlink()
        (path.parent / "provider-result.json").unlink()
        before = self.h.d.budget.rows()
        self.assertEqual(self.review()["attempts"], 1)
        self.assertEqual((self.count(), len(self.calls)), (1, 1))
        self.assertEqual(self.h.d.budget.rows(), before)

    def test_lost_paid_receipt_cannot_buy_another_attempt(self):
        job = self.review()
        folder = Path(job["result"]["path"]).parent
        for name in ("provider-result.json", "raw-response.json"):
            (folder / name).unlink()
        self.h.d.budget.policy["max_evidence_reviews"] = 2
        self.h.p.retry_failed = True
        before = self.h.d.budget.rows()
        with self.assertRaises(AgentError):
            self.review()
        self.assertEqual(self.store.get(job["job_id"])["attempts"], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.h.d.budget.rows(), before)

    def test_damaged_provider_cannot_be_copied_into_new_attempt(self):
        job = self.review()
        saved = Path(job["result"]["path"]).parent / "provider-result.json"
        write_json(saved, {**read_json(saved), "job_id": "unrelated"})
        before = self.h.d.budget.rows()
        with self.assertRaises(AgentError):
            self.review()
        self.assertEqual(self.store.get(job["job_id"])["attempts"], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.h.d.budget.rows(), before)

    def test_old_unsettled_request_stops_changed_contract_before_reservation(self):
        job = self.review()
        folder = Path(job["result"]["path"]).parent
        (folder / "provider-result.json").unlink()
        (folder / "raw-response.json").unlink()
        before = self.h.d.budget.rows()
        self.h.d.budget.policy["max_evidence_reviews"] = 2
        for state in ("submitting", "running", "queued", "validating", "unknown"):
            with self.subTest(state=state):
                self.h.p.dispatch_block = None
                self.store.update(job["job_id"], state)
                with self.assertRaises(UnknownSubmission) as error:
                    self.review(protocol_feedback={"new": True})
                self.assertEqual(error.exception.problem["evidence"]["job_id"], job["job_id"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.h.d.budget.rows(), before)

    def test_changed_label_does_not_reset_total_or_reserve_new_budget(self):
        self.review()
        before = self.h.d.budget.rows()
        with self.assertRaises(AgentError) as error:
            self.review(protocol_feedback={"new": True})
        self.assertEqual(error.exception.problem["code"], "evidence_review_limit")
        self.assertEqual((self.count(), len(self.calls)), (1, 1))
        self.assertEqual(self.h.d.budget.rows(), before)

    def test_rejected_request_needs_explicit_retry_before_taking_more_budget(self):
        h = self.h
        h.d.budget.policy["max_evidence_reviews"] = 2
        def reject(**kwargs):
            self.calls.append("rejected")
            raise AgentError("fixture: request rejected", code="aliyun_request_rejected")
        h.d.original_call = reject
        with self.assertRaises(AgentError) as error:
            self.review()
        rid = error.exception.problem["evidence"]["job_id"]
        self.assertEqual(self.store.get(rid)["state"], "failed")
        before = h.d.budget.rows()
        h.d.original_call = self.synthetic_reply
        with self.assertRaises(AgentError):
            self.review()
        self.assertEqual(h.d.budget.rows(), before)
        self.assertEqual(self.calls, ["rejected"])
        h.p.retry_failed = True
        self.assertEqual(self.review()["attempts"], 2)
        self.assertEqual(self.owner, f"review-policy:{rid}:2")
        self.assertEqual(self.review()["attempts"], 2)
        self.assertEqual(self.owner, f"review-policy:{rid}:2")
        self.assertEqual((self.count(), len(self.calls)), (2, 2))

    def test_denied_before_submission_can_retry_once_authorized(self):
        h = self.h
        old = h.d.budget.policy["max_model_calls"]
        h.d.budget.policy["max_model_calls"] = h.d.budget.snapshot()["reserved"]["model"]
        with self.assertRaises(AgentError) as error:
            self.review(supplement=0, protocol_feedback={"new": True})
        self.assertEqual(error.exception.problem["code"], "director_budget_exhausted")
        rid = error.exception.problem["evidence"]["job_id"]
        folder = h.root / "projects" / self.project / "assets" / rid / "attempt-1"
        self.assertEqual(read_json(folder / "request.json")["state"], "not_submitted")
        self.assertFalse(self.calls)
        h.d.budget.policy["max_model_calls"] = old
        h.p.dispatch_block = None
        h.p.retry_failed = True
        job = self.review(supplement=0, protocol_feedback={"new": True})
        self.assertEqual((job["job_id"], job["attempts"]), (rid, 2))
        self.assertEqual(len(self.calls), 1)

    def test_export_windows_preserve_overlap_history_across_labels(self):
        def record(label, segment):
            payload = {"source_job": self.source, "source_sha256": self.sha, "context": {
                "stage": "export", "supplement": 1, "segment": segment, "protocol": label}}
            rid = self.store.ensure(self.project, "v", "director_review", label, payload)
            self.store.begin(rid)

        def count(start):
            return additional_review_count(self.store, self.project, self.source, self.sha, "export",
                                           segment={"start": start, "duration": 2})

        record("first", {"start": 0, "duration": 2})
        record("second", {"start": 2, "duration": 2})
        self.assertEqual([count(i) for i in (0, 1, 2, 4)], [1, 2, 1, 0])
        record("legacy", None)
        self.assertEqual([count(i) for i in (0, 1, 2, 4)], [2, 3, 2, 1])
