"""Agent orchestration uses mocks; media checks use real FFmpeg, not AI inference."""
import asyncio
import contextlib
import io
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from manju_agent.comfy import ComfyClient
from manju_agent.aliyun import generation_schema
from manju_agent.desktop import DesktopWorker
from manju_agent.media import Media, artifact
from manju_agent.models import Plan, Settings
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, digest, read_json, write_json
from manju_agent.workbench import Workbench
from manju_agent.workflows import Workflow
from test_pipeline import temporary_workspace
from test_upgrade import DynamicHarness, VideoHarness, VIDEO_PASS, VIDEO_REPAIR, VIDEO_REVIEW, ROOT


def enable(h):
    h.settings.upscale.enabled = True
    h.p.media.validate_upscale = lambda *a: {"output": {"width": 1056, "height": 1856, "fps": 24}}
    write_json(h.root / "config.json", h.settings.model_dump())


class UpscalePipelineTests(unittest.TestCase):
    def test_independent_cache_and_downstream_only_redo(self):
        with temporary_workspace() as folder:
            h = DynamicHarness(Path(folder)); enable(h)
            try:
                first = h.run()
                self.assertEqual([c[0] for c in h.calls], ["local-image.json", "h3-first-last.json", "seedvr2-upscale.json"])
                source = h.calls[-1][3]["source_video"]
                self.assertTrue(source.is_file()); self.assertNotIn("first_frame", h.calls[-1][1])
                h.run(); self.assertEqual(len(h.calls), 3)
                h.plan.shots[0].upscale_generation += 1
                h.run(); self.assertEqual(len(h.calls), 4); self.assertEqual(h.calls[-1][0], "seedvr2-upscale.json")
                self.assertEqual(h.calls[-1][3]["source_video"], source)
                self.assertTrue(Path(first["path"]).is_file())
                h.settings.upscale.multiplier = 3
                h.run(); self.assertEqual(len(h.calls), 5); self.assertEqual(h.calls[-1][1]["multiplier"], 3)
                h.settings.media.width = 1080; h.settings.media.height = 1920
                h.run(); self.assertEqual(len(h.calls), 5)
                h.settings.upscale.enabled = False
                h.run(); self.assertEqual(len(h.calls), 5)
                jobs = [h.p.store.get(r["job_id"]) for r in h.p.store.listing(h.plan.project_id)]
                up = next(j for j in jobs if j["kind"] == "upscale")
                dep = h.p.store.db.execute("SELECT dependency FROM dependencies WHERE job_id=?", (up["job_id"],)).fetchone()
                self.assertEqual(dep[0], up["payload"]["source_job"])
            finally: h.close()

    def test_selected_repair_candidate_is_upscaled_and_review_is_reused(self):
        with temporary_workspace() as folder:
            h = VideoHarness(Path(folder), [VIDEO_REPAIR, VIDEO_PASS]); enable(h)
            try:
                h.run(); report = h.report()
                self.assertNotEqual(report["selected_job"], report["source_job"])
                self.assertEqual(h.calls[-1][3]["source_video"], Path(h.p.store.get(report["selected_job"])["result"]["path"]))
                h.plan.shots[0].upscale_generation += 1
                h.run(); self.assertEqual(len(h.reviews), 2); self.assertEqual(len(h.calls), 5)
            finally: h.close()

    def test_pending_review_never_upscales(self):
        with temporary_workspace() as folder:
            h = VideoHarness(Path(folder), [VIDEO_REVIEW]); enable(h)
            try:
                with self.assertRaises(AgentError): h.run()
                self.assertNotIn("seedvr2-upscale.json", [c[0] for c in h.calls])
            finally: h.close()

    def test_missing_route_fails_before_generation_but_disabled_and_static_work(self):
        with temporary_workspace() as folder:
            h = DynamicHarness(Path(folder)); enable(h); h.settings.upscale.workflow = "workflows/missing.json"
            try:
                with self.assertRaisesRegex(AgentError, "缺少工作流登记"): h.run()
                self.assertEqual(h.calls, [])
                h.settings.upscale.enabled = False; h.run(); self.assertEqual(len(h.calls), 2)
                h.settings.upscale.enabled = True
                with contextlib.redirect_stdout(io.StringIO()): asyncio.run(h.p.render(h.plan, no_voice=True, static_only=True))
                self.assertEqual(len(h.calls), 2)
            finally: h.close()

    def test_workflow_changes_invalidate_only_upscale(self):
        with temporary_workspace() as folder:
            h = DynamicHarness(Path(folder)); enable(h)
            try:
                h.run(); path = h.root / "workflows/seedvr2-upscale.api.json"; graph = read_json(path)
                graph["seedvr2/55"]["inputs"]["overlap"] = 32
                write_json(path, graph); h.run()
                self.assertEqual(len(h.calls), 4); self.assertEqual(h.calls[-1][0], "seedvr2-upscale.json")
            finally: h.close()

    def test_failed_upscale_retry_preserves_upstream_and_attempt_limit(self):
        with temporary_workspace() as folder:
            h = DynamicHarness(Path(folder)); enable(h)
            try:
                h.p.media.validate_upscale = lambda *a: (_ for _ in ()).throw(AgentError("坏输出"))
                with self.assertRaisesRegex(AgentError, "坏输出"): h.run()
                with self.assertRaisesRegex(AgentError, "retry-failed"): h.run()
                self.assertEqual(len(h.calls), 3)
                h.settings.limits.max_retries = 0
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(AgentError, "重试上限"):
                    asyncio.run(h.p.render(h.plan, no_voice=True, retry_failed=True))
                self.assertEqual(len(h.calls), 3)
                h.settings.limits.max_retries = 2; enable(h)
                with contextlib.redirect_stdout(io.StringIO()): asyncio.run(h.p.render(h.plan, no_voice=True, retry_failed=True))
                self.assertEqual(len(h.calls), 4); self.assertEqual(h.calls[-1][0], "seedvr2-upscale.json")
            finally: h.close()


