"""Offline recovery through the normal director, workbench and media pipeline."""
import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from manju_agent.director import Director
from manju_agent.human_review import entries, decide
from manju_agent.store import Store
from manju_agent.story import Change, issues_for
from manju_agent.util import AgentError, UnknownSubmission, write_json
from manju_agent.workbench import Workbench
from test_character_lock import add_asset
from test_correctness import approve_semantics
from test_director import Harness, PASS, fake_visual
from test_pipeline import temporary_workspace


class ReviewResumeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(temporary_workspace()))

    def harness(self):
        h = Harness(self.root)
        self.addCleanup(h.close)
        return h

    def test_workers_cannot_register_two_jobs_in_the_last_slot(self):
        stores = [Store(self.root / "state.db") for _ in range(2)]
        for store in stores:
            self.addCleanup(store.close)
        barrier = Barrier(2)

        def register(index):
            barrier.wait()
            try:
                return stores[index].ensure("episode", "rev", "image", "s1", {"seed": index}, max_jobs=1)
            except AgentError as exc:
                self.assertEqual(exc.problem["code"], "director_job_budget")
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(register, range(2)))
        winner, = [jid for jid in jobs if jid]
        store = stores[0]
        self.assertEqual(store.job_count("episode", "rev"), 1)
        self.assertEqual(store.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(store.ensure("episode", "rev", "image", "s1",
                                      store.get(winner)["payload"], max_jobs=1), winner)
        # A job known in a different revision still needs a slot here.
        store.ensure("episode", "old", "tts", "line", {})
        with self.assertRaises(AgentError):
            store.ensure("episode", "rev", "tts", "line", {}, max_jobs=1)
        self.assertEqual(store.job_count("episode", "old"), 1)
        self.assertEqual(store.job_count("episode", "rev"), 1)

    def test_explicit_failed_retry_reaches_export_and_preserves_completed_shots(self):
        h = self.harness()
        with patch.object(h.p.media, "export", side_effect=AgentError("fixture encoder failure")):
            with self.assertRaisesRegex(AgentError, "fixture encoder failure"):
                h.run()
        job = h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='export'").fetchone()[0]
        before = len(h.generations)
        h.plan = h.d.plan.model_copy(deep=True)
        h.d = Director(h.p, decide_provider=h.decide, review_provider=h.review)
        with self.assertRaisesRegex(AgentError, "--retry-failed"):
            h.run()
        self.assertEqual(h.p.store.get(job)["attempts"], 1)
        self.assertEqual(h.run(retry_failed=True)["result_state"], "delivered")
        self.assertEqual(h.p.store.get(job)["attempts"], 2)
        self.assertEqual(len(h.generations), before)
        self.assertIn("export", h.d.report["stage_results"]["s2"])

    def test_known_retry_cannot_resend_unknown_casting_review(self):
        h = self.harness()
        calls = []

        def lose_response(context, frames, refs):
            calls.append(context["stage"])
            raise UnknownSubmission("fixture: response lost")

        h.d.review_provider = lose_response
        with self.assertRaises(UnknownSubmission):
            h.run()
        with self.assertRaises(UnknownSubmission):
            h.run(retry_failed=True)
        self.assertEqual(calls, ["identity"])

    def test_clip_repair_limit_preserves_inspectable_verdict_and_can_resume(self):
        import test_review_scope_recovery as recovery
        h, review, proposal = recovery.ClipRepairTests().fixture(self.root)
        self.addCleanup(h.close)
        h.d.production_settings.autonomy.max_episode_repairs = 0
        write_json(self.root / "config.json", h.d.production_settings.model_dump())
        self.assertEqual(h.run()["result_state"], "needs_review")
        issue, = h.d.report["remaining_problems"]
        self.assertEqual(issue["code"], "director_budget_exhausted")
        self.assertIn("limits", issue["evidence"])
        app = Workbench(self.root)
        item, = app.snapshot()["human_reviews"]
        self.assertTrue(item["can_decide"], item.get("disabled_reason"))
        self.assertEqual((item["stage"], item["issues"][0]["code"]), ("clip", "wrong_state"))
        self.assertNotIn("clip", h.d.report["stage_results"]["s1"])
        original = h.p.store.assessment(item["source_assessment"])
        self.assertEqual(original["evidence"]["verdict"]["decision"], "rework")
        app.command("human-review", {"review_id": item["review_id"], "decision": "pass"})
        h.plan = app._plan()
        h.p.settings.autonomy.max_episode_repairs = 0
        h.d = Director(h.p, decide_provider=proposal, review_provider=review)
        self.assertEqual(h.run()["result_state"], "delivered")
        self.assertEqual(h.d.report["human_resolutions"]["s1"]["clip"]["job_id"], item["job_id"])
        self.assertEqual(h.p.store.assessment(item["source_assessment"]), original)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 0)

    def test_duplicate_repair_preserves_last_candidate_not_the_rejected_original(self):
        h = self.harness()

        def missing(context, frames, refs):
            if context["stage"] == "image" and context["requirements"]["shot_id"] == "s1":
                return fake_visual(context, {**PASS, "decision": "rework", "summary": "fixture",
                    "issues": [{"code": "missing_subject", "expected": "one person", "evidence": "none"}]})
            return h.review(context, frames, refs)

        h.d.review_provider = missing
        self.assertEqual(h.run()["result_state"], "needs_review")
        issue, = h.d.report["remaining_problems"]
        self.assertEqual(issue["code"], "strategy_ineffective")
        item, = entries(h.root, h.p.store, h.d.production_settings, h.d.plan, h.d.report)
        self.assertTrue(item["can_decide"], item.get("disabled_reason"))
        self.assertEqual(h.p.store.get(item["job_id"])["kind"], "image_candidate")
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 1)
        self.assertEqual(sum(s == "s1" for s, _ in h.generations), 2)
        Path(item["frames"][0]["path"]).write_bytes(b"changed")
        with self.assertRaises(AgentError):
            decide(h.root, h.p.store, h.d.production_settings, h.d.plan, h.d.report, item["review_id"], "pass")

    def test_uploaded_tail_preview_uses_verified_library_file_and_rejects_changes(self):
        h = self.harness()
        shot = h.plan.shots[0]
        shot.video_mode = "first_last"
        shot.end_frame = add_asset(h.root, h.p.store, "ending", "end_frame")
        approve_semantics(h.plan)

        def review(context, frames, refs):
            if context["stage"] == "tail":
                return fake_visual(context, {**PASS, "decision": "uncertain", "identity_passed": None,
                    "issues": [{"code": "unclear", "expected": "face", "evidence": "fixture occlusion"}]})
            return h.review(context, frames, refs)

        h.d.review_provider = review
        self.assertEqual(h.dynamic()["result_state"], "needs_review")
        app = Workbench(h.root)
        item, = app.snapshot()["human_reviews"]
        self.assertTrue(item["can_decide"], item.get("disabled_reason"))
        self.assertEqual(item["stage"], "tail")
        self.assertTrue(item["media"].startswith("/media/"))
        asset = app.media[item["media"].split("/")[-1]]
        self.assertTrue(asset.is_relative_to((h.root / "library").resolve()))
        self.assertEqual(asset, Path(h.p.store.get(item["job_id"])["result"]["path"]).resolve())
        asset.write_bytes(b"changed")
        with self.assertRaises(AgentError):
            app.command("human-review", {"review_id": item["review_id"], "decision": "pass"})

    def test_tail_review_reconstructs_end_cast_and_rechecks_after_manual_adoption(self):
        h = self.harness()
        shot = h.plan.shots[0]
        shot.video_mode = "first_last"
        shot.end_frame_prompt = "The outside woman now holds the key."
        shot.continuity.start.visible_characters = ["inside"]
        shot.continuity.end.visible_characters = ["outside"]
        shot.continuity.changes.append(Change(field="visible_cast", target_id="cast",
            before="inside", after="outside", provenance={"basis": "creative", "note": "fixture handoff"}))
        approve_semantics(h.plan)
        self.assertEqual(issues_for(h.plan), [])
        calls = []

        def review(context, frames, refs):
            if context["stage"] == "tail":
                calls.append(context["requirements"]["characters"])
                return fake_visual(context, {**PASS, "decision": "uncertain", "identity_passed": None,
                    "issues": [{"code": "unclear", "expected": "visible face", "evidence": "fixture occlusion"}]})
            return h.review(context, frames, refs)

        h.d.review_provider = review
        self.assertEqual(h.dynamic()["result_state"], "needs_review")
        item, = entries(h.root, h.p.store, h.d.production_settings, h.d.plan, h.d.report)
        self.assertTrue(item["can_decide"], item.get("disabled_reason"))
        self.assertEqual(item["stage"], "tail")
        self.assertEqual({ref["target"] for ref in item["references"]}, {"outside", "outfit:outside/wet"})
        decide(h.root, h.p.store, h.d.production_settings, h.d.plan, h.d.report, item["review_id"], "pass")
        before = len(calls)
        h.d = Director(h.p, decide_provider=h.decide, review_provider=review)
        result = asyncio.run(h.d.run(h.plan, no_voice=True))
        self.assertEqual(result["result_state"], "delivered")
        self.assertEqual(len(calls), before)
        self.assertEqual(h.d.report["human_resolutions"]["s1"]["tail"]["job_id"], item["job_id"])
        self.assertIn("video", h.d.report["stage_results"]["s1"])
