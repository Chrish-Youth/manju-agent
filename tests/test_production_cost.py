"""Isolated estimates and normalized mock receipts, without providers or media."""
import json
import tempfile
import unittest
from pathlib import Path

from manju_agent.models import AssetRef, Plan, ReferenceLock
from manju_agent.production_cost import estimate, production_cost, record_submission, start_round
from manju_agent.store import Store
from manju_agent.util import AgentError


RATES = {"image_yuan_per_output": 0.17, "video_yuan_per_second": 0.43}


class EstimateTests(unittest.TestCase):
    def setUp(self):
        self.plan = Plan.model_validate({
            "project_id": "island", "title": "渡口", "production_strategy": "autonomous",
            "characters": [{"character_id": "traveller", "name": "行人", "appearance": "短发",
                            "outfits": [{"outfit_id": "coat", "description": "风衣"}]}],
            "scenes": [{"scene_id": "pier", "description": "渡口"}], "dialogue": [],
            "shots": [{"shot_id": "a", "scene_id": "pier", "positive_prompt": "清晨",
                       "workflow_kind": "image_to_video", "estimated_duration_seconds": 2.1},
                      {"shot_id": "b", "scene_id": "pier", "positive_prompt": "傍晚",
                       "workflow_kind": "image_to_video", "estimated_duration_seconds": 3.1,
                       "video_mode": "first_last", "end_frame_prompt": "船驶向远方"},
                      {"shot_id": "c", "scene_id": "pier", "positive_prompt": "夜色"}]})

    def test_before_planning_only_video_can_be_quoted(self):
        result = estimate(None, 13, False, **RATES)
        self.assertFalse(result["planned"])
        self.assertIsNone(result["images"])
        self.assertIsNone(result["image_cost"])
        self.assertEqual(result["total"], 5.59)
        self.assertEqual(estimate(None, 13, True, **RATES)["seconds"], 0)
        self.assertIsNone(estimate(None, 13, True, **RATES)["total"])
        with self.assertRaises(AgentError):
            estimate(None, -1, False, **RATES)

    def test_excludes_static_motion_and_rounds_each_request_separately(self):
        original = self.plan.model_dump()
        result = estimate(self.plan, 13, False, **RATES)
        self.assertTrue(result["planned"])
        self.assertEqual((result["images"], result["seconds"], result["total"]), (5, 7, 3.86))
        self.assertEqual(self.plan.model_dump(), original)
        result = estimate(self.plan, 13, False, **RATES, request_seconds={"b": 6})
        self.assertEqual(result["seconds"], 9)
        with self.assertRaises(AgentError):
            estimate(self.plan, 13, False, **RATES, request_seconds={"b": 1.5})
        self.assertEqual(estimate(self.plan, 13, True, **RATES)["total"], 0.68)

    def test_video_quotes_use_only_preflighted_dynamic_shots_and_catalog_prices(self):
        requests = {"b": 6, "c": 5}  # No known request for a; c is a still.
        quote = estimate(self.plan, 13, False, **RATES, request_seconds=requests)
        self.assertEqual(quote["video_requests"], {"b": {"seconds": 6, "video_cost": 2.58}})
        self.assertEqual(estimate(self.plan, 13, True, **RATES, request_seconds=requests)["video_requests"], {})
        for rate, expected in ((None, None), (.1725, 1.04)):
            quote = estimate(self.plan, 13, False, image_yuan_per_output=.17, video_yuan_per_second=rate,
                             request_seconds=requests)
            self.assertEqual(quote["video_requests"]["b"]["video_cost"], expected)

    def test_locked_portrait_outfit_and_supplied_tail_do_not_require_new_images(self):
        from manju_agent.character_lock import enable
        plan = enable(self.plan)
        lock = ReferenceLock(reference=AssetRef(asset_id="person", version=1, purpose="character"),
                             sha256="a" * 64, confirmed_at=1)
        plan.visual_identities[0].reference_lock = lock
        plan.characters[0].outfits[0].reference_lock = lock
        plan.shots[1].end_frame = AssetRef(asset_id="last", version=1, purpose="end_frame")
        self.assertEqual(estimate(plan, 13, False, **RATES)["images"], 3)

    def test_missing_prices_do_not_imply_free_generation(self):
        for invalid in (None, 0, -1, True, float("nan")):
            result = estimate(self.plan, 13, False, image_yuan_per_output=invalid, video_yuan_per_second=0.43)
            self.assertIsNone(result["image_cost"])
            self.assertEqual(result["video_cost"], 3.01)
            self.assertIsNone(result["total"])


class ProductionCostTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.project = "island"
        self.run_id = start_round(self.store, self.project, **RATES)

    def submit(self, kind, name, *, prompt=None, repair=False):
        jid = self.store.ensure(self.project, "rev", kind, name, {"provider": "aliyun"})
        self.store.begin(jid)
        record_submission(self.store, jid, self.run_id, repair=repair)
        if prompt:
            self.store.update(jid, "queued", prompt_id=prompt)
        return jid

    def confirm(self, jid, **usage):
        self.store.update(jid, "succeeded", result={"cloud_usage": usage, "adopted": False})

    def summary(self, run_id=None):
        return production_cost(self.store, self.project, run_id=run_id)

    def test_only_first_submission_counts_with_duplicate_receipts_and_new_revision(self):
        jid = self.submit("image", "a")
        self.confirm(jid, outputs=2)
        self.confirm(jid, outputs=2)
        self.assertEqual(jid, self.store.ensure(self.project, "rev2", "image", "a", {"provider": "aliyun"}))
        video = self.submit("video", "a", prompt="cloud-1")
        self.confirm(video, billed_seconds=3)
        self.confirm(self.submit("video", "b", prompt="cloud-1"), billed_seconds=3)
        self.assertEqual((self.summary()["images"], self.summary()["seconds"], self.summary()["total"]),
                         (2, 3, 1.63))
        self.assertIsNone(production_cost(self.store, "unrelated"))

    def test_unadopted_repairs_and_unconfirmed_tasks_are_separate(self):
        self.confirm(self.submit("look_candidate", "actor"), outputs=1)
        self.confirm(self.submit("end_frame", "a", repair=True), outputs=1)
        self.confirm(self.submit("video_candidate", "a", prompt="1"), billed_seconds=1.5)
        self.store.update(self.submit("video", "b"), "unknown")
        self.store.update(self.submit("video", "c"), "failed")
        result = self.summary()
        self.assertEqual((result["unknown"], result["repairs"]), (1, 2))
        self.assertEqual(result["repair_cost"], 0.82)
        self.assertEqual(result["total"], 0.99)

    def test_pause_resume_and_new_round_share_no_charges(self):
        task = self.submit("video", "a", prompt="remote")
        self.assertEqual(self.summary()["unknown"], 1)
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        reopened.update(task, "succeeded", result={"cloud_usage": {"billed_seconds": 8}})
        self.assertEqual(production_cost(reopened, self.project)["total"], 3.44)
        previous = self.run_id
        self.run_id = start_round(self.store, self.project, image_yuan_per_output=0.8, video_yuan_per_second=0.5)
        self.assertEqual(self.summary()["total"], 0)
        self.confirm(self.submit("video", "duplicate", prompt="remote"), billed_seconds=8)
        self.confirm(self.submit("video", "new", prompt="another"), billed_seconds=2)
        self.assertEqual(self.summary()["total"], 1)
        self.assertEqual(self.summary(previous)["total"], 3.44)

    def test_late_success_uses_the_original_round_even_after_retry_or_reset(self):
        jid = self.submit("video", "a", prompt="old")
        self.store.update(jid, "unknown")
        first = self.run_id
        self.run_id = start_round(self.store, self.project, **RATES)
        self.confirm(jid, billed_seconds=3)
        self.assertEqual(self.summary()["total"], 0)
        self.store.reset(jid, clear_prompt=True)
        self.assertEqual(self.summary(first)["total"], 1.29)
        self.confirm(self.submit("video", "a", prompt="new"), billed_seconds=4)
        self.assertEqual(self.summary()["total"], 1.72)
        self.assertEqual(self.summary(first)["total"], 1.29)

    def test_confirmed_provider_receipt_survives_failed_download_and_strips_extra_fields(self):
        jid = self.submit("video", "a")
        self.store.update(jid, "validating", prompt_id="v1", result={
            "cloud_usage": {"billed_seconds": 3, "confirmed": True, "unexpected": "discard-me"}})
        self.store.update(jid, "failed")
        self.assertEqual(self.summary()["seconds"], 3)
        self.assertEqual(self.store.get(jid)["result"]["cloud_usage"], {"billed_seconds": 3})
        self.assertFalse(self.store.db.execute("SELECT 1 FROM events WHERE detail LIKE '%discard-me%'").fetchone())

    def test_duplicate_remote_id_with_late_confirmation_belongs_to_earliest_round(self):
        first = self.run_id
        self.submit("image", "a", prompt="remote-id")
        self.run_id = start_round(self.store, self.project, **RATES)
        self.confirm(self.submit("image", "b", prompt="remote-id"), outputs=2)
        self.assertEqual((self.summary(first)["images"], self.summary(first)["unknown"]), (2, 0))
        self.assertEqual(self.summary()["images"], 0)

    def test_explicit_unconfirmed_usage_is_not_a_success_receipt(self):
        jid = self.submit("image", "a")
        self.confirm(jid, confirmed=False, outputs=2)
        self.assertEqual((self.summary()["images"], self.summary()["unknown"]), (0, 1))
        self.confirm(jid, confirmed=True, outputs=1)
        self.assertEqual((self.summary()["images"], self.summary()["unknown"]), (1, 0))

    def test_late_task_id_deduplicates_sync_image_and_confirms_async_video(self):
        jid = self.submit("image", "a")
        self.confirm(jid, outputs=2)
        self.store.update(jid, "succeeded", prompt_id="p1", result={"cloud_usage": {"outputs": 2}})
        self.store.reset(jid, clear_prompt=True)
        self.confirm(self.submit("image", "b", prompt="p1"), outputs=2)
        self.assertEqual(self.summary()["images"], 2)
        video = self.submit("video", "c")
        self.confirm(video, billed_seconds=5)
        self.assertEqual((self.summary()["seconds"], self.summary()["unknown"]), (0, 1))
        self.store.update(video, "succeeded", prompt_id="p2")
        self.assertEqual((self.summary()["seconds"], self.summary()["unknown"]), (5, 0))

    def test_read_only_snapshot_leaves_local_events_and_cloud_history_intact(self):
        jid = self.store.ensure(self.project, "rev", "video", "local", {"provider": "comfyui"})
        self.store.update(jid, "succeeded", prompt_id="same", result={"duration": 8})
        self.confirm(self.submit("video", "cloud", prompt="same"), billed_seconds=3)
        with_store = Store(self.path, preview=True)
        self.addCleanup(with_store.close)
        self.assertEqual(production_cost(with_store, self.project)["seconds"], 3)
        self.assertEqual(with_store.db.total_changes, 0)
        event = with_store.db.execute("SELECT detail FROM events WHERE job_id=?", (jid,)).fetchone()
        self.assertEqual(json.loads(event[0]), {"state": "succeeded", "error": None})

    def test_untrusted_receipts_and_missing_prices_never_imply_free_generation(self):
        self.run_id = start_round(self.store, self.project, image_yuan_per_output=None, video_yuan_per_second=None)
        self.assertEqual(self.summary()["total"], 0)
        for i, value in enumerate((False, -1, 1.5, "1", None)):
            self.confirm(self.submit("image", str(i)), outputs=value)
        self.confirm(self.submit("video", "a"), duration=9)
        self.assertEqual(self.summary()["unknown"], 6)
        self.confirm(self.submit("image", "valid"), outputs=1)
        self.assertIsNone(self.summary()["total"])

    def test_other_providers_non_media_and_wrong_project_are_rejected(self):
        for kind, provider in (("tts", "aliyun"), ("image", "comfyui"), ("upscale", "aliyun")):
            with self.assertRaises(AgentError):
                jid = self.store.ensure(self.project, "rev", kind, "a", {"provider": provider})
                self.store.begin(jid)
                record_submission(self.store, jid, self.run_id)
        jid = self.store.ensure("other", "rev", "video", "b", {"provider": "aliyun"})
        self.store.begin(jid)
        with self.assertRaises(AgentError):
            record_submission(self.store, jid, self.run_id)
        self.assertEqual(self.summary()["total"], 0)