class UpscaleMappingTests(unittest.TestCase):
    def test_uploaded_video_and_audio_fps_mapping(self):
        workflow = Workflow(ROOT / "workflows/seedvr2-upscale.json")
        workflow.require("video_upscale")
        workflow.enums[("source_video", "file")] = ["old.mp4"]
        graph = workflow.build({"source_video": "new.mp4", "multiplier": 2, "seed": 42, "split_latent": True, "prefix": "fixture"})
        self.assertEqual(graph["source_video"]["inputs"]["file"], "new.mp4")
        self.assertEqual(graph["seedvr2/57"]["inputs"]["resize_type.multiplier"], 2)
        video = graph["seedvr2/75"]["inputs"]
        self.assertEqual(video["audio"], ["seedvr2/74", 1]); self.assertEqual(video["fps"], ["seedvr2/74", 2])
        graph["seedvr2/75"]["inputs"].pop("audio")
        workflow.graph = graph
        with self.assertRaisesRegex(AgentError, "未证明支持"): workflow.require("video_upscale")

    def test_unknown_submission_reconciles_without_upload_or_resubmit(self):
        with temporary_workspace() as folder:
            root = Path(folder); store = Store(root / "state.db")
            workflow = Workflow(ROOT / "workflows/seedvr2-upscale.json")
            jid = store.ensure("upscale_test", "v1", "upscale", "s", {"source": "fixture"})
            store.begin(jid); store.update(jid, "unknown"); calls = []
            # A submitted attempt has a signed graph before its prompt id is known.
            # It leaves the queue before completion appears in history.
            graph={"1":{"class_type":"Fixture","inputs":{"seed":42}}}
            key=store.get(jid)["input_hash"]
            tags={"agent_job_id":jid,"agent_submission_id":"offline","agent_input_hash":key,"agent_attempt":1}
            prompt=[0,"pid",graph,tags,["1"]]
            write_json(root/"output"/"submission.json",{"job_id":jid,"input_hash":key,"attempt":1,
                       "client_id":"offline","submitted_graph":graph,"graph_sha256":digest(graph)})
            def request(req):
                calls.append((req.method, req.url.path))
                self.assertEqual(req.method,"GET")
                self.assertLessEqual(len(calls),4)
                if req.url.path == "/queue": return httpx.Response(200, json={"queue_running": [prompt] if len(calls)==1 else [], "queue_pending": []})
                if req.url.path == "/history": return httpx.Response(200, json={})
                if req.url.path == "/history/pid": return httpx.Response(200, json={"pid": {"prompt":prompt,"status": {"completed": True,"status_str":"success"}, "outputs": {}}})
                raise AssertionError(str(req.url))
            client = ComfyClient(Settings().comfyui, store, httpx.MockTransport(request))
            try:
                recovered=root/"recovered.mp4";recovered.write_bytes(b"fake-recovered-video")
                result = {"path": str(recovered), "files":[artifact(recovered)]}
                with patch.object(client, "download", return_value=result) as download, patch.object(client, "upload") as upload:
                    self.assertEqual(client.run(jid, workflow, {}, root / "output", source_video=root / "nonexistent.mp4"), result)
                upload.assert_not_called()
                download.assert_called_once()
                self.assertEqual(calls, [("GET","/queue"),("GET","/history"),("GET","/queue"),("GET","/history/pid")])
                self.assertEqual(store.get(jid)["attempts"],1)
                self.assertEqual(store.get(jid)["prompt_id"],"pid")
            finally: client.close(); store.close()

    def test_legacy_defaults_and_inline_settings_validation(self):
        with temporary_workspace() as folder:
            h = DynamicHarness(Path(folder))
            try:
                raw = h.plan.model_dump(); raw["shots"][0].pop("upscale_generation")
                self.assertEqual(Plan.model_validate(raw).shots[0].upscale_generation, 0)
                self.assertFalse(Settings.model_validate({}).upscale.enabled)
                self.assertNotIn("upscale_generation", generation_schema()["properties"]["shots"]["items"]["properties"])
                h.run(); app = Workbench(h.root)
                with patch.object(app, "check_connection"):
                    app.command("settings", {"upscale": {"enabled": True, "multiplier": 2}, "media": {"width": 1080, "height": 1920}})
                self.assertEqual(read_json(h.root / "config.json")["media"]["width"], 1080)
                self.assertFalse(app.snapshot()["shots"][0]["clip"]); self.assertFalse(app.snapshot()["output"])
                before = (h.root / "config.json").read_bytes()
                with self.assertRaises(ValueError): app.command("settings", {"upscale": {"multiplier": 1}})
                self.assertEqual((h.root / "config.json").read_bytes(), before)
            finally: h.close()

    def test_resume_worker_respects_updated_dimensions(self):
        with temporary_workspace() as folder:
            h = DynamicHarness(Path(folder))
            try:
                h.run(); app = Workbench(h.root); settings = Settings.load(h.root)
                settings.media.width = 1080; settings.media.height = 1920; write_json(h.root / "config.json", settings.model_dump())
                calls = []
                def invoke(workspace, args, on_line):
                    calls.append(args)
                    return (0, {}, "{}") if args[0] == "doctor" else (0, {"path": app.project.output_path}, "{}")
                DesktopWorker(app.workspace, app.project, "make", lambda *a: None, invoke=invoke).run()
                args = calls[-1]; self.assertEqual(args[args.index("--width") + 1], "1080"); self.assertEqual(args[args.index("--height") + 1], "1920")
            finally: h.close()

    def test_inline_redo_changes_only_upscale_version(self):
        with temporary_workspace() as folder:
            h = DynamicHarness(Path(folder)); enable(h)
            class Worker:
                def __init__(self, workspace, project, action, emit, **kwargs): self.emit = emit
                def run(self): self.emit("finished", None)
            try:
                h.run(); app = Workbench(h.root, worker_factory=Worker); app.project.static_only = False
                before = app._plan().shots[0]
                app.command("regenerate-upscale", {"shot_id": before.shot_id}); app.thread.join(3)
                after = app._plan().shots[0]
                self.assertEqual(after.upscale_generation, before.upscale_generation + 1)
                self.assertEqual((after.seed, after.generation, after.video_generation), (before.seed, before.generation, before.video_generation))
            finally: h.close()


