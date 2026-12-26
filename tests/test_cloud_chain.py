"""Offline cloud production from a screenplay to a decoded, subtitled test card.

The SDK answers, portraits, motion, voice and judgements are synthetic. Planning,
locking, candidate selection, job recovery, accounting and FFmpeg run normally.
"""
import asyncio
import base64
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from itertools import count
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

import httpx
from PIL import Image

from manju_agent import cli
from manju_agent.aliyun import AliyunClient, generation_schema
from manju_agent.cloud_jobs import CloudJobs
from manju_agent.desktop import DesktopWorkspace
from manju_agent.director import Director, status
from manju_agent.engine import Production
from manju_agent.generation import CloudOptions, Generation
from manju_agent.media import Media, artifact
from manju_agent.models import Dialogue, Plan, Settings
from manju_agent.offline_guard import forbid_inference
from manju_agent.planning_repair import writer_view
from manju_agent.production_cost import production_cost
from manju_agent.store import Store
from manju_agent.story import Claim, StoryLine
from manju_agent.util import AgentError, read_json, write_json
from manju_agent.workbench import Workbench
from test_correctness import SOURCE, facts_plan
from test_directed_repair import eligible, reject
from test_director import fake_visual
from test_pipeline import temporary_workspace


def image_sha(uri):
    return sha256(base64.b64decode(uri.split(",", 1)[1], validate=True)).hexdigest()


def story_replies(project_id):
    plan = facts_plan()
    plan.project_id = project_id
    for n, (shot, text) in enumerate(zip(plan.shots, ["请收好钥匙", "我拿到了"]), 1):
        line = Dialogue(line_id=f"line{n}", speaker_id=shot.characters[0].character_id, text=text)
        plan.dialogue.append(line)
        plan.story_facts.dialogue.append(StoryLine(
            line_id=line.line_id, speaker_id=line.speaker_id, text=text, delivery=line.delivery,
            provenance=Claim(basis="creative", note="模拟分镜对白")))
        shot.dialogue_ids = [line.line_id]
        shot.workflow_kind = "image_to_video"
        shot.video_prompt = shot.action
        shot.estimated_duration_seconds = 3.25
    return iter([
        plan.story_facts.model_dump(exclude={"source_text", "source_sha256", "version"}),
        writer_view(plan.model_dump(), generation_schema(plan.story_facts)),
        {"decision": "pass", "issues": [], "note": "模拟独立语义审核"},
    ])


