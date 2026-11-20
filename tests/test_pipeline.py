from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import os
import shutil
import unittest
import uuid
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from PIL import Image
from pydantic import ValidationError

from manju_agent.aliyun import AliyunClient
from manju_agent.comfy import ComfyClient
from manju_agent.demo import demo_plan, image_provider, tts_provider
from manju_agent.engine import Production
from manju_agent.media import Media, artifact
from manju_agent.models import AliyunSettings, ComfySettings, Plan, Settings
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, WorkspaceLock, read_json, safe_error, write_json
from manju_agent.workflows import Workflow, ancestor_graph, extract_local_workflows


class temporary_workspace:
    # Normal inherited Windows ACLs; tempfile's mode=0o700 denies the restricted
    # desktop token even when the directory is under the writable workspace.
    def __init__(self, prefix="test-"):
        self.root = Path(__file__).resolve().parent.parent / "data" / "test-tmp"
        self.path = self.root / (prefix + uuid.uuid4().hex)
        if not self.path.resolve().is_relative_to(self.root.resolve()):
            raise RuntimeError("Test temporary directory escaped its workspace")
        self.path.mkdir(parents=True)
        self.name = str(self.path)

    def __enter__(self):
        return self.name

    def __exit__(self, *args):
        self.cleanup()

    def cleanup(self):
        if not self.path.resolve().is_relative_to(self.root.resolve()):
            raise RuntimeError("Refusing to clean outside the test workspace")
        if self.path.exists():
            shutil.rmtree(self.path)