class UpscaleMediaTests(unittest.TestCase):
    def test_real_ffmpeg_checks_and_native_audio_through_export(self):
        with temporary_workspace() as folder:
            root = Path(folder); settings = Settings(); settings.media.width = settings.media.height = 256
            media = Media(settings.media); source = root / "source.mp4"; output = root / "scaled.mp4"
            media.run(["-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x128:r=24:d=1", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(source)])
            media.run(["-v", "error", "-i", str(source), "-vf", "scale=256:256", "-c:a", "copy", str(output)])
            measured = media.validate_upscale(source, output, 2)
            self.assertEqual(measured["output"]["frames"], 24); self.assertEqual(measured["output"]["fps"], 24)
            self.assertTrue(measured["output"]["audio_present"])
            clip = media.make_clip(output, root / "clip/clip.mp4", 1, True, "固定机位", "keep")
            result = media.export([{**clip, "shot_id": "s", "start": 0}], [], root / "export", "Upscale test")
            self.assertEqual(media.video_metrics(Path(result["path"]))["width"], 256); self.assertTrue(media.has_audio(Path(result["path"])))
            silent = root / "silent.mp4"; media.run(["-v", "error", "-i", str(output), "-c:v", "copy", "-an", str(silent)])
            with self.assertRaisesRegex(AgentError, "丢失原声音轨"): media.validate_upscale(source, silent, 2)
            with self.assertRaisesRegex(AgentError, "尺寸"): media.validate_upscale(source, output, 3)


if __name__ == "__main__": unittest.main()
