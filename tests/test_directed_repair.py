"""Offline, output-bound checks for targeted visual repairs and resumed production."""
import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from manju_agent.acceptance import current
from manju_agent.director import Director
from manju_agent.human_review import approved
from manju_agent.offline_guard import forbid_inference
from manju_agent.util import AgentError, UnknownSubmission, read_json, write_json
from manju_agent.workbench import Workbench
from test_director import Harness, PASS, fake_visual, propose
from test_pipeline import temporary_workspace


def reject(ctx, *codes):
    issues = [{"code": code, "expected": "original requirements", "evidence": "synthetic review"}
              for code in codes]
    return fake_visual(ctx, {**PASS, "decision": "rework", "issues": issues,
                             "identity_passed": "identity_mismatch" not in codes,
                             "state_passed": "wrong_state" not in codes})


def eligible(obs):
    """Choose the first registered repair. Never invent a recipe outside the contract."""
    for action, options in obs["allowed_recipes"].items():
        if action.startswith("repair_") and options:
            return {**propose(obs), "action": action, "recipe": options[0]}
    return propose({**obs, "allowed_actions": [a for a in obs["allowed_actions"] if not a.startswith("repair_")]})


class DirectedRepairTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        self.root = Path(self.enterContext(temporary_workspace()))
        h = self.h = Harness(self.root)
        self.addCleanup(h.close)
        self.proposals = []

        def decide(obs):
            self.proposals.append(obs)
            return eligible(obs)

        self.decide = h.d.decide_provider = decide

    def jobs(self, kind, shot_id="s1"):
        store = self.h.p.store
        return [store.get(row[0]) for row in store.db.execute(
            "SELECT job_id FROM jobs WHERE kind=? AND logical_id=? ORDER BY rowid", (kind, shot_id))]

    def restart(self):
        h = self.h
        h.d = Director(h.p, decide_provider=self.decide, review_provider=h.d.review_provider)
        return asyncio.run(h.d.run(h.plan, no_voice=True, retry_failed=True))

    def dynamic(self):
        # Simulate distinct provider outputs, so a new clip and final segment
        # cannot borrow the old file's review by content hash.
        h = self.h
        alternate = self.root / "replacement.mp4"
        h.p.media.run(["-f", "lavfi", "-i", "color=c=green:s=180x320:r=24:d=6",
                       "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(alternate)])

        def transport(request, forward):
            if request.url.path == "/view" and self.jobs("video_candidate"):
                return httpx.Response(200, content=alternate.read_bytes())
            return forward(request)

        return h.dynamic(transport_hook=transport)

    def test_failed_recipe_excluded_before_second_decision_with_independent_review(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["stage"] == "image" and ctx["requirements"]["shot_id"] == "s1":
                if len(self.jobs("image_candidate")) < 2:
                    return reject(ctx, "missing_subject", "wrong_state")
            return h.review(ctx, frames, refs)

        h.d.review_provider = review
        result = h.run()
        decisions = [o for o in self.proposals if o.get("verdict", {}).get("decision") == "rework"]
        self.assertEqual(decisions[1]["failed_recipes"], ["restore_subject"])
        self.assertEqual(decisions[1]["allowed_recipes"]["repair_image"], ["restore_state"])
        self.assertEqual(result["result_state"], "delivered")
        first, second = self.jobs("image_candidate")
        self.assertNotEqual(first["payload"]["prompt"], second["payload"]["prompt"])
        self.assertEqual(first["payload"]["references"], second["payload"]["references"])
        self.assertEqual(len(self.jobs("image", "s2")), 1)
        self.assertEqual(h.d.report["stage_results"]["s1"]["image"]["job_id"], second["job_id"])
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 2)
        self.assertEqual(h.d.report["repair_summary"]["passed_recheck"], 1)
        self.assertEqual(h.d.report["repair_summary"]["attempts"], 2)
        self.assertEqual(h.d.report["repair_summary"]["outcomes"], {"rework": 1, "verified": 1})
        self.assertEqual(decisions[1]["last_repair"]["remaining"], ["missing_subject","wrong_state"])
        before = len(h.generations), len(h.reviews), len(self.proposals)
        h.d = Director(h.p, decide_provider=self.decide, review_provider=review)
        self.assertEqual(h.run()["result_state"], "delivered")
        self.assertEqual((len(h.generations), len(h.reviews), len(self.proposals)), before)

    def test_new_problem_in_static_clip_replacement_gets_a_different_repair(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["requirements"]["shot_id"] == "s1":
                count = len(self.jobs("image_candidate"))
                if ctx["stage"] == "clip" and count == 0:
                    return reject(ctx, "wrong_state")
                if ctx["stage"] == "image" and count == 1:
                    return reject(ctx, "missing_subject")
            return h.review(ctx, frames, refs)

        h.d.review_provider = review
        self.assertEqual(h.run()["result_state"], "delivered")
        self.assertEqual(len(self.jobs("image_candidate")), 2)
        self.assertEqual(len(self.jobs("image_candidate", "s2")), 0)
        self.assertEqual(len(self.jobs("clip")), 2)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 2)
        self.assertIn("export", h.d.report["stage_results"]["s1"])
        self.assertEqual(h.d.report["repair_summary"]["outcomes"], {"candidate_rejected":1,"verified":1})

    def test_well_formed_distortion_report_has_scoped_image_repair(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["stage"] == "image" and ctx["requirements"]["shot_id"] == "s1" and not self.jobs("image_candidate"):
                return reject(ctx, "distortion")
            return h.review(ctx, frames, refs)

        h.d.review_provider = review
        self.assertEqual(h.run()["result_state"], "delivered")
        self.assertEqual(len(self.jobs("image_candidate")), 1)
        self.assertEqual(len(self.jobs("image_candidate", "s2")), 0)
        self.assertTrue(current(h.p.store, h.p.store.assessment(h.d.report["stage_results"]["s1"]["image"]["assessment"])))

    def assert_video_repair(self, stage, code):
        h = self.h
        checks = []
        def review(ctx, frames, refs):
            if ctx["requirements"]["shot_id"] == "s1":
                checks.append(ctx["stage"])
                if ctx["stage"] == stage and not self.jobs("video_candidate"):
                    return reject(ctx, code)
            return h.review(ctx, frames, refs)

        h.d.review_provider = review
        result = self.dynamic()
        self.assertEqual(result["result_state"], "delivered",
                         [p["code"] for p in h.d.report["remaining_problems"]])
        self.assertEqual(sum(s == "s1" for s, _ in h.generations), 1)
        self.assertEqual(len(self.jobs("video_candidate", "s2")), 0)
        original, = self.jobs("video")
        candidate, = self.jobs("video_candidate")
        for key in ("keyframe_job", "first_frame_sha256", "last_frame_sha256", "seed",
                    "duration", "references", "native_audio", "workflow_hash"):
            self.assertEqual(original["payload"][key], candidate["payload"][key])
        self.assertNotEqual(original["payload"]["prompt"], candidate["payload"]["prompt"])
        self.assertEqual(checks.count(stage), 2)
        self.assertEqual(checks.count("video"), 2)
        self.assertEqual(checks.count("image"), 1)
        self.assertEqual(checks[-1], "export")
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 1)
        attempt, = h.d.report["repair_attempts"].values()
        self.assertEqual(attempt["origin_stage"], stage)
        self.assertEqual(attempt["no_longer_reported"], [code])
        self.assertEqual(attempt["outcome"], "verified")
        self.assertEqual(h.d.report["stage_results"]["s1"]["video"]["job_id"], candidate["job_id"])
        for reviewed in ("video", "clip", "export"):
            accepted = h.p.store.assessment(h.d.report["stage_results"]["s1"][reviewed]["assessment"])
            self.assertEqual(accepted["status"], "accepted_agent")
            self.assertEqual(accepted["evidence"]["verdict"]["decision"], "pass")
            self.assertTrue(current(h.p.store, accepted))
        before = len(h.posts), len(h.generations), len(self.proposals), len(checks)
        self.assertEqual(self.restart()["result_state"], "delivered")
        self.assertEqual((len(h.posts), len(h.generations), len(self.proposals), len(checks)), before)

    def test_wrong_outfit_in_video_has_a_specific_repair(self):
        self.assert_video_repair("video", "wrong_state")

    def test_motion_drift_in_dynamic_clip_repairs_only_the_video(self):
        self.assert_video_repair("clip", "motion_drift")

    def test_dynamic_export_segment_repairs_video_and_rechecks_new_export(self):
        self.assert_video_repair("export", "wrong_scene_prop")

    def test_manual_video_rejection_does_not_reroll_an_accepted_image(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["stage"] == "video" and ctx["requirements"]["shot_id"] == "s1" and len(self.jobs("video")) == 1:
                return reject(ctx, "other")
            return h.review(ctx, frames, refs)

        h.d.review_provider = review
        self.assertEqual(self.dynamic()["result_state"], "needs_review")
        original = h.d.report["stage_results"]["s1"]["image"]
        app = Workbench(h.root)
        item, = app.snapshot()["human_reviews"]
        before = app._plan().shots[0]
        app.command("human-review", {"review_id": item["review_id"], "decision": "reject"})
        h.plan = app._plan()
        shot = h.plan.shots[0]
        self.assertEqual((shot.seed, shot.generation), (before.seed, before.generation))
        self.assertEqual(shot.video_generation, before.video_generation + 1)
        item, = Workbench(h.root).snapshot()["human_reviews"]
        self.assertFalse(item["can_decide"])
        self.assertEqual(Workbench(h.root).snapshot()["director"]["manual_decisions"], {"reject":1})
        self.assertEqual(self.restart()["result_state"], "delivered")
        self.assertEqual(h.d.report["stage_results"]["s1"]["image"], original)
        self.assertEqual(sum(s == "s1" for s, _ in h.generations), 1)
        self.assertEqual(len(self.jobs("video")), 2)
        self.assertEqual(len(self.jobs("video", "s2")), 1)

    def test_video_rejection_keeps_the_exact_user_approved_keyframe(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["requirements"]["shot_id"] == "s1":
                if ctx["stage"]=="image" or (ctx["stage"]=="video" and len(self.jobs("video")) == 1):
                    return reject(ctx,"other")
            return h.review(ctx,frames,refs)
        h.d.review_provider = review
        self.assertEqual(self.dynamic()["result_state"],"needs_review")
        app = Workbench(h.root)
        image, = app.snapshot()["human_reviews"]
        self.assertEqual(image["stage"],"image")
        app.command("human-review", {"review_id":image["review_id"],"decision":"pass"})
        h.plan=app._plan()
        self.assertEqual(self.restart()["result_state"],"needs_review")
        prior=h.d.report["human_resolutions"]["s1"]["image"]
        video,=app.snapshot()["human_reviews"]
        self.assertEqual(video["stage"],"video")
        app.command("human-review", {"review_id":video["review_id"], "decision":"reject"})
        h.plan=app._plan()
        self.assertEqual(self.restart()["result_state"],"delivered")
        self.assertEqual(h.d.report["human_resolutions"]["s1"]["image"],prior)
        self.assertEqual(sum(s=="s1" for s,_ in h.generations),1)
        self.assertEqual(len(self.jobs("video")),2)
        shot=h.d.plan.shots[0]
        def approval():
            return approved(h.d,h.p,h.d.plan,shot,prior["job_id"],"image")
        self.assertEqual(approval()["token"],prior["assessment"])
        shot.action+=" changed"
        self.assertIsNone(approval())
        shot.action=shot.action.removesuffix(" changed")
        shot.generation+=1
        self.assertIsNone(approval())
        shot.generation-=1
        self.assertEqual(approval()["token"],prior["assessment"])
        record=h.p.store.assessment(prior["assessment"])
        reference=next(f for f in record["evidence"]["human_review"]["files"] if "library" in Path(f["path"]).parts)
        Path(reference["path"]).write_bytes(b"changed")
        self.assertFalse(current(h.p.store,record))

    def test_repair_job_shortfall_stops_before_any_partial_candidate(self):
        h = self.h
        h.fail_image = True
        h.p.settings.limits.max_jobs = h.d.production_settings.limits.max_jobs = 12
        self.assertEqual(h.run()["result_state"], "needs_review")
        self.assertFalse(self.jobs("image_candidate"))
        self.assertFalse(self.jobs("prompt_semantic_review"))
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 0)
        issue = next(p for p in h.d.report["remaining_problems"] if "s1" in p["objects"])
        self.assertEqual(issue["code"], "director_job_budget")
        self.assertIn("assessment", issue["evidence"])
        self.assertEqual(issue["evidence"]["shortfall"], 3)
        self.assertFalse(h.p.store.db.execute(
            "SELECT 1 FROM repair_strategies WHERE shot='s1'").fetchone())

    def test_second_identity_repair_uses_only_actual_portrait_and_observed_features(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["stage"] == "image" and ctx["requirements"]["shot_id"] == "s1" and len(self.jobs("image_candidate")) < 2:
                return reject(ctx, "identity_mismatch")
            return h.review(ctx, frames, refs)

        h.d.review_provider = review
        self.assertEqual(h.run()["result_state"], "delivered")
        first, second = self.jobs("image_candidate")
        self.assertEqual(first["payload"]["references"], second["payload"]["references"])
        self.assertEqual(first["payload"]["seed"], second["payload"]["seed"])
        obs = next(o for o in self.proposals if o.get("candidate_id")==first["job_id"])
        self.assertEqual(obs["allowed_recipes"]["repair_image"], ["match_reference"])
        portrait, = second["payload"]["reference_input_map"]
        self.assertEqual(portrait["purpose"],"outfit")
        self.assertEqual(portrait["identity_targets"],["inside"])
        original=h.d.plan.characters[0].outfits[0].reference_lock
        self.assertEqual(portrait["sha256"],original.sha256)
        self.assertIn("both the face and the exact outfit",second["payload"]["compiled_prompt"])
        self.assertIn(portrait["label"],second["payload"]["prompt"])
        self.assertIn("eyes, nose",second["payload"]["prompt"])
        self.assertNotIn("synthetic",second["payload"]["prompt"])
        self.assertEqual(h.d.report["repair_summary"]["outcomes"], {"rework":1,"verified":1})

    def test_new_identity_error_cannot_be_scored_away_by_improvement(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["stage"] == "image" and ctx["requirements"]["shot_id"] == "s1":
                return reject(ctx, "identity_mismatch" if self.jobs("image_candidate") else "wrong_scene_prop")
            return h.review(ctx, frames, refs)

        h.d.production_settings.autonomy.max_episode_repairs = 1
        h.d.review_provider = review
        self.assertEqual(h.run()["result_state"], "needs_review")
        entry, = h.d.report["repair_attempts"].values()
        self.assertEqual(entry["newly_reported"], ["identity_mismatch"])
        self.assertEqual(entry["no_longer_reported"], ["wrong_scene_prop"])
        self.assertEqual(h.d.report["repair_summary"]["passed_recheck"], 0)
        self.assertNotIn("image", h.d.report.get("stage_results",{}).get("s1",{}))
        self.assertFalse(self.jobs("clip"))

    def pause_before_video_repair(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["stage"] == "clip" and ctx["requirements"]["shot_id"] == "s1" and not self.jobs("video_candidate"):
                return reject(ctx, "motion_drift")
            return h.review(ctx, frames, refs)
        h.d.review_provider = review
        original = h.d.video_stage
        async def pause(p,plan,shot,jid,handler):
            if shot.shot_id == "s1" and h.d.report.get("video_repairs",{}).get("s1"):
                raise AgentError("pause after the durable proposal", code="director_stopped")
            return await original(p,plan,shot,jid,handler)

        with patch.object(h.d, "video_stage", pause), self.assertRaises(AgentError) as stopped:
            self.dynamic()
        self.assertEqual(stopped.exception.problem["code"],"director_stopped")
        self.assertEqual(h.d.report["video_repairs"]["s1"]["state"],"pending")
        self.assertFalse(self.jobs("video_candidate"))

    def test_interrupted_dynamic_clip_repair_resumes_once(self):
        h = self.h
        self.pause_before_video_repair()
        self.assertEqual(self.restart()["result_state"],"delivered")
        self.assertEqual(len(self.jobs("video_candidate")),1)
        self.assertEqual(sum(o.get("origin_stage")=="clip" for o in self.proposals),1)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],1)
        self.assertEqual(sum(s=="s1" for s,_ in h.generations),1)

    def test_interruption_between_review_and_image_selection_preserves_older_evidence(self):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["stage"]=="clip" and ctx["requirements"]["shot_id"]=="s1" and not self.jobs("image_candidate"):
                return reject(ctx,"wrong_state")
            return h.review(ctx,frames,refs)
        h.d.review_provider = review
        save = h.d.save_image_adoption
        def pause(p,plan,shot,source,selected,accepted):
            if shot.shot_id=="s1" and selected!=source:
                raise AgentError("interrupted adoption",code="director_stopped")
            return save(p,plan,shot,source,selected,accepted)
        with patch.object(h.d,"save_image_adoption",pause), self.assertRaises(AgentError):
            h.run()
        self.assertEqual(h.d.report["final_repairs"]["s1"]["state"],"pending")
        h.d=Director(h.p,decide_provider=self.decide,review_provider=review)
        self.assertEqual(h.run(retry_failed=True)["result_state"],"delivered")
        self.assertEqual(len(self.jobs("image_candidate")),1)
        self.assertEqual(h.d.report["repair_summary"]["passed_recheck"],1)

    def test_tampered_pending_video_proposal_never_dispatches(self):
        h = self.h
        self.pause_before_video_repair()
        path = h.d.directory / "state.json"
        state = read_json(path)
        state["video_repairs"]["s1"]["proposal"]["recipe"]="restore_identity"
        write_json(path,state)
        self.assertEqual(self.restart()["result_state"],"needs_review")
        self.assertIn("director_final_repair_stale",[p["code"] for p in h.d.report["remaining_problems"]])
        self.assertFalse(self.jobs("video_candidate"))

    def test_unknown_repair_decision_not_resent_when_opening_frozen_plan(self):
        h = self.h
        calls = []
        def lose_repair(obs):
            if "repair_image" in obs["allowed_actions"]:
                calls.append(obs["candidate_id"])
                raise UnknownSubmission("lost repair decision")
            return eligible(obs)

        h.fail_image = True
        h.d.decide_provider = lose_repair
        self.assertEqual(h.run()["result_state"],"needs_review")
        h.plan = Workbench(h.root)._plan()
        h.d = Director(h.p,decide_provider=lose_repair,review_provider=h.review)
        self.assertEqual(h.run(retry_failed=True)["result_state"],"needs_review")
        self.assertEqual(len(calls),1)
        self.assertFalse(self.jobs("image_candidate"))
        self.assertEqual(h.d.report["remaining_problems"][0]["category"],"submission_unknown")

    def test_completed_video_repair_is_not_an_unknown_submission_at_clip_review(self):
        h=self.h
        def review(ctx,frames,refs):
            if ctx["requirements"]["shot_id"]=="s1":
                count=len(self.jobs("video_candidate"))
                if (ctx["stage"]=="video" and count==0) or (ctx["stage"]=="clip" and count==1):
                    return reject(ctx,"wrong_state")
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        self.assertEqual(self.dynamic()["result_state"],"needs_review")
        problem,=h.d.report["remaining_problems"]
        self.assertEqual(problem["code"],"strategy_ineffective")
        self.assertNotEqual(problem["category"],"submission_unknown")
        item,=Workbench(h.root).snapshot()["human_reviews"]
        self.assertTrue(item["can_decide"])
        self.assertEqual((item["stage"],item["redo_stage"]),("clip","video"))
        self.assertEqual(len(self.jobs("video_candidate")),1)
        self.assertEqual(h.d.report["repair_summary"]["outcomes"],{"reappeared":1})
        before=len(h.posts),len(self.proposals)
        self.assertEqual(self.restart()["result_state"],"needs_review")
        self.assertEqual((len(h.posts),len(self.proposals)),before)

    def test_repeated_state_problem_at_clip_uses_the_prior_drawings_actual_outfit_slot(self):
        h=self.h
        def review(ctx,frames,refs):
            if ctx["requirements"]["shot_id"]=="s1":
                count=len(self.jobs("image_candidate"))
                if (ctx["stage"]=="image" and count==0) or (ctx["stage"]=="clip" and count==1):
                    return reject(ctx,"wrong_state")
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        self.assertEqual(h.run()["result_state"],"delivered")
        first,second=self.jobs("image_candidate")
        obs=next(o for o in self.proposals if o.get("origin_stage")=="clip")
        self.assertEqual(obs["failed_recipes"],["restore_state"])
        self.assertEqual(obs["allowed_recipes"]["repair_image"],["match_reference"])
        self.assertEqual(first["payload"]["references"],second["payload"]["references"])
        self.assertEqual(h.d.report["repair_summary"]["outcomes"],{"reappeared":1,"verified":1})
        self.assertEqual(h.d.report["repair_summary"]["passed_recheck"],1)
        self.assertIn("garment region",second["payload"]["prompt"])
        self.assertEqual(len(self.jobs("image_candidate","s2")),0)
        self.assertIn("export",h.d.report["stage_results"]["s1"])