def wav_bytes():
    data = io.BytesIO()
    with wave.open(data, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\0\0" * 24000)
    return data.getvalue()


class PlanTests(unittest.TestCase):
    def test_character_links_and_outfits_require_explicit_ids(self):
        data = demo_plan().model_dump()
        data["shots"][0]["characters"] = [{"id": data["characters"][0]["character_id"]}]
        with self.assertRaises(ValidationError):
            Plan.model_validate(data)
        data = demo_plan().model_dump()
        data["characters"][0]["outfits"] = [{"description": "米色风衣"}]
        with self.assertRaises(ValidationError):
            Plan.model_validate(data)

    def test_invalid_references_and_path_ids(self):
        data = demo_plan().model_dump()
        data["project_id"] = "../outside"
        with self.assertRaises(ValidationError):
            Plan.model_validate(data)
        data = demo_plan().model_dump()
        data["shots"][0]["dialogue_ids"] = ["missing"]
        with self.assertRaises(ValidationError):
            Plan.model_validate(data)

    def test_duplicate_dialogue_is_rejected(self):
        data = demo_plan().model_dump()
        data["shots"][0]["dialogue_ids"] = ["L001"]
        with self.assertRaises(ValidationError):
            Plan.model_validate(data)

    def test_infinite_duration_rejected(self):
        data = demo_plan().model_dump()
        data["shots"][0]["estimated_duration_seconds"] = float("inf")
        with self.assertRaises(ValidationError):
            Plan.model_validate(data)

    def test_render_aspect_is_validated_before_generation(self):
        settings = Settings()
        settings.media.width, settings.media.height = 1280, 720
        plan = demo_plan()
        settings.validate_plan(plan)
        with self.assertRaises(AgentError):
            settings.validate_plan(plan, check_dimensions=True)


class StoreTests(unittest.TestCase):
    def test_hash_invalidates_corrupt_asset(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            store = Store(root / "state.db")
            jid = store.ensure("p", "r", "image", "s", {"seed": 1})
            file = root / "image.txt"
            file.write_text("original")
            store.update(jid, "succeeded", result={"files": [artifact(file)]})
            self.assertTrue(store.reusable(jid))
            file.write_text("changed")
            self.assertFalse(store.reusable(jid))
            self.assertEqual(store.get(jid)["state"], "planned")
            store.close()

    def test_dependency_prevents_early_submission(self):
        with temporary_workspace() as folder:
            store = Store(Path(folder) / "state.db")
            upstream = store.ensure("p", "r", "image", "s", {})
            downstream = store.ensure("p", "r", "video", "s", {}, [upstream])
            with self.assertRaises(AgentError):
                store.begin(downstream)
            store.close()

    def test_exclusive_worker_lock(self):
        with temporary_workspace() as folder:
            path = Path(folder) / "worker.lock"
            with WorkspaceLock(path):
                with self.assertRaises(AgentError):
                    with WorkspaceLock(path):
                        pass


class AliyunTests(unittest.TestCase):
    def settings(self):
        return AliyunSettings(base_url="https://example.com/api/v1", llm_model="test-llm", tts_model="qwen3-tts-instruct-flash", api_key_env="MANJU_TEST_API_KEY")

    def test_official_compatible_address_is_normalized_but_proxy_is_not_guessed(self):
        settings = self.settings()
        settings.base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        client = AliyunClient(settings)
        self.assertEqual(client.http_base(), "https://dashscope.aliyuncs.com/api/v1")
        self.assertEqual(client.websocket_base(), "wss://dashscope.aliyuncs.com/api-ws/v1/inference")
        settings.base_url = "https://proxy.example.com/compatible-mode/v1"
        with self.assertRaises(AgentError):
            client.http_base()

    def test_cosyvoice_uses_own_key_restores_globals_and_reuses_saved_audio(self):
        import dashscope
        settings = self.settings()
        settings.base_url, settings.tts_model = "https://dashscope.aliyuncs.com/compatible-mode/v1", "cosyvoice-v1"
        synthesizer = MagicMock()
        synthesizer.call.return_value = wav_bytes()
        synthesizer.get_last_request_id.return_value = "cosy-request"
        synthesizer.get_response.return_value = {"header": {"event": "task-finished"}, "payload": {"usage": {"characters": 2}}}
        captured = []
        def factory(**kwargs):
            captured.append((dashscope.api_key, kwargs))
            return synthesizer
        with temporary_workspace() as folder, patch.dict(os.environ, {"MANJU_TEST_API_KEY": "sk-cosy-private-key"}), patch.object(dashscope, "api_key", "unrelated-key"), patch("dashscope.audio.tts_v2.SpeechSynthesizer", side_effect=factory):
            client = AliyunClient(settings)
            raw, metadata = client.synthesize("测试", "longxiaochun", "疑惑", Path(folder))
            self.assertEqual(dashscope.api_key, "unrelated-key")
            self.assertEqual(raw.read_bytes(), wav_bytes())
            self.assertFalse(metadata["instructions_applied"])
            client.synthesize("测试", "longxiaochun", "疑惑", Path(folder))
            self.assertEqual(synthesizer.call.call_count, 1)
            self.assertEqual(captured[0][0], "sk-cosy-private-key")
            self.assertEqual(captured[0][1]["url"], client.websocket_base())
            raw.write_bytes(b"corrupt")
            with self.assertRaises(UnknownSubmission):
                client.synthesize("测试", "longxiaochun", "疑惑", Path(folder))
            self.assertEqual(synthesizer.call.call_count, 1)

    def test_cosyvoice_explicit_task_failure_is_not_unknown(self):
        settings = self.settings()
        settings.base_url, settings.tts_model = "https://dashscope.aliyuncs.com/api/v1", "cosyvoice-v1"
        synthesizer = MagicMock()
        synthesizer.call.side_effect = RuntimeError("SDK failure")
        synthesizer.get_response.return_value = {"header": {"event": "task-failed", "error_code": "InvalidVoice", "error_message": "voice not available"}}
        with temporary_workspace() as folder, patch.dict(os.environ, {"MANJU_TEST_API_KEY": "sk-cosy-private-key"}), patch("dashscope.audio.tts_v2.SpeechSynthesizer", return_value=synthesizer):
            with self.assertRaises(AgentError) as error:
                AliyunClient(settings).synthesize("测试", "wrong", "疑惑", Path(folder))
            self.assertNotIsInstance(error.exception, UnknownSubmission)
            self.assertIn("InvalidVoice", str(error.exception))

    def test_download_failure_resumes_without_new_synthesis(self):
        calls, downloads = [], []
        def call(**kwargs):
            calls.append(kwargs)
            return {"status_code": 200, "request_id": "r1", "output": {"audio": {"url": "https://audio.example/test.wav"}}, "usage": {"characters": 7}}
        def fetch(request):
            downloads.append(request)
            if len(downloads) == 1:
                raise httpx.ReadTimeout("download interrupted", request=request)
            return httpx.Response(200, content=wav_bytes())
        with temporary_workspace() as folder, patch.dict(os.environ, {"MANJU_TEST_API_KEY": "sk-test-secret-value"}):
            client = AliyunClient(self.settings(), call=call, transport=httpx.MockTransport(fetch))
            with self.assertRaises(httpx.ReadTimeout):
                client.synthesize("测试", "Cherry", "悲伤", Path(folder))
            raw, data = client.synthesize("测试", "Cherry", "悲伤", Path(folder))
            self.assertEqual(len(calls), 1)
            self.assertEqual(raw.read_bytes(), wav_bytes())
            self.assertNotIn("audio_url", data)
            self.assertEqual(calls[0]["base_address"], "https://example.com/api/v1")
            self.assertEqual(calls[0]["instructions"], "悲伤")

    def test_invalid_generated_plan_is_not_accepted(self):
        def call(**kwargs):
            return {"status_code": 200, "output": {"choices": [{"message": {"content": [{"text": '{"project_id":"bad"}'}]}}]}}
        with temporary_workspace() as folder, patch.dict(os.environ, {"MANJU_TEST_API_KEY": "sk-test-secret-value"}):
            with self.assertRaises(AgentError):
                AliyunClient(self.settings(), call=call).plan("故事", "p", 6, "9:16", 3, Path(folder))
            self.assertFalse((Path(folder) / "plan.json").exists())

    def test_errors_redact_credentials(self):
        with patch.dict(os.environ, {"MANJU_TEST_API_KEY": "a-long-private-secret"}):
            value = safe_error(RuntimeError("Bearer a-long-private-secret sk-example-key https://audio.example/?token=secret"))
        self.assertNotIn("a-long-private-secret", value)
        self.assertNotIn("sk-example-key", value)
        self.assertNotIn("token=secret", value)

    def test_installed_sdk_contract_uses_request_address_and_timeout(self):
        from dashscope.api_entities.dashscope_response import DashScopeAPIResponse
        request = MagicMock()
        request.call.return_value = DashScopeAPIResponse(status_code=200, request_id="test", output={"audio": {"url": "https://test/audio.wav"}}, usage={})
        with patch.dict(os.environ, {"MANJU_TEST_API_KEY": "sk-contract-test"}), patch("dashscope.client.base_api._build_api_request", return_value=request) as factory:
            client = AliyunClient(self.settings())
            response = client.call(model="qwen3-tts-instruct-flash", text="测试", voice="Cherry", language_type="Chinese", instructions="悲伤")
        fields = factory.call_args.kwargs
        self.assertEqual(fields["input"]["voice"], "Cherry")
        self.assertEqual(fields["input"]["language_type"], "Chinese")
        self.assertEqual(fields["instructions"], "悲伤")
        self.assertEqual(fields["base_address"], self.settings().base_url)
        self.assertEqual(fields["request_timeout"], self.settings().timeout_seconds)
        self.assertEqual(response["status_code"], 200)
        client.settings.llm_model = "qwen3.8-flash"
        with patch.dict(os.environ, {"MANJU_TEST_API_KEY": "sk-contract-test"}), patch("dashscope.client.base_api._build_api_request", return_value=request) as factory:
            client.call(model=client.settings.llm_model, messages=[{"role": "user", "content": [{"text": "生成分镜"}]}], response_format=client.plan_response_format(), enable_thinking=False)
        format_value = factory.call_args.kwargs["response_format"]
        self.assertEqual(format_value["type"], "json_schema")
        self.assertTrue(format_value["json_schema"]["strict"])
        self.assertIn("shots", format_value["json_schema"]["schema"]["required"])


class ComfyTests(unittest.TestCase):
    def setUp(self):
        self.temp = temporary_workspace()
        self.root = Path(self.temp.name)
        graph = {"1": {"class_type": "Text", "inputs": {"text": "placeholder"}}, "9": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "test"}}}
        write_json(self.root / "api.json", graph)
        write_json(self.root / "manifest.json", {"api_workflow": "api.json", "output_node": "9", "output_kind": "image", "bindings": {"prompt": [{"node_id": "1", "input_name": "text", "class_type": "Text"}]}})
        self.workflow = Workflow(self.root / "manifest.json")
        self.store = Store(self.root / "state.db")
        self.jid = self.store.ensure("p", "r", "image", "s", {"prompt": "test"})
        data = io.BytesIO()
        Image.new("RGB", (16, 16), "red").save(data, format="PNG")
        self.png = data.getvalue()
        self.post_count = 0
        self.record = None

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def transport(self, accepted=True, timeout=True):
        def handle(request):
            route = request.url.path
            if route == "/queue":
                return httpx.Response(200, json={"queue_pending": [], "queue_running": []})
            if route == "/history":
                return httpx.Response(200, json={"p1": self.record} if self.record else {})
            if route == "/prompt":
                self.post_count += 1
                payload = json.loads(request.content)
                if accepted:
                    self.record = {"prompt": [0, "p1", payload["prompt"], payload["extra_data"], ["9"]], "status": {"completed": True, "status_str": "success"}, "outputs": {"9": {"images": [{"filename": "test.png", "type": "output", "subfolder": ""}]}}}
                if timeout:
                    raise httpx.ReadTimeout("lost response", request=request)
                return httpx.Response(200, json={"prompt_id": "p1"})
            if route == "/history/p1":
                return httpx.Response(200, json={"p1": self.record} if self.record else {})
            if route == "/view":
                return httpx.Response(200, content=self.png)
            return httpx.Response(404)
        return httpx.MockTransport(handle)

    def test_accepted_timeout_reconciles_and_does_not_submit_twice(self):
        client = ComfyClient(ComfySettings(base_url="http://test", poll_seconds=0.05), self.store, self.transport())
        result = client.run(self.jid, self.workflow, {"prompt": "test"}, self.root / "output")
        self.assertEqual(self.post_count, 1)
        self.assertEqual(result["prompt_id"], "p1")
        self.assertEqual(Path(result["path"]).read_bytes(), self.png)
        client.close()

    def test_unknown_submission_is_never_automatically_duplicated(self):
        client = ComfyClient(ComfySettings(base_url="http://test", poll_seconds=0.05), self.store, self.transport(accepted=False))
        with self.assertRaises(UnknownSubmission):
            client.run(self.jid, self.workflow, {"prompt": "test"}, self.root / "output")
        self.store.update(self.jid, "unknown")
        with self.assertRaises(UnknownSubmission):
            client.run(self.jid, self.workflow, {"prompt": "test"}, self.root / "output")
        self.assertEqual(self.post_count, 1)
        client.close()

    def test_prompt_id_survives_restart(self):
        client = ComfyClient(ComfySettings(base_url="http://test"), self.store, self.transport())
        result = client.run(self.jid, self.workflow, {"prompt": "test"}, self.root / "output")
        self.store.update(self.jid, "queued", prompt_id=result["prompt_id"])
        self.store.close()
        self.store = Store(self.root / "state.db")
        second = ComfyClient(ComfySettings(base_url="http://test"), self.store, self.transport())
        second.run(self.jid, self.workflow, {"prompt": "test"}, self.root / "output")
        self.assertEqual(self.post_count, 1)
        client.close()
        second.close()

    def test_native_video_can_be_in_images_collection(self):
        self.workflow.manifest["output_kind"] = "video"
        self.png = b"test-video-bytes"
        record = {"outputs": {"9": {"images": [{"filename": "test.mp4", "type": "output", "subfolder": ""}], "animated": [True]}}}
        client = ComfyClient(ComfySettings(base_url="http://test"), self.store, self.transport())
        (self.root / "output").mkdir()
        result = client.download(self.workflow, record, self.root / "output", "p1")
        self.assertEqual(Path(result["path"]).suffix, ".mp4")
        client.close()

    def test_binding_type_mismatch_stops_import(self):
        graph = read_json(self.root / "api.json")
        graph["1"]["class_type"] = "DifferentType"
        write_json(self.root / "api.json", graph)
        with self.assertRaises(AgentError):
            Workflow(self.root / "manifest.json")

    def test_ratio_display_labels_are_resolved_from_node_schema(self):
        self.workflow.graph["1"]["inputs"]["aspect"] = "9:16 (Portrait)"
        self.workflow.manifest["bindings"]["aspect_ratio"] = [{"node_id": "1", "input_name": "aspect", "class_type": "Text"}]
        self.workflow.enums[("1", "aspect")] = ["16:9 (Widescreen)", "9:16 (Portrait)"]
        graph = self.workflow.build({"aspect_ratio": "9:16"})
        self.assertEqual(graph["1"]["inputs"]["aspect"], "9:16 (Portrait)")

    def test_preflight_reads_both_combo_schema_versions(self):
        self.workflow.graph["1"]["inputs"]["aspect"] = "16:9 (Widescreen)"
        self.workflow.manifest["bindings"]["aspect_ratio"] = [{"node_id": "1", "input_name": "aspect", "class_type": "Text"}]
        options = ["16:9 (Widescreen)", "9:16 (Portrait)"]
        for spec in ([options, {}], ["COMBO", {"options": options}]):
            with self.subTest(spec=spec):
                info = {"Text": {"input": {"required": {"aspect": spec}}}, "SaveImage": {"input": {}}}
                transport = httpx.MockTransport(lambda r: httpx.Response(200, json=info))
                client = ComfyClient(ComfySettings(base_url="http://test"), self.store, transport)
                try:
                    client.preflight(self.workflow)
                    self.assertEqual(self.workflow.build({"aspect_ratio": "9:16"})["1"]["inputs"]["aspect"], options[1])
                finally:
                    client.close()

    def test_local_import_controls_image_size_and_uses_saved_first_frame(self):
        graph = {
            "57:27": {"class_type": "CLIPTextEncode", "inputs": {"text": "old"}},
            "57:13": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1280, "height": 720}},
            "57:3": {"class_type": "KSampler", "inputs": {"seed": 1, "positive": ["57:27", 0], "latent_image": ["57:13", 0]}},
            "146": {"class_type": "ResolutionSelector", "inputs": {"aspect_ratio": "16:9 (Widescreen)", "megapixels": 0.5}},
            "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "old", "images": ["57:3", 0]}},
            "143:129": {"class_type": "RandomNoise", "inputs": {"noise_seed": 1}},
            "143:133": {"class_type": "PrimitiveFloat", "inputs": {"value": 5}},
            "143:131": {"class_type": "MiniMaxH3ImageToVideo", "inputs": {"prompt": "old", "first_frame": ["9", 0], "width": ["146", 0], "noise": ["143:129", 0], "duration": ["143:133", 0]}},
            "141": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "old", "video": ["143:131", 0]}}
        }
        from PIL.PngImagePlugin import PngInfo
        info = PngInfo()
        info.add_text("prompt", json.dumps(graph))
        png = self.root / "workflow.png"
        Image.new("RGB", (8, 8)).save(png, pnginfo=info)
        destination = self.root / "imported"
        extract_local_workflows(png, destination)
        image = Workflow(destination / "local-image.json")
        video = Workflow(destination / "local-video.json")
        self.assertIn("146", image.graph)
        self.assertEqual(image.graph["57:13"]["inputs"]["width"], ["146", 0])
        self.assertEqual(video.graph["143:131"]["inputs"]["first_frame"], ["agent_first_frame", 0])
        self.assertNotIn("57:3", video.graph)


