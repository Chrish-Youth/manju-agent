"""协议级回归。仅使用内存素材、合成配置和 MockTransport 回执。"""
import base64
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from PIL import Image

from manju_agent.bailian import BailianClient, dispute_fields, request_seconds
from manju_agent.cloud_jobs import CloudJobs
from manju_agent.generation import CloudOptions, Generation
from manju_agent.reconciliation import outstanding, reconcile
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission


IMAGE = "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/output.png?Signature=private"
VIDEO = IMAGE.replace("png", "mp4")
AUDIO = "https://audio.example.org/dialogue.wav?Signature=private"


def picture(color="blue", mode="RGB", size=(320, 240), fmt="PNG"):
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, fmt)
    return out.getvalue()


def specs(api="wan-video-3.0", resolution="480P", audio="separate", image_api="wan-image-2.7"):
    options = CloudOptions(image_model="example-image", image_api=image_api, video_model="example-video",
                           video_resolution=resolution, video_models=[
                               dict(id="example-video", label="模拟", api=api, audio_mode=audio,
                                    resolutions={resolution: None})])
    return Generation(production_mode="cloud", image_model=options.image_model, video_model=options.video_model,
                      video_resolution=resolution, audio_mode=audio), options


def image_receipt():
    item = {"type": "image", "image": IMAGE}
    return {"request_id": "img-1", "output": {"choices": [
        {"finish_reason": "stop", "message": {"content": [item]}}]}, "usage": {"image_count": 1}}


def video_receipt(state, task="vid-1", **usage):
    output = {"task_status": state, "task_id": task}
    if state == "SUCCEEDED":
        output["video_url"] = VIDEO
    return {"output": output, "usage": usage}


