"""第三阶段的所有账户回执均在本机模拟，禁止真实网络。"""
from contextlib import redirect_stderr, redirect_stdout, closing
from io import StringIO
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

import httpx

from manju_agent import cli, cloud_auth
from manju_agent.cloud_preflight import cloud_check, require_scope, saved_project
from manju_agent.desktop import DesktopWorkspace
from manju_agent.generation import CloudOptions
from manju_agent.media import Media
from manju_agent.models import Settings
from manju_agent.offline_guard import forbid_inference
from manju_agent.store import Store
from manju_agent.util import AgentError, write_json
from manju_agent.workbench import Workbench
from manju_agent.workflows import Workflow
from test_pipeline import temporary_workspace


class CloudPreflightTests(unittest.TestCase):
    def setUp(self):
        blocked = self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse, blocked)
        self.root = Path(self.enterContext(temporary_workspace(prefix="check-"))).resolve()
        source = self.root / "input.txt"
        source.write_text("本地合成测试剧本。", encoding="utf-8")
        self.settings = s = Settings()
        s.aliyun.api_key_env = "MANJU_MOCK_CLOUD_KEY"
        s.aliyun.base_url = "https://unit.cn-beijing.maas.aliyuncs.com/api/v1"
        s.aliyun.llm_model, s.quality.vision_model = "writer", "vision"
        s.aliyun.tts_model, s.aliyun.voices = "cosyvoice-v2", {"default": "unit"}
        write_json(self.root / "config.json", s.model_dump())
        self.enterContext(patch.dict(os.environ, {s.aliyun.api_key_env: "sk-unit-test-only"}))
        self.doctor = self.enterContext(patch.object(Media, "doctor", return_value={
            "h264_encoder": True, "subtitle_filter": True, "font_file_exists": True}))
        self.probe = self.enterContext(patch.object(cloud_auth, "probe_access", return_value=[
            dict(name="鉴权", status="ok", message="离线模拟")]))
        self.provider = self.enterContext(patch.object(cloud_auth, "create_client", side_effect=AssertionError))
        code, result = self.command("cloud-prepare", "--name", "测试", "--story", str(source),
                                    "--seconds", "12", "--aspect", "16:9")
        self.assertEqual(code, 0, result)
        self.pid = json.loads(result)["project_id"]
        self.p = saved_project(self.root, self.pid)
        self.workspace = DesktopWorkspace(self.root)
        self.assertFalse(self.p.generation_locked or self.probe.called)
        self.addCleanup(self.provider.assert_not_called)

    def command(self, *args):
        output = StringIO()
        with redirect_stderr(output), redirect_stdout(output):
            rc = cli.main(["--root", str(self.root), *args])
        self.assertNotIn("sk-unit-test-only", output.getvalue())
        return rc, output.getvalue()

    def test_doctor_only_queries_models_and_never_writes_jobs(self):
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        rc, output = self.command("doctor", "--production-mode", "cloud", "--project", self.pid)
        self.assertEqual(rc, 0, output)
        result = json.loads(output)
        self.assertTrue(result["ok"] and result["scope"])
        self.assertNotIn("本地合成测试剧本", output)
        self.assertEqual(result["max_repairs_per_shot"], 1)
        self.assertEqual(result["estimate"]["total"], 3.60)
        self.assertIsNone(result["estimate"]["images"])
        self.assertEqual(self.probe.call_args.args[1], ["writer", "vision", "cosyvoice-v2",
                                                      self.p.image_model, self.p.video_model])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_cloud_make_preserves_spec_lock_after_unconfirmed_planning_and_retry(self):
        from manju_agent.desktop import DesktopWorker
        from manju_agent.util import UnknownSubmission

        def invoke(root, args, on_line):
            # Execute the child CLI against the same isolated disk state as the parent.
            rc, output = self.command(*args)
            return rc, json.loads(output) if not rc else None, output

        rc, report = self.command("doctor", "--production-mode", "cloud", "--project", self.pid)
        self.assertEqual(rc, 0, report)
        scope = json.loads(report)["scope"]
        with patch("manju_agent.desktop.DesktopWorker",
                   side_effect=lambda *a, **kw: DesktopWorker(*a, invoke=invoke, **kw)), \
                patch.object(cli.AliyunClient, "plan", side_effect=UnknownSubmission("模拟规划回执丢失")) as plan:
            for _ in range(2):
                rc, output = self.command("cloud-make", "--project", self.pid, "--confirm-cloud", scope)
                self.assertEqual(rc, 1, output)
                saved = saved_project(self.root, self.pid)
                plan.assert_called_once()
                self.assertFalse(saved.plan_path)
                self.assertTrue(saved.generation_started and saved.generation_locked, output)
                with closing(Store(self.root / "data/state.db", read_only=True)) as store:
                    self.assertEqual(store.db.execute("SELECT state FROM jobs WHERE kind='story'").fetchone()[0],
                                     "unknown")
        with self.assertRaisesRegex(AgentError, "项目已开始制作"):
            self.workspace.prepare(saved.name, "修改后的剧本", saved.seconds, saved.aspect, False,
                                   self.settings, previous=saved, generation={"production_mode": "local"}, draft=True)

    def test_cloud_make_invalid_confirmation_does_not_lock_an_unsubmitted_draft(self):
        scope = cloud_check(self.root, self.settings, self.pid)["scope"]
        rc, _ = self.command("cloud-make", "--project", self.pid, "--confirm-cloud", scope + "-stale")
        self.assertEqual(rc, 1)
        self.assertFalse(saved_project(self.root, self.pid).generation_locked)
        self.assertFalse((self.root / "data/state.db").exists())

    def test_missing_credentials_or_media_no_network_no_scope(self):
        with patch.dict(os.environ, {"DASHSCOPE_LOGGING_LEVEL": "debug"}):
            self.assertFalse(cloud_check(self.root, self.settings, self.pid)["ok"])
        with patch.dict(os.environ, {self.settings.aliyun.api_key_env: ""}):
            result = cloud_check(self.root, self.settings, self.pid)
            self.assertFalse(result["ok"] or result["scope"])
        self.doctor.return_value["subtitle_filter"] = False
        self.assertFalse(cloud_check(self.root, self.settings, self.pid)["ok"])
        self.probe.assert_not_called()

    def test_project_mismatch_and_unsupported_inputs_stop_locally(self):
        for key, value in (("static_only", True), ("hd", True), ("production_strategy", "manual"),
                           ("max_repairs_per_shot", 2), ("plan_path", str(self.root / "input.txt")),
                           ("story_file", str(self.root / "input.txt")), ("fingerprint", "changed")):
            with self.subTest(key=key), patch.object(self.p, key, value):
                self.workspace.save(self.p)
                self.assertFalse(cloud_check(self.root, self.settings, self.pid)["ok"])
        self.workspace.save(self.p)
        options = CloudOptions.load(self.root)
        options.image_yuan_per_output = None
        self.assertFalse(cloud_check(self.root, self.settings, self.pid, options=options)["ok"])
        self.probe.assert_not_called()

    def test_changed_policy_script_or_config_cannot_reuse_confirmation(self):
        scope = cloud_check(self.root, self.settings, self.pid)["scope"]
        with patch.object(self.settings.aliyun, "llm_model", "other"):
            with self.assertRaises(AgentError):
                require_scope(self.root, self.settings, self.pid, scope, probe=True)
        with patch.object(self.p, "max_repairs_per_shot", 0):
            self.workspace.save(self.p)
            with self.assertRaises(AgentError):
                require_scope(self.root, self.settings, self.pid, scope, probe=True)
        self.workspace.save(self.p)
        Path(self.p.story_file).write_text("剧本已改", encoding="utf-8")
        with self.assertRaises(AgentError):
            require_scope(self.root, self.settings, self.pid, scope, probe=True)
        self.probe.assert_called_once()

    def test_cli_rejects_unrelated_script_settings_wrong_mode_and_bulk_retry(self):
        scope = cloud_check(self.root, self.settings, self.pid)["scope"]
        args = ["plan", "--project", self.pid, "--confirm-cloud", scope, "--story", self.p.story_file,
                "--seconds", "12", "--aspect", "16:9"]
        for extra in ([], ["--production-mode", "local"], ["--production-mode", "cloud", "--retry-unknown"],
                      ["--production-mode", "cloud", "--seconds", "11"],
                      ["--production-mode", "cloud", "--strategy", "manual"],
                      ["--production-mode", "cloud", "--story", str(self.root / "input.txt")]):
            with self.subTest(extra=extra):
                rc, output = self.command(*args, *extra)
                self.assertEqual(rc, 1)
                self.assertIn("cloud_generation_unavailable", output)
        self.probe.assert_called_once()
        self.assertFalse((self.root / "data/state.db").exists())
        self.assertFalse(saved_project(self.root, self.pid).generation_started)

    def test_simulation_cannot_be_promoted_to_paid_project(self):
        with closing(Store(self.root / "data/state.db")) as store:
            store.ensure(self.pid, "test", "image", "shot", {"provider": "aliyun", "simulated": True})
        result = cloud_check(self.root, self.settings, self.pid)
        self.assertFalse(result["ok"])
        self.assertIn("模拟", result["checks"][-1]["message"])
        self.probe.assert_not_called()

    def test_other_window_cannot_replay_or_change_confirmed_form(self):
        app = Workbench(self.root)
        reply = app.command("cloud-check", {"project_id": self.pid})
        self.assertTrue(reply["ok"])
        other = Workbench(self.root)
        for desk, form in ((other, other.form), (app, {**app.form, "hd": True}),
                           (app, {**app.form, "name": "其他"})):
            with self.assertRaises(AgentError):
                desk.command("make", {"cloud_scope": reply["scope"], "form": form})
            self.assertFalse(desk.busy)
        self.assertFalse(saved_project(self.root, self.pid).generation_locked)

    def test_catalog_rates_follow_saved_model_and_resolution_without_switching(self):
        prepare = ["cloud-prepare", "--name", "规格", "--story", str(self.root / "input.txt"),
                   "--seconds", "12", "--aspect", "16:9"]
        for model, rates in (("wan3.0-video", {"480P": .30, "720P": .60, "1080P": 1.20}),
                             ("wan2.7-i2v", {"720P": .60, "1080P": 1.00}),
                             ("wan2.6-i2v-flash", {"720P": .30, "1080P": .50})):
            for resolution, rate in rates.items():
                rc, output = self.command(*prepare, "--video-model", model, "--video-resolution", resolution)
                self.assertEqual(rc, 0, output)
                draft = json.loads(output)
                self.assertEqual((draft["image_yuan_per_output"], draft["video_yuan_per_second"]), (.20, rate))
                project = saved_project(self.root, draft["project_id"])
                self.assertEqual((project.video_model, project.video_resolution), (model, resolution))
                report = cloud_check(self.root, self.settings, project.project_id)
                if project.audio_mode == "driving":
                    self.assertIn("驱动音频", draft["live_blocker"])
                    self.assertFalse(report["ok"] or report["scope"])
                    app = Workbench(self.root)
                    app.command("project", {"id": project.project_id})
                    quote = app.snapshot()["cost_estimate"]
                    self.assertIsNone(quote["total"])
                    self.assertAlmostEqual(quote["reference_total"], 12 * rate)
                else:
                    self.assertTrue(report["ok"], report)
                    self.assertIn(resolution, report["checks"][0]["message"])
                    self.assertAlmostEqual(report["estimate"]["total"], 12 * rate)
        for model, resolution in (("wan2.7-i2v", "480P"), ("missing", "720P"), ("wan3.0-video", "4K")):
            self.assertEqual(self.command(*prepare, "--video-model", model, "--video-resolution", resolution)[0], 1)
        self.assertEqual(self.probe.call_count, 3)

    def test_custom_catalog_reprices_and_missing_rate_blocks_without_probe(self):
        options = CloudOptions.load(self.root)
        options.video_model = options.video_models[0].id = "new-motion"
        options.image_model = "new-image"
        options.video_resolution = "1080P"
        options.video_models[0].resolutions = {"1080P": .17}
        write_json(self.root / "cloud_models.json", options.model_dump())
        rc, output = self.command("cloud-prepare", "--name", "配置", "--story", str(self.root / "input.txt"),
                                  "--seconds", "12", "--aspect", "16:9")
        self.assertEqual(rc, 0, output)
        pid = json.loads(output)["project_id"]
        result = cloud_check(self.root, self.settings, pid)
        self.assertEqual(result["models"][-2:], ["new-image", "new-motion"])
        self.assertEqual(result["estimate"]["total"], 2.04)
        options.video_models[0].resolutions["1080P"] = None
        self.assertFalse(cloud_check(self.root, self.settings, pid, options=options)["ok"])
        self.probe.assert_called_once()

    def test_unavailable_probe_does_not_grant_or_rescue_a_denial(self):
        app = Workbench(self.root)
        previous = app.command("cloud-check", {"project_id": self.pid})["scope"]
        unavailable = dict(status="error", name="权限", message="查询不可用", unverified=True)
        self.probe.side_effect = lambda *_: [unavailable.copy()]
        with self.assertRaises(AgentError):
            require_scope(self.root, app.settings, self.pid, previous, probe=True)
        report = app.command("cloud-check", {"project_id": self.pid})
        self.assertTrue(report["permission_unverified"])
        self.assertEqual(report["checks"][-1]["status"], "warning")
        scope = report["scope"]
        self.assertNotEqual(scope, previous)
        with self.assertRaises(AgentError):
            require_scope(self.root, app.settings, self.pid, scope, probe=True)
        for flag in (False, 1, "true"):
            with self.assertRaises(AgentError):
                app.command("make", {"cloud_scope": scope, "accept_unverified": flag})
        rc, output = self.command("cloud-make", "--project", self.pid, "--confirm-cloud", scope)
        self.assertEqual(rc, 1, output)
        self.assertIn("--accept-unverified", output)
        self.assertFalse(app.busy or app.thread)
        self.probe.side_effect = lambda *_: [dict(status="error", name="权限", message="403"), unavailable.copy()]
        self.assertFalse(cloud_check(self.root, self.settings, self.pid)["scope"])
        with self.assertRaisesRegex(AgentError, "403"):
            require_scope(self.root, app.settings, self.pid, scope, probe=True, accept_unverified=True)

    def test_cloud_output_follows_the_selected_short_edge_without_changing_local_settings(self):
        from manju_agent.desktop import frame_dimensions
        for size, long_edge in ((480, 854), (720, 1280), (1080, 1920)):
            for aspect, expected in (("9:16", (size, long_edge)), ("16:9", (long_edge, size)), ("1:1", (size, size))):
                project = self.workspace.prepare("尺寸", "镜头。", 7, aspect, False, self.settings,
                    generation={**self.p.__dict__, "video_resolution": f"{size}P"})
                self.assertEqual((project.width, project.height), expected)
                restored = saved_project(self.root, project.project_id)
                with patch.object(self.settings.media, "width", 360):
                    local = frame_dimensions("9:16", self.settings)
                    media = restored.production_settings(self.settings).media
                    self.assertEqual((media.width, media.height), expected)
                    self.assertEqual(frame_dimensions("9:16", self.settings), local)
        self.probe.assert_not_called()

    def test_upscale_check_is_read_only_and_does_not_authorize_or_consume_cloud_actions(self):
        app = Workbench(self.root)
        manifest = Path(__file__).resolve().parents[1] / self.settings.upscale.workflow
        self.settings.upscale.workflow = str(manifest)
        self.assertFalse(self.settings.upscale.enabled)
        write_json(self.root / "config.json", self.settings.model_dump())
        info = {n["class_type"]: {} for n in Workflow(manifest).graph.values()}
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with patch.object(httpx.HTTPTransport, "handle_request", autospec=True,
                          return_value=httpx.Response(200, json=info)) as get, \
                patch.dict(os.environ, {self.settings.aliyun.api_key_env: ""}):
            result = app.command("upscale-check", {})
            self.assertTrue(result["ok"], result)
            self.assertIsNone(app.cloud_confirmation)
            get.assert_called_once()
            request = get.call_args.args[-1]
            self.assertEqual((request.method, request.url.path, request.content), ("GET", "/object_info", b""))
            with self.assertRaises(AgentError):
                app.command("doctor", {})
            with self.assertRaises(AgentError):
                app.command("upscale-check", {"comfy_url": "http://example.invalid"})
            get.assert_called_once()
        self.probe.assert_not_called()
        scope = app.command("cloud-check", {"project_id": self.pid})["scope"]
        self.assertTrue(scope)
        info["UNETLoader"] = {"input": {"required": {"unet_name": [["unrelated.safetensors"]]}}}
        with patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(200, json=info)):
            failed = app.command("upscale-check", {})
            self.assertFalse(failed["ok"])
            self.assertIn("缺少模型", failed["message"])
        with patch.object(httpx.HTTPTransport, "handle_request", side_effect=httpx.ConnectError("offline")):
            failed = app.command("upscale-check", {})
            self.assertFalse(failed["ok"])
            self.assertIn("ComfyUI", failed["message"])
        self.assertEqual(app.cloud_confirmation, scope)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_missing_upscale_workflow_explains_fix_without_requests(self):
        app = Workbench(self.root)
        self.assertIn("找不到工作流文件", app.routes["upscale"]["note"])
        self.assertNotIn("Errno", app.routes["upscale"]["note"])
        with patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError):
            reply = app.command("upscale-check", {})
            self.assertFalse(reply["ok"])
            self.assertIn("缺少工作流登记", reply["message"])
            self.assertFalse(app.busy)
        self.probe.assert_not_called()

    def test_upscale_check_releases_lock_for_snapshot_and_rejects_stale_config_changes(self):
        app = Workbench(self.root)
        manifest = Path(__file__).resolve().parents[1] / self.settings.upscale.workflow
        self.settings.upscale.workflow = str(manifest)
        write_json(self.root / "config.json", self.settings.model_dump())
        info = {n["class_type"]: {} for n in Workflow(manifest).graph.values()}
        scope = app.command("cloud-check", {"project_id": self.pid})["scope"]
        self.assertTrue(scope)

        # 1) While ComfyUI /object_info is slow, snapshot() must not block on Workbench.lock.
        entered, release = threading.Event(), threading.Event()
        replies = []

        def slow_info(transport, request):
            entered.set()
            self.assertTrue(release.wait(10))
            return httpx.Response(200, json=info)

        with patch.object(httpx.HTTPTransport, "handle_request", autospec=True, side_effect=slow_info):
            worker = threading.Thread(target=lambda: replies.append(app.command("upscale-check", {})))
            worker.start()
            self.assertTrue(entered.wait(5))
            snap = app.snapshot()
            self.assertEqual(snap["project_id"], self.pid)
            self.assertFalse(snap["busy"])
            release.set()
            worker.join(10)
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0]["ok"], replies[0])
        self.assertEqual(app.cloud_confirmation, scope)

        # 2) If config.json changes while the probe is in flight, never return a stale pass.
        entered.clear()
        release.clear()
        replies.clear()
        with patch.object(httpx.HTTPTransport, "handle_request", autospec=True, side_effect=slow_info):
            worker = threading.Thread(target=lambda: replies.append(app.command("upscale-check", {})))
            worker.start()
            self.assertTrue(entered.wait(5))
            updated = self.settings.model_copy(deep=True)
            updated.comfyui.base_url = "http://127.0.0.1:8199"
            write_json(self.root / "config.json", updated.model_dump())
            release.set()
            worker.join(10)
        self.assertEqual(len(replies), 1)
        self.assertFalse(replies[0]["ok"], replies[0])
        self.assertIn("重新检查", replies[0]["message"])
        self.assertEqual(app.cloud_confirmation, scope)

        # 3) If production becomes busy while the probe is in flight, never return a stale pass.
        entered.clear()
        release.clear()
        replies.clear()
        with patch.object(httpx.HTTPTransport, "handle_request", autospec=True, side_effect=slow_info):
            worker = threading.Thread(target=lambda: replies.append(app.command("upscale-check", {})))
            worker.start()
            self.assertTrue(entered.wait(5))
            with app.lock:
                app.busy = True
            release.set()
            worker.join(10)
        with app.lock:
            app.busy = False
        self.assertEqual(len(replies), 1)
        self.assertFalse(replies[0]["ok"], replies[0])
        self.assertIn("制作任务已开始", replies[0]["message"])
        self.assertEqual(app.cloud_confirmation, scope)

    def test_stale_workbench_save_cannot_rollback_disk_lock_or_delivery_pointers(self):
        app_a = Workbench(self.root)
        self.assertFalse(app_a.project.generation_locked)
        stale_copy = saved_project(self.root, self.pid)

        # Another window / CLI advances the disk project to locked with plan and output pointers.
        plan_file = self.root / "projects" / self.pid / "plan.json"
        out_file = self.root / "projects" / self.pid / "final.mp4"
        advanced = saved_project(self.root, self.pid)
        advanced.generation_started = True
        advanced.plan_path = str(plan_file)
        advanced.output_path = str(out_file)
        advanced.stage = "制作完成"
        self.workspace.save(advanced)

        with self.assertRaisesRegex(AgentError, "其他窗口|已开始制作"):
            app_a.command("save_project", {"form": app_a.form})
        with self.assertRaisesRegex(AgentError, "其他窗口|已开始制作"):
            self.workspace.prepare(stale_copy.name, app_a.form["story"], stale_copy.seconds, stale_copy.aspect,
                                   stale_copy.static_only, self.settings, previous=stale_copy,
                                   generation=app_a.form, draft=True)
        disk = saved_project(self.root, self.pid)
        self.assertTrue(disk.generation_started and disk.generation_locked)
        self.assertEqual((disk.plan_path, disk.output_path, disk.stage), (str(plan_file), str(out_file), "制作完成"))

    def test_cloud_hd_only_requires_delivery_and_cannot_authorize_generation(self):
        args = ["resume", "--production-mode", "cloud", "--project", self.pid]
        for flags in (["--hd-only"], ["--hd-only", "--confirm-cloud", "unrelated"], ["--hd"],
                      ["--hd-only", "--retry-unknown"], ["--hd-only", "--no-voice"]):
            rc, output = self.command(*args, *flags)
            self.assertEqual(rc, 1, output)
        self.probe.assert_not_called()
        self.assertFalse((self.root / "data/state.db").exists())
