"""Fault injection at the provider boundary, using isolated, reopened SQLite stores."""
import io
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from PIL import Image

from manju_agent.cloud_jobs import CloudJobs
from manju_agent.media import Media
from manju_agent.models import MediaSettings
from manju_agent.production_cost import production_cost
from manju_agent.reconciliation import outstanding, reconcile
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, write_json


RATES = {"image_yuan_per_output": 0.17, "video_yuan_per_second": 0.43}
URL = "https://example.invalid/x?signature=private-test"
IMAGE = {"state": "succeeded", "request_id": "sync-1", "outputs": 1, "url": URL}
QUEUED = {"state": "queued", "task_id": "v-1"}
VIDEO = {"state": "succeeded", "task_id": "v-1", "billed_seconds": 3, "url": URL}


class CloudJobTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "blank.mp4"
            Media(MediaSettings()).run(["-f", "lavfi", "-i", "color=s=64x64:d=1", "-an", path])
            cls.video = path.read_bytes()
        png = io.BytesIO()
        Image.new("RGB", (16, 16)).save(png, "PNG")
        cls.image = png.getvalue()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "data" / "state.db"
        self.provider = Mock(service="https://example.invalid", simulated=True)
        self.provider.submit.return_value = QUEUED
        self.provider.query.return_value = VIDEO
        self.provider.download.return_value = self.video
        self.jobs = self.open_jobs()
        self.store = self.jobs.store

    def open_jobs(self, **overrides):
        store = Store(self.path)
        self.addCleanup(store.close)
        return CloudJobs(store, self.provider, "test", timeout=0, poll_interval=0, **{**RATES, **overrides})

    def plan(self, kind="video", name="one", **payload):
        return self.store.ensure("test", "r", kind, name, {
            "provider": "aliyun", "service": self.provider.service, "simulated": True, **payload})

    def execute(self, job, jobs=None, **kwargs):
        folder = self.root / "projects" / "test" / "assets" / job / "attempt-1"
        return (jobs or self.jobs).execute(job, folder, {"input": "unlogged-request"}, **kwargs)

    def cost(self, **kw):
        return production_cost(self.store, "test", **kw)

    def test_stop_during_request_preparation_keeps_claim_and_cost_empty(self):
        jid = self.plan()
        def prepare():
            self.jobs.stop_check = Mock(side_effect=AgentError("暂停", code="director_stopped"))
            return {"input": "prepared"}

        with self.assertRaises(AgentError) as stopped:
            self.jobs.execute(jid, self.root / "preparing", prepare)
        self.assertEqual(stopped.exception.problem["code"], "director_stopped")
        job = self.store.get(jid)
        self.assertEqual((job["state"], job["attempts"]), ("planned", 0))
        self.provider.submit.assert_not_called()
        self.assertEqual(self.cost()["unknown"], 0)
        self.jobs.stop_check = None
        self.execute(jid)
        self.provider.submit.assert_called_once()

    def test_pause_during_claim_does_not_charge_or_block_next_round(self):
        jid = self.plan()
        def check():
            if self.store.get(jid)["state"] == "submitting":
                raise AgentError("暂停", code="director_stopped")
        self.jobs.stop_check = check
        with self.assertRaises(AgentError):
            self.execute(jid)
        self.provider.submit.assert_not_called()
        before = self.store.get(jid)
        self.assertEqual((before["state"], before["attempts"]), ("planned", 0))
        self.assertEqual(self.cost()["unknown"], 0)
        self.jobs.finish_round()
        self.execute(jid, self.open_jobs())
        self.provider.submit.assert_called_once()
        self.assertEqual(self.cost(run_id=self.jobs.run_id)["seconds"], 0)
        self.assertEqual(self.cost()["seconds"], 3)

    def test_concurrent_claims_persist_submission_before_post(self):
        jid = self.plan()
        second = self.open_jobs()
        barrier = Barrier(2)

        def first_request():
            barrier.wait(timeout=10)
            return {"input": "unlogged-request"}

        def before_send(body):
            job = second.store.get(jid)
            self.assertEqual((job["state"], job["attempts"]), ("submitting", 1))
            self.assertEqual(production_cost(second.store, "test")["unknown"], 1)
            return QUEUED

        def dispatch(jobs):
            try:
                jobs.execute(jid, self.root / str(id(jobs)), first_request)
                return True
            except UnknownSubmission:
                return False

        self.provider.submit.side_effect = before_send
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(dispatch, [self.jobs, second]), [True, False])
        self.provider.submit.assert_called_once()
        self.assertTrue(self.store.reusable(jid))
        self.assertEqual(self.cost()["total"], 1.29)

    def test_reopen_queued_task_and_resume_at_original_price(self):
        jid = self.plan(duration=0.9, request_seconds=5)
        observer = self.open_jobs()

        def running(task):
            job = observer.store.get(jid)
            self.assertEqual((job["state"], job["prompt_id"]), ("queued", task))
            return {**QUEUED, "state": "running"}

        self.provider.query.side_effect = running
        with self.assertRaises(UnknownSubmission):
            self.execute(jid)
        self.provider.query.side_effect = None
        resumed = self.open_jobs(video_yuan_per_second=8)
        self.assertEqual(resumed.run_id, self.jobs.run_id)
        result = self.execute(jid, resumed)
        self.assertAlmostEqual(result["duration"], 1, delta=0.1)
        self.assertEqual(self.cost()["total"], 1.29)
        self.assertEqual(self.provider.query.call_count, 2)
        self.provider.query.assert_called_with("v-1")
        resumed.finish_round()
        new = self.open_jobs()
        self.assertNotEqual(new.run_id, resumed.run_id)
        self.assertEqual(self.execute(jid, new), result)
        self.assertEqual(self.cost()["total"], 0)
        self.assertEqual(self.cost(run_id=resumed.run_id)["total"], 1.29)
        self.provider.submit.assert_called_once()

    def test_reused_worker_new_rate_applies_only_after_delivery_and_cache_is_free(self):
        first = self.jobs.run_id
        jid = self.plan("image", model="a")
        self.provider.submit.return_value = IMAGE
        self.provider.download.return_value = self.image
        self.execute(jid)
        self.assertEqual(self.jobs.resume_round(image_yuan_per_output=2), first)
        self.assertEqual(self.cost()["total"], 0.17)
        self.jobs.finish_round()
        second = self.jobs.resume_round(image_yuan_per_output=2)
        self.assertNotEqual(second, first)
        self.assertEqual(self.jobs.resume_round(), second)
        self.execute(jid)
        self.assertEqual(self.cost()["total"], 0)
        self.provider.submit.return_value = {**IMAGE, "request_id": "sync-2"}
        self.execute(self.plan("image", model="b"))
        self.assertEqual(self.cost()["total"], 2)
        self.assertEqual(self.cost(run_id=first)["images"], 1)
        self.assertEqual(self.provider.submit.call_count, 2)

    def test_process_lost_at_submission_and_lost_task_id_cannot_repost(self):
        jid = self.plan()
        self.provider.submit.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.execute(jid)
        self.assertEqual(self.store.get(jid)["state"], "submitting")
        with self.assertRaises(UnknownSubmission):
            self.execute(jid, self.open_jobs())
        self.provider.submit.side_effect = None
        self.provider.query.return_value = QUEUED
        other = self.plan(name="two")
        with self.assertRaises(UnknownSubmission):
            self.execute(other)
        self.store.reset(other, clear_prompt=True)
        with self.assertRaises(UnknownSubmission):
            self.execute(other, self.open_jobs())
        self.assertEqual(self.provider.submit.call_count, 2)
        self.provider.query.assert_called_once_with("v-1")

    def test_recovery_requires_intact_upstream_and_does_not_guess_missing_charge(self):
        frame = self.plan("image")
        self.provider.submit.return_value = IMAGE
        self.provider.download.return_value = self.image
        path = Path(self.execute(frame)["path"])
        self.provider.submit.return_value = QUEUED
        self.provider.query.side_effect = [TimeoutError(), {**VIDEO, "billed_seconds": None}]
        self.provider.download.return_value = self.video
        payload = {"provider": "aliyun", "service": self.provider.service, "simulated": True}
        jid = self.store.ensure("test", "r", "video", "one", payload, [frame])
        with self.assertRaises(UnknownSubmission):
            self.execute(jid)
        path.write_bytes(b"edited")
        with self.assertRaises(AgentError):
            self.execute(jid, self.open_jobs())
        self.provider.query.assert_called_once_with("v-1")
        path.write_bytes(self.image)
        self.store.update(frame, "succeeded")
        self.execute(jid, self.open_jobs())
        self.assertEqual((self.cost()["seconds"], self.cost()["unknown"]), (0, 1))
        self.assertEqual(self.provider.submit.call_count, 2)

    def test_lost_acceptance_missing_id_and_generic_reset_never_resubmit(self):
        self.provider.submit.side_effect = [TimeoutError(URL), {"state": "queued"}, {"task_id": URL}]
        for i in range(3):
            jid = self.plan(name=str(i))
            with self.assertRaises(UnknownSubmission):
                self.execute(jid)
            self.store.reset(jid, clear_prompt=True)
            with self.assertRaises(UnknownSubmission):
                self.execute(jid, self.open_jobs())
        self.assertEqual(self.provider.submit.call_count, 3)
        self.provider.query.assert_not_called()
        self.assertEqual(self.cost()["unknown"], 3)
        self.assert_private()

    def test_unknown_cannot_be_bypassed_by_changing_the_same_shot_input(self):
        original = self.plan(seed=100)
        self.provider.submit.side_effect = TimeoutError(URL)
        with self.assertRaises(UnknownSubmission):
            self.execute(original)
        changed = self.plan(seed=101)
        with self.assertRaisesRegex(UnknownSubmission, "同镜头"):
            self.execute(changed, self.open_jobs())
        self.provider.submit.assert_called_once()
        self.assertEqual(self.store.get(changed)["attempts"], 0)
        self.assertEqual(self.cost()["unknown"], 1)

    def test_switching_between_original_and_repair_cannot_bypass_an_unresolved_claim(self):
        for index, (prior, new) in enumerate((
            ("video_candidate", "video"), ("video", "video_candidate"),
            ("image_candidate", "image"), ("image", "image_candidate"),
        )):
            with self.subTest(prior=prior, new=new):
                shot = f"shot-{index}"
                original = self.plan(prior, shot, seed=1)
                self.provider.submit.side_effect = TimeoutError(URL)
                with self.assertRaises(UnknownSubmission):
                    self.execute(original)
                changed = self.plan(new, shot, seed=2)
                self.provider.submit.reset_mock()
                with self.assertRaisesRegex(UnknownSubmission, "同镜头"):
                    self.execute(changed, self.open_jobs())
                self.provider.submit.assert_not_called()
                self.assertEqual(self.store.get(original)["state"], "unknown")
                untouched = self.store.get(changed)
                self.assertEqual((untouched["state"], untouched["attempts"]), ("planned", 0))
                self.assertEqual(self.cost()["unknown"], index + 1)

    def test_queued_candidate_recovers_by_id_without_blocking_other_shots_or_stages(self):
        candidate = self.plan("video_candidate", "SH4")
        self.provider.query.return_value = QUEUED
        with self.assertRaises(UnknownSubmission):
            self.execute(candidate)
        self.assertEqual(self.store.get(candidate)["prompt_id"], "v-1")
        other = self.plan("video", "SH4", seed=7)
        with self.assertRaisesRegex(UnknownSubmission, "同镜头"):
            self.execute(other, self.open_jobs())
        self.provider.submit.assert_called_once()
        self.provider.query.return_value = VIDEO
        self.execute(candidate, self.open_jobs())
        self.provider.query.assert_called_with("v-1")
        self.provider.submit.assert_called_once()
        self.provider.submit.return_value = {**QUEUED, "task_id": "v-2"}
        self.provider.query.return_value = {**VIDEO, "task_id": "v-2"}
        self.execute(other)
        self.provider.submit.side_effect = TimeoutError(URL)
        with self.assertRaises(UnknownSubmission):
            self.execute(self.plan("image_candidate", "SH4"))
        self.provider.submit.side_effect = None
        self.provider.submit.return_value = IMAGE
        self.provider.download.return_value = self.image
        for kind, shot in (("image", "SH5"), ("end_frame", "SH4"), ("look_candidate", "SH4")):
            self.execute(self.plan(kind, shot))
        self.assertEqual(self.provider.submit.call_count, 6)
        self.assertEqual(self.cost()["unknown"], 1)

    def test_competing_original_and_candidate_claim_only_one_submission_across_stores(self):
        other = self.open_jobs()
        both_ready = Barrier(2)
        self.provider.submit.side_effect = TimeoutError(URL)

        def dispatch(jobs, jid):
            def request():
                both_ready.wait(timeout=10)
                return {"input": "simulated"}
            with self.assertRaises(UnknownSubmission):
                jobs.execute(jid, self.root / jid, request)

        ids = [self.plan(kind, "SH4") for kind in ("video", "video_candidate")]
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(dispatch, [self.jobs, other], ids))
        self.provider.submit.assert_called_once()
        self.assertCountEqual([(self.store.get(j)["state"], self.store.get(j)["attempts"]) for j in ids],
                              [("unknown", 1), ("planned", 0)])
        self.assertEqual(self.cost()["unknown"], 1)

    def test_casting_original_and_repair_share_boundary_without_blocking_same_id_shots(self):
        self.provider.submit.return_value = IMAGE
        self.provider.download.return_value = self.image

        # 1) Unresolved look_candidate blocks casting image_candidate across different casting_decision
        #    and also when linked only via repair_basis_job.
        look_pending = self.plan("look_candidate", "look_outfit_1", casting_decision="dec-v2", seed=1)
        self.provider.submit.side_effect = TimeoutError(URL)
        with self.assertRaises(UnknownSubmission):
            self.execute(look_pending)
        repair_by_decision = self.plan("image_candidate", "look_outfit_1", casting_decision="dec-v1", seed=2)
        repair_by_basis = self.plan("image_candidate", "look_outfit_1", repair_basis_job=look_pending, seed=3)
        self.provider.submit.reset_mock()
        for blocked in (repair_by_decision, repair_by_basis):
            with self.assertRaisesRegex(UnknownSubmission, "同角色定妆"):
                self.execute(blocked, self.open_jobs())
            self.assertEqual((self.store.get(blocked)["state"], self.store.get(blocked)["attempts"]), ("planned", 0))
        self.provider.submit.assert_not_called()

        # 2) Unresolved casting image_candidate blocks a new look_candidate for the same outfit.
        look_ok = self.plan("look_candidate", "look_outfit_2", casting_decision="dec-a", seed=1)
        self.provider.submit.side_effect = None
        self.execute(look_ok)
        repair_pending = self.plan("image_candidate", "look_outfit_2", casting_decision="dec-a",
                                   repair_basis_job=look_ok, redraw=1, seed=2)
        self.provider.submit.side_effect = TimeoutError(URL)
        with self.assertRaises(UnknownSubmission):
            self.execute(repair_pending)
        new_look = self.plan("look_candidate", "look_outfit_2", casting_decision="dec-b", seed=3)
        self.provider.submit.reset_mock()
        with self.assertRaisesRegex(UnknownSubmission, "同角色定妆"):
            self.execute(new_look, self.open_jobs())
        self.provider.submit.assert_not_called()
        self.assertEqual((self.store.get(new_look)["state"], self.store.get(new_look)["attempts"]), ("planned", 0))

        # 3) Succeeded look_candidate normally allows its casting repair, and recovering an interrupted
        #    casting repair reuses its original receipt without resending.
        look_done = self.plan("look_candidate", "look_outfit_3", casting_decision="dec-c", seed=1)
        self.provider.submit.side_effect = None
        self.execute(look_done)
        repair_recover = self.plan("image_candidate", "look_outfit_3", casting_decision="dec-c",
                                   repair_basis_job=look_done, redraw=1, seed=2)
        self.provider.download.side_effect = [TimeoutError(URL), self.image]
        with self.assertRaises(UnknownSubmission):
            self.execute(repair_recover)
        self.provider.submit.reset_mock()
        self.execute(repair_recover, self.open_jobs())
        self.provider.submit.assert_not_called()
        self.assertEqual(self.store.get(repair_recover)["state"], "succeeded")

        # 4) Same logical_id across shot keyframes vs portraits and across different outfits never collide.
        self.provider.download.side_effect = None
        self.provider.download.return_value = self.image
        self.provider.submit.side_effect = TimeoutError(URL)
        casting_on_sh4 = self.plan("image_candidate", "SH4", casting_decision="dec-sh4", seed=1)
        with self.assertRaises(UnknownSubmission):
            self.execute(casting_on_sh4)
        self.provider.submit.side_effect = None
        for kind, target, extra in (
            ("image", "SH4", {}),
            ("image_candidate", "SH4", {"redraw": 1}),
            ("look_candidate", "look_other_role", {"casting_decision": "dec-other"}),
        ):
            self.execute(self.plan(kind, target, **extra))
        self.assertEqual(self.cost()["unknown"], 3)

    def test_competing_casting_original_and_repair_claim_only_one_submission_across_stores(self):
        other = self.open_jobs()
        both_ready = Barrier(2)
        self.provider.submit.side_effect = TimeoutError(URL)

        def dispatch(jobs, jid):
            def request():
                both_ready.wait(timeout=10)
                return {"input": "simulated"}
            with self.assertRaises(UnknownSubmission):
                jobs.execute(jid, self.root / jid, request)

        ids = [
            self.plan("look_candidate", "look_race", casting_decision="dec-new", seed=1),
            self.plan("image_candidate", "look_race", casting_decision="dec-old", redraw=1, seed=2),
        ]
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(dispatch, [self.jobs, other], ids))
        self.provider.submit.assert_called_once()
        self.assertCountEqual([(self.store.get(j)["state"], self.store.get(j)["attempts"]) for j in ids],
                              [("unknown", 1), ("planned", 0)])
        self.assertEqual(self.cost()["unknown"], 1)

    def test_workbench_and_director_casting_namespaces_share_atomic_submission_boundary(self):
        from manju_agent.util import digest
        self.provider.submit.return_value = IMAGE
        self.provider.download.return_value = self.image

        def plan_manual(cid, look_kind="character", outfit_id="", seed=1):
            return self.store.ensure("test", "casting-candidates", "look_candidate", cid, {
                "provider": "aliyun", "service": self.provider.service, "simulated": True,
                "kind": look_kind, "outfit_id": outfit_id, "seed": seed})

        # 1) Manual workbench look_candidate (logical_id=char_a) unknown -> blocks director look_<hash>.
        self.provider.submit.side_effect = TimeoutError(URL)
        manual_id = plan_manual("char_a", "character", "", seed=1)
        with self.assertRaises(UnknownSubmission):
            self.execute(manual_id)
        director_logical = "look_" + digest(["char_a", None])[:16]
        director_id = self.plan("look_candidate", director_logical, casting_decision="dec-1", seed=2)
        self.provider.submit.reset_mock()
        with self.assertRaisesRegex(UnknownSubmission, "同角色定妆"):
            self.execute(director_id, self.open_jobs())
        self.provider.submit.assert_not_called()
        self.assertEqual((self.store.get(director_id)["state"], self.store.get(director_id)["attempts"]), ("planned", 0))

        # Manual outfit look_candidate (logical_id=char_outfit, outfit_id=coat) -> blocks director outfit & repair.
        manual_outfit = plan_manual("char_outfit", "outfit", "coat", seed=1)
        with self.assertRaises(UnknownSubmission):
            self.execute(manual_outfit)
        outfit_logical = "look_" + digest(["char_outfit", "coat"])[:16]
        for blocked in (
            self.plan("look_candidate", outfit_logical, casting_decision="dec-coat", seed=2),
            self.plan("image_candidate", outfit_logical, casting_decision="dec-coat", redraw=1, seed=3),
        ):
            with self.assertRaisesRegex(UnknownSubmission, "同角色定妆"):
                self.execute(blocked, self.open_jobs())
            self.assertEqual((self.store.get(blocked)["state"], self.store.get(blocked)["attempts"]), ("planned", 0))

        # 2) Reverse: director look_<hash> unknown -> blocks manual workbench look_candidate(char_b).
        dir_b_logical = "look_" + digest(["char_b", None])[:16]
        dir_b = self.plan("look_candidate", dir_b_logical, casting_decision="dec-b", seed=1)
        with self.assertRaises(UnknownSubmission):
            self.execute(dir_b)
        manual_b = plan_manual("char_b", "character", "", seed=2)
        self.provider.submit.reset_mock()
        with self.assertRaisesRegex(UnknownSubmission, "同角色定妆"):
            self.execute(manual_b, self.open_jobs())
        self.provider.submit.assert_not_called()

        # 3) Concurrent claim across two SQLite connections for manual vs director namespaces.
        other = self.open_jobs()
        both_ready = Barrier(2)

        def dispatch(jobs, jid):
            def request():
                both_ready.wait(timeout=10)
                return {"input": "simulated"}
            with self.assertRaises(UnknownSubmission):
                jobs.execute(jid, self.root / jid, request)

        race_ids = [
            plan_manual("char_race", "character", "", seed=1),
            self.plan("look_candidate", "look_" + digest(["char_race", None])[:16], casting_decision="dec-r", seed=2),
        ]
        self.provider.submit.reset_mock()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(dispatch, [self.jobs, other], race_ids))
        self.provider.submit.assert_called_once()
        self.assertCountEqual([(self.store.get(j)["state"], self.store.get(j)["attempts"]) for j in race_ids],
                              [("unknown", 1), ("planned", 0)])

        # 4) A shot with the same ID as char_a is still independent of casting.
        self.provider.submit.side_effect = None
        self.execute(self.plan("image", "char_a", seed=9))

    def test_split_shot_lineage_blocks_ancestor_descendant_without_blocking_siblings(self):
        self.provider.submit.side_effect = TimeoutError(URL)
        parent = self.plan("video", "s1", seed=1)
        with self.assertRaises(UnknownSubmission):
            self.execute(parent)
        self.provider.submit.reset_mock()
        for descendant in ("s1_p1", "s1_p1_p2"):
            child = self.plan("video", descendant, seed=2)
            with self.assertRaisesRegex(UnknownSubmission, "同镜头"):
                self.execute(child, self.open_jobs())
            self.assertEqual((self.store.get(child)["state"], self.store.get(child)["attempts"]), ("planned", 0))
        self.provider.submit.assert_not_called()

        # Sibling split shots (s2_p1 vs s2_p2) must not block each other, while s2_p1 still blocks s2 & s2_p1_p1.
        sib1 = self.plan("video", "s2_p1", seed=1)
        with self.assertRaises(UnknownSubmission):
            self.execute(sib1)
        for related in ("s2", "s2_p1_p1"):
            with self.assertRaisesRegex(UnknownSubmission, "同镜头"):
                self.execute(self.plan("video_candidate", related, seed=2), self.open_jobs())
        self.provider.submit.side_effect = None
        self.provider.submit.return_value = QUEUED
        self.provider.query.return_value = VIDEO
        sib2 = self.plan("video", "s2_p2", seed=3)
        self.execute(sib2)
        self.assertEqual(self.store.get(sib2)["state"], "succeeded")

    def test_unknown_expired_wrong_service_and_wrong_id_never_reach_download(self):
        jid = self.plan()
        self.provider.query.side_effect = [TimeoutError(URL), {"state": "unknown", "task_id": "v-1"},
                                           {**VIDEO, "task_id": "other"}]
        for _ in range(3):
            with self.assertRaises(UnknownSubmission):
                self.execute(jid, self.open_jobs())
        self.provider.service = "https://other.invalid"
        with self.assertRaises(AgentError):
            self.execute(jid)
        self.provider.service = "https://example.invalid"
        self.provider.simulated = False
        with self.assertRaises(AgentError):
            self.execute(jid)
        self.provider.submit.assert_called_once()
        self.assertEqual(self.provider.query.call_count, 3)
        self.provider.download.assert_not_called()
        self.assertEqual(self.store.get(jid)["prompt_id"], "v-1")

    def test_interrupted_download_and_corrupt_file_only_retry_original_result(self):
        jid = self.plan("video_candidate")
        self.provider.download.side_effect = [OSError(URL), b"bad media", self.video, self.video]
        for _ in range(2):
            with self.assertRaises(UnknownSubmission):
                self.execute(jid, self.open_jobs())
            self.assertEqual(self.cost()["repair_cost"], 1.29)
            self.assertFalse(list(self.root.rglob("*.part")))
        result = self.execute(jid, self.open_jobs())
        Path(result["path"]).write_bytes(b"lost")
        self.assertFalse(self.store.reusable(jid))
        self.execute(jid, self.open_jobs())
        self.assertTrue(self.store.reusable(jid))
        self.provider.submit.assert_called_once()
        self.assertEqual((self.cost()["seconds"], self.cost()["repairs"]), (3, 1))
        self.assert_private()

    def test_sync_image_receipt_private_bound_and_removed_after_download(self):
        jid = self.plan("end_frame")
        self.provider.submit.return_value = IMAGE
        self.provider.download.side_effect = [TimeoutError(URL), self.image]
        with self.assertRaises(UnknownSubmission):
            self.execute(jid, repair=True)
        self.assert_private()
        self.assertEqual(self.cost()["repair_cost"], 0.17)
        path = self.path.parent / ".cloud-receipts" / (jid + ".json")
        saved = path.read_bytes()
        path.write_bytes(saved.replace(b"sync-1", b"other"))
        with self.assertRaises(UnknownSubmission):
            self.execute(jid, self.open_jobs())
        path.write_bytes(saved)
        self.assertTrue(next(outstanding(self.root, self.store, "test"))["recovered"])
        result = self.execute(jid, self.open_jobs())
        self.assertEqual(result["request_id"], "sync-1")
        self.assertFalse(path.exists())
        self.assertEqual(self.cost()["images"], 1)
        self.provider.submit.assert_called_once()
        self.provider.query.assert_not_called()
        self.assert_private()

    def test_same_sync_request_id_counts_once_without_becoming_a_query_id(self):
        self.provider.submit.return_value = IMAGE
        self.provider.download.return_value = self.image
        for name in ("one", "two"):
            jid = self.plan("image", name)
            self.execute(jid)
            self.assertIsNone(self.store.get(jid)["prompt_id"])
        self.assertEqual((self.cost()["images"], self.cost()["unknown"]), (1, 0))
        self.provider.query.assert_not_called()

    def test_bad_video_and_explicit_rejection_cannot_trigger_auto_retry(self):
        jid = self.plan(duration=2)
        with self.assertRaises(AgentError) as err:
            self.execute(jid)
        self.assertEqual(err.exception.problem["code"], "video_too_short")
        self.provider.submit.side_effect = AgentError(URL)
        other = self.plan(name="two")
        with self.assertRaises(AgentError):
            self.execute(other)
        for task in [jid, other]:
            with self.assertRaises(AgentError):
                self.execute(task, self.open_jobs())
            self.assertEqual(self.store.get(task)["state"], "failed")
        self.assertEqual(self.provider.submit.call_count, 2)
        self.assertEqual((self.cost()["seconds"], self.cost()["unknown"]), (3, 0))
        self.assert_private()

    def test_reconcile_uses_bound_task_and_never_submits_or_downloads(self):
        jid = self.plan()
        self.provider.query.side_effect = [TimeoutError(), VIDEO]
        with self.assertRaises(UnknownSubmission):
            self.execute(jid)
        original = next(outstanding(self.root, self.store, "test"))
        data = {"project_id": "test", **{k: original[k] for k in ("scope", "attempt", "job_id")}}
        with patch("manju_agent.reconciliation.ComfyClient") as local:
            result = reconcile(self.root, self.store, None, "test", data, cloud_provider=self.provider)
            self.assertEqual(result["status"], "located")
            self.assertTrue(next(outstanding(self.root, self.store, "test"))["recovered"])
            with self.assertRaises(AgentError):
                reconcile(self.root, self.store, None, "test", data, cloud_provider=self.provider)
            local.assert_not_called()
        self.provider.submit.assert_called_once()
        self.provider.download.assert_not_called()
        self.assertEqual(self.cost()["seconds"], 3)
        self.assert_private()

    def test_local_project_local_job_and_stale_round_are_rejected_before_dispatch(self):
        with self.assertRaises(AgentError):
            self.execute(self.plan(provider="comfyui"))
        self.jobs.finish_round()
        jid = self.plan()
        with self.assertRaises(AgentError):
            self.execute(jid)
        self.assertEqual(self.store.get(jid)["attempts"], 0)
        self.provider.submit.assert_not_called()
        self.store.begin(jid)
        self.store.update(jid, "queued", prompt_id="local-id")
        write_json(self.root / "data/gui/projects/test.json", {"project_id": "test"})
        row = next(outstanding(self.root, self.store, "test"))
        data = {"project_id": "test", **{k: row[k] for k in ("scope", "attempt", "job_id")}}
        with self.assertRaises(AgentError):
            reconcile(self.root, self.store, None, "test", data, cloud_provider=self.provider)
        self.provider.query.assert_not_called()

    def assert_private(self):
        for sql in ("SELECT result, error, prompt_id FROM jobs", "SELECT detail FROM events"):
            for row in self.store.db.execute(sql):
                self.assertNotIn("private-test", str(tuple(row)))
                self.assertNotIn("unlogged-request", str(tuple(row)))

    def test_disputed_success_is_saved_separately_and_only_confirmed_on_matching_receipt(self):
        import httpx
        from manju_agent.bailian import BailianClient
        from test_bailian import picture, specs, video_receipt

        calls = []
        reply = video_receipt("SUCCEEDED", served_model="example-video-preview", SR="720P", duration="3")
        reply["output"]["video_url"] += "-test"

        def handler(request):
            calls.append(request.method)
            if request.method == "POST":
                return httpx.Response(200, json=video_receipt("PENDING"))
            if request.url.path.endswith("vid-1"):
                return httpx.Response(200, json=reply)
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, content=self.video)

        self.provider = BailianClient(*specs(resolution="720P"), transport=httpx.MockTransport(handler))
        self.addCleanup(self.provider.close)
        jid = self.plan(generation_spec=self.provider.spec.model_dump())
        folder = self.root / jid
        body = self.provider.build_video("对照", picture(), 3)
        with self.assertRaisesRegex(UnknownSubmission, "模型.*费用待核"):
            self.open_jobs().execute(jid, folder, body)
        self.assertEqual(calls, ["POST", "GET", "GET"])
        self.assertEqual((folder / "pending-review.mp4").read_bytes(), self.video)
        self.assertFalse((folder / "output.mp4").exists())
        self.assertFalse(self.store.reusable(jid))
        row = next(outstanding(self.root, self.store, "test"))
        self.assertEqual((row["state"], row["prompt_id"]), ("unknown", "vid-1"))
        data = {"project_id": "test", **{k: row[k] for k in ("scope", "attempt", "job_id")}}
        checked = reconcile(self.root, self.store, None, "test", data, cloud_provider=self.provider)
        self.assertEqual(checked["status"], "unknown")
        self.assertEqual((self.cost()["unknown"], self.cost()["seconds"]), (1, 0))
        del reply["usage"]["served_model"]
        with self.assertRaises(UnknownSubmission):
            self.open_jobs().execute(jid, folder, None)
        self.assertEqual(calls, ["POST"] + ["GET"] * 4)
        self.assertEqual(self.store.get(jid)["result"]["served_model"], "example-video-preview")
        self.assertEqual(self.cost()["unknown"], 1)
        reply["usage"]["served_model"] = "example-video-20261224"
        self.open_jobs().execute(jid, folder, None)
        self.assertEqual(calls, ["POST"] + ["GET"] * 6)
        self.assertTrue(self.store.reusable(jid))
        self.assertEqual(self.store.get(jid)["result"]["served_model"], "example-video-20261224")
        self.assertEqual((self.cost()["unknown"], self.cost()["total"]), (0, 1.29))
        self.assert_private()

    def test_multi_field_dispute_persists_until_every_field_is_explicitly_clarified(self):
        import httpx
        from manju_agent.bailian import BailianClient
        from test_bailian import picture, specs, video_receipt

        reply = video_receipt("SUCCEEDED", served_model="wrong-model", SR="480P", duration="3")
        reply["output"]["video_url"] += "-test"

        def handler(request):
            if request.method == "POST":
                return httpx.Response(200, json=video_receipt("PENDING"))
            if request.url.path.endswith("vid-1"):
                return httpx.Response(200, json=reply)
            return httpx.Response(200, content=self.video)

        self.provider = BailianClient(*specs(resolution="720P"), transport=httpx.MockTransport(handler))
        self.addCleanup(self.provider.close)
        jid = self.plan(generation_spec=self.provider.spec.model_dump())
        folder = self.root / jid
        body = self.provider.build_video("多项争议", picture(), 3)
        with self.assertRaisesRegex(UnknownSubmission, "模型、分辨率"):
            self.open_jobs().execute(jid, folder, body)
        self.assertEqual(self.store.get(jid)["result"]["disputed"], "模型、分辨率")
        # Omitting both fields later must keep both disputes active.
        del reply["usage"]["served_model"], reply["usage"]["SR"]
        with self.assertRaisesRegex(UnknownSubmission, "模型、分辨率"):
            self.open_jobs().execute(jid, folder, None)
        # Clarifying only model still blocks on resolution.
        reply["usage"]["served_model"] = "example-video"
        with self.assertRaisesRegex(UnknownSubmission, "分辨率"):
            self.open_jobs().execute(jid, folder, None)
        self.assertEqual(self.store.get(jid)["result"]["disputed"], "分辨率")
        # Clarifying resolution resolves the task and records confirmed billing.
        reply["usage"]["SR"] = "720P"
        self.open_jobs().execute(jid, folder, None)
        self.assertTrue(self.store.reusable(jid))
        self.assertEqual((self.cost()["unknown"], self.cost()["total"]), (0, 1.29))

    def test_disputed_receipt_persists_inside_poll_before_receive_runs(self):
        import httpx
        from manju_agent.bailian import BailianClient
        from test_bailian import picture, specs, video_receipt

        reply = video_receipt("SUCCEEDED", served_model="wrong-model", SR="720P", duration="3")

        def handler(request):
            if request.method == "POST":
                return httpx.Response(200, json=video_receipt("PENDING"))
            return httpx.Response(200, json=reply)

        self.provider = BailianClient(*specs(resolution="720P"), transport=httpx.MockTransport(handler))
        self.addCleanup(self.provider.close)
        jid = self.plan(generation_spec=self.provider.spec.model_dump())
        jobs = self.open_jobs()
        body = self.provider.build_video("崩溃窗口", picture(), 3)
        with patch.object(jobs, "_receive", side_effect=RuntimeError("crash before receive")), \
                self.assertRaisesRegex(RuntimeError, "crash before receive"):
            jobs.execute(jid, self.root / jid, body)
        saved = self.store.get(jid)
        self.assertEqual(saved["state"], "unknown")
        self.assertEqual(saved["result"]["disputed"], "模型")
        self.assertEqual(saved["result"]["served_model"], "wrong-model")
        self.assertNotIn("url", saved["result"])