class BailianTests(unittest.TestCase):
    def setUp(self):
        self.calls, self.replies = [], []
        self.frame = picture()

    def handler(self, request):
        self.calls.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    def client(self, *args, **kwargs):
        c = BailianClient(*specs(*args, **kwargs), transport=httpx.MockTransport(self.handler))
        self.addCleanup(c.close)
        return c

    def test_only_mock_and_explicit_compatible_protocols(self):
        for transport in (None, object()):
            with self.assertRaises(AgentError):
                BailianClient(*specs(), transport=transport)
        for bad in ({"api": ""}, {"image_api": ""}, {"api": "other"}, {"audio": "driving"},
                    {"api": "wan-i2v-2.7"}, {"api": "wan-flash-2.6"}):
            with self.subTest(bad=bad), self.assertRaises(AgentError):
                self.client(**bad)
        self.assertEqual(self.calls, [])

    def test_injected_authorization_never_reaches_the_signed_download(self):
        token = "mock-session"
        c = BailianClient(*specs(), transport=httpx.MockTransport(self.handler), api_key=token)
        self.addCleanup(c.close)
        self.replies.extend([image_receipt(), httpx.Response(200, content=self.frame)])
        receipt = c.submit(c.build_image("角色定妆", "1:1"))
        c.download(receipt["url"])
        self.assertEqual(self.calls[0].headers["Authorization"], "Bearer " + token)
        self.assertNotIn("Authorization", self.calls[1].headers)
        self.assertNotIn(token, str(receipt))

    def test_image_sync_preserves_identity_order_and_explicit_size(self):
        client = self.client()
        other = picture("red", fmt="JPEG")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reference.jpg"
            path.write_bytes(other)
            body = client.build_image("图1人物穿图2服饰", "9:16", references=[self.frame, path], seed=0)
        self.replies.extend([image_receipt(), httpx.Response(200, content=self.frame)])
        receipt = client.submit(body)
        self.assertEqual(receipt, dict(state="succeeded", url=IMAGE, outputs=1, request_id="img-1", task_id=""))
        with self.assertNoLogs("httpx", "INFO"):
            self.assertEqual(client.download(receipt["url"]), self.frame)
        post, download = self.calls
        self.assertEqual(str(post.url), "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation")
        self.assertNotIn("X-DashScope-Async", post.headers)
        self.assertIn("Authorization", post.headers)
        self.assertEqual(download.method, "GET")
        self.assertNotIn("Authorization", download.headers)
        self.assertNotIn("Cookie", download.headers)
        payload = json.loads(post.content)
        self.assertEqual(payload["model"], "example-image")
        self.assertEqual(payload["parameters"], dict(n=1, size="720*1280", enable_sequential=False,
                                                     seed=0, watermark=False))
        a, b, prompt = payload["input"]["messages"][0]["content"]
        self.assertEqual(a["image"], "data:image/png;base64," + base64.b64encode(self.frame).decode())
        self.assertEqual(b["image"], "data:image/jpeg;base64," + base64.b64encode(other).decode())
        self.assertEqual(prompt["text"], "图1人物穿图2服饰")
        self.assertEqual(client.build_image("图", "1:1")["parameters"]["size"], "1024*1024")
        self.assertEqual(client.build_image("图", "16:9")["parameters"]["size"], "1280*720")

    def test_rejects_bad_inputs_instead_of_dropping_or_truncating(self):
        c = self.client()
        for refs in ([self.frame] * 10, [self.frame, b"broken"], [picture(mode="RGBA")],
                     [picture(size=(239, 300))], [picture(size=(240, 1921))]):
            with self.assertRaises(AgentError):
                c.build_image("人物", "16:9", references=refs)
        for prompt, aspect, seed in ((" ", "1:1", 0), ("图" * 5001, "9:16", 1), ("图", "21:9", 1),
                                     ("图", "1:1", 2**31), ("图", "1:1", True)):
            with self.assertRaises(AgentError):
                c.build_image(prompt, aspect, seed=seed)
        self.assertFalse(self.calls)

    def test_shared_domain_checks_whole_request_before_sending(self):
        c = self.client()
        frame = picture(size=(2048, 1024), fmt="BMP")
        with self.assertRaisesRegex(AgentError, "16 MiB"):
            c.build_image("图1人物和图2场景", "16:9", references=[frame, frame])
        self.assertFalse(self.calls)

    def test_rgba_uploads_preserve_frame_pixels_and_original_file(self):
        c = self.client()
        data = picture((12, 34, 56, 253), mode="RGBA")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "key.png"
            path.write_bytes(data)
            video = c.build_video("红丝带", path, 2, last_frame=data)
            tail = c.build_image("尾帧", "16:9", references=[path], generated_refs={0})
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(list(path.parent.iterdir()), [path])
        uris = [item["url"] for item in video["input"]["media"]]
        self.assertEqual(uris, [tail["input"]["messages"][0]["content"][0]["image"]] * 2)
        prefix, payload = uris[0].split(",")
        self.assertEqual(prefix, "data:image/png;base64")
        with Image.open(io.BytesIO(base64.b64decode(payload, validate=True))) as rgb:
            self.assertEqual((rgb.mode, rgb.size), ("RGB", (320, 240)))
            self.assertNotIn("transparency", rgb.info)
            self.assertEqual(rgb.tobytes(), bytes([12, 34, 56]) * (320 * 240))
        self.assertFalse(self.calls)

    def test_transparency_metadata_removed_only_from_frame_upload(self):
        c = self.client()
        source = io.BytesIO()
        Image.new("RGB", (320, 240), "blue").save(source, "PNG", transparency=(0, 0, 255))
        with self.assertRaises(AgentError):
            c.build_image("参考", "1:1", references=[self.frame, source.getvalue()], generated_refs={0})
        first, last = c.build_video("首尾", source.getvalue(), 2, last_frame=self.frame)["input"]["media"]
        with Image.open(io.BytesIO(base64.b64decode(first["url"].split(",")[1]))) as rgb:
            self.assertNotIn("transparency", rgb.info)
            self.assertEqual(rgb.getpixel((0, 0)), (0, 0, 255))
        self.assertEqual(base64.b64decode(last["url"].split(",")[1]), self.frame)
        self.assertFalse(self.calls)

    def test_oversized_video_input_stops_before_submission(self):
        frame = picture(size=(2048, 1024), fmt="BMP")
        with self.assertRaisesRegex(AgentError, "16 MiB"):
            self.client().build_video("首尾", frame, 2, last_frame=frame)
        self.assertFalse(self.calls)

    def test_async_video_and_status_polling(self):
        c = self.client()
        self.replies.extend([video_receipt("PENDING"), video_receipt("RUNNING"),
                             video_receipt("SUCCEEDED", duration=3.0, output_video_duration=3.0, SR=480)])
        body = c.build_video("走向门口", self.frame, 2.1, last_frame=picture("green"), seed=2147483647)
        self.assertEqual(c.submit(body), {"task_id": "vid-1", "state": "queued"})
        self.assertEqual(c.query("vid-1")["state"], "running")
        self.assertEqual(c.query("vid-1"), dict(state="succeeded", task_id="vid-1", url=VIDEO, billed_seconds=3))
        post, *polls = self.calls
        self.assertEqual(post.url.path, "/api/v1/services/aigc/video-generation/video-synthesis")
        self.assertEqual(post.headers["X-DashScope-Async"], "enable")
        payload = json.loads(post.content)
        self.assertEqual(payload["model"], "example-video")
        self.assertEqual(payload["parameters"], dict(duration=3, seed=2147483647, prompt_extend=False,
                                                     audio=False, ratio="adaptive", watermark=False, resolution="480P"))
        self.assertEqual([i["type"] for i in payload["input"]["media"]], ["first_frame", "last_frame"])
        self.assertTrue(payload["input"]["media"][0]["url"].startswith("data:image/png;base64,"))
        for poll in polls:
            self.assertEqual((poll.method, poll.url.path), ("GET", "/api/v1/tasks/vid-1"))
            self.assertNotIn("X-DashScope-Async", poll.headers)
            self.assertIn("Authorization", poll.headers)
        with self.assertRaises(AgentError):
            c.build_video("走路", self.frame, 3, audio_url=AUDIO, audio_seconds=3)

    def test_driving_protocols_audio_and_duration(self):
        for api, minimum in (("wan-i2v-2.7", 2), ("wan-flash-2.6", 3)):
            c = self.client(api, "720P", "driving")
            self.assertEqual(request_seconds(c.spec, c.options, 0.2), minimum)
            audio = dict(audio_url=AUDIO, audio_seconds=minimum)
            payload = c.build_video("说话", self.frame, minimum, **audio)
            self.assertEqual(payload["parameters"]["resolution"], "720P")
            self.assertEqual(payload["parameters"]["duration"], minimum)
            if api == "wan-i2v-2.7":
                payload = c.build_video("说话", self.frame, minimum, last_frame=self.frame, **audio)
                self.assertEqual([i["type"] for i in payload["input"]["media"]],
                                 ["first_frame", "last_frame", "driving_audio"])
                self.assertEqual(payload["input"]["media"][-1]["url"], AUDIO)
                self.assertNotIn("audio", payload["parameters"])
            else:
                self.assertTrue(payload["parameters"]["audio"])
                self.assertEqual(payload["input"]["audio_url"], AUDIO)
                self.assertTrue(payload["input"]["img_url"].startswith("data:image/png;base64,"))
                with self.assertRaises(AgentError):
                    c.build_video("说话", self.frame, 3, last_frame=self.frame, **audio)
            for url, length in ((AUDIO, minimum - 0.1), (AUDIO, None), (AUDIO, 6), (AUDIO, 31),
                                (None, 3), ("file:///voice.wav", 3), ("data:audio/wav;base64,eA==", 3),
                                ("https://127.0.0.1/voice.wav", 3), ("http://example.org/voice.wav", 3)):
                with self.subTest(api=api, length=length), self.assertRaises(AgentError):
                    c.build_video("说话", self.frame, 5, audio_url=url, audio_seconds=length)
        self.assertFalse(self.calls)

    def test_no_auto_split_or_prompt_truncation(self):
        for c, maximum, limit in [(self.client(), 30, 20000), (self.client("wan-i2v-2.7", "1080P", "driving"), 15, 5000),
                                  (self.client("wan-flash-2.6", "720P", "driving"), 15, 1500)]:
            self.assertEqual(request_seconds(c.spec, c.options, maximum - 0.1), maximum)
            for length in (0, True, float("nan"), float("inf"), maximum + 0.1):
                with self.assertRaises(AgentError):
                    request_seconds(c.spec, c.options, length)
            with self.assertRaisesRegex(AgentError, "提示词"):
                c.build_video("文" * (limit + 1), self.frame, 4)

    def test_rejected_unknown_and_interrupted_are_never_resubmitted(self):
        c = self.client()
        body = c.build_image("漫画人物", "16:9")
        self.replies = [httpx.Response(403, json={"message": IMAGE}), httpx.Response(503),
                        httpx.ReadTimeout(IMAGE), httpx.Response(200, content=b"?"), {}]
        with self.assertRaises(AgentError) as refused:
            c.submit(body)
        self.assertNotIsInstance(refused.exception, UnknownSubmission)
        self.assertNotIn("private", str(refused.exception))
        for _ in range(4):
            with self.assertRaises(UnknownSubmission) as error:
                c.submit(body)
            self.assertNotIn("private", str(error.exception))
        self.assertEqual(len(self.calls), 5)

    def test_expired_and_mismatched_task_ids(self):
        c = self.client()
        for status, expected in (("CANCELED", "failed"), ("FAILED", "failed"), ("UNKNOWN", "unknown")):
            self.replies.append(video_receipt(status))
            self.assertEqual(c.query("vid-1")["state"], expected)
        self.replies.extend([video_receipt("SUCCEEDED", task="other"), httpx.ReadTimeout(VIDEO)])
        for task in ("vid-1", "vid-1", "../bad?id=2"):
            with self.assertRaises(AgentError):
                c.query(task)
        self.assertEqual([r.method for r in self.calls], ["GET"] * 5)

    def test_conflicting_usage_pauses_with_original_task_id(self):
        c = self.client()
        for problem in ({"served_model": "other"}, {"SR": 1080}, {"input_video_duration": 1}):
            self.replies.append(video_receipt("SUCCEEDED", duration=5, **problem))
            self.assertEqual(c.query("vid-1"), {"task_id": "vid-1", "state": "unknown"})
        self.replies.append(video_receipt("SUCCEEDED", output_video_duration=2.5))
        self.assertEqual(c.query("vid-1")["billed_seconds"], 2.5)
        self.replies.append(video_receipt("SUCCEEDED"))
        self.assertNotIn("billed_seconds", c.query("vid-1"))
        self.assertEqual([r.method for r in self.calls], ["GET"] * 5)

    def test_download_denies_redirects_and_keeps_signatures_private(self):
        c = self.client()
        self.replies = [httpx.Response(302, headers={"Location": AUDIO}), httpx.ReadError(VIDEO)]
        for url in (VIDEO, VIDEO, AUDIO, VIDEO.replace("https:", "http:"), VIDEO.replace("aliyuncs.com", "aliyuncs.com.invalid")):
            with self.assertRaises(AgentError) as error:
                c.download(url)
            self.assertNotIn("private", str(error.exception))
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all("Authorization" not in r.headers for r in self.calls))

    def test_equivalent_usage_formats_preserve_success_without_guessing_charges(self):
        for resolution, sr in [("480P", "480P"), ("720P", " 720p "), ("1080P", 1080.0), ("480P", None)]:
            c = self.client(resolution=resolution)
            self.replies.append(video_receipt("SUCCEEDED", SR=sr, duration=" 3.25 ",
                                              input_video_duration="0.0", served_model=None))
            self.assertEqual(c.query("vid-1"), {"task_id": "vid-1", "state": "succeeded",
                                               "url": VIDEO, "billed_seconds": 3.25})
        self.replies.append(video_receipt("SUCCEEDED", duration=None, output_video_duration="2"))
        self.assertEqual(c.query("vid-1")["billed_seconds"], 2)
        for usage in (None, {}, "invalid", {"duration": True}, {"duration": "NaN"}, {"duration": "-3"}):
            self.replies.append({**video_receipt("SUCCEEDED"), "usage": usage})
            self.assertEqual(c.query("vid-1"), {"task_id": "vid-1", "state": "succeeded", "url": VIDEO})
        self.replies.append({**image_receipt(), "usage": {"image_count": "1"}})
        self.assertEqual(c.submit(c.build_image("角色", "1:1"))["outputs"], 1)

    def test_only_exact_or_calendar_dated_model_is_priced(self):
        c = self.client()
        for name in ("example-video", "example-video-2026-12-24", "example-video-20261224"):
            self.replies.append(video_receipt("SUCCEEDED", duration="2", served_model=name))
            receipt = c.query("vid-1")
            self.assertEqual((receipt["served_model"], receipt["billed_seconds"]), (name, 2))
        for name in ("other-2026-12-24", "example-video-2026-02-30", "example-video-2026-W01-2",
                     "example-video-20261224-preview", "example-video2-20261224", "example-video-plus"):
            self.replies.append(video_receipt("SUCCEEDED", duration="2", served_model=name))
            receipt = c.query("vid-1", include_disputed=True)
            self.assertEqual((receipt["disputed"], receipt["url"]), ("模型", VIDEO))
            self.assertNotIn("billed_seconds", receipt)

    def test_dispute_fields_normalizes_single_multi_and_legacy_strings_without_substring_matches(self):
        self.assertEqual(dispute_fields(None), ())
        self.assertEqual(dispute_fields(""), ())
        self.assertEqual(dispute_fields("模型"), ("模型",))
        self.assertEqual(dispute_fields("模型、分辨率"), ("模型", "分辨率"))
        self.assertEqual(dispute_fields(["模型", "输入视频时长", "", 123]), ("模型", "输入视频时长"))
        self.assertNotIn("时长", dispute_fields("输入视频时长"))

        c = self.client(resolution="720P")
        # Both legacy string and normalized tuple keep prior disputes when fields vanish.
        for prior in ("模型、分辨率", ("模型", "分辨率")):
            self.replies.append(video_receipt("SUCCEEDED", duration="3"))
            receipt = c.query("vid-1", include_disputed=True, prior_disputes=prior)
            self.assertEqual(receipt["disputed"], "模型、分辨率")
            self.assertNotIn("billed_seconds", receipt)
        # Clarifying only one dispute still keeps the remaining dispute active.
        self.replies.append(video_receipt("SUCCEEDED", served_model="example-video", duration="3"))
        receipt = c.query("vid-1", include_disputed=True, prior_disputes=("模型", "分辨率"))
        self.assertEqual(receipt["disputed"], "分辨率")
        self.assertNotIn("billed_seconds", receipt)
        # Clarifying all disputed fields clears the dispute and restores billing confirmation.
        self.replies.append(video_receipt("SUCCEEDED", served_model="example-video", SR="720P", duration="3"))
        receipt = c.query("vid-1", include_disputed=True, prior_disputes=("模型", "分辨率"))
        self.assertNotIn("disputed", receipt)
        self.assertEqual(receipt["billed_seconds"], 3)


