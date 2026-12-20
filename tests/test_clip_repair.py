"""Real center crop, simulated provider and independently injected verdicts."""
import asyncio
import unittest
from pathlib import Path

import httpx

from manju_agent.offline_guard import forbid_inference
from test_directed_repair import eligible, reject
from test_director import Harness, Director, fake_visual, PASS
from test_pipeline import temporary_workspace


class ClipRepairTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        self.h = h = Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(h.close)
        h.d.decide_provider = eligible
        self.wide = h.root / "wide.mp4"
        h.p.media.run(["-f", "lavfi", "-i", "testsrc2=s=320x320:r=24:d=6", "-c:v", "libx264",
                       "-pix_fmt", "yuv420p", "-y", str(self.wide)])
        self.checked = []

    def jobs(self, kind):
        store = self.h.p.store
        return [store.get(r[0]) for r in store.db.execute(
            "SELECT job_id FROM jobs WHERE kind=? AND logical_id='s1' ORDER BY rowid", (kind,))]

    def transport(self, request, forward):
        if request.url.path == "/view":
            return httpx.Response(200, content=self.wide.read_bytes())
        return forward(request)

    def dynamic(self, *, uncertain=False, missing_again=False, stage="clip"):
        h = self.h
        def review(ctx, frames, refs):
            if ctx["requirements"]["shot_id"] == "s1":
                self.checked.append((ctx["stage"], ctx["supplement"]))
                if ctx["stage"] == stage and (len(self.jobs("clip")) == 1 or missing_again):
                    value = reject(ctx,"missing_subject")
                    value["issues"][0].update(character_id="inside", at_seconds=.25)
                    return value
                if ctx["stage"] == "video":
                    if ctx["supplement"] and uncertain:
                        return fake_visual(ctx,{**PASS,"decision":"uncertain","identity_passed":None,
                            "issues":[{"code":"unclear","expected":"face","evidence":"occlusion"}]})
                    value = fake_visual(ctx)
                    subject = value["subjects"][0]
                    subject["bbox"] = [.01,.1,.19,.8]
                    subject["face_comparison"]["face_bbox"] = [.03,.2,.13,.4]
                    return value
            return h.review(ctx, frames, refs)
        h.d.review_provider = review
        return h.dynamic(transport_hook=self.transport)["result_state"]

    def test_actual_crop_reframes_only_the_clip_and_is_reviewed_again(self):
        h = self.h
        self.assertEqual(self.dynamic(), "delivered", h.d.report["remaining_problems"])
        self.assertEqual(len(self.jobs("video")),1)
        self.assertFalse(self.jobs("video_candidate"))
        old, new = self.jobs("clip")
        self.assertEqual(old["payload"]["source_job"],new["payload"]["source_job"])
        self.assertNotEqual(old["result"]["files"][0]["sha256"],new["result"]["files"][0]["sha256"])
        self.assertEqual(old["result"]["duration"],new["result"]["duration"])
        self.assertEqual(self.checked.count(("video",1)),1)
        self.assertEqual(self.checked.count(("clip",0)),2)
        self.assertEqual(self.checked.count(("export",0)),1)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],1)
        before = list(self.checked)
        h.d = Director(h.p, decide_provider=eligible, review_provider=h.d.review_provider)
        self.assertEqual(asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))["result_state"],"delivered")
        self.assertEqual(self.checked,before)

    def test_insufficient_source_evidence_never_justifies_video_regeneration(self):
        self.assertEqual(self.dynamic(uncertain=True), "needs_review")
        self.assertEqual(self.checked.count(("video",1)),1)
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(len(self.jobs("clip")),1)

    def test_same_crop_failure_is_not_retried_or_promoted(self):
        self.assertEqual(self.dynamic(missing_again=True), "needs_review")
        self.assertEqual(self.checked.count(("video",1)),1)
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(len(self.jobs("clip")),2)

    def test_no_extra_review_or_repair_budget_stops_before_unverified_dispatch(self):
        self.h.d.production_settings.autonomy.max_evidence_reviews = 0
        self.assertEqual(self.dynamic(), "needs_review")
        self.assertNotIn(("video",1), self.checked)
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(len(self.jobs("clip")),1)

    def test_only_the_upscale_is_redone_when_the_original_is_clear(self):
        h = self.h
        h.d.production_settings.upscale.enabled = True
        evidence = []
        def review(ctx, frames, refs):
            if ctx["requirements"]["shot_id"] == "s1":
                if ctx["supplement"]:
                    evidence.append(ctx["stage"])
                if (ctx["stage"]=="clip" or (ctx["stage"]=="upscale" and ctx["supplement"])) and len(self.jobs("upscale"))==1:
                    value = reject(ctx,"distortion")
                    value["issues"][0].update(at_seconds=.25)
                    return value
            return h.review(ctx,frames,refs)
        h.d.review_provider = review
        self.assertEqual(h.dynamic()["result_state"],"delivered",h.d.report["remaining_problems"])
        self.assertEqual(evidence, ["upscale","video"])
        self.assertEqual(len(self.jobs("video")),1)
        self.assertFalse(self.jobs("video_candidate"))
        first, second = self.jobs("upscale")
        self.assertEqual(first["payload"]["source_job"],second["payload"]["source_job"])
        self.assertNotEqual(first["payload"]["seed"],second["payload"]["seed"])
        self.assertEqual(len(self.jobs("clip")),2)
        self.assertEqual(h.d.report["repair_summary"]["passed_recheck"],1)
        h.d=Director(h.p,decide_provider=eligible,review_provider=review)
        self.assertEqual(asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))["result_state"],"delivered")
        self.assertEqual(len(self.jobs("upscale")),2)
        self.assertEqual(evidence, ["upscale","video"])

    def test_export_crop_uses_actual_clip_source_not_the_whole_film(self):
        self.assertEqual(self.dynamic(stage="export"), "delivered")
        self.assertEqual(self.checked.count(("video",1)),1)
        self.assertEqual(len(self.jobs("clip")),2)
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(self.checked.count(("export",0)),2)

    def test_zero_local_repair_budget_does_not_shift_crop_or_claim_gpu(self):
        self.h.d.production_settings.autonomy.max_episode_repairs = 0
        self.assertEqual(self.dynamic(), "needs_review")
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(len(self.jobs("clip")),1)
        self.assertEqual(self.h.d.budget.snapshot()["reserved"]["repair"],0)
        self.assertEqual(self.h.p.store.db.execute(
            "SELECT COUNT(*) FROM repair_strategies WHERE json_extract(detail,'$.stage')='clip'").fetchone()[0],0)

    def test_manual_crop_choice_uses_the_bound_uncropped_source_and_rechecks_it(self):
        from manju_agent.workbench import Workbench
        from manju_agent.util import AgentError
        h = self.h
        self.assertEqual(self.dynamic(uncertain=True), "needs_review")
        app = Workbench(h.root)
        item, = app.snapshot()["human_reviews"]
        self.assertTrue(item["can_decide"])
        self.assertTrue(item["crop_media"].startswith("/media/"))
        data = {"review_id":item["review_id"], "decision":"reject"}
        with self.assertRaises(AgentError):
            app.command("human-review", {**data, "reason":{"code":"crop","region":[0,0,1,1]}})
        app.command("human-review", {**data, "reason":{"code":"crop","region":[.02,.15,.3,.8],"at_seconds":.25,"object_id":"inside"}})
        queued, = Workbench(h.root).snapshot()["human_reviews"]
        self.assertEqual((queued["status"], queued["redo_stage"]), ("rejected", "clip"))
        h.plan = app._plan()
        self.assertEqual(h.plan.shots[0].video_generation,0)
        h.d = Director(h.p, decide_provider=eligible, review_provider=h.review)
        self.assertEqual(asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))["result_state"],"delivered")
        self.assertEqual(len(self.jobs("video")),1)
        self.assertFalse(self.jobs("video_candidate"))
        old,new = self.jobs("clip")
        self.assertEqual(old["payload"]["source_job"], new["payload"]["source_job"])
        self.assertLess(new["payload"]["crop_position"][0],.5)
        for stage in ("clip","export"):
            token = h.d.report["stage_results"]["s1"][stage]["assessment"]
            coverage = h.p.store.assessment(token)["evidence"]["coverage"]
            self.assertIn(.25, [p["relative_at"] for p in coverage["points"]])

    def test_source_diagnosis_obeys_the_stricter_video_sampling_limit(self):
        h = self.h
        h.d.production_settings.autonomy.max_evidence_reviews = 2
        h.d.production_settings.quality.video_sampling.max_extra_reviews = 1
        counts = []
        def review(ctx,frames,refs):
            if ctx["requirements"]["shot_id"]=="s1":
                if ctx["stage"]=="video":
                    counts.append(ctx["supplement"])
                    if not ctx["supplement"]:
                        return fake_visual(ctx,{**PASS,"decision":"uncertain","identity_passed":None,
                            "issues":[{"code":"unclear","expected":"face","evidence":"occlusion"}]})
                if ctx["stage"]=="clip":
                    return reject(ctx,"missing_subject")
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        self.assertEqual(h.dynamic(transport_hook=self.transport)["result_state"],"needs_review")
        self.assertEqual(counts,[0,1])
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(len(self.jobs("clip")),1)
