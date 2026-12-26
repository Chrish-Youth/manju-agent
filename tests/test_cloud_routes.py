"""Offline checks for retakes, tail frames and workbench recovery."""
from contextlib import closing
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from manju_agent.cloud_generation import video_prompt, video_view
from manju_agent.generation import CloudOptions
from manju_agent.engine import Production
from manju_agent.offline_guard import forbid_inference
from manju_agent.reconciliation import outstanding
from manju_agent.store import Store
from manju_agent.story import requirements
from manju_agent.util import AgentError, write_json
from manju_agent.workbench import Workbench
from test_cloud_chain import CloudEpisode
from test_directed_repair import reject
from test_pipeline import temporary_workspace


class CloudRoutesTests(unittest.TestCase):
    def setUp(self):
        denied = self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse, denied)
        self.enterContext(patch.dict(os.environ, {"MANJU_TEST_CLOUD_CREDENTIAL": "offline"}))
        self.root = Path(self.enterContext(temporary_workspace(prefix="routes-")))
        self.e = CloudEpisode(self.root)
        self.plan = self.e.plan()

    def change_shot(self, **changes):
        shot = self.plan.shots[0]
        for field, value in changes.items():
            setattr(shot, field, value)
        self.plan.semantic_review.requirements_hash = requirements(self.plan)
        write_json(Path(self.e.project.plan_path), self.plan.model_dump())

    def reject_first(self, *stages):
        original = self.e.review

        def review(context, frames, refs):
            key = context["stage"], context["requirements"]["shot_id"]
            if key[0] in stages and key[1] == "s1" and key not in self.e.reviews:
                self.e.reviews.append(key)
                return reject(context, "distortion")
            return original(context, frames, refs)

        self.e.review = review

    def test_separate_audio_keeps_original_lines_for_review_only(self):
        line = self.plan.dialogue[0]
        self.change_shot(video_prompt=f'伸手交出钥匙，轻声说：“{line.text}。”',
                         action=f"轻声说{line.text}。", camera=f"固定机位，{line.text}")
        self.e.render()
        payload, = [j["payload"] for j in self.e.jobs if j["kind"] == "video" and j["logical_id"] == "s1"]
        self.assertEqual(payload["video_prompt_version"], 2)
        timed, = payload["performance"]["dialogue"]
        self.assertEqual(timed["text"], line.text)
        self.assertNotIn(line.text, payload["prompt"])
        self.assertIn(f"{timed['start']:.2f}–{timed['end']:.2f} 秒", payload["prompt"])
        self.assertIn("张口自然说话", payload["prompt"])
        self.assertIn("其余时间闭嘴", payload["prompt"])
        self.assertIn("伸手交出钥匙", payload["prompt"])

    def test_solo_motion_removes_the_other_performance_and_two_person_camera(self):
        shot = self.plan.shots[0]
        shot.video_prompt = "她摇头，望向左侧的门外林晚。右下角门外林晚的肩膀下沉，靠在椅背上。"
        shot.action = "她收回手，随后门外林晚长舒一口气。"
        shot.camera = "缓慢拉远，展示两人之间的距离。"
        before = self.plan.model_dump()
        view = video_view(self.plan, shot)
        prompt = video_prompt(self.plan, shot, [], "separate")
        for token in ("门外林晚", "肩膀", "椅背", "长舒", "两人", "拉远"):
            self.assertNotIn(token, prompt)
        self.assertIn("望向画外左侧", view.video_prompt)
        self.assertIn("她收回手", view.action)
        self.assertIn("全程仅画内 1 人", prompt)
        self.assertIn("单镜头连续拍摄，禁止切镜，画面内禁止出现任何字幕、文字或水印。", prompt)
        self.assertEqual(self.plan.model_dump(), before)

    def test_solo_reactions_keep_visible_actions_in_generation_and_review(self):
        self.plan.characters[0].name, self.plan.characters[1].name = "陆川", "许棠"
        shot = self.plan.shots[0]
        for text, action in [
            ("陆川听到许棠的话后，微微皱眉，轻声回答。", "微微皱眉，轻声回答"),
            ("陆川被许棠逗笑了，肩膀微微抖动，露出灿烂笑容。", "被逗笑了，肩膀微微抖动，露出灿烂笑容"),
            ("陆川对着许棠笑了笑，随后低下头轻敲桌面。", "笑了笑，随后低下头轻敲桌面"),
            ("陆川抬头看许棠，眼里闪过一丝惊讶。", "抬头看画外，眼里闪过一丝惊讶"),
            ("陆川回应许棠，伸手端起桌上的水杯。", "伸手端起桌上的水杯"),
            ("陆川向许棠微微点头，然后靠回椅背。", "微微点头，然后靠回椅背"),
            ("陆川看着许棠的背影，微微皱眉。", "看着画外，微微皱眉"),
        ]:
            with self.subTest(text=text):
                shot.action = shot.video_prompt = text
                view = video_view(self.plan, shot)
                for value in (view.action, view.video_prompt, video_prompt(self.plan, shot, [], "separate")):
                    self.assertIn(action, value)
                    self.assertNotIn("许棠", value)

    def test_solo_action_resumes_after_offscreen_or_group_clause(self):
        self.plan.characters[0].name, self.plan.characters[1].name = "陆川", "许棠"
        shot = self.plan.shots[0]
        shot.action = "许棠说道，陆川放下杯子，推开门。"
        shot.video_prompt = "陆川轻轻点头，两人隔桌对望，陆川握拳。"
        shot.camera = "许棠长舒一口气，靠回椅背，镜头推近陆川。"
        view = video_view(self.plan, shot)
        self.assertEqual(view.action, "陆川放下杯子，推开门。")
        self.assertEqual(view.video_prompt, "陆川轻轻点头，陆川握拳。")
        self.assertEqual(view.camera, "镜头推近陆川。")

    def test_two_actors_real_entrance_and_over_shoulder_keep_their_blocking(self):
        shot = self.plan.shots[0]
        shot.video_prompt = "门外林晚入画，两人交换钥匙。"
        for variation in ("entrance", "over_shoulder", "pair"):
            with self.subTest(variation=variation):
                take = shot.model_copy(deep=True)
                if variation == "entrance":
                    take.continuity.end.visible_characters = ["inside", "outside"]
                elif variation == "over_shoulder":
                    take.framing = "过肩镜头"
                else:
                    take.characters.extend(self.plan.shots[1].characters)
                prompt = video_prompt(self.plan, take, [], "separate")
                self.assertIn(shot.video_prompt, prompt)
                self.assertNotIn("全程仅画内 1 人", prompt)

    def test_off_screen_cues_do_not_force_lips_or_ban_required_prop_text(self):
        shot = self.plan.shots[0]
        shot.text_requirements = [{"kind": "story_free", "text_id": "shop_sign"}]
        line = self.plan.dialogue[0]
        for delivery in ("off_screen", "narration", "voiceover"):
            with self.subTest(delivery=delivery):
                line.delivery = delivery
                timed = dict(line_id=line.line_id, speaker_id=line.speaker_id, text=line.text, start=0.3, end=1.87)
                prompt = video_prompt(self.plan, shot, [timed], "separate")
                self.assertNotIn(line.text, prompt)
                self.assertNotIn("张口自然说话", prompt)
                self.assertIn("0.30–1.87 秒 画外音", prompt)
                self.assertIn("仅保留剧情要求的场内文字", prompt)
                self.assertIn("禁止字幕", prompt)

    def test_tail_repaired_once_and_first_video_keeps_both_endpoints(self):
        e = self.e
        self.change_shot(video_mode="first_last", end_frame_prompt="保持衣着，钥匙交到手中。")
        self.reject_first("tail", "video")
        e.render()
        self.assertEqual(e.reviews.count(("tail", "s1")), 2)
        self.assertEqual(e.reviews.count(("video", "s1")), 1)
        self.assertEqual([(x["stage"], x["shot_id"]) for x in e.report["cloud_repair_blocks"]],
                         [("video", "s1")])
        self.assertEqual(e.cost["repairs"], 1)
        self.assertEqual(len(e.videos), 2)
        tail = e.report["stage_results"]["s1"]["tail"]
        video, = [j for j in e.jobs if j["kind"] == "video" and j["logical_id"] == "s1"]
        self.assertEqual(video["payload"]["last_frame_sha256"], tail["sha256"])
        self.assertIn(["first_frame", "last_frame"], [r.get("media") for r in e.trace])

    def test_video_repair_reuses_original_first_frame_and_does_not_rewrite_with_h3(self):
        self.reject_first("video")
        self.e.render()
        self.assertEqual((len(self.e.videos), self.e.cost["repairs"]), (3, 1))
        self.assertFalse(any(j["kind"] == "video_prompt" for j in self.e.jobs))
        retry, = [j for j in self.e.jobs if j["kind"] == "video_candidate"]
        original, = [j for j in self.e.jobs if j["job_id"] == retry["payload"]["repair_basis_job"]]
        self.assertEqual(original["payload"]["first_frame_sha256"], retry["payload"]["first_frame_sha256"])
        self.assertNotEqual(original["payload"]["prompt"], retry["payload"]["prompt"])

    def test_unsupported_route_rejected_before_casting_or_voice(self):
        self.change_shot(video_mode="ref2va")
        with self.assertRaisesRegex(AgentError, "额外视频参考"):
            self.e.render()
        self.assertEqual((self.e.images, self.e.videos, self.e.voices), ({}, {}, []))

    def test_manual_look_uses_same_project_client_and_cache(self):
        app = Workbench(self.root, cloud_transport=self.e.transport)
        data = {"character_id": self.plan.characters[0].character_id, "prompt": "人物正面定妆照", "seed": 4}
        for _ in range(2):
            app.command("generate-look", data)
            app.thread.join(15)
            self.assertFalse(app.busy)
            self.assertFalse(app.error, app.error)
        self.assertEqual(len(self.e.images), 1)
        self.assertEqual(app.snapshot()["production_cost"]["images"], 1)

    def test_wrong_reference_target_stops_before_image_post(self):
        with closing(Production(self.root, self.e.settings, simulated=True, cloud_transport=self.e.transport)) as p:
            p.bind_project(self.plan.project_id)
            refs = [{"purpose": "character", "target_id": "wrong", "asset_id": "portrait"}]
            with self.assertRaisesRegex(AgentError, "参考绑定"):
                p.cloud.image(self.plan, self.plan.shots[0], {"payload": {}}, refs, self.root)
        self.assertFalse(self.e.images)

    def test_user_retake_only_regenerates_the_selected_video(self):
        self.e.render()
        project, = self.e.workspace.history()
        from manju_agent.models import Plan
        from manju_agent.util import read_json
        version = Plan.model_validate(read_json(Path(project.plan_path)))
        version.shots[0].video_generation += 1
        # Simulate saving a new immutable revision through the existing editor.
        app = Workbench(self.root)
        app._save_plan(version)
        result = self.e.render()
        self.assertEqual(result["result_state"], "delivered")
        self.assertEqual((len(self.e.images), len(self.e.videos)), (5, 3))
        self.assertEqual((self.e.cost["images"], self.e.cost["seconds"], self.e.cost["repairs"]), (0, 4, 0))
        self.assertEqual([j["logical_id"] for j in self.e.jobs if j["kind"] == "video"
                          and j["payload"]["generation"] == 1], ["s1"])

    def test_legacy_retake_keeps_other_video_and_its_paid_repair_across_snapshots(self):
        from manju_agent.cloud_generation import CloudGeneration
        from manju_agent.models import Plan

        def first_release(cloud, revision, original, payload, kind="video"):
            payload.pop("video_prompt_version")
            return {**payload, "prompt": original}

        self.reject_first("video")
        with patch.object(CloudGeneration, "video_binding", first_release):
            self.e.render()
        paid = {j["job_id"] for j in self.e.jobs if j["logical_id"] == "s1"
                and j["kind"] in {"video", "video_candidate"}}
        self.assertEqual((len(paid), len(self.e.videos)), (2, 3))
        project, = self.e.workspace.history()
        version = Plan.model_validate_json(Path(project.plan_path).read_bytes())
        version.shots[1].video_generation += 1
        version.source_revision += 1
        Workbench(self.root)._save_plan(version)
        self.e.render()
        self.assertEqual((len(self.e.images), len(self.e.videos)), (5, 4))
        self.assertEqual((self.e.cost["seconds"], self.e.cost["repairs"]), (4, 0))
        new, = [j for j in self.e.jobs if j["kind"] == "video" and j["payload"].get("video_prompt_version")]
        self.assertEqual(new["logical_id"], "s2")
        with closing(Store(self.root / "data/state.db")) as store:
            self.assertTrue(paid <= {j["job_id"] for j in store.listing(project.project_id)})
        self.e.render()
        self.assertEqual(len(self.e.videos), 4)

    def test_legacy_binding_rejects_changed_action_camera_and_service(self):
        from manju_agent.cloud_generation import legacy_video_prompt
        with closing(Production(self.root, self.e.settings, simulated=True, cloud_transport=self.e.transport)) as p:
            p.bind_project(self.plan.project_id)
            shot = self.plan.shots[0]
            old = {"requirements": {"shot_id": shot.shot_id}, "prompt": legacy_video_prompt(self.plan, shot, [])}
            jid = p.ensure(self.plan.project_id, "before", "video", shot.shot_id, old)
            p.store.begin(jid, cloud_run=p.cloud.jobs.run_id)
            p.store.update(jid, "unknown")
            current = {**old, "prompt": "新提示", "video_prompt_version": 2}

            def lookup(take):
                return p.cloud.video_binding("after", legacy_video_prompt(self.plan, take, []), current)

            self.assertEqual(lookup(shot), old)
            for field in ("video_prompt", "action", "camera"):
                with self.subTest(field=field):
                    self.assertEqual(lookup(shot.model_copy(update={field: "改为新动作或机位"})), current)
            with patch.object(p.cloud.client, "service", "https://other.invalid"):
                self.assertEqual(lookup(shot), current)

    def test_reconcile_readonly_then_resume_and_reprice_without_new_posts(self):
        e = self.e
        e.interrupt = "download"
        with self.assertRaises(AgentError):
            e.render()
        app = Workbench(self.root, cloud_transport=e.transport)
        with closing(Store(self.root / "data/state.db")) as store:
            pending = next(r for r in outstanding(self.root, store, e.project.project_id) if r["stage"] == "video")
        data = {k: pending[k] for k in ("job_id", "scope", "attempt")}
        index = len(e.trace)
        response = app.command("reconcile-job", {**data, "project_id": e.project.project_id})
        self.assertEqual(response["status"], "located")
        self.assertEqual([r["event"] for r in e.trace[index:]], ["GET"])
        e.interrupt = ""
        e.render()
        options = CloudOptions.load(self.root)
        options.image_yuan_per_output = 7
        options.video_models[0].resolutions["480P"] = 8
        write_json(self.root / "cloud_models.json", options.model_dump())
        count = len(e.images), len(e.videos)
        e.render()
        self.assertEqual((len(e.images), len(e.videos)), count)
        self.assertEqual(e.cost["total"], 0)
        self.assertTrue(app.snapshot()["director_current"])
