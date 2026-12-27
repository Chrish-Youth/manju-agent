"""真实 Workbench、CLI、导演、成片和恢复流程，只在 SDK / HTTP 传输边界返回模拟回执。"""
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from manju_agent import cli
from manju_agent.desktop import DesktopWorker, final_json
from manju_agent.generation import CloudOptions
from manju_agent.offline_guard import forbid_inference
from manju_agent.store import Store
from manju_agent.util import AgentError, write_json
from manju_agent.workbench import Workbench
from test_cloud_chain import CloudEpisode
from test_directed_repair import eligible
from test_pipeline import temporary_workspace


class LiveCloudChainTests(unittest.TestCase):
    def setUp(self):
        blocked = self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse, blocked)
        self.root = Path(self.enterContext(temporary_workspace(prefix="live-")))
        self.episode = e = CloudEpisode(self.root)
        self.pid = e.project.project_id
        a = e.settings.aliyun
        a.tts_model, a.voices = "cosyvoice-v1", {"default": "longxiaochun"}
        write_json(self.root / "config.json", e.settings.model_dump())
        # Deliberate fixture prices, independent of the account catalogue.
        options = CloudOptions.load(self.root)
        options.image_yuan_per_output = 0.20
        options.video(e.project.video_model, "480P").resolutions["480P"] = 0.30
        write_json(self.root / "cloud_models.json", options.model_dump())
        self.marker = "sk-unit-test-only"
        self.enterContext(patch.dict(os.environ, {a.api_key_env: self.marker}))
        self.commands, self.permissions = [], []
        self.denied = None
        # Keep the real HTTPTransport type so the provider cannot take the simulated branch.
        mock = httpx.MockTransport(self.respond)
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", autospec=True,
                                       side_effect=lambda transport, req: mock.handle_request(req)))
        self.sdk = self.enterContext(patch("dashscope.MultiModalConversation.call", side_effect=self.reply))
        self.tts = self.enterContext(patch("dashscope.audio.tts_v2.SpeechSynthesizer"))
        self.tts.return_value.call.side_effect = self.voice
        self.tts.return_value.get_response.return_value = {"payload": {"usage": {}}}
        self.tts.return_value.get_last_request_id.return_value = "offline-voice"
        self.app = Workbench(self.root, worker_factory=partial(DesktopWorker, invoke=self.invoke))

    def respond(self, request):
        if request.url.host == "dashscope.aliyuncs.com":
            self.assertEqual(request.headers.get("authorization"), "Bearer " + self.marker)
        else:
            self.assertTrue(str(request.url).startswith(self.episode.host))
            self.assertNotIn("authorization", request.headers)
        if request.url.path == "/api/v1/models/permissions":
            self.assertEqual(request.method, "GET")
            model = request.url.params["model"]
            self.permissions.append(model)
            row = {"model": model, "permissions": {"inference": model != self.denied}}
            return httpx.Response(200, json={"success": True, "code": None,
                                            "output": {"total": 1, "permissions": [row]}})
        return self.episode.handle(request)

    def reply(self, **kwargs):
        self.assertEqual(kwargs["api_key"], self.marker)
        e = self.episode
        if sum(x["event"] == "planning" for x in e.trace) < 3:
            return e.planning_reply(**kwargs)
        content = kwargs["messages"][1]["content"]
        # Keyframe reviews put the image before the requirements, portraits do the reverse.
        context, = [json.loads(item["text"]) for item in content if item.get("text", "").startswith("{")]
        if "allowed_actions" in context:
            value = eligible(context)
        else:
            self.assertEqual(kwargs["model"], e.settings.quality.vision_model)
            self.assertTrue(any(item.get("image", "").startswith("data:image/") for item in content))
            value = e.review(context, [], [])
        choice = {"finish_reason": "stop", "message": {"content": [{"text": json.dumps(value)}]}}
        return {"status_code": 200, "request_id": "offline-review", "output": {"choices": [choice]}}

    def voice(self, text, **kwargs):
        # Only a silent WAV is returned. The regular CosyVoice adapter still creates its receipts.
        directory = self.root / ("silence-" + str(len(text)))
        directory.mkdir(exist_ok=True)
        return Path(self.episode.voice(SimpleNamespace(line_id=text), directory)["path"]).read_bytes()

    def invoke(self, root, arguments, on_line=lambda line: None):
        # Dispatch the real CLI in the worker thread so all transport patches apply.
        out = StringIO()
        keep_cancel = {"MANJU_DESKTOP_KEEP_CANCEL": "1"} if arguments[0] in {"plan", "render"} else {}
        with patch.dict(os.environ, keep_cancel), redirect_stdout(out), redirect_stderr(out):
            code = cli.main(["--root", str(root), *arguments])
        output = out.getvalue()
        for line in output.splitlines():
            on_line(line)
        self.assertNotIn(self.marker, output)
        reply = final_json(output)
        self.commands.append((arguments, code, reply))
        return code, reply, output

    def check(self):
        report = self.app.command("cloud-check", {"project_id": self.pid})
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["scope"])
        return report["scope"]

    def make(self, scope):
        self.app.command("make", {"cloud_scope": scope})
        self.app.thread.join(120)
        self.assertFalse(self.app.thread.is_alive())
        self.assertFalse(self.app.busy)

    def test_native_voice_planning_binding_and_audible_export(self):
        self.native_film(False)

    def test_native_alignment_static_reuse_and_hd(self):
        self.native_film(True)

    def test_no_audible_donor_and_asr_timeout_still_delivers_with_warnings(self):
        self.native_film(True, silent=True)

    def native_film(self, align, silent=False):
        import base64
        from manju_agent.util import digest
        from manju_agent.generation import Generation
        from manju_agent.cloud_preflight import require_scope
        from manju_agent.native_voice import sample_path
        e = self.episode
        project = self.app.project
        project.audio_mode = "native_locked"
        fields = Generation.read(project).model_dump()
        project.fingerprint = digest([project.name, Path(project.story_file).read_text(encoding="utf8").strip(),
                                      project.seconds, project.aspect, fields])
        self.app.form.update(fields)
        self.app.workspace.save(project)
        e.settings.aliyun.voices = {}
        e.settings.aliyun.tts_model = ""
        if align:
            e.settings.quality.asr_model = "offline-recognition"
            e.settings.quality.asr_max_calls = 2
            original = e.review
            def review(context, frames, refs):
                result = original(context, frames, refs)
                if context["stage"] == "video" and context["requirements"]["shot_id"] == "s1":
                    result.update(unexpected_overlay=True, decision="pass",
                        issues=[dict(code="unclear", evidence="底部出现字幕‘错误对白’", noncritical=True)])
                return result
            e.review = review
        write_json(self.root / "config.json", e.settings.model_dump())
        self.make(self.check())
        plan = self.app._plan()
        self.assertIsNotNone(plan, self.app.error)
        self.assertFalse(e.videos)
        self.assertFalse(self.tts.called)
        self.assertNotIn("cosyvoice-v1", self.permissions)
        self.assertFalse(self.app.command("cloud-check", {"project_id":self.pid})["ok"])
        def bind(cid, hz):
            wav = self.root / "tone.wav"
            e.media.run(["-f","lavfi","-i",f"sine=frequency={hz}:duration=3",wav])
            self.app.command("bind-voice",dict(character_id=cid,project_id=self.pid,
                              content=base64.b64encode(wav.read_bytes()).decode()))
        for cid in {line.speaker_id for line in plan.dialogue}:
            bind(cid, 330)
        old = self.check()
        bind(plan.dialogue[0].speaker_id, 440)
        with self.assertRaises(AgentError):
            require_scope(self.root,e.settings,self.pid,old)
        self.app = Workbench(self.root, worker_factory=partial(DesktopWorker, invoke=self.invoke))
        project = self.app.project
        self.assertTrue(all(c.get("voice_sample") for c in self.app.snapshot()["characters"] if c["needs_sample"]))
        scope = self.check()
        self.assertNotEqual(old, scope)
        calls = []
        def dispatch(transport, req):
            if req.url.path == "/api/v1/uploads":
                self.assertEqual(req.url.params["model"],"wan3.0-video")
                return httpx.Response(200,json={"data":dict(upload_host="https://test.oss-cn-beijing.aliyuncs.com",
                    upload_dir="test/private-path",policy="mockPolicy",signature="temporarySignature",
                    oss_access_key_id="temporary-id",x_oss_object_acl="private",x_oss_forbid_overwrite="true")})
            if req.url.host.startswith("test.oss-"):
                self.assertNotIn("authorization",req.headers)
                self.assertIn(b"RIFF",req.read())
                return httpx.Response(200)
            if req.url.path.endswith("video-synthesis"):
                self.assertEqual(req.headers["X-DashScope-OssResourceResolve"],"enable")
                calls.append(json.loads(req.read()))
            if req.url.path.endswith(".mp4"):
                path = self.root / (Path(req.url.path).stem + "-native.mp4")
                e.media.run(["-f","lavfi","-i","color=c=steelblue:s=480x854:r=30:d=4",
                             "-f","lavfi","-i","anullsrc=d=4" if silent else "sine=frequency=550:duration=4","-c:v","libx264","-c:a","aac",path])
                return httpx.Response(200,content=path.read_bytes(),headers={"Content-Type":"video/mp4"})
            return self.respond(req)
        receipts = iter([plan.dialogue[0].text, plan.dialogue[1].text+"多"])
        def recognize(client, model, path):
            self.assertEqual(path.stat().st_size, 4*16000*2)
            if silent:
                raise TimeoutError()
            return {"sentences":[dict(text=next(receipts),begin_time=1200,end_time=2800)]}
        asr = self.enterContext(patch("manju_agent.speech_audit.recognize",side_effect=recognize))
        with patch.object(httpx.HTTPTransport,"handle_request",new=dispatch):
            self.make(scope)
        self.assertTrue(project.output_path, (self.app.error,self.app.phase))
        self.assertFalse(self.tts.called)
        self.assertEqual(len(calls),3 if align else 2)
        for body in calls:
            self.assertEqual([m["type"] for m in body["input"]["media"]],["reference_image","reference_audio"])
            self.assertTrue(body["parameters"]["audio"])
            self.assertEqual(body["parameters"]["ratio"],project.aspect)
            self.assertEqual(body["parameters"]["duration"],4)
            self.assertIn("音色参考音频1",body["input"]["prompt"])
        self.assertTrue(all(any(line.text in b["input"]["prompt"] for b in calls) for line in plan.dialogue))
        with closing(Store(self.root/"data/state.db")) as store:
            jobs=store.listing(self.pid)
            self.assertFalse(any(j["kind"]=="tts" for j in jobs))
            self.assertNotRegex(str(jobs),r"oss://|temporarySignature|test/private-path")
        if silent:
            state = self.app.snapshot()
            self.assertTrue(state["output"])
            self.assertEqual(state["director"]["result_state"],"delivered_with_defects")
            self.assertEqual(asr.call_count,1)
            reports = state["director"]["native_speech"]
            self.assertEqual(reports["s1"]["reason"],"static_fallback_audio_missing")
            self.assertEqual(reports["s2"]["reason"],"recognition_failed")
            self.assertTrue(all(r["cues"][0]["timing"] == "estimated_native" for r in reports.values()))
            return
        result=e.media.run(["-i",project.output_path,"-af","volumedetect","-f","null","-"])
        import re
        self.assertGreater(float(re.search(r"max_volume: ([-.0-9]+) dB",result.stderr)[1]), -35)
        timeline = json.loads((Path(project.output_path).parent/"timeline.json").read_text(encoding="utf8"))
        self.assertTrue(all(c["native_policy"] == "wan_native" for c in timeline["clips"]))
        self.assertEqual(asr.call_count, 2 if align else 0)
        self.assertEqual([d["timing"] for d in timeline["dialogue"]], ["asr_aligned" if align else "estimated_native"]*2)
        if align:
            state = self.app.snapshot()
            self.assertEqual(state["director"]["fallback_shots"], ["s1"])
            self.assertEqual(timeline["clips"][0]["audio_origin"],"fallback_video_native")
            self.assertTrue(state["shots"][0]["native_audio"])
            self.assertEqual([d["start"] for d in timeline["dialogue"]],[1.2,5.2])
            self.assertEqual([d["text"] for d in timeline["dialogue"]],[l.text for l in plan.dialogue])
            self.assertEqual(state["director"]["native_speech"]["s2"]["status"],"speech_partial_mismatch")
            self.check_native_hd(state, timeline)
            self.assertEqual(asr.call_count,2)
        self.assertEqual(self.app.snapshot()["cost_estimate"]["seconds"],8)
        sha=project.voice_samples[plan.dialogue[0].speaker_id]
        sample_path(self.root,self.pid,sha).write_bytes(b"changed")
        self.assertFalse(self.app.command("cloud-check", {"project_id":self.pid})["ok"])

    def check_native_hd(self, state, timeline):
        import shutil
        from manju_agent.comfy import ComfyClient
        from manju_agent.media import artifact
        from manju_agent.util import read_json
        e = self.episode
        clips = {Path(c["path"]) for c in timeline["clips"]}
        folder = self.root / "workflows"
        folder.mkdir()
        for name in ("seedvr2-upscale.json", "seedvr2-upscale.api.json"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / "workflows" / name, folder / name)
        graph = read_json(folder / "seedvr2-upscale.api.json")
        models = Path(e.settings.comfyui.models_path)
        self.assertTrue(models.resolve().is_relative_to(self.root.resolve()))
        models.mkdir(exist_ok=True)
        for node in graph.values():
            for value in node["inputs"].values():
                if isinstance(value, str) and value.endswith(".safetensors"):
                    (models / Path(value).name).write_bytes(b"offline")
        supplied = []

        def render(jid, workflow, values, directory, *, source_video):
            supplied.append(source_video)
            self.assertIn(source_video, clips)
            self.assertEqual(values["multiplier"], 2)
            target = directory / "local.mp4"
            e.media.run(["-v", "error", "-i", source_video, "-vf", "scale=2*iw:2*ih", "-an",
                         "-c:v", "libx264", "-preset", "ultrafast", target])
            return {"path": str(target), "files": [artifact(target)]}

        routes = {"/object_info": {node["class_type"]: {"input": {}} for node in graph.values()},
                  "/system_stats": {"system": {}, "devices": []}}
        with patch.object(ComfyClient, "json", side_effect=routes.__getitem__), patch.object(ComfyClient, "run", side_effect=render):
            self.app.command("enhance", {"project_id": self.pid, "output": state["output"]})
            self.app.thread.join(120)
            self.assertFalse(self.app.busy or self.app.error, self.app.error)
        hd = self.app.snapshot()["director"]["hd"]
        result = read_json(Path(hd["path"]).parent / "timeline.json")
        self.assertEqual(result["dialogue"], timeline["dialogue"])
        self.assertEqual([c["native_audio"] for c in result["clips"]],[c["native_audio"] for c in timeline["clips"]])
        self.assertTrue(all(not e.media.has_audio(path) for path in supplied))
        self.assertTrue(e.media.has_audio(hd["path"]))

    def test_workbench_checks_permissions_then_cli_makes_real_branch_film(self):
        e = self.episode
        scope = self.check()
        self.assertEqual(set(self.permissions), {
            e.settings.aliyun.llm_model, e.settings.quality.vision_model,
            e.settings.aliyun.tts_model, e.project.image_model, e.project.video_model})
        self.assertFalse(e.trace or self.sdk.called or self.tts.called)
        self.make(scope)
        self.assertFalse(self.app.error, (self.app.error, self.commands[-1:]))
        self.assertEqual([(args[0], rc) for args, rc, _ in self.commands],
                         [("doctor", 0), ("plan", 0), ("render", 0)])
        for args, _, _ in self.commands:
            self.assertEqual(args[args.index("--production-mode") + 1], "cloud")
            if args[0] != "doctor":
                self.assertTrue(args[args.index("--confirm-cloud") + 1])
        film = self.commands[-1][2]
        self.assertEqual(film["result_state"], "delivered")
        self.assertEqual(film["delivery_audit"]["report"]["status"], "technical_passed")
        metrics = e.media.video_metrics(Path(film["path"]))
        self.assertEqual((metrics["width"], metrics["height"], metrics["audio_present"]), (480, 854, True))
        self.assertCountEqual(e.voices, ["请收好钥匙", "我拿到了"])
        self.assertEqual(len(e.reviews), 7)
        submitted = [x for x in e.trace if x["event"] == "POST"]
        self.assertEqual(len(submitted), 7)
        self.assertEqual([x["media"] for x in submitted if "media" in x], [["first_frame"]] * 2)
        with closing(Store(self.root / "data/state.db")) as store:
            rows = store.db.execute("SELECT kind,payload FROM jobs WHERE kind IN ('image','video','tts')")
            jobs = [(kind, json.loads(payload)["simulated"]) for kind, payload in rows]
            self.assertCountEqual(jobs, [(kind, False) for kind in ("image", "video", "tts")] * 2)
        state = Workbench(self.root).snapshot()
        self.assertTrue(state["output"] and state["director_current"])
        self.assertEqual(len(state["shots"]), 2)
        self.assertTrue(all(not s["stale"] and s["clip"] for s in state["shots"]))
        cost = state["production_cost"]
        self.assertEqual((cost["images"], cost["seconds"], cost["unknown"], cost["total"]), (5, 8, 0, 3.40))
        self.assertFalse((self.root / "workflows").exists())
        for path in self.root.rglob("*"):
            if path.suffix in {".json", ".txt", ".db", ".db-wal", ".log"}:
                self.assertFalse(self.marker.encode() in path.read_bytes(), path)

    def test_changed_rate_invalidates_confirmation_before_worker_creation(self):
        scope = self.check()
        options = CloudOptions.load(self.root)
        options.video(self.episode.project.video_model, "480P").resolutions["480P"] = 0.31
        write_json(self.root / "cloud_models.json", options.model_dump())
        with patch.object(self.app, "worker_factory") as factory:
            with self.assertRaises(AgentError):
                self.app.command("make", {"cloud_scope": scope})
            factory.assert_not_called()
        self.assertIsNone(self.app.thread)
        self.assertFalse(self.app.busy or self.commands or self.episode.trace or self.sdk.called or self.tts.called)
        self.assertNotEqual(self.check(), scope)

    def test_quotes_use_verified_voice_and_ignore_superseded_or_damaged_audio(self):
        from manju_agent.cloud_preflight import cloud_check
        from manju_agent.tts import tts_payload, voice_for
        e = self.episode
        plan = e.plan()
        line = plan.dialogue[0]
        e.settings.media.dialogue_lead_seconds = 1.0
        write_json(self.root / "config.json", e.settings.model_dump())
        app = Workbench(self.root)

        def check(seconds):
            report = cloud_check(self.root, app.settings, self.pid, probe=False)
            self.assertTrue(report["ok"], report)
            quote = app.snapshot()["cost_estimate"]
            self.assertEqual(quote, report["estimate"])
            self.assertEqual(quote["seconds"], seconds)
            self.assertAlmostEqual(quote["video_cost"], seconds * .30)

        check(8)  # Two 3.25 s shots before TTS.
        audio = e.voice(line, self.root)
        payload = tts_payload(e.settings, line.text, voice_for(e.settings, plan, line), line.emotion)
        with closing(Store(self.root / "data/state.db")) as store:
            key = store.ensure(self.pid, "older", "tts", line.line_id, payload)
            store.update(key, "succeeded", result=audio)
            check(9)  # First shot: ceil(1 s lead + 3 s audio + 0.3 s tail) = 5 s.
            line.generation += 1
            write_json(Path(e.project.plan_path), plan.model_dump())
            check(8)
            line.generation -= 1
            write_json(Path(e.project.plan_path), plan.model_dump())
            Path(audio["path"]).write_bytes(b"changed")
            check(8)
            self.assertEqual(store.get(key)["state"], "succeeded")
        self.assertFalse(self.sdk.called or self.tts.called or self.permissions)

    def test_missing_confirmation_or_revoked_video_access_stops_before_planning(self):
        scope = self.check()
        with self.assertRaises(AgentError):
            self.app.command("make", {})
        self.assertFalse(self.app.busy)
        self.permissions.clear()
        self.denied = self.episode.project.video_model
        try:
            self.make(scope)
        except AgentError:
            self.assertFalse(self.app.busy)
        else:
            self.assertTrue(self.app.error)
        self.assertIn(self.denied, self.permissions)
        self.assertFalse(self.episode.trace or self.sdk.called or self.tts.called)
        self.assertFalse(self.app.project.plan_path)
        self.denied = None
        with self.assertRaises(AgentError):
            self.app.command("make", {"cloud_scope": scope})

    def test_resume_cli_recovers_download_by_old_task_id(self):
        e = self.episode
        e.interrupt = "download"
        self.make(self.check())
        self.assertTrue(self.app.error)
        self.assertTrue(e.videos, (self.app.error, self.commands[-1:]))
        known = set(e.videos)
        with closing(Store(self.root / "data/state.db")) as store:
            rows = store.db.execute("SELECT prompt_id FROM jobs WHERE kind='video' AND state='unknown'")
            self.assertEqual({row[0] for row in rows}, known)
        before = self.app.snapshot()["production_cost"]
        e.interrupt = ""
        args = ["resume", "--project", self.pid, "--production-mode", "cloud", "--retry-failed"]
        rc, _, _ = self.invoke(self.root, args)
        self.assertNotEqual(rc, 0)
        self.assertEqual(known, set(e.videos))
        start = len(e.trace)
        rc, film, output = self.invoke(self.root, [*args, "--confirm-cloud", self.check()])
        self.assertEqual(rc, 0, output[-1200:])
        self.assertEqual(film["result_state"], "delivered")
        self.assertTrue(known <= set(e.videos))
        queried = {x["path"] for x in e.trace[start:] if x["event"] == "GET"}
        self.assertTrue({"/api/v1/tasks/" + task for task in known} <= queried)
        self.assertEqual((len(e.images), len(e.videos), len(e.voices)), (5, 2, 2))
        after = self.app.snapshot()["production_cost"]
        self.assertEqual(after["run_id"], before["run_id"])
        self.assertEqual((after["seconds"], after["unknown"], after["total"]), (8, 0, 3.40))

    def test_shared_host_probe_unavailable_needs_separate_confirmation_through_render(self):
        def dispatch(transport, request):
            if request.url.path == "/api/v1/models/permissions":
                self.permissions.append(request.url.params["model"])
                return httpx.Response(404)
            return self.respond(request)

        with patch.object(httpx.HTTPTransport, "handle_request", new=dispatch):
            reply = self.app.command("cloud-check", {"project_id": self.pid})
            self.assertTrue(reply["permission_unverified"] and reply["scope"])
            with self.assertRaises(AgentError):
                self.app.command("make", {"cloud_scope": reply["scope"]})
            self.assertFalse(self.sdk.called or self.episode.trace or self.commands)
            self.app.command("make", {"cloud_scope": reply["scope"], "accept_unverified": True})
            self.app.thread.join(120)
        self.assertFalse(self.app.busy or self.app.error, self.app.error)
        self.assertEqual(self.commands[-1][2]["result_state"], "delivered")
        self.assertEqual(len(self.permissions), 3)
        self.assertTrue(all("--accept-unverified" in args for args, _, _ in self.commands))

    def test_empty_authorized_lists_need_consent_and_cannot_mask_denial(self):
        from manju_agent.cloud_preflight import require_scope

        previous = self.check()
        models = {self.episode.project.image_model, self.episode.project.video_model}

        def dispatch(transport, request):
            self.assertEqual((request.method, request.url.path), ("GET", "/api/v1/models/permissions"))
            self.assertEqual(request.url.params["authorization_scope"], "AUTHORIZED")
            model = request.url.params["model"]
            if model in models and model != self.denied:
                return httpx.Response(200, json={"success": True, "output": {"total": 0, "permissions": []}})
            return self.respond(request)

        with patch.object(httpx.HTTPTransport, "handle_request", new=dispatch):
            report = self.app.command("cloud-check", {"project_id": self.pid})
            self.assertTrue(report["ok"] and report["permission_unverified"])
            warnings = [c for c in report["checks"] if c.get("unverified")]
            self.assertEqual({c["name"] for c in warnings}, {"模型权限 · " + m for m in models})
            self.assertTrue(all(c["status"] == "warning" and "列表为空" in c["message"] for c in warnings))
            scope = report["scope"]
            rc, cli_report, _ = self.invoke(self.root, ["doctor", "--production-mode", "cloud", "--project", self.pid])
            self.assertEqual((rc, cli_report["scope"]), (0, scope))
            with self.assertRaises(AgentError):
                self.app.command("make", {"cloud_scope": scope})
            with self.assertRaises(AgentError):
                require_scope(self.root, self.app.settings, self.pid, previous, probe=True)
            require_scope(self.root, self.app.settings, self.pid, scope, probe=True, accept_unverified=True)
            self.denied = self.episode.project.video_model
            self.assertFalse(self.app.command("cloud-check", {"project_id": self.pid})["scope"])
            with self.assertRaises(AgentError):
                require_scope(self.root, self.app.settings, self.pid, scope, probe=True, accept_unverified=True)
        self.assertFalse(self.sdk.called or self.tts.called or self.episode.trace)

    def test_cloud_original_survives_optional_local_hd_without_credentials(self):
        import shutil
        from manju_agent.comfy import ComfyClient
        from manju_agent.media import artifact
        from manju_agent.util import file_hash, read_json
        e = self.episode
        e.settings.media.width, e.settings.media.height = 720, 1280
        e.settings.upscale.enabled = True
        write_json(self.root / "config.json", e.settings.model_dump())
        self.make(self.check())
        self.assertFalse(self.app.error, self.app.error)
        state = self.app.snapshot()
        self.assertEqual(state["direct_size"], [480, 854])
        self.assertFalse(state.get("hd_output"))
        direct = Path(self.app.project.output_path)
        original = file_hash(direct)
        clips = {Path(c["path"]) for c in read_json(direct.parent / "timeline.json")["clips"]}
        permissions, trace = self.permissions.copy(), e.trace.copy()
        self.sdk.reset_mock()
        self.tts.reset_mock()
        os.environ.pop(e.settings.aliyun.api_key_env)
        command = ["resume", "--production-mode", "cloud", "--project", self.pid, "--hd-only"]
        self.assertEqual(self.invoke(self.root, command)[0], 1)  # No local workflow installed.
        self.assertEqual(self.app.snapshot()["output"], state["output"])
        with self.assertRaises(AgentError):
            self.app.command("enhance", {"project_id": self.pid, "output": "old-cut"})

        folder = self.root / "workflows"
        folder.mkdir()
        for name in ("seedvr2-upscale.json", "seedvr2-upscale.api.json"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / "workflows" / name, folder / name)
        graph = read_json(folder / "seedvr2-upscale.api.json")
        models = Path(e.settings.comfyui.models_path)
        self.assertTrue(models.resolve().is_relative_to(self.root.resolve()))
        models.mkdir(exist_ok=True)
        for node in graph.values():
            for value in node["inputs"].values():
                if isinstance(value, str) and value.endswith(".safetensors"):
                    (models / Path(value).name).write_bytes(b"offline")
        supplied = []

        def render(jid, workflow, values, directory, *, source_video):
            supplied.append(source_video)
            self.assertIn(source_video, clips)
            self.assertEqual(values["multiplier"], 2)
            target = directory / "local.mp4"
            e.media.run(["-v", "error", "-i", source_video, "-vf", "scale=2*iw:2*ih", "-an",
                         "-c:v", "libx264", "-preset", "ultrafast", target])
            return {"path": str(target), "files": [artifact(target)]}

        routes = {"/object_info": {node["class_type"]: {"input": {}} for node in graph.values()},
                  "/system_stats": {"system": {}, "devices": []}}
        with patch.object(ComfyClient, "json", side_effect=routes.__getitem__), patch.object(ComfyClient, "run", side_effect=render):
            self.app.command("enhance", {"project_id": self.pid, "output": state["output"]})
            self.app.thread.join(120)
            self.assertFalse(self.app.busy or self.app.error, self.app.error)
            self.assertEqual(self.invoke(self.root, command)[0], 0)
        self.assertCountEqual(supplied, clips)
        after = Workbench(self.root).snapshot()
        self.assertEqual((after["output"], after["direct_size"]), (state["output"], [480, 854]))
        self.assertEqual(after["hd_size"], [960, 1708])
        self.assertNotEqual(after["hd_output"], after["output"])
        self.assertEqual(file_hash(direct), original)
        self.assertEqual(after["production_cost"], state["production_cost"])
        self.assertEqual((self.permissions, e.trace), (permissions, trace))
        self.assertFalse(self.sdk.called or self.tts.called)

    def test_cloud_static_fallback_hd_clip_marks_is_video_without_changing_fallback_or_legacy_hd(self):
        import shutil
        from manju_agent.comfy import ComfyClient
        from manju_agent.director import status
        from manju_agent.media import artifact
        from manju_agent.util import canonical, digest, file_hash, read_json

        e = self.episode
        original_review = e.review

        def review(context, frames, refs):
            value = original_review(context, frames, refs)
            if context["stage"] == "video" and context["requirements"]["shot_id"] == "s1":
                value.update(unexpected_overlay=True, decision="pass",
                             issues=[dict(code="unclear", evidence="底部出现字幕‘错误对白’", noncritical=True)])
            return value

        e.review = review
        self.make(self.check())
        self.assertFalse(self.app.error, self.app.error)
        state = self.app.snapshot()
        self.assertEqual(state["director"]["result_state"], "delivered_with_defects")
        self.assertEqual(state["director"]["fallback_shots"], ["s1"])
        self.assertEqual(state["director"]["dynamic_shots"], 1)
        direct = Path(self.app.project.output_path)
        original_hash = file_hash(direct)
        direct_s1_clip = state["director"]["shot_results"]["s1"]["clip_job"]
        with closing(Store(self.root / "data/state.db", read_only=True)) as store:
            self.assertFalse(store.get(direct_s1_clip)["payload"]["is_video"])
            self.assertTrue(store.get(state["director"]["shot_results"]["s2"]["clip_job"])["payload"]["is_video"])

        folder = self.root / "workflows"
        folder.mkdir()
        for name in ("seedvr2-upscale.json", "seedvr2-upscale.api.json"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / "workflows" / name, folder / name)
        graph = read_json(folder / "seedvr2-upscale.api.json")
        models = Path(e.settings.comfyui.models_path)
        models.mkdir(exist_ok=True)
        for node in graph.values():
            for value in node["inputs"].values():
                if isinstance(value, str) and value.endswith(".safetensors"):
                    (models / Path(value).name).write_bytes(b"offline")

        permissions, trace = self.permissions.copy(), e.trace.copy()
        self.sdk.reset_mock()
        self.tts.reset_mock()
        os.environ.pop(e.settings.aliyun.api_key_env)
        upscaled_calls = []

        def render(jid, workflow, values, directory, *, source_video):
            upscaled_calls.append(source_video)
            target = directory / "local.mp4"
            e.media.run(["-v", "error", "-i", source_video, "-vf", "scale=2*iw:2*ih", "-an",
                         "-c:v", "libx264", "-preset", "ultrafast", target])
            return {"path": str(target), "files": [artifact(target)]}

        routes = {"/object_info": {node["class_type"]: {"input": {}} for node in graph.values()},
                  "/system_stats": {"system": {}, "devices": []}}
        hd_cmd = ["resume", "--production-mode", "cloud", "--project", self.pid, "--hd-only"]
        with patch.object(ComfyClient, "json", side_effect=routes.__getitem__), \
                patch.object(ComfyClient, "run", side_effect=render):
            self.app.command("enhance", {"project_id": self.pid, "output": state["output"]})
            self.app.thread.join(120)
            self.assertFalse(self.app.busy or self.app.error, self.app.error)
            self.assertEqual(len(upscaled_calls), 2)
        # Re-running local HD when all upscale jobs are reusable makes ZERO ComfyUI calls (no /object_info).
        with patch.object(ComfyClient, "json", side_effect=AssertionError("unexpected ComfyUI preflight")), \
                patch.object(ComfyClient, "run", side_effect=AssertionError("unexpected ComfyUI run")):
            self.assertEqual(self.invoke(self.root, hd_cmd)[0], 0)
            self.assertEqual(len(upscaled_calls), 2)

        after = Workbench(self.root).snapshot()
        self.assertTrue(after["output"] and after["hd_output"])
        self.assertEqual(after["director"]["fallback_shots"], ["s1"])
        self.assertEqual(after["director"]["dynamic_shots"], 1)
        self.assertEqual(after["director"]["remaining_problems"], state["director"]["remaining_problems"])
        self.assertEqual(file_hash(direct), original_hash)
        self.assertEqual(self.invoke(self.root, ["export", "--project", self.pid, "--hd"])[0], 0)

        with closing(Store(self.root / "data/state.db")) as store:
            report = status(store, self.pid)
            self.assertFalse(store.get(direct_s1_clip)["payload"]["is_video"])
            hd_export = store.get(report["hd_job"])
            hd_clips = [store.get(dep) for dep in hd_export["payload"]["dependencies"]
                        if store.get(dep)["kind"] == "clip"]
            hd_s1 = next(c for c in hd_clips if c["logical_id"] == "s1")
            self.assertTrue(hd_s1["payload"]["is_video"])
            self.assertEqual((hd_s1["payload"]["media"]["width"], hd_s1["payload"]["media"]["height"]), (960, 1708))

            # Simulate a pre-fix historical HD edition where both the clip and export
            # were stored under their legacy is_video=False job_ids.
            legacy_payload = {**hd_s1["payload"], "is_video": False}
            legacy_hash = digest(legacy_payload)
            legacy_jid = digest([self.pid, "clip", "s1", legacy_hash])[:32]
            self.assertNotEqual(legacy_jid, hd_s1["job_id"])
            legacy_deps = [legacy_jid if d == hd_s1["job_id"] else d for d in hd_export["payload"]["dependencies"]]
            legacy_export_payload = {**hd_export["payload"], "dependencies": legacy_deps}
            legacy_export_hash = digest(legacy_export_payload)
            legacy_export_jid = digest([self.pid, "export", "film", legacy_export_hash])[:32]
            self.assertNotEqual(legacy_export_jid, hd_export["job_id"])
            with store.db:
                for old_id, new_id, new_payload, new_hash in (
                    (hd_s1["job_id"], legacy_jid, legacy_payload, legacy_hash),
                    (hd_export["job_id"], legacy_export_jid, legacy_export_payload, legacy_export_hash),
                ):
                    store.db.execute("UPDATE jobs SET job_id=?, payload=?, input_hash=? WHERE job_id=?",
                                     (new_id, canonical(new_payload), new_hash, old_id))
                    store.db.execute("UPDATE revision_jobs SET job_id=? WHERE job_id=?", (new_id, old_id))
                    store.db.execute("UPDATE dependencies SET job_id=? WHERE job_id=?", (new_id, old_id))
                    store.db.execute("UPDATE dependencies SET dependency=? WHERE dependency=?", (new_id, old_id))
                    store.db.execute("UPDATE dependency_gates SET job_id=? WHERE job_id=?", (new_id, old_id))
                    store.db.execute("UPDATE dependency_gates SET dependency=? WHERE dependency=?", (new_id, old_id))
                report["hd_job"] = legacy_export_jid
                store.db.execute("UPDATE director_runs SET report=? WHERE project=?", (canonical(report), self.pid))
                write_json(Path(report["snapshot_path"]).with_name("state.json"), report)

        # Existing historical HD edition must still open and export cleanly.
        legacy_view = Workbench(self.root).snapshot()
        self.assertEqual(legacy_view["hd_output"], after["hd_output"])
        self.assertEqual(self.invoke(self.root, ["export", "--project", self.pid, "--hd"])[0], 0)

        # Re-running local HD upgrades only the local clip metadata with ZERO ComfyUI calls.
        with patch.object(ComfyClient, "json", side_effect=AssertionError("unexpected ComfyUI preflight")), \
                patch.object(ComfyClient, "run", side_effect=AssertionError("unexpected ComfyUI run")):
            self.assertEqual(self.invoke(self.root, hd_cmd)[0], 0)
            self.assertEqual(len(upscaled_calls), 2)
        with closing(Store(self.root / "data/state.db", read_only=True)) as store:
            upgraded_export = store.get(status(store, self.pid)["hd_job"])
            upgraded_s1 = next(store.get(dep) for dep in upgraded_export["payload"]["dependencies"]
                               if store.get(dep)["kind"] == "clip" and store.get(dep)["logical_id"] == "s1")
            self.assertTrue(upgraded_s1["payload"]["is_video"])

        self.assertEqual(after["production_cost"], state["production_cost"])
        self.assertEqual((self.permissions, e.trace), (permissions, trace))
        self.assertFalse(self.sdk.called or self.tts.called)

    def test_cli_regenerate_shot_and_line_persist_plan_and_invalidate_old_scope(self):
        from manju_agent.cloud_preflight import saved_project
        e = self.episode
        self.make(self.check())
        self.assertFalse(self.app.error, self.app.error)
        plan_v1 = saved_project(self.root, self.pid).plan_path
        scope_v1 = self.check()
        posts_before = sum(x["event"] == "POST" for x in e.trace)

        rc, film, output = self.invoke(self.root, [
            "regenerate-shot", "--project", self.pid, "--shot", "s1",
            "--production-mode", "cloud", "--confirm-cloud", scope_v1])
        self.assertEqual(rc, 0, output[-1200:])
        self.assertEqual(film["result_state"], "delivered")
        plan_v2 = saved_project(self.root, self.pid).plan_path
        self.assertNotEqual(plan_v2, plan_v1)
        posts_after_s1 = sum(x["event"] == "POST" for x in e.trace)
        self.assertGreater(posts_after_s1, posts_before)

        # The old scope_v1 is immediately dead on disk and cannot authorize another shot or resume.
        for args in (
            ["regenerate-shot", "--project", self.pid, "--shot", "s2",
             "--production-mode", "cloud", "--confirm-cloud", scope_v1],
            ["resume", "--project", self.pid, "--production-mode", "cloud", "--confirm-cloud", scope_v1],
        ):
            rc, _, _ = self.invoke(self.root, args)
            self.assertNotEqual(rc, 0)
        self.assertEqual(sum(x["event"] == "POST" for x in e.trace), posts_after_s1)

        # Regenerating a line with a fresh scope persists v3 and invalidates scope_v2.
        self.app = Workbench(self.root, worker_factory=self.app.worker_factory)
        scope_v2 = self.check()
        self.assertNotEqual(scope_v2, scope_v1)
        rc, film, output = self.invoke(self.root, [
            "regenerate-line", "--project", self.pid, "--line", "line1",
            "--production-mode", "cloud", "--confirm-cloud", scope_v2])
        self.assertEqual(rc, 0, output[-1200:])
        self.assertNotEqual(saved_project(self.root, self.pid).plan_path, plan_v2)
        rc, _, _ = self.invoke(self.root, [
            "regenerate-line", "--project", self.pid, "--line", "line2",
            "--production-mode", "cloud", "--confirm-cloud", scope_v2])
        self.assertNotEqual(rc, 0)

    def test_edited_script_requires_current_human_review_then_can_make(self):
        from manju_agent.story import require_valid
        self.app.command("plan", {"cloud_scope": self.check()})
        self.app.thread.join(30)
        original = self.app._plan()
        old_scope = self.check()
        calls = self.sdk.call_count
        self.app.command("edit", {"shot_id":"s1", "action":"将钥匙递给对方", "camera":"慢推"})
        first = self.app.snapshot()
        self.assertEqual(first["next_action"], "confirm-edits")
        self.assertFalse(self.app.command("cloud-check", {"project_id":self.pid})["ok"])
        self.app.command("edit", {"shot_id":"s1", "lines":[{"line_id":"line1", "text":"请收好这把钥匙"}]})
        current = self.app.snapshot()
        self.assertEqual(current["edit_review"]["previous_lines"], {"line1":original.dialogue[0].text})
        payload = {"project_id":self.pid, "scope":current["edit_review"]["scope"], "confirm":True}
        for change in ({"confirm":False}, {"scope":first["edit_review"]["scope"]}, {"project_id":"other"}):
            with self.assertRaises(AgentError):
                self.app.command("confirm-edits", {**payload, **change})
        self.app.command("confirm-edits", payload)
        self.assertEqual(self.sdk.call_count, calls)
        self.assertIsNone(self.app.cloud_confirmation)
        self.app = Workbench(self.root, worker_factory=self.app.worker_factory)
        saved = self.app._plan()
        require_valid(saved)
        self.assertEqual(saved.story_facts.source_text, original.story_facts.source_text)
        self.assertEqual(saved.story_facts.dialogue[0].text, "请收好这把钥匙")
        self.assertEqual(saved.story_facts.dialogue[0].provenance.basis, "creative")
        self.assertEqual(saved.semantic_review.actor, "user")
        self.assertNotIn("edit_review", self.app.snapshot())
        new_scope = self.check()
        self.assertNotEqual(old_scope, new_scope)
        self.make(new_scope)
        self.assertTrue(self.app.project.output_path, self.app.error)

    def test_timing_only_edit_needs_no_review_and_bad_continuity_cannot_be_confirmed(self):
        self.app.command("plan", {"cloud_scope": self.check()})
        self.app.thread.join(30)
        self.app.command("edit", {"shot_id":"s1", "duration":3.75})
        self.assertNotIn("edit_review", self.app.snapshot())
        self.assertTrue(self.check())
        plan = self.app._plan()
        plan.shots[0].continuity = None
        self.app._save_plan(plan)
        self.assertNotIn("edit_review", self.app.snapshot())
        with self.assertRaises(AgentError):
            self.app.command("confirm-edits", {"project_id":self.pid, "confirm":True})

    def test_pause_after_story_receipt_continues_same_planning_attempt(self):
        def pause_on_reply(**kwargs):
            reply = self.reply(**kwargs)
            if self.sdk.call_count == 1:
                self.app.command("pause", {})
            return reply

        self.sdk.side_effect = pause_on_reply
        self.make(self.check())
        self.assertEqual(self.app.phase, "已暂停")
        self.assertFalse(self.app.project.plan_path)
        self.assertEqual(self.sdk.call_count, 1)
        with closing(Store(self.root / "data/state.db")) as store:
            job, = store.listing(self.pid)
            self.assertEqual((job["state"], job["attempts"]), ("planned", 1))
            self.assertFalse(store.problem_records(self.pid))
        self.app.command("plan", {"cloud_scope": self.check()})
        self.app.thread.join(30)
        self.assertTrue(self.app.project.plan_path, self.app.error)
        self.assertEqual(self.sdk.call_count, 3)
        with closing(Store(self.root / "data/state.db")) as store:
            job, = store.listing(self.pid)
            self.assertEqual((job["state"], job["attempts"]), ("succeeded", 1))

    def test_pause_while_constructing_cosyvoice_never_calls_synthesizer(self):
        def pause_before_call(**kwargs):
            self.app.command("pause", {})
            return self.tts.return_value

        self.tts.side_effect = pause_before_call
        self.make(self.check())
        self.assertTrue(self.tts.called)
        self.tts.return_value.call.assert_not_called()
        self.assertEqual(self.app.phase, "已暂停")
        with closing(Store(self.root / "data/state.db")) as store:
            jobs = [j for j in store.listing(self.pid) if j["kind"] == "tts"]
            self.assertTrue(jobs)
            self.assertTrue(all((j["state"], j["attempts"]) == ("planned", 0) for j in jobs))
            self.assertFalse(store.problem_records(self.pid))
        self.tts.side_effect = None
        self.make(self.check())
        self.assertTrue(self.app.project.output_path, self.app.error)
        self.assertEqual(self.tts.return_value.call.call_count, 2)

    def test_pause_before_vision_review_call_reverts_job_and_allows_normal_resume(self):
        from manju_agent.director import status
        from manju_agent.validation_budget import call_marked as real_call_marked
        marker = self.root / "projects" / self.pid / "cancel.request"
        paused_once = {"done": False}

        def pause_before_image_review(client, req_marker, **kwargs):
            content = kwargs["messages"][1]["content"]
            context, = [json.loads(item["text"]) for item in content if item.get("text", "").startswith("{")]
            if not paused_once["done"] and context["stage"] == "image":
                paused_once["done"] = True
                marker.write_text("pause", encoding="utf-8")
            return real_call_marked(client, req_marker, **kwargs)

        scope = self.check()
        with patch("manju_agent.director_review.call_marked", side_effect=pause_before_image_review):
            self.make(scope)
        self.assertTrue(paused_once["done"])
        with closing(Store(self.root / "data/state.db", read_only=True)) as store:
            review_jobs = [j for j in store.listing(self.pid) if j["kind"] == "director_review"]
            self.assertFalse(any(j["state"] == "failed" for j in review_jobs))
            self.assertTrue(any(j["state"] == "planned" and j["attempts"] == 0 for j in review_jobs))
            self.assertFalse(store.problem_records(self.pid))
            self.assertEqual(status(store, self.pid)["result_state"], "paused")
        if marker.exists():
            marker.unlink()
        # Normal resume without --retry-failed must succeed and deliver cleanly.
        self.app = Workbench(self.root, worker_factory=self.app.worker_factory)
        rc, film, output = self.invoke(self.root, [
            "resume", "--project", self.pid, "--production-mode", "cloud", "--confirm-cloud", self.check()])
        self.assertEqual(rc, 0, output[-1200:])
        self.assertEqual(film["result_state"], "delivered")
