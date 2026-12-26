"""Offline coverage for the desktop, CLI, policy and persisted production choices."""
import asyncio
import io
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from manju_agent import cli
from manju_agent.demo import demo_plan
from manju_agent.desktop import DesktopWorker
from manju_agent.director import Director, settings_fingerprint
from manju_agent.director_budget import Budget
from manju_agent.engine import Production
from manju_agent.generation import CloudOptions, Generation
from manju_agent.models import Settings
from manju_agent.production_cost import start_round, record_submission
from manju_agent.reconciliation import outstanding, reconcile
from manju_agent.review_scope import scopes
from manju_agent.store import Store
from manju_agent.util import AgentError, digest, read_json, write_json
from manju_agent.workbench import Workbench


class GenerationModeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "data/state.db"
        write_json(self.root / "config.json", Settings().model_dump())
        self.catalog = self.root / "cloud_models.json"
        self.options = CloudOptions.load(self.root)
        self.options.image_yuan_per_output = .11
        self.options.video_models[0].resolutions["480P"] = .23
        self.configure()
        self.app = Workbench(self.root, worker_factory=Mock(side_effect=AssertionError("unexpected worker")))
        self.local = {**self.app.form, "name":"测试", "story":"窗外亮起了灯。", "seconds":17, "aspect":"16:9"}
        self.cloud = {**self.local, "production_mode":"cloud", "image_model":self.options.image_model,
                      "video_model":self.options.video_model, "video_resolution":"480P", "audio_mode":"separate"}

    def configure(self):
        write_json(self.catalog, self.options.model_dump())

    def save(self, form):
        self.app.command("save_project", {"form":form})
        return self.app.project

    def planned(self):
        project = self.save({**self.cloud, "strategy":"manual"})
        plan = demo_plan()
        plan.project_id, plan.aspect_ratio = project.project_id, project.aspect
        plan.shots[0].workflow_kind = plan.shots[1].workflow_kind = "image_to_video"
        plan.shots[0].estimated_duration_seconds = 2.25
        plan.shots[1].estimated_duration_seconds = 3.5
        self.app._save_plan(plan)
        return project

    def test_new_and_unfinished_cloud_drafts_restore_without_executing(self):
        self.assertEqual(self.app.form["production_mode"], "local")
        self.app.command("draft", {**self.cloud, "video_model":"", "audio_mode":""})
        restored = Workbench(self.root)
        with patch("manju_agent.workbench.httpx.get") as network:
            restored.check_connection()
            state = restored.snapshot()
            network.assert_not_called()
        self.assertEqual(state["form"]["video_model"], "")
        self.assertTrue(state["generation_error"])
        self.assertIsNone(state["cost_estimate"])
        self.assertFalse(state["project_id"])
        self.assertFalse(state["busy"])

    def test_switch_and_new_keep_unsaved_scripts_across_restart(self):
        project = self.save(self.local)
        self.app.command("new", {})
        first = {**self.cloud, "name":"草稿一", "story":"唯一正文一"}
        self.app.command("draft", first)
        self.app.command("project", {"id":project.project_id})
        self.app.command("draft", {"story":"修改后正文二"})
        self.app.command("new", {})
        app = Workbench(self.root)
        drafts = {d["preview"]: d["id"] for d in app.command("script-drafts", {})["drafts"]}
        self.assertEqual(set(drafts), {"唯一正文一", "修改后正文二"})
        app.command("draft", {**self.local, "story":"当前正文三"})
        app.command("restore-draft", {"id":drafts["唯一正文一"]})
        self.assertIsNone(app.project)
        self.assertEqual(Workbench(self.root).form, first)
        self.assertEqual(len(app.command("script-drafts", {})["drafts"]), 3)
        self.assertEqual(Path(project.story_file).read_text(encoding="utf-8"), self.local["story"])
        app.command("project", {"id":project.project_id})
        app.command("new", {})
        self.assertEqual(len(app.command("script-drafts", {})["drafts"]), 3)

    def test_archive_failure_does_not_discard_editor_or_startup_form(self):
        self.app.command("draft", self.local)
        with patch("manju_agent.workbench.write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.app.command("new", {})
        self.assertEqual(self.app.form, self.local)
        self.assertEqual(Workbench(self.root).form, self.local)

    def test_local_submit_before_debounce_uses_explicit_form(self):
        self.app.command("draft", self.cloud)
        self.app.worker_factory = Mock()
        self.app.command("make", {"form":self.local})
        self.app.thread.join(3)
        self.assertEqual(self.app.worker_factory.call_args.args[1].production_mode, "local")
        self.assertTrue(self.app.project.generation_locked)

    def test_explicit_empty_new_project_stays_local_after_cloud_history(self):
        self.save(self.cloud)
        self.app.command("new", {})
        restored = Workbench(self.root)
        self.assertIsNone(restored.project)
        self.assertEqual(restored.form["production_mode"], "local")
        self.assertEqual(restored.form["story"], "")

    def test_project_mode_and_controls_round_trip_and_switch_independently(self):
        local = self.save(self.local)
        original = (self.app.workspace.directory/"projects"/(local.project_id+".json")).read_bytes()
        cloud = self.save({**self.cloud, "hd":True, "strategy":"casting_confirm"})
        self.assertNotEqual(local.project_id, cloud.project_id)
        self.assertEqual((cloud.width, cloud.height), (local.width, local.height))
        self.assertEqual(original, (self.app.workspace.directory/"projects"/(local.project_id+".json")).read_bytes())
        app = Workbench(self.root)
        self.assertEqual(app.project, cloud)
        self.assertTrue(app.snapshot()["current_form"])
        self.assertFalse(app.snapshot()["generation_locked"])
        self.assertTrue(app.form["hd"])
        self.assertEqual(app.form["strategy"], "casting_confirm")
        self.assertEqual(app.snapshot()["cost_estimate"]["total"], 3.91)
        for p in (local, cloud):
            app.command("project", {"id":p.project_id})
            self.assertEqual(Generation.read(p), Generation.read(app.form))
        app.command("draft", {"static_only":True})
        self.assertEqual(app.snapshot()["cost_estimate"]["seconds"], 0)
        self.assertEqual(app.project.production_mode, "cloud")

    def test_cloud_budget_uses_one_repair_in_existing_policy_across_restarts(self):
        project = self.save(self.cloud)
        frozen = project.production_settings(self.app.settings)
        self.assertEqual(self.app.settings.autonomy.max_repairs_per_shot, 2)
        self.assertEqual(frozen.autonomy.max_repairs_per_shot, 1)
        with closing(Store(self.db)) as store:
            budget = Budget(store, project.project_id, frozen.autonomy)
            budget.reserve("image", {"repair":1}, shot="s", problem="first")
        with closing(Store(self.db)) as store:
            budget = Budget(store, project.project_id, self.app.settings.autonomy)
            budget.reserve("first-video", {"gpu":1}, shot="s")
            with self.assertRaises(AgentError):
                budget.reserve("video", {"repair":1}, shot="s_p1", problem="second")
            budget.reserve("other", {"repair":1}, shot="next")

    def test_legacy_project_reads_without_migration_and_preserves_receipts(self):
        project = self.save(self.local)
        path = self.app.workspace.directory/"projects"/(project.project_id+".json")
        old = read_json(path)
        for key in (*Generation.model_fields, "generation_started", "max_repairs_per_shot"):
            old.pop(key)
        write_json(path, old)
        write_json(self.app.workspace.directory/"draft.json", {"project_id":project.project_id,
                   **{k:v for k,v in self.local.items() if k not in Generation.model_fields}})
        content = path.read_bytes()
        with closing(Store(self.db)) as store:
            jid = store.ensure(project.project_id, "original", "image", "s", {"prompt":"old"})
            store.update(jid, "unknown", prompt_id="old-id")
            job = store.get(jid)
        app = Workbench(self.root)
        state = app.snapshot()
        self.assertEqual(state["form"]["production_mode"], "local")
        self.assertTrue(state["current_form"] and state["generation_locked"])
        self.assertEqual(app.project.fingerprint, digest(["测试", "窗外亮起了灯。", 17.0, "16:9"]))
        self.assertEqual(path.read_bytes(), content)
        self.assertIsNone(state["production_cost"])
        with closing(Store(self.db)) as store:
            self.assertEqual(store.get(jid), job)

    def test_new_specs_are_separate_even_with_identical_input(self):
        first = self.save(self.cloud)
        second = self.save({**self.cloud, "video_resolution":"720P"})
        third = self.save({**self.cloud, "video_resolution":"720P",
                           "video_model":self.options.video_models[1].id, "audio_mode":"driving"})
        self.assertEqual(len({x.project_id for x in (first,second,third)}), 3)
        self.assertEqual(len({x.fingerprint for x in (first,second,third)}), 3)
        self.assertIsNone(self.app.snapshot()["cost_estimate"]["total"])
        with closing(Store(self.db)) as store:
            ids = {store.ensure(p.project_id,"rev","image","s",{"prompt":"same"}) for p in (first,second,third)}
            self.assertEqual(len(ids), 3)

    def test_unsupported_specs_and_injected_prices_never_authorize_or_replace_models(self):
        for delta in ({"video_model":self.options.video_models[-1].id, "audio_mode":"driving"},
                      {"video_resolution":"4K"}, {"audio_mode":"driving"}, {"image_model":"missing"},
                      {"video_model":""}, {"production_mode":"other"}):
            with self.subTest(delta=delta), self.assertRaises(AgentError):
                self.save({**self.cloud, **delta})
        self.assertFalse(self.app.workspace.history())
        self.save({**self.cloud, "video_yuan_per_second":0})
        self.assertEqual(self.app.snapshot()["cost_estimate"]["video_yuan_per_second"], .23)

    def test_configuration_controls_model_ids_prices_and_supported_resolutions(self):
        self.options.image_model = "new-still"
        self.options.video_model = self.options.video_models[0].id = "new-motion"
        self.options.video_models[0].resolutions = {"1080P":.17}
        self.options.video_resolution = "1080P"
        self.configure()
        self.save({**self.cloud, "image_model":"new-still", "video_model":"new-motion", "video_resolution":"1080P"})
        self.assertEqual(self.app.snapshot()["cost_estimate"]["total"], 2.89)
        for rate in (-1, True, 0, "0.17"):
            self.options.video_models[0].resolutions = {"1080P":rate}
            write_json(self.catalog, self.options.model_dump(warnings=False))
            self.assertIsNone(self.app.snapshot()["cloud_options"])
            self.assertIn("cloud_models.json", self.app.snapshot()["generation_error"])
        self.app.command("new", {})
        self.assertEqual(self.save(self.local).production_mode, "local")

    def test_price_change_updates_quote_not_identity_review_scope_or_history(self):
        project = self.save(self.cloud)
        pid, identity = project.project_id, project.fingerprint
        settings = Settings.load(self.root)
        before = (settings.model_dump(), settings_fingerprint(settings), scopes(settings))
        with closing(Store(self.db)) as store:
            rid = start_round(store, pid, image_yuan_per_output=.11, video_yuan_per_second=.23)
            payload = {"provider":"aliyun", **Generation.read(project).model_dump()}
            jid = store.ensure(pid,"rev","video","s",payload)
            store.begin(jid)
            record_submission(store,jid,rid)
            store.update(jid,"queued",prompt_id="task1")
            store.update(jid,"succeeded",result={"cloud_usage":{"billed_seconds":4}})
        self.options.video_models[0].resolutions["480P"] = .51
        self.configure()
        self.assertEqual(self.save(self.cloud).project_id, pid)
        self.assertEqual(self.app.project.fingerprint, identity)
        state = Workbench(self.root).snapshot()
        self.assertEqual(state["production_cost"]["total"], .92)
        self.assertEqual(state["cost_estimate"]["total"], 8.67)
        with closing(Store(self.db)) as store:
            self.assertEqual(store.ensure(pid,"rev","video","s",payload), jid)
            self.assertEqual(store.get(jid)["attempts"], 1)
        loaded = Settings.load(self.root)
        self.assertEqual(before, (loaded.model_dump(), settings_fingerprint(loaded), scopes(loaded)))
        self.options.image_model = "different"
        self.configure()
        state = self.app.snapshot()
        self.assertTrue(state["generation_error"])
        self.assertIsNone(state["cost_estimate"])
        self.assertEqual(state["production_cost"]["total"], .92)

    def test_locked_copy_keeps_plan_and_uses_shot_estimates_only_for_current_form(self):
        p = self.planned()
        plan = Path(p.plan_path).read_bytes()
        state = self.app.snapshot()
        self.assertTrue(state["generation_locked"])
        self.assertEqual(state["cost_estimate"]["total"], 1.94)
        self.app.command("draft", {"seconds":21})
        self.assertFalse(self.app.snapshot()["cost_estimate"]["planned"])
        with self.assertRaises(AgentError):
            self.app.command("draft", self.local)
        with self.assertRaises(AgentError):
            self.save(self.local)
        self.app.command("copy_script", {"form":self.app.form})
        self.assertIsNone(self.app.project)
        self.assertEqual(self.app.form["story"], self.local["story"])
        self.assertNotEqual(self.save(self.local).project_id, p.project_id)
        self.assertEqual(Path(p.plan_path).read_bytes(), plan)
        self.app.command("project", {"id":p.project_id})
        self.assertEqual(self.app.project, p)

    def test_cloud_restart_blocks_resume_retake_cast_and_recovery_before_side_effects(self):
        project = self.planned()
        original = Path(project.plan_path).read_bytes()
        factory = Mock()
        app = Workbench(self.root, worker_factory=factory)
        with patch("manju_agent.workbench.release_failed_cast") as release:
            for action in ("doctor","make","plan","render","keyframes","enhance","resume-preview",
                           "confirm-resume","regenerate","regenerate-video","regenerate-voice","regenerate-upscale",
                           "generate-look","retry-plan","reconcile-job","resume-original","resolve-references"):
                with self.subTest(action=action), self.assertRaisesRegex(AgentError, "全云端制作"):
                    app.command(action, {"shot_id":"S001","character_id":"C001","form":self.local})
            factory.assert_not_called()
            release.assert_not_called()
        self.assertFalse(app.busy)
        self.assertEqual(original, Path(project.plan_path).read_bytes())
        self.assertEqual(app.project, project)
        self.assertFalse(self.db.exists())

    def test_worker_director_and_manual_engine_block_cloud_before_dispatch(self):
        project = self.planned()
        events, invoke = Mock(), Mock()
        DesktopWorker(self.app.workspace,project,"make",events,invoke=invoke).run()
        invoke.assert_not_called()
        self.assertEqual(events.call_args_list[0].args[0], "failed")
        self.assertEqual(events.call_args_list[-1].args[0], "finished")
        plan = self.app._plan()
        with closing(Production(self.root, self.app.settings, simulated=True)) as production:
            director = Director(production)
            director.plan = plan
            for future in (director.run(plan),director.generate_look(None,None,"test",0),production.render(plan)):
                with self.assertRaisesRegex(AgentError, "全云端制作"):
                    asyncio.run(future)
            self.assertEqual(production.store.listing(project.project_id), [])

    def test_cli_blocks_before_clients_or_jobs_even_if_mode_flag_is_omitted(self):
        p = self.planned()
        loose = self.root/"loose.json"
        write_json(loose,{**demo_plan().model_dump(), "production_mode":"cloud"})
        with patch("manju_agent.cli.Production") as production, patch("manju_agent.cli.AliyunClient") as client:
            for args in (["plan","--story",p.story_file,"--project",p.project_id],
                         ["render","--plan",p.plan_path],["doctor","--plan",p.plan_path],
                         ["resume","--project",p.project_id,"--production-mode","local"],
                         ["regenerate-line","--project",p.project_id,"--line","L001"],
                         ["regenerate-shot","--project",p.project_id,"--shot","S001"],
                         ["render","--plan",str(loose)],["doctor","--production-mode","cloud"]):
                err = io.StringIO()
                with self.subTest(command=args[0]), redirect_stderr(err), redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["--root",str(self.root),*args]),1)
                    self.assertIn("cloud_generation_unavailable",err.getvalue())
            client.assert_not_called()
            production.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_cloud_task_never_reaches_comfy_even_without_desktop_metadata(self):
        with closing(Store(self.db)) as store, patch("manju_agent.reconciliation.ComfyClient") as client:
            jid = store.ensure("orphan", "rev", "video", "s", {"provider":"aliyun"})
            store.begin(jid)
            store.update(jid, "queued", prompt_id="cloud-task")
            row = next(outstanding(self.root, store, "orphan"))
            data = {"project_id":"orphan", **{k:row[k] for k in ("scope","job_id","attempt")}}
            with self.assertRaisesRegex(AgentError, "百炼任务"):
                reconcile(self.root, store, self.app.settings, "orphan", data)
            client.assert_not_called()
            self.assertEqual(store.get(jid)["state"], "queued")
