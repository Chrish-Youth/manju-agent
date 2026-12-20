"""Project-scope admission, user grants and conservation of reserved calls."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx

from manju_agent import cli, project_budget
from manju_agent.comfy import ComfyClient
from manju_agent.desktop import DesktopWorkspace, DesktopWorker
from manju_agent.director import Director
from manju_agent.director_budget import Budget
from manju_agent.episode_limits import VoiceUsage, check_duration
from manju_agent.media import Media
from manju_agent.models import Settings
from manju_agent.offline_guard import forbid_inference
from manju_agent.store import Store
from manju_agent.util import AgentError, read_json, write_json
from manju_agent.workbench import Workbench
from test_correctness import facts_plan
from test_director import Harness
from test_pipeline import temporary_workspace


class ProjectBudgetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        self.root = Path(self.enterContext(temporary_workspace()))
        self.settings = Settings()
        self.store = self.enterContext(contextlib.closing(Store(self.root / "data/state.db")))
        self.plan = facts_plan()
        self.plan.production_strategy = "autonomous"
        self.pid = self.plan.project_id

    def ledger(self):
        return Budget(self.store, self.pid, self.settings.autonomy)

    def desk(self):
        write_json(self.root / "config.json", self.settings.model_dump())
        ws = DesktopWorkspace(self.root)
        p = ws.prepare("fixture", "fixture story", 12, self.plan.aspect_ratio, True, self.settings)
        self.plan.project_id = self.pid = p.project_id
        path = self.root / "projects" / self.pid / "revisions" / "plan.json"
        write_json(path, self.plan.model_dump())
        p.plan_path = str(path)
        ws.save(p)
        return Workbench(self.root)

    def test_quote_does_not_create_project_or_update_elapsed(self):
        before = self.store.db.total_changes
        quote = project_budget.quote(self.store, self.settings, self.plan, static_only=True)
        self.assertFalse(quote["frozen"])
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(quote["estimate"]["pending_casting"], 3)
        self.assertEqual(quote["estimate"]["gpu_tasks"], 5)
        self.assertEqual(quote["estimate"]["model_calls"], 9)
        self.ledger()
        before = self.store.db.total_changes
        again = project_budget.quote(self.store, self.settings, self.plan, static_only=True)
        self.assertTrue(again["frozen"])
        self.assertEqual(self.store.db.total_changes, before)

    def test_funding_denied_before_any_casting_or_dispatch(self):
        for key, value in [("max_model_calls", 8), ("max_gpu_tasks", 4)]:
            with self.subTest(key=key):
                h = Harness(self.root / key)
                self.addCleanup(h.close)
                setattr(h.d.production_settings.autonomy, key, value)
                with self.assertRaises(AgentError) as caught:
                    h.run()
                self.assertEqual(caught.exception.problem["code"], "director_budget_exhausted")
                self.assertFalse(h.generations or h.reviews or h.decisions)
                self.assertEqual(h.d.budget.rows(), [])

    def test_only_explicit_project_confirmation_changes_effective_limits(self):
        app = self.desk()
        b = self.ledger()
        b.reserve("uncertain", {"model": 1})
        prior = b.snapshot()
        config = (self.root / "config.json").read_bytes()
        q = app.command("episode-budget", {})
        targets = {"max_model_calls": 121, "max_gpu_tasks": 61, "max_jobs": 151}
        request = {"scope": q["scope"], "targets": targets}
        offer = app.command("prepare-budget-increase", request)
        self.assertEqual(offer["increase"], dict.fromkeys(targets, 1))
        self.assertEqual(b.grants(), [])
        confirm = {"confirmation_id": offer["confirmation_id"], "confirmed": True}
        with self.assertRaises(AgentError):
            app.command("confirm-budget-increase", {**confirm, "confirmed": False})
        with self.assertRaises(AgentError):
            app.command("confirm-budget-increase", confirm)
        self.assertEqual(b.grants(), [])
        offer = app.command("prepare-budget-increase", request)
        confirm["confirmation_id"] = offer["confirmation_id"]
        app.command("confirm-budget-increase", confirm)
        with self.assertRaises(AgentError):
            app.command("confirm-budget-increase", confirm)
        restart = self.ledger()
        self.assertEqual(restart.policy, self.settings.autonomy.model_dump())
        self.assertEqual(restart.snapshot()["reserved"], prior["reserved"])
        self.assertEqual(restart.snapshot()["limits"]["max_model_calls"], 121)
        self.assertEqual(restart.job_limit(self.settings), 151)
        self.assertEqual(restart.grants()[0]["actor"], "user")
        self.assertEqual(len(restart.grants()), 1)
        self.assertEqual((self.root / "config.json").read_bytes(), config)
        unrelated = Budget(self.store, "unrelated", self.settings.autonomy)
        self.assertEqual(unrelated.snapshot()["limits"]["max_model_calls"], 120)
        self.assertEqual(unrelated.job_limit(self.settings), 150)
        self.assertFalse(app.busy)
        restart.reserve("remaining", {"model": 120})
        with self.assertRaises(AgentError):
            restart.reserve("too-much", {"model": 1})

    def test_invalid_or_outdated_grant_is_rejected(self):
        app = self.desk()
        b = self.ledger()
        scope = app.command("episode-budget", {})["scope"]
        for targets in ({}, {"max_jobs": True}, {"max_gpu_tasks": 59}, {"max_model_calls": 2001},
                        {"max_model_calls": 121.5}, {"allow_defective_delivery": True}, {"max_jobs": "200"}):
            with self.assertRaises((AgentError, ValueError)):
                app.command("prepare-budget-increase", {"scope": scope, "targets": targets})
        offer = app.command("prepare-budget-increase", {"scope": scope, "targets": {"max_jobs": 160}})
        b.reserve("new-work", {"model": 1})
        with self.assertRaises(AgentError):
            app.command("confirm-budget-increase", {"confirmation_id": offer["confirmation_id"], "confirmed": True})
        self.assertFalse(b.grants())
        self.assertEqual(b.job_limit(self.settings), 150)

    def test_project_jobs_grant_reaches_preflight_and_live_registration(self):
        self.settings.limits.max_jobs = 10
        app = self.desk()
        b = self.ledger()
        with self.assertRaises(AgentError):
            b.check_episode(self.settings, self.plan, static_only=True)
        forecast = app.command("episode-budget", {})
        self.assertEqual(forecast["estimate"]["shortfall"], 2)
        offer = app.command("prepare-budget-increase", {"scope": forecast["scope"], "targets": {"max_jobs": 12}})
        app.command("confirm-budget-increase", {"confirmation_id": offer["confirmation_id"], "confirmed": True})
        from manju_agent.engine import Production
        with contextlib.closing(Production(self.root, self.settings, simulated=True)) as p:
            p.director = Director(p)
            p.director.budget = self.ledger()
            self.assertEqual(p.director.budget.check_episode(self.settings, self.plan,
                                                            static_only=True)["shortfall"], 0)
            for n in range(12):
                p.ensure(self.pid, "rev", "image", str(n), {"seed": n})
            with self.assertRaises(AgentError) as caught:
                p.ensure(self.pid, "rev", "image", "over", {})
            self.assertEqual(caught.exception.problem["code"], "director_job_budget")
        self.assertEqual(self.store.job_count(self.pid, "rev"), 12)
        self.assertEqual(self.settings.limits.max_jobs, 10)

    def test_voice_admission_is_atomic_and_denied_slots_cost_no_characters(self):
        b = self.ledger()
        meter = VoiceUsage()
        def admit(n):
            try:
                meter.admit(b, f"voice-{n}", str(n), 4, 6)
                return True
            except AgentError:
                return False
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(admit, range(5))), 1)
        self.assertEqual(meter.used, 4)
        self.assertEqual(b.snapshot()["reserved"]["model"], 1)
        meter.admit(b, "receipt", "restored", 15, 6, recovering=True)
        self.assertEqual(meter.used, 4)
        b.reserve("used", {"model": 119})
        with self.assertRaises(AgentError):
            meter.admit(b, "too-expensive", "extra", 1, 6)
        self.assertEqual(meter.used, 4)

    def test_encoded_overrun_or_invalid_duration_cannot_be_adopted(self):
        clips = [{"shot_id": "a", "duration": 2.0}, {"shot_id": "b", "duration": 3.0}]
        self.assertEqual(check_duration(5, clips), 5)
        for duration in (5.001, float("inf"), float("nan"), -1):
            with self.assertRaises(AgentError):
                check_duration(5, clips, measured=duration)

    def test_fixed_adoption_settles_exactly_once_and_closes_parent(self):
        h = Harness(self.root / "fixed")
        self.addCleanup(h.close)
        h.d.decide_provider = None
        h.p.aliyun.ready = lambda *a: None
        self.assertEqual(h.run()["result_state"], "delivered")
        b = h.d.budget
        first = b.snapshot()
        self.assertEqual(first["gross_reserved"]["model"], 14)
        self.assertEqual(first["submitted"]["model"], 9)
        self.assertEqual(first["released_model"], 5)
        self.assertEqual(first["reserved"]["model"], 9)
        self.assertEqual(first["held"]["model"], 0)
        parent = next(iter(b.settled()))
        with self.assertRaises(AgentError):
            b.reserve("duplicate", {"model": 1}, parent=parent)
        h.d = Director(h.p, review_provider=h.review)
        self.assertEqual(h.run()["result_state"], "delivered")
        after = h.d.budget.snapshot()
        self.assertEqual(after["released_model"], 5)
        self.assertEqual(after["submitted"], first["submitted"])

    def test_unconfirmed_children_and_unknown_calls_remain_reserved(self):
        b = self.ledger()
        parent = b.bundle("held")
        b.reserve("unknown", {"model": 1}, parent=parent)
        self.assertEqual(b.snapshot()["held"]["model"], 2)
        self.assertFalse(b.settled())
        self.assertEqual(self.ledger().snapshot()["reserved"]["model"], 2)


class RouteCheckTests(unittest.TestCase):
    def test_workbench_uses_existing_plan_and_rechecks_after_route_switch(self):
        with temporary_workspace() as folder, forbid_inference():
            root = Path(folder)
            settings = Settings()
            workspace = DesktopWorkspace(root)
            project = workspace.prepare("route", "route story", 12, "9:16", True, settings)
            plan = facts_plan()
            plan.project_id = project.project_id
            project.plan_path = str(root / "plan.json")
            write_json(Path(project.plan_path), plan.model_dump())
            calls = []

            def invoke(root, args, on_line):
                calls.append(args)
                return 2, {}, "route probe"

            for static_only in (True, False):
                project.static_only = static_only
                DesktopWorker(workspace, project, "make", lambda *_: None, invoke=invoke).run()
                flags = cli.parser().parse_args(calls[-1])
                self.assertEqual(flags.command, "doctor")
                self.assertTrue(flags.for_production)
                self.assertEqual(flags.static_only, static_only)
                self.assertEqual(flags.strategy, project.production_strategy)
                self.assertEqual(read_json(flags.plan)["project_id"], project.project_id)
            self.assertEqual(len(calls), 2)

    def test_full_diagnostics_and_dynamic_route_still_reject_missing_video(self):
        root = Path(__file__).resolve().parents[1]
        settings = Settings()
        settings.aliyun.base_url = "https://fixture/api/v1"
        settings.aliyun.llm_model = "fixture"
        settings.aliyun.tts_model = "qwen-tts"
        settings.aliyun.voices = {"default": "sample"}
        settings.aliyun.api_key_env = "MANJU_OFFLINE_FIXTURE"
        settings.quality.vision_model = "fixture"
        settings.comfyui.video_workflow = "workflows/absent-video.json"
        plan = facts_plan()
        plan.shots[0].workflow_kind = "image_to_video"
        import os
        reports = []
        with forbid_inference(), patch.dict(os.environ, {"MANJU_OFFLINE_FIXTURE": "offline"}), \
                patch.object(ComfyClient, "preflight", lambda *args: None), \
                patch.object(httpx, "get", return_value=httpx.Response(200, request=httpx.Request("GET","http://127.0.0.1/"))), \
                patch.object(Media, "doctor", return_value=dict(subtitle_filter=True, h264_encoder=True, font_file_exists=True)), \
                patch.object(cli, "emit", reports.append):
            self.assertEqual(cli.doctor(root, settings), 2)
            self.assertEqual(cli.doctor(root, settings, for_production=True, plan=plan, static_only=True), 0)
            self.assertNotIn("first_frame", reports[-1]["required_routes"])
            self.assertEqual(cli.doctor(root, settings, for_production=True, plan=plan), 2)
            settings.quality.vision_model = ""
            self.assertEqual(cli.doctor(root, settings, for_production=True, strategy="autonomous"), 2)
            self.assertEqual(cli.doctor(root, settings, for_production=True, strategy="manual"), 0)