class CloudEpisode:
    host = "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/"

    def __init__(self, root, *, resume=False, video_model=None, resolution="480P"):
        self.root = root
        self.trace = []
        self.reviews = []
        self.voices = []
        self.audio_urls = []
        self.images = {}
        self.videos = {}
        self.image_ids, self.video_ids = count(1), count(1)
        self.rework = False
        self.interrupt = ""
        self.settings = s = Settings()
        s.media.width, s.media.height = (480, 854) if resolution == "480P" else (720, 1280)
        s.aliyun.api_key_env = "MANJU_TEST_CLOUD_CREDENTIAL"
        s.aliyun.base_url = "https://dashscope.aliyuncs.com/api/v1"
        s.aliyun.llm_model = "fixture-writer"
        s.quality.vision_model = "fixture-vision"
        s.comfyui.models_path = str(root / "no-local-weights")
        self.workspace = DesktopWorkspace(root)
        if resume:
            self.project, = self.workspace.history()
            self.replies = iter(())
        else:
            write_json(root / "config.json", s.model_dump())
            options = CloudOptions.load(root)
            video = options.video(video_model or options.video_model, resolution)
            spec = Generation(production_mode="cloud", image_model=options.image_model,
                              video_model=video.id, video_resolution=resolution, audio_mode=video.audio_mode)
            self.project = self.workspace.prepare("门口的钥匙", SOURCE, 7, "9:16", False, s, generation=spec)
            self.replies = story_replies(self.project.project_id)
        self.transport = httpx.MockTransport(self.handle)
        self.media = Media(s.media)

    def planning_reply(self, **kwargs):
        reply = next(self.replies)
        self.trace.append({"event": "planning", "keys": sorted(reply)})
        return {"status_code": 200, "request_id": f"plan-{len(self.trace)}", "output": {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply)}}]}}

    def plan(self):
        p = self.project
        args = SimpleNamespace(project=p.project_id, story=p.story_file, seconds=p.seconds,
                               aspect=p.aspect, strategy=p.production_strategy,
                               retry_unknown=False, retry_failed=False)
        client = AliyunClient(self.settings.aliyun, call=self.planning_reply, transport=self.transport)
        cli.story_plan(self.root, self.settings, args, planning_client=client)
        path, = (self.root / "projects" / p.project_id / "drafts").glob("*/plan.json")
        p.plan_path = str(path)
        self.workspace.save(p)
        return Plan.model_validate(read_json(path))

    def voice(self, line, directory):
        self.voices.append(line.line_id)
        path = directory / "silence.wav"
        with wave.open(str(path), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            out.writeframes(bytes(16000 * 2 * 3))
        return {"path": str(path), "duration": 3, "files": [artifact(path)]}

    def review(self, context, frames, refs):
        key = context["stage"], context["requirements"]["shot_id"]
        self.reviews.append(key)
        if self.rework and key in {("image", "s1"), ("video", "s1")} and self.reviews.count(key) == 1:
            return {**reject(context, "distortion"), "summary": "模拟审片发现肢体结构失真"}
        return fake_visual(context)

    def mock_audio_url(self, wav):
        if self.media.audio_duration(wav) != 3:
            raise AssertionError("incomplete test WAV")
        url = f"https://voice.invalid/fixture-{len(self.audio_urls)+1}.wav"
        self.audio_urls.append(url)
        return url

    def handle(self, request):
        path = request.url.path
        entry = {"event": request.method, "path": path}
        self.trace.append(entry)
        if request.method == "POST":
            data = json.loads(request.content)
            params = data["parameters"]
            entry["model"] = data["model"]
            if path == "/api/v1/services/aigc/multimodal-generation/generation":
                name = f"image-{next(self.image_ids)}"
                content = data["input"]["messages"][0]["content"]
                entry.update(id=name, size=params["size"],
                             references=[image_sha(row["image"]) for row in content if "image" in row])
                if self.interrupt == "image":
                    raise httpx.ReadTimeout("lost image POST reply")
                self.images[name] = params["size"]
                result = {"type": "image", "image": self.host + name + ".png?fake=1"}
                return httpx.Response(200, json={"request_id": name, "usage": {"image_count": 1},
                    "output": {"choices": [{"finish_reason": "stop", "message": {"content": [result]}}]}})
            if path == "/api/v1/services/aigc/video-generation/video-synthesis":
                name = f"video-{next(self.video_ids)}"
                self.videos[name] = params["duration"]
                inputs = data["input"]
                media = inputs.get("media", [])
                first = media[0]["url"] if media else inputs["img_url"]
                audio = next((x["url"] for x in media if x["type"] == "driving_audio"), inputs.get("audio_url"))
                entry.update(id=name, duration=params["duration"], resolution=params["resolution"],
                             media=[x["type"] for x in media], first=image_sha(first),
                             driver=audio in self.audio_urls, audio=params.get("audio"))
                return httpx.Response(200, json={"request_id": "post-" + name, "output": {
                    "task_id": name, "task_status": "PENDING"}})
        if request.method == "GET" and path.startswith("/api/v1/tasks/"):
            name = path.split("/")[-1]
            seconds = self.videos[name]
            return httpx.Response(200, json={"request_id": "get-" + name,
                "output": {"task_id": name, "task_status": "SUCCEEDED",
                           "video_url": self.host + name + ".mp4?fake=1"},
                "usage": {"duration": seconds, "output_video_duration": seconds, "input_video_duration": 0}})
        if request.method == "GET" and str(request.url).startswith(self.host):
            name = Path(path).stem
            if name in self.images:
                size = tuple(map(int, self.images[name].split("*")))
                png = BytesIO()
                Image.new("RGB", size, (int(name.split("-")[1]) * 20, 80, 130)).save(png, format="PNG")
                return httpx.Response(200, content=png.getvalue(), headers={"Content-Type": "image/png"})
            if self.interrupt == "download":
                raise httpx.ReadTimeout("lost video download")
            target = self.root / (name + ".mp4")
            color = "steelblue" if name == "video-1" else "seagreen"
            size = "480x854" if self.project.video_resolution == "480P" else "720x1280"
            self.media.run(["-f", "lavfi", "-i", f"color=c={color}:s={size}:r=24:d={self.videos[name]}",
                            "-vf", "drawgrid=w=80:h=80:t=1:c=white@0.25,hue=h=10*t",
                            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(target)])
            return httpx.Response(200, content=target.read_bytes(), headers={"Content-Type": "video/mp4"})
        raise AssertionError(f"unexpected route {request.method} {path}")

    def render(self, **kwargs):
        # Re-open the persisted project and SQLite database on every attempt.
        project, = self.workspace.history()
        plan = Plan.model_validate(read_json(Path(project.plan_path)))
        settings = project.production_settings(Settings.load(self.root))
        self.trace.append({"event": "director", **kwargs})
        with closing(Production(self.root, settings, simulated=True, tts_provider=self.voice,
                                cloud_transport=self.transport, audio_source=self.mock_audio_url)) as p:
            p.aliyun._call = self.planning_reply  # No other LLM replies are available.
            director = Director(p, decide_provider=eligible, review_provider=self.review)
            try:
                result = asyncio.run(director.run(plan, **kwargs))
                project.output_path = result.get("path", "")
                if result.get("result_state") in {"delivered", "delivered_with_defects"}:
                    project.stage = "制作完成"
                return result
            finally:
                self.cost = production_cost(p.store, project.project_id)
                self.jobs = [p.store.get(row[0]) for row in p.store.db.execute("SELECT job_id FROM jobs")]
                self.report = director.report
                if self.report.get("snapshot_path"):
                    project.plan_path = self.report["snapshot_path"]
                    self.workspace.save(project)


class CloudChainTests(unittest.TestCase):
    def setUp(self):
        blocked = self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse, blocked)
        self.enterContext(patch.dict(os.environ, {"MANJU_TEST_CLOUD_CREDENTIAL": "offline"}))
        self.episode = CloudEpisode(Path(self.enterContext(temporary_workspace(prefix="cloud-"))))

    def assert_director_cancelled(self, expected):
        e = self.episode
        with self.assertRaises(AgentError) as caught:
            e.render()
        self.assertEqual(caught.exception.problem["code"], "director_stopped")
        with closing(Store(e.root / "data/state.db", read_only=True)) as store:
            saved = status(store, e.project.project_id)
            self.assertFalse(store.problem_records(e.project.project_id))
        snapshot = read_json(Path(e.report["snapshot_path"]).with_name("state.json"))
        for report in (e.report, saved, snapshot):
            self.assertEqual((report["stage"], report["result_state"]), (expected, expected))
            self.assertNotIn("last_problem", report)

    def test_cloud_poll_pause_stop_then_resume_same_video_without_resubmitting(self):
        e = self.episode
        e.plan()
        marker = e.root / "projects" / e.project.project_id / "cancel.request"
        polls = []

        def interrupt(request):
            if request.method == "GET" and request.url.path.startswith("/api/v1/tasks/"):
                task_id = request.url.path.split("/")[-1]
                polls.append(task_id)
                if len(polls) <= 2:
                    marker.write_text("pause" if len(polls) == 1 else "stop dispatching", encoding="utf-8")
                    return httpx.Response(200, json={"output": {"task_id": task_id, "task_status": "RUNNING"}})
            return e.handle(request)

        e.transport = httpx.MockTransport(interrupt)
        for expected in ("paused", "stopped"):
            self.assert_director_cancelled(expected)
            video, = [j for j in e.jobs if j["kind"] == "video" and j["attempts"]]
            self.assertEqual((video["prompt_id"], video["attempts"], video["state"]), ("video-1", 1, "running"))
            marker.unlink()
        self.assertEqual(e.render()["result_state"], "delivered")
        self.assertEqual(polls[:3], ["video-1"] * 3)
        self.assertEqual(len(e.videos), 2)
        self.assertTrue(any(j["job_id"] == video["job_id"] and j["state"] == "succeeded"
                            and j["attempts"] == 1 for j in e.jobs))

    def test_cloud_pause_before_video_dispatch_keeps_jobs_unsubmitted(self):
        e = self.episode
        e.plan()
        ensure = Production.ensure

        def prepare(p, project, revision, kind, *args, **kwargs):
            jid = ensure(p, project, revision, kind, *args, **kwargs)
            if kind == "video":
                p.cancel_path.write_text("pause", encoding="utf-8")
            return jid

        with patch.object(Production, "ensure", prepare):
            self.assert_director_cancelled("paused")
        videos = [j for j in e.jobs if j["kind"] == "video"]
        self.assertTrue(videos)
        self.assertTrue(all(j["state"] == "planned" and not j["attempts"] for j in videos))
        self.assertFalse(e.videos)

    def test_cloud_pause_during_repair_wait_preserves_candidate_and_repair_limit(self):
        e = self.episode
        e.plan()
        marker = e.root / "projects" / e.project.project_id / "cancel.request"
        original_review, original_poll = e.review, CloudJobs._poll
        sleeps = []

        def review(context, frames, refs):
            if (context["stage"] == "video" and context["requirements"]["shot_id"] == "s1"
                    and not context.get("repair_checks")):
                return reject(context, "distortion")
            return original_review(context, frames, refs)

        def pause(seconds):
            sleeps.append(seconds)
            marker.write_text("pause", encoding="utf-8")

        def poll(jobs, job, receipt):
            if job["kind"] != "video_candidate":
                return original_poll(jobs, job, receipt)
            jobs.poll_interval = 15
            with patch.object(jobs.provider, "query", return_value=receipt), \
                    patch("manju_agent.cloud_jobs.time", wraps=time) as clock:
                clock.sleep.side_effect = pause
                return original_poll(jobs, job, receipt)

        e.review = review
        with patch.object(CloudJobs, "_poll", poll):
            self.assert_director_cancelled("paused")
        self.assertEqual(sleeps, [1])
        candidate, = [j for j in e.jobs if j["kind"] == "video_candidate"]
        self.assertEqual(e.report["repair_attempts"][candidate["job_id"]]["outcome"], "generating")
        marker.unlink()
        e.render()
        resumed, = [j for j in e.jobs if j["kind"] == "video_candidate"]
        self.assertEqual((resumed["state"], resumed["attempts"], resumed["prompt_id"]),
                         ("succeeded", 1, candidate["prompt_id"]))
        self.assertEqual((e.cost["repairs"], len(e.videos)), (1, 3))

    def test_cloud_upgrade_resumes_billed_video_and_cleans_only_new_repair(self):
        from manju_agent.cloud_generation import CloudGeneration
        e = self.episode
        e.plan()

        def old_binding(cloud, revision, shot, payload):
            payload.pop("video_prompt_version")
            return {**payload, "prompt": "旧提示 " + payload["performance"]["dialogue"][0]["text"]}

        e.interrupt = "download"
        with patch.object(CloudGeneration, "video_binding", old_binding), self.assertRaises(AgentError):
            e.render()
        old = next(j for j in e.jobs if j["kind"] == "video" and j["prompt_id"])
        original = e.review

        def review(context, frames, refs):
            if (context["stage"] == "video" and context["requirements"]["shot_id"] == old["logical_id"]
                    and not context.get("repair_checks")):
                return reject(context, "distortion")
            return original(context, frames, refs)

        e.review = review
        e.interrupt = ""
        e.render(retry_failed=True)
        self.assertEqual(len(e.videos), 3)
        self.assertTrue(any(j["job_id"] == old["job_id"] and j["state"] == "succeeded" for j in e.jobs))
        repaired, = [j["payload"] for j in e.jobs if j["kind"] == "video_candidate"]
        self.assertEqual(repaired["repair_basis_job"], old["job_id"])
        self.assertNotIn(old["payload"]["performance"]["dialogue"][0]["text"], repaired["prompt"])
        self.assertEqual(repaired["video_prompt_version"], 2)

    def test_cloud_overlay_retries_once_then_uses_clean_frame(self):
        e = self.episode
        e.plan()
        original_review = e.review

        def review(context, frames, refs):
            value = original_review(context, frames, refs)
            if context["stage"] == "video" and context["requirements"]["shot_id"] == "s1":
                self.assertIn("solo_video", context)
                self.assertTrue(context["performance"]["dialogue"][0]["text"])
                value.update(unexpected_overlay=True, decision="pass",
                             issues=[dict(code="unclear", evidence="底部出现字幕‘错误对白’", noncritical=True)])
            return value

        e.review = review
        e.render()
        self.assertEqual(e.cost["repairs"], 1)
        self.assertEqual(len(e.videos), 3)
        self.assertEqual(e.reviews.count(("video", "s1")), 2)
        self.assertEqual(e.report["fallback_shots"], ["s1"])
        self.assertEqual(e.report["result_state"], "delivered_with_defects")
        retry, = [j["payload"] for j in e.jobs if j["kind"] == "video_candidate"]
        self.assertIn("不得生成对白字幕", retry["prompt"])
        self.assertNotIn("请收好钥匙", retry["prompt"])
        self.assertEqual(retry["repair_checks"][0]["code"], "distortion")
        self.assertEqual(len(e.images), 5)

    def test_cloud_subtitle_evidence_and_ordinary_minor_issues(self):
        from manju_agent.director_review import cloud_video_findings
        from manju_agent.visual_audit import VisualVerdict
        for message, expected in [
            ("字幕显示‘无效对白’，属校对问题。", True),
            ("对白字幕与剧情意图一致。", True),
            ("帧3出现字幕‘意外文字’。", True),
            ("画面下方有多余的硬字幕。", True),
            ("画面文字为乱码。", True),
            ("没有出现字幕，画面正常。", False),
            ("上一版出现字幕，当前已修复。", False),
            ("无对白字幕与人物遮挡，场景一致。", False),
            ("未发现水印，手机上有要求的文字。", False),
            ("衣褶略有畸变。", False),
        ]:
            with self.subTest(message=message):
                raw = dict(decision="pass", summary=message, issues=[
                    dict(code="distortion", noncritical=True, evidence="轻微纹理变化")])
                v = VisualVerdict.model_validate(raw)
                self.assertEqual(cloud_video_findings(v, raw, {}, {}, set(), False), expected)
                self.assertEqual(v.decision, "rework" if expected else "pass")
                self.assertEqual(any(i.code == "distortion" and not i.noncritical for i in v.issues), expected)

    def test_cloud_overlay_can_use_a_warned_keyframe_without_adopting_bad_video(self):
        e = self.episode
        e.plan()
        original = e.review

        def review(context, frames, refs):
            value = original(context, frames, refs)
            if context["requirements"]["shot_id"] == "s1":
                if context["stage"] == "image":
                    return reject(context, "distortion")
                if context["stage"] == "video":
                    value.update(unexpected_overlay=True, issues=[
                        dict(code="unclear", evidence="衣褶纹理轻微变化", noncritical=True)])
            return value

        e.review = review
        result = e.render()
        self.assertEqual(result["result_state"], "delivered_with_defects")
        self.assertEqual(e.report["fallback_shots"], ["s1"])
        self.assertEqual(e.report["dynamic_shots"], 1)
        self.assertEqual(e.cost["repairs"], 1)
        self.assertEqual(len(e.videos), 2)
        self.assertEqual(set(e.report["shot_warnings"]["s1"]), {"image", "video"})
        warning = e.report["shot_warnings"]["s1"]["video"]
        self.assertEqual(warning["severity"], "critical")
        self.assertTrue(warning["requires_review"])
        shot = e.report["shot_results"]["s1"]
        self.assertIsNone(shot["video_job"])
        clip = next(j["payload"] for j in e.jobs if j["job_id"] == shot["clip_job"])
        self.assertFalse(clip["is_video"])
        self.assertEqual(clip["source_sha256"], e.report["stage_results"]["s1"]["image"]["sha256"])
        self.assertTrue(Path(result["path"]).is_file())

    def test_cloud_caption_only_repair_skips_anatomy_but_keeps_real_hand_defects(self):
        from manju_agent.director_repair import video_prompt
        shot = self.episode.plan().shots[0]
        base = dict(provider="aliyun", prompt="保持单人构图。", references=[], duration=4)
        overlay = dict(code="distortion", evidence="底部出现字幕，文字扭曲", at_seconds=1, end_seconds=2)
        hand = dict(code="distortion", evidence="手指扭曲")
        for issues, geometry in [([overlay], False), ([overlay, hand], True), ([hand], True)]:
            with self.subTest(issues=issues):
                prompt, targets = video_prompt(shot, base, dict(issues=issues, unexpected_overlay=overlay in issues))
                self.assertEqual("anatomy" in prompt, geometry)
                self.assertEqual("不得生成对白字幕" in prompt, overlay in issues)
                if overlay in issues:
                    self.assertIn(dict(code="distortion", at_seconds=1, end_seconds=2), targets)

    def test_history_words_do_not_erase_a_current_missing_subject(self):
        from manju_agent.director_review import cloud_video_findings
        from manju_agent.visual_audit import VisualVerdict
        target = dict(code="missing_subject", characters=["a"], at_seconds=1, end_seconds=3)
        payload = dict(repair_basis_job="prior", repair_checks=[target])
        coverage = dict(points=[dict(index=i, relative_at=i) for i in range(5)],
                        repair_windows=[dict(target=target, required_indices=[0, 1, 3, 4])])
        for summary, evidence, decision in [
            ("与上一版相同，当前仍然缺人。", "", "rework"),
            ("repair_checks 中的问题仍未解决。当前帧7陆川再次消失。", "", "rework"),
            ("旧记录报缺人", "当前第2帧仍无人入画。", "rework"),
            ("上一版的问题再次发生。", "陆川离开画面未返回。", "rework"),
            ("上一版缺人，当前已无缺人现象。", "陆川全程可见。", "pass"),
            ("repair_checks 已修复，当前未见缺失。", "陆川全程可见。", "pass"),
        ]:
            with self.subTest(summary=summary):
                raw = dict(decision="rework", summary=summary, identity_passed=True, state_passed=True,
                           style_passed=True, person_count=1, subjects=[dict(character_id="a",
                               visibility="face_visible", identity="match", frame_indices=list(range(5)))],
                           issues=[dict(code="missing_subject", character_id="a", at_seconds=1,
                                        end_seconds=3, evidence=evidence)])
                v = VisualVerdict.model_validate(raw)
                cloud_video_findings(v, raw, payload, coverage, {"a"}, True)
                self.assertEqual(v.decision, decision)
                self.assertEqual([i.code for i in v.issues], ["missing_subject"] if decision=="rework" else [])

    def test_cloud_candidate_requires_current_visible_evidence_for_every_repair_frame(self):
        from manju_agent.director_review import cloud_video_findings
        from manju_agent.visual_audit import VisualVerdict
        target = dict(code="missing_subject", characters=["a"], at_seconds=1, end_seconds=3)
        payload = dict(repair_basis_job="prior", repair_checks=[target])
        coverage = dict(points=[dict(index=i, relative_at=i) for i in range(5)],
                        repair_windows=[dict(target=target, required_indices=[0, 1, 3, 4])])
        issue = dict(code="missing_subject", character_id="a", at_seconds=1, end_seconds=3)
        for indices, extra, bound, decision in [
            ([0, 1, 2, 3, 4], [], payload, "pass"),
            ([0, 1, 3, 4], [], payload, "rework"),
            ([0, 1, 2, 3, 4], [dict(code="wrong_state")], payload, "rework"),
            ([0, 1, 2, 3, 4], [], {}, "rework"),
            ([0, 1, 2, 3, 4], [], dict(payload, repair_checks=[dict(target, characters=["b"])]), "rework"),
        ]:
            raw = dict(decision="rework", summary="旧记录报缺人", identity_passed=True, style_passed=True,
                       state_passed=True, person_count=1, issues=[issue, *extra],
                       subjects=[dict(character_id="a", visibility="face_visible", identity="match",
                                      frame_indices=indices)])
            v = VisualVerdict.model_validate(raw)
            cloud_video_findings(v, raw, bound, coverage, {"a"}, True)
            self.assertEqual(v.decision, decision)
            self.assertEqual(bool(v.issues), decision != "pass")
        raw["summary"] = "当前画面仍然缺人。"
        v = VisualVerdict.model_validate(raw)
        cloud_video_findings(v, raw, payload, coverage, {"a"}, True)
        self.assertEqual(v.decision, "rework")

    def test_cloud_solo_partial_person_conflicts_with_single_headcount(self):
        from manju_agent.director_review import cloud_video_findings
        from manju_agent.visual_audit import VisualVerdict
        for solo, visibility, blocked in [(True, "partial", True), (True, "back_view", True),
                                          (True, "missing", False), (False, "partial", False)]:
            v = VisualVerdict(decision="pass", summary="人物", person_count=1,
                              subjects=[dict(character_id="b", visibility=visibility,
                                             frame_indices=[1], evidence="人物肩膀")])
            cloud_video_findings(v, {}, {}, {}, {"a"}, solo)
            self.assertEqual([i.code for i in v.issues], ["extra_subject"] if blocked else [])

    def test_story_to_film_restores_confirmed_video_without_resubmission(self):
        e = self.episode
        plan = e.plan()
        self.assertEqual(e.plan(), plan)
        self.assertEqual(len(e.trace), 3)
        e.interrupt = "download"
        with self.assertRaises(AgentError):
            e.render()
        submitted = list(e.videos)
        self.assertTrue(submitted)
        self.assertTrue(set(submitted) <= {j["prompt_id"] for j in e.jobs if j["kind"] == "video"})
        first_round = e.cost["run_id"]
        e.interrupt = ""
        result = e.render(retry_failed=True)
        self.assertEqual(result["result_state"], "delivered")
        self.assertEqual(e.report["dynamic_shots"], 2)
        self.assertFalse(e.report["fallback_shots"])
        self.assertFalse((e.root / "workflows").exists())
        self.assertCountEqual(e.voices, ["line1", "line2"])
        self.assertEqual(e.audio_urls, [])
        self.assertCountEqual([s for s, _ in e.reviews],
                              ["identity", "outfit", "outfit", "image", "image", "video", "video"])
        self.assertEqual(result["delivery_audit"]["report"]["status"], "technical_passed")
        self.assertEqual(sum(j["kind"] == "delivery_audit" for j in e.jobs), 1)
        self.assertNotIn("video_prompt", {j["kind"] for j in e.jobs})
        posts = [x for x in e.trace if x["event"] == "POST"]
        self.assertEqual(len(posts), len(e.images) + 2)
        locked = Plan.model_validate(read_json(Path(result["plan"])))
        face, = locked.visual_identities
        portraits = [c.outfits[0].reference_lock.sha256 for c in locked.characters]
        self.assertEqual(len(set(portraits)), 2)
        image_refs = {x["id"]: x["references"] for x in posts if "references" in x}
        self.assertEqual(list(image_refs.values())[:3], [[], [face.reference_lock.sha256],
                                                         [face.reference_lock.sha256]])
        first_frames = {x["id"]: x["first"] for x in posts if "first" in x}
        for shot, portrait in zip(locked.shots, portraits):
            image, = [j for j in e.jobs if j["kind"] == "image" and j["logical_id"] == shot.shot_id]
            video, = [j for j in e.jobs if j["kind"] == "video" and j["logical_id"] == shot.shot_id]
            self.assertEqual(image_refs[image["result"]["request_id"]], [portrait])
            self.assertEqual(first_frames[video["prompt_id"]], image["result"]["files"][0]["sha256"])
        self.assertEqual([(x["media"], x["resolution"]) for x in posts if "media" in x],
                         [(["first_frame"], "480P")] * 2)
        self.assertEqual(e.cost["run_id"], first_round)
        self.assertEqual((e.cost["images"], e.cost["seconds"], e.cost["unknown"]), (5, 8, 0))
        path = Path(result["path"])
        timeline = read_json(path.parent / "timeline.json")
        self.assertEqual(len(timeline["dialogue"]), 2)
        metrics = e.media.video_metrics(path)
        self.assertTrue(metrics["audio_present"])
        self.assertEqual((metrics["width"], metrics["height"]), (480, 854))
        self.assertAlmostEqual(metrics["duration"], result["duration"], delta=1/24)
        self.assertGreater(metrics["duration"], 7)
        self.assertLess(metrics["duration"], e.cost["seconds"])
        state = Workbench(e.root).snapshot()
        self.assertTrue(state["director_current"] and state["output"])
        self.assertEqual((state["image_count"], state["voice_count"]), (2,2))
        self.assertEqual(state["production_cost"], e.cost)
        for shot in state["shots"]:
            self.assertFalse(shot["reference_error"] or shot["stale"])
            self.assertTrue(shot["image"] and shot["clip"])
            # The player displays director_assessment. Editorial is for manual selection.
            self.assertEqual(shot["director_assessment"]["status"], "accepted_agent")
            self.assertEqual(shot["director_assessment"]["actor"], "agent")
            self.assertTrue(shot["reference_input_map"])

    def test_lost_portrait_reply_is_not_sent_again_after_restart(self):
        e = self.episode
        e.plan()
        e.interrupt = "image"
        for retry in (False, True):
            with self.assertRaises(AgentError):
                e.render(retry_failed=retry)
        self.assertEqual(sum(x["event"] == "POST" for x in e.trace), 1)
        self.assertEqual([j["state"] for j in e.jobs if j["kind"] == "look_candidate"], ["unknown"])
        self.assertEqual((e.cost["unknown"], e.cost["images"]), (1, 0))
        self.assertFalse(e.videos)

    def test_keyframe_repair_exhausts_shot_budget_but_other_shot_still_finishes(self):
        e = self.episode
        e.plan()
        e.rework = True
        result = e.render()
        self.assertEqual(result["result_state"], "delivered_with_defects")
        self.assertEqual(e.reviews.count(("image", "s1")), 2)
        self.assertEqual(e.reviews.count(("video", "s1")), 1)
        self.assertIn(("video", "s2"), e.reviews)
        self.assertEqual(len(e.videos), 2)
        self.assertEqual((e.cost["repairs"], e.cost["images"]), (1, 6))
        self.assertEqual([(b["shot_id"], b["stage"]) for b in e.report["cloud_repair_blocks"]],
                         [("s1", "video")])
        self.assertEqual([(p["objects"], p["stage"]) for p in e.report["remaining_problems"]],
                         [(["s1"], "video")])
        before = len(e.trace)
        replay = e.render(retry_failed=True)
        self.assertEqual(replay["result_state"], "delivered_with_defects")
        self.assertEqual([x["event"] for x in e.trace[before:]], ["director"])
        self.assertEqual((e.cost["images"], e.cost["seconds"], e.cost["total"]), (0, 0, 0))
        self.assertEqual(len(Workbench(e.root).snapshot()["human_reviews"]), 1)
        self.assertEqual((len(e.images), len(e.videos)), (6, 2))
        self.assertFalse([j for j in e.jobs if j["kind"] == "video_candidate" and j["attempts"]])

    def test_reusable_outfit_look_does_not_repair_while_another_outfit_submission_is_unknown(self):
        from manju_agent.util import UnknownSubmission
        e = self.episode
        e.plan()
        marker = e.root / "projects" / e.project.project_id / "cancel.request"
        original_review = e.review
        outfit_job = {}

        def pause_on_outfit_review(context, frames, refs):
            if context["stage"] == "outfit":
                outfit_job["logical_id"] = context["requirements"]["shot_id"]
                marker.write_text("pause", encoding="utf-8")
                return reject(context, "wrong_state")
            return original_review(context, frames, refs)

        e.review = pause_on_outfit_review
        with self.assertRaises(AgentError) as caught:
            e.render()
        self.assertEqual(caught.exception.problem["code"], "director_stopped")
        marker.unlink()

        # The first outfit look_candidate is already succeeded & reusable.
        logical_id = outfit_job["logical_id"]
        with closing(Store(e.root / "data/state.db")) as store:
            row, = [j for j in store.listing(e.project.project_id)
                    if j["kind"] == "look_candidate" and j["logical_id"] == logical_id]
            look_a = store.get(row["job_id"])
            self.assertEqual(look_a["state"], "succeeded")
            self.assertTrue(store.reusable(look_a["job_id"]))
            # Seed a second version of the same outfit look that is still unresolved (unknown).
            other_payload = {**look_a["payload"], "casting_decision": "other-version", "seed": look_a["payload"]["seed"] + 9}
            look_b = store.ensure(e.project.project_id, "other-rev", "look_candidate", logical_id, other_payload)
            store.begin(look_b)
            store.update(look_b, "unknown", error="模拟未对账")

        # Now resume: look_a is reusable (so generate_look skips check_pending_look), then
        # the cached rejection triggers an outfit repair (image_candidate).
        e.review = original_review
        before_posts = sum(x["event"] == "POST" for x in e.trace)
        for bypass_app_guard in (False, True):
            with self.subTest(bypass_app_guard=bypass_app_guard):
                ctx = (patch("manju_agent.casting_queue.check_pending_look", return_value=None)
                       if bypass_app_guard else patch.object(e, "interrupt", ""))
                with ctx, self.assertRaises(UnknownSubmission):
                    e.render()
                self.assertEqual(sum(x["event"] == "POST" for x in e.trace), before_posts)
                repairs = [j for j in e.jobs if j["kind"] == "image_candidate" and j["logical_id"] == logical_id]
                self.assertTrue(all(j["attempts"] == 0 and j["state"] == "planned" for j in repairs))

    def test_pre_begin_repair_failure_releases_reservation_so_resume_still_repairs(self):
        e = self.episode
        e.plan()
        original_review = e.review
        original_execute = CloudJobs.execute
        failed_once = {"done": False}

        def review(context, frames, refs):
            if (context["stage"] == "video" and context["requirements"]["shot_id"] == "s1"
                    and not context.get("repair_checks")):
                return reject(context, "distortion")
            return original_review(context, frames, refs)

        def fail_before_begin(jobs, jid, directory, request, *, repair=False):
            job = jobs.store.get(jid)
            if job["kind"] == "video_candidate" and not failed_once["done"]:
                failed_once["done"] = True
                # Fail inside request() before Store.begin() runs.
                raise AgentError("视频请求超过共享域名 16 MiB 限制，请压缩首尾帧后重试。")
            return original_execute(jobs, jid, directory, request, repair=repair)

        e.review = review
        with patch.object(CloudJobs, "execute", fail_before_begin), self.assertRaisesRegex(AgentError, "16 MiB"):
            e.render()
        # Repair failed before submission, so video_candidate stayed planned/attempts=0
        # and its reservation was released rather than permanently exhausting the 1-repair cap.
        candidate, = [j for j in e.jobs if j["kind"] == "video_candidate"]
        self.assertEqual((candidate["state"], candidate["attempts"]), ("planned", 0))
        with closing(Store(e.root / "data/state.db", read_only=True)) as store:
            held = store.db.execute(
                "SELECT * FROM director_reservations WHERE project=? AND key=?",
                (e.project.project_id, f"job:{candidate['job_id']}:1")).fetchone()
            self.assertIsNone(held)
        # Also seed an orphaned reserved row simulating a kill -9 between before_execute and Store.begin.
        with closing(Store(e.root / "data/state.db")) as store, store.db:
            store.db.execute(
                "INSERT OR IGNORE INTO director_reservations VALUES(?,?,?,?,?,?,?,?)",
                (e.project.project_id, f"job:{candidate['job_id']}:1", None,
                 json.dumps({"gpu": 1, "repair": 1}), "s1", "s1:video_candidate", "reserved", "{}"))
        # Resume: orphaned reservation is cleaned up and s1 still gets its 1 auto-repair.
        resumed = e.render()
        self.assertEqual(resumed["result_state"], "delivered")
        repaired, = [j for j in e.jobs if j["kind"] == "video_candidate"]
        self.assertEqual((repaired["state"], repaired["attempts"]), ("succeeded", 1))
        self.assertEqual((e.cost["repairs"], len(e.videos)), (1, 3))

    def test_prepare_constraints_refuses_split_while_shot_has_unresolved_cloud_task(self):
        from manju_agent.util import UnknownSubmission
        e = self.episode
        plan = e.plan()
        with closing(Production(e.root, e.settings, simulated=True, cloud_transport=e.transport)) as p:
            p.bind_project(plan.project_id)
            director = Director(p, decide_provider=lambda *a, **kw: {}, review_provider=e.review)
            director.plan = plan
            director.report = {"motion_mode": "per_shot_generation", "snapshot_hash": "a" * 64}
            director.reference_count = lambda *a, **kw: 1
            jid = p.ensure(plan.project_id, "rev", "video", "s1", {"provider": "aliyun"})
            p.store.begin(jid, cloud_run=p.cloud.jobs.run_id)
            p.store.update(jid, "unknown", error="未对账")
            with patch.object(p.aliyun, "structured_stage", side_effect=AssertionError("must not call split LLM")):
                with self.assertRaises(UnknownSubmission):
                    asyncio.run(director.prepare_constraints(only="s1", actual_seconds={"s1": 99}))