class BailianErrorTests(unittest.TestCase):
    """Exercise the actual job boundary without a server, media service or saved project."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "data" / "state.db")
        self.addCleanup(self.store.close)
        self.calls, self.replies = [], []

        def respond(request):
            self.calls.append(request.method)
            return self.replies.pop(0)

        self.client = BailianClient(*specs(), transport=httpx.MockTransport(respond))
        self.addCleanup(self.client.close)
        self.jobs = CloudJobs(self.store, self.client, "demo", timeout=0, poll_interval=0)
        self.private = "sk-private-test PromptText " + VIDEO

    def plan(self, kind):
        return self.store.ensure("demo", "r", kind, str(len(self.calls)), {
            "provider": "aliyun", "service": self.client.service, "simulated": True,
            "generation_spec": self.client.spec.model_dump()})

    def execute_error(self, *responses, image=False, unknown=False):
        self.replies.extend(responses)
        jid = self.plan("image" if image else "video")
        body = (self.client.build_image("PromptText", "1:1") if image else
                self.client.build_video("PromptText", picture(), 2))
        with self.assertRaises(UnknownSubmission if unknown else AgentError) as caught:
            self.jobs.execute(jid, self.root / jid, body)
        job = self.store.get(jid)
        self.assertEqual(job["state"], "unknown" if unknown else "failed")
        self.assertEqual(caught.exception.problem["code"],
                         "submission_unknown" if unknown else "external_execution_failed")
        self.assertEqual(job["error"], str(caught.exception))
        self.assert_private(caught.exception.problem)
        return job

    def assert_private(self, value):
        rows = [tuple(row) for query in ("SELECT error, result, prompt_id FROM jobs", "SELECT detail FROM events")
                for row in self.store.db.execute(query)]
        self.assertNotRegex(str((rows, value)), r"private|PromptText|Signature|https://|sk-")

    def test_oversized_request_keeps_local_reason_before_claim(self):
        jid = self.plan("video")
        frame = picture(size=(2048, 1024), fmt="BMP")
        with self.assertRaisesRegex(AgentError, "16 MiB"):
            self.jobs.execute(jid, self.root / jid,
                              lambda: self.client.build_video("PromptText", frame, 2, last_frame=frame))
        job = self.store.get(jid)
        self.assertEqual((job["state"], job["attempts"], self.calls), ("planned", 0, []))

    def test_rejections_keep_status_and_only_recognized_codes(self):
        cases = [(400, "DataInspectionFailed", "内容审核"), (403, "Arrearage", "欠费"),
                 (429, "Throttling", "限流"), (422, "InvalidParameter", "参数")]
        for status, code, hint in cases:
            with self.subTest(code=code):
                response = httpx.Response(status, json={"code": code, "message": self.private})
                job = self.execute_error(response, image=True)
                for part in (f"HTTP {status}", code, hint):
                    self.assertIn(part, job["error"])
                with self.assertRaisesRegex(AgentError, "原百炼任务已失败"):
                    self.jobs.execute(job["job_id"], self.root / job["job_id"], {})
        self.assertEqual(self.calls, ["POST"] * len(cases))

    def test_untrusted_code_and_malformed_rejections_do_not_leak_or_change_state(self):
        for code in ("sk-private-test", "PromptText", VIDEO, "Arrearage\nPromptText", ["Arrearage"], None):
            response = httpx.Response(401, json={"code": code, "message": self.private})
            job = self.execute_error(response)
            self.assertIn("HTTP 401", job["error"])
            self.assertNotIn("Arrearage", job["error"])
        job = self.execute_error(httpx.Response(413, content=self.private.encode()))
        self.assertIn("HTTP 413", job["error"])

    def test_failed_on_submit_or_poll_retains_original_task_and_safe_reason(self):
        for poll in (False, True):
            failed = video_receipt("FAILED")
            failed["output"].update(code="DataInspectionFailed", message=self.private, video_url=VIDEO)
            replies = [httpx.Response(200, json=video_receipt("PENDING"))] if poll else []
            job = self.execute_error(*replies, httpx.Response(200, json=failed))
            self.assertEqual(job["prompt_id"], "vid-1")
            self.assertIn("FAILED", job["error"])
            self.assertIn("DataInspectionFailed", job["error"])
        self.assertEqual(self.calls, ["POST", "POST", "GET"])

    def test_failed_receipt_never_exposes_untrusted_code_message_or_url(self):
        failed = video_receipt("CANCELED")
        failed["output"].update(code="sk-private-test", message=self.private, video_url=VIDEO)
        self.replies.append(httpx.Response(200, json=failed))
        self.assertEqual(self.client.query("vid-1"),
                         {"state": "failed", "task_id": "vid-1", "task_status": "CANCELED"})

    def test_rejected_query_remains_unknown_until_reconciled_with_original_id(self):
        job = self.execute_error(httpx.Response(200, json=video_receipt("PENDING")),
                                 httpx.Response(429, json={"code": "Throttling", "message": self.private}),
                                 unknown=True)
        self.assertIn("HTTP 429", job["error"])
        self.assertIn("Throttling", job["error"])
        self.assertEqual(job["prompt_id"], "vid-1")
        item = next(outstanding(self.root, self.store, "demo"))
        data = {"project_id": "demo", **{k: item[k] for k in ("scope", "attempt", "job_id")}}
        failed = video_receipt("FAILED")
        failed.update(code="InvalidParameter", message=self.private)
        self.replies.append(httpx.Response(200, json=failed))
        result = reconcile(self.root, self.store, None, "demo", data, cloud_provider=self.client)
        self.assertEqual(result["status"], "failed")
        self.assertIn("InvalidParameter", result["message"])
        self.assertEqual(self.store.get(job["job_id"])["error"], result["message"])
        self.assert_private(result)
        self.assertEqual(self.calls, ["POST", "GET", "GET"])

    def test_ambiguous_post_and_mismatched_failed_receipt_never_authorize_resubmission(self):
        for response in (httpx.Response(503, json={"code": "Arrearage"}),
                         httpx.Response(200, json={"code": "Arrearage", "output": {"task_status": "FAILED"}})):
            job = self.execute_error(response, unknown=True)
            self.assertNotIn("Arrearage", job["error"])
            with self.assertRaises(UnknownSubmission):
                self.jobs.execute(job["job_id"], self.root / job["job_id"], {})
        job = self.execute_error(httpx.Response(200, json=video_receipt("PENDING")),
                                 httpx.Response(200, json=video_receipt("FAILED", task="wrong")), unknown=True)
        self.assertEqual(job["prompt_id"], "vid-1")
        self.assertEqual(self.calls, ["POST", "POST", "POST", "GET"])
