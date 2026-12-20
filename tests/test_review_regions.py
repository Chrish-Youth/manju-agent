"""Bounded supplemental evidence on real, deterministically rendered files."""
import unittest
from pathlib import Path

from manju_agent.models import VideoSamplingSettings
from manju_agent.offline_guard import forbid_inference
from manju_agent.sampling import choose
from manju_agent.util import AgentError
from test_correctness import approve_semantics
from test_directed_repair import reject
from test_director import Harness, fake_visual
from test_pipeline import temporary_workspace


class ReviewRegionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())

    def test_each_problem_location_precedes_heuristics_and_neighbors(self):
        policy = VideoSamplingSettings(base_frames=4, max_frames=6)
        result = choose(6, 24, policy, offset=10, action="turn and cross",
                        issues=[{"at_seconds": .25}, {"at_seconds": 3.5}])
        self.assertEqual(len(result["points"]), 6)
        self.assertTrue({10, 10.25, 13.5}.issubset({p["at"] for p in result["points"]}))
        self.assertTrue(result["uncovered_requested_intervals"])
        with self.assertRaises(AgentError):
            choose(5, 24, policy, issues=[{"end_seconds": 2}])

    def dispute(self, *, multiple=False, wrong=False, tight=False, swapped=False):
        h = Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(h.close)
        if multiple:
            h.plan.shots[0].characters += h.plan.shots[1].characters
            approve_semantics(h.plan)
        if tight:
            h.d.production_settings.quality.video_sampling.max_frames = 8
        calls = []

        def review(ctx, frames, refs):
            if ctx["stage"] != "clip" or ctx["requirements"]["shot_id"] != "s1":
                return h.review(ctx, frames, refs)
            calls.append(ctx)
            if not ctx["supplement"]:
                verdict = reject(ctx, "identity_mismatch")
                at = ctx["frame_catalog"][4]["relative_at"]
                verdict["issues"][0].update(character_id="inside", at_seconds=at)
                for i, subject in enumerate(verdict["subjects"]):
                    subject["face_comparison"].update(frame_index=4,
                        face_bbox=[.05 + i*.5, .2, .35 + i*.5, .4])
                return verdict
            value = fake_visual(ctx)
            for subject in value["subjects"]:
                face = subject["face_comparison"]
                if swapped and subject["character_id"] == "inside":
                    face["face_bbox"] = [.6,.24,.8,.39]
                face["frame_index"] = 0 if wrong else next(
                    f["index"] for f in ctx["frame_catalog"]
                    if f["role"] == "result" and f["relative_at"] == calls[0]["frame_catalog"][4]["relative_at"])
            return value

        h.d.review_provider = review
        result = h.run()
        return h, calls, result["result_state"]

    def test_old_position_and_each_character_survive_dense_resampling(self):
        h, calls, state = self.dispute(multiple=True)
        self.assertEqual(state, "delivered", h.d.report["remaining_problems"])
        self.assertEqual(len(calls), 2)
        first, second = calls
        at = first["frame_catalog"][4]["relative_at"]
        old = {f["at"] for f in first["frame_catalog"]}
        new = {f["at"] for f in second["frame_catalog"] if f["role"] == "result"}
        self.assertLess(old, new)
        checked = h.p.store.assessment(h.d.report["stage_results"]["s1"]["clip"]["assessment"])
        frames = checked["evidence"]["frames"]
        self.assertLessEqual(len(frames), h.settings.quality.video_sampling.max_frames)
        crops = [f for f in frames if f["role"] == "detail_crop"]
        self.assertEqual([f.get("character_id") for f in crops], ["inside", "outside"])
        for f in crops:
            source = frames[f["source_index"]]
            self.assertNotEqual(source["index"], 4)
            self.assertEqual(source["relative_at"], at)
            self.assertEqual(f["transform"]["original_index"], 4)
            self.assertEqual(f["transform"]["source_sha256"], source["sha256"])
        self.assertLess(crops[0]["transform"]["crop_pixels"][2], crops[1]["transform"]["crop_pixels"][0])
        self.assertEqual(h.run(retry_failed=True)["result_state"], "delivered")
        self.assertEqual(len(calls), 2)

    def test_other_frame_cannot_settle_disputed_face(self):
        h, calls, state = self.dispute(wrong=True)
        self.assertEqual(state, "needs_review")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("clip", h.d.report["stage_results"]["s1"])
        self.assertEqual(h.run(retry_failed=True)["result_state"], "needs_review")
        self.assertEqual(len(calls), 2)

    def test_right_frame_but_other_person_is_still_an_open_dispute(self):
        from manju_agent.workbench import Workbench
        h, calls, state = self.dispute(multiple=True, swapped=True)
        self.assertEqual(state, "needs_review")
        self.assertEqual(len(calls), 2)
        item, = Workbench(h.root).snapshot()["human_reviews"]
        self.assertTrue(item["can_decide"],item.get("disabled_reason"))
        self.assertEqual(item["stage"],"clip")
        self.assertNotIn("clip", h.d.report["stage_results"]["s1"])

    def test_no_extra_capacity_never_replaces_an_original_frame(self):
        h, calls, state = self.dispute(tight=True)
        self.assertEqual(state, "needs_review")
        self.assertEqual(len(calls), 1)
        self.assertEqual(h.d.report["remaining_problems"][0]["code"], "review_conflict")