class ProductionTests(unittest.TestCase):
    def test_voice_role_alias_resolves_to_provider_voice(self):
        with temporary_workspace() as folder:
            settings = Settings()
            settings.aliyun.voices = {"female_young": "longxiaochun"}
            production = Production(Path(folder), settings)
            try:
                plan = demo_plan()
                plan.characters[0].voice_id = "female_young"
                self.assertEqual(production.voice(plan, plan.dialogue[0]), "longxiaochun")
            finally:
                production.close()

    def test_real_export_restart_and_line_change_reuse_images(self):
        with temporary_workspace(prefix="漫剧 测试 ") as folder:
            root = Path(folder)
            settings = Settings()
            settings.media.width, settings.media.height, settings.media.fps = 160, 288, 12
            counts = {"image": 0, "tts": 0}
            def images(shot, directory):
                counts["image"] += 1
                return image_provider(shot, directory)
            def voices(line, directory):
                counts["tts"] += 1
                return tts_provider(line, directory)
            def run(plan):
                production = Production(root, settings, simulated=True, image_provider=images, tts_provider=voices)
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        result = asyncio.run(production.render(plan, static_only=True))
                    jobs = production.store.listing(plan.project_id)
                    return result, jobs
                finally:
                    production.close()
            plan = demo_plan()
            result1, jobs1 = run(plan)
            self.assertEqual(result1["duration"], 6)
            self.assertTrue(Path(result1["path"]).exists())
            result2, jobs2 = run(plan)
            self.assertEqual(counts, {"image": 3, "tts": 1})
            self.assertEqual(result1["path"], result2["path"])
            self.assertTrue(all(j["attempts"] == 1 for j in jobs2))
            plan.dialogue[0].text = "修改一句台词，只重做配音。"
            plan.source_revision += 1
            result3, jobs3 = run(plan)
            self.assertEqual(counts, {"image": 3, "tts": 2})
            clips1 = {j["job_id"] for j in jobs1 if j["kind"] == "clip"}
            clips3 = {j["job_id"] for j in jobs3 if j["kind"] == "clip"}
            self.assertEqual(clips1, clips3)
            subtitle = Path(next(f["path"] for f in result3["files"] if f["path"].endswith(".srt")))
            self.assertIn("00:00:02,250 --> 00:00:03,500", subtitle.read_text(encoding="utf-8"))
            self.assertIn(plan.dialogue[0].text, subtitle.read_text(encoding="utf-8"))
            settings.media.font_name = "SimHei"
            result4, jobs4 = run(plan)
            self.assertEqual(counts, {"image": 3, "tts": 2})
            clips4 = {j["job_id"] for j in jobs4 if j["kind"] == "clip"}
            self.assertEqual(clips3, clips4)
            self.assertNotEqual(result3["path"], result4["path"])


if __name__ == "__main__":
    unittest.main()
