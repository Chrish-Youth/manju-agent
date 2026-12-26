"""隔离工作台审核与规划恢复。沿用拦截网络及 SDK 的双模式回归夹具。"""
from contextlib import closing
import unittest
from unittest.mock import patch

import test_live_cloud_chain as fixtures
from test_cloud_chain import story_replies
from test_directed_repair import reject
from manju_agent.desktop import DesktopWorker
from manju_agent.director import status
from manju_agent.speech_audit import pending_report
from manju_agent.store import Store
from manju_agent.util import AgentError, canonical, file_hash, write_json
from manju_agent.workbench import Workbench


class CloudWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.case = case = fixtures.LiveCloudChainTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.app, self.episode = case.app, case.episode
        self.assertEqual(self.app.settings.autonomy.max_repairs_per_shot, 2)
        self.assertEqual(self.app.project.max_repairs_per_shot, 1)

    def dispatch(self, action, **data):
        self.app.command(action, {**data, "cloud_scope": self.case.check()})
        self.app.thread.join(60)
        self.assertFalse(self.app.thread.is_alive() or self.app.busy)

    def test_cloud_casting_uses_frozen_limits_on_confirm(self):
        app = self.app
        app.project.production_strategy = app.form["strategy"] = "casting_confirm"
        app.workspace.save(app.project)
        self.dispatch("make")
        view = app.snapshot()
        batch = view["casting_tasks"]
        self.assertTrue(batch and all(t["can_confirm"] for t in batch), app.error)
        choices = [dict(confirmation_id=t["confirmation_id"], confirm=True, confirm_shared=t["shared"])
                   for t in batch]
        old = self.case.check()
        count = len(self.episode.trace)
        app.command("confirm-casting-batch", dict(project_id=self.case.pid, confirmations=choices))
        self.assertIsNone(app.cloud_confirmation)
        self.assertNotEqual(app.snapshot()["casting_scope"], view["casting_scope"])
        self.assertTrue(any(i.reference_lock and i.reference_lock.actor == "user"
                            for i in app._plan().visual_identities))
        with self.assertRaises(AgentError):
            app.command("make", {"cloud_scope": old})
        self.assertEqual(len(self.episode.trace), count)
        self.assertEqual(app.settings.autonomy.max_repairs_per_shot, 2)

    def test_cloud_pass_and_reject_keep_the_original_review_basis(self):
        app = self.app
        app.project.max_repairs_per_shot = 0
        app.workspace.save(app.project)
        original = self.episode.review

        def review(context, frames, refs):
            if context["stage"] == "image":
                return reject(context, "distortion")
            return original(context, frames, refs)

        self.episode.review = review
        self.dispatch("plan")
        self.dispatch("keyframes")
        warnings = app.snapshot()["human_reviews"]
        self.assertEqual(len(warnings), 2, app.error)
        self.assertFalse(any(item["can_decide"] for item in warnings))
        # Recreate the older blocking review queue with the two real fixture
        # assessments. Current V3 delivery warnings must remain read-only.
        with closing(Store(app.root / "data/state.db")) as store, store.db:
            report = status(store, self.case.pid)
            issues = [dict(objects=[item["shot_id"]], code="director_visual_blocked", message="待判定",
                           evidence={"assessment": report["review_coverage"][item["shot_id"]]["image"]["assessment"]})
                      for item in warnings]
            report.update(result_state="needs_review", remaining_problems=issues)
            store.db.execute("UPDATE director_runs SET report=? WHERE project=?", (canonical(report), self.case.pid))
        first, second = app.snapshot()["human_reviews"]
        self.assertTrue(first["can_decide"] and second["can_decide"], (first, second))
        before = app._plan()
        count = len(self.episode.trace)
        old = self.case.check()
        app.command("human-review", {"review_id": first["review_id"], "decision": "pass"})
        self.assertIsNone(app.cloud_confirmation)
        self.assertEqual(app._plan(), before)
        self.assertEqual(app.snapshot()["human_reviews"][0]["status"], "passed")
        with self.assertRaises(AgentError):
            app.command("make", {"cloud_scope": old})
        self.case.check()
        app.command("human-review", {"review_id": second["review_id"], "decision": "reject"})
        self.assertIsNone(app.cloud_confirmation)
        self.assertEqual(app._plan().shots[0], before.shots[0])
        self.assertEqual(app._plan().shots[1].generation, before.shots[1].generation + 1)
        self.assertEqual(len(self.episode.trace), count)

    def test_cloud_listening_uses_frozen_limits_but_still_rejects_changed_model(self):
        app = self.app
        self.dispatch("make")
        with closing(Store(app.root / "data/state.db")) as store, store.db:
            report = status(store, self.case.pid)
            self.assertNotIn("speech_audit", report)
            job = store.get(report["delivery_job"])
            speech = pending_report("no_recognition_budget", job["job_id"],
                                    job["result"]["files"][0]["sha256"], job["payload"]["dialogue"])
            report.update(speech_audit=speech, result_state="needs_review")
            store.db.execute("UPDATE director_runs SET report=? WHERE project=?", (canonical(report), self.case.pid))
        self.assertTrue(app.snapshot()["listening_available"])
        self.assertEqual(app.command("listening-review", {})["speech"], speech)
        changed = app.settings.model_copy(deep=True)
        changed.quality.vision_model += "-changed"
        write_json(app.root / "config.json", changed.model_dump())
        with self.assertRaises(AgentError):
            app.command("listening-review", {})

    def test_single_video_quote_follows_preflight_request_not_clip_length(self):
        self.dispatch("plan")
        app = self.app
        first, second = app._plan().shots
        requested = {first.shot_id: 5, second.shot_id: 7}
        with patch("manju_agent.cloud_generation.planned_requests", return_value=requested):
            report = app.command("cloud-check", {"project_id": self.case.pid})
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["estimate"]["video_requests"], {
                first.shot_id: {"seconds": 5, "video_cost": 1.5},
                second.shot_id: {"seconds": 7, "video_cost": 2.1},
            })
            self.assertEqual(report["estimate"], app.snapshot()["cost_estimate"])
        self.assertEqual(len(self.case.commands), 1)

    def test_audio_tracks_invalidate_previous_check_despite_an_unchanged_price(self):
        self.dispatch("plan")
        app = self.app
        old = self.case.check()
        before = app.snapshot()
        app.command("audio-tracks", {"tracks": []})
        after = app.snapshot()
        self.assertEqual(before["cost_estimate"], after["cost_estimate"])
        self.assertNotEqual(before["casting_scope"], after["casting_scope"])
        self.assertIsNone(app.cloud_confirmation)
        with self.assertRaises(AgentError):
            app.command("make", {"cloud_scope": old})
        self.assertNotEqual(self.case.check(), old)
        self.assertEqual(len(self.case.commands), 1)

    def ambiguous_plan(self):
        app = self.app
        app.command("copy_script", {"form": app.form})
        app.command("save_project", {"form": app.form})
        self.case.pid = app.project.project_id
        replies = list(story_replies(self.case.pid))
        shot = replies[1]["shots"][0]
        shot["characters"][0]["outfit_id"] = "missing"
        for side in ("start", "end"):
            shot["continuity"][side]["outfits"]["inside"] = "missing"
        self.episode.replies = iter(replies)
        self.dispatch("plan")
        self.assertTrue(app.error)
        view = app.snapshot()
        self.assertEqual(view["next_action"], "resolve-references", app.error)
        task = view["planning_review"]
        choices = dict(project_id=self.case.pid, scope=task["scope"], confirm=True, choices={"0": "dry"})
        folder, = (app.root / "projects" / self.case.pid / "drafts").iterdir()
        receipt = folder / "shot-plan-response.json"
        self.assertEqual(self.case.sdk.call_count, 2)
        return choices, receipt, file_hash(receipt)

    def assert_recovered(self, receipt, original):
        self.assertFalse(self.app.error, self.app.error)
        self.assertEqual(self.app._plan().shots[0].characters[0].outfit_id, "dry")
        self.assertEqual(file_hash(receipt), original)
        self.assertEqual(self.case.sdk.call_count, 3)
        self.assertFalse(self.episode.images or self.episode.videos or self.episode.voices)

    def test_cloud_reference_resolution_checks_authority_and_reuses_original_receipts(self):
        choices, receipt, original = self.ambiguous_plan()
        with self.assertRaises(AgentError):
            self.app.command("resolve-references", choices)
        with self.assertRaises(AgentError):
            self.app.command("resolve-references", {**choices, "scope": "stale", "cloud_scope": self.case.check()})
        self.assertFalse(receipt.with_name("reference-selection.json").exists())
        self.dispatch("resolve-references", **choices)
        self.assert_recovered(receipt, original)

    def test_cloud_retry_plan_requires_new_confirmation_after_interruption(self):
        choices, receipt, original = self.ambiguous_plan()
        old = self.case.check()
        # Simulate exiting right after recording the choice, before planning resumes.
        with patch.object(DesktopWorker, "run", autospec=True) as worker:
            self.app.command("resolve-references", {**choices, "cloud_scope": old})
            self.app.thread.join(10)
            worker.assert_called_once()
        self.assertTrue(receipt.with_name("reference-selection.json").is_file())
        self.app = self.case.app = Workbench(self.app.root, worker_factory=self.app.worker_factory)
        self.assertEqual(self.app.snapshot()["next_action"], "retry-plan")
        payload = dict(project_id=self.case.pid, scope=choices["scope"])
        with self.assertRaises(AgentError):
            self.app.command("retry-plan", {**payload, "cloud_scope": old})
        self.dispatch("retry-plan", **payload)
        self.assert_recovered(receipt, original)

    def test_manual_adoption_and_quality_actions_clear_cloud_confirmation(self):
        self.dispatch("make")
        app = self.app
        for action, payload in (
            ("approve-episode", {}),
            ("clear-reference", {"character_id": app._plan().characters[0].character_id}),
        ):
            with self.subTest(action=action):
                old = self.case.check()
                self.assertEqual(app.cloud_confirmation, old)
                app.command(action, payload)
                self.assertIsNone(app.cloud_confirmation)
                with self.assertRaises(AgentError):
                    app.command("make", {"cloud_scope": old})
        for action in ("approve-keyframe", "approve-quality", "set-reference", "approve-video"):
            with self.subTest(action=action):
                old = self.case.check()
                self.assertEqual(app.cloud_confirmation, old)
                with self.assertRaises(AgentError):
                    app.command(action, {})
                self.assertIsNone(app.cloud_confirmation)
