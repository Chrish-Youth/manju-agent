"""No credentials, live services or user files."""
import io
import tempfile
import unittest
import wave
from pathlib import Path

import httpx
from manju_agent.bailian import BailianClient
from manju_agent.cloud_generation import check_shots, video_prompt
from manju_agent.generation import CloudOptions, Generation
from manju_agent.models import Dialogue
from manju_agent.native_voice import duration, timing, MODE
from manju_agent.util import AgentError
from test_bailian import picture
from test_cloud_chain import facts_plan


class SubtitleTests(unittest.TestCase):
    def cues(self, *texts):
        return [dict(line_id=str(i),text=t,start=i,end=i+1,timing="estimated_native") for i,t in enumerate(texts)]

    def test_missing_negation_and_repeated_words_keep_script(self):
        from manju_agent.native_subtitles import align
        for heard in ("我想离开","我不不想离开"):
            lines,r=align(self.cues("我不想离开！"),4,[dict(text=heard,begin_time=1500,end_time=1800)])
            self.assertEqual(r["status"],"speech_partial_mismatch")
            self.assertEqual(lines[0]["text"],"我不想离开！")
            self.assertEqual((lines[0]["start"],lines[0]["end"]),(1.5,2.3))

    def test_words_and_missing_middle_line(self):
        from manju_agent.native_subtitles import align
        lines,r=align(self.cues("进门","关窗","坐下"),5,[dict(text="进门，坐下",words=[
            dict(text="进门",begin_time=500,end_time=1200),dict(word="坐下",begin_time=2800,end_time=5500)])])
        self.assertEqual([(l["start"],l["end"]) for l in lines],[(.5,1.2),(1.2,2.8),(2.8,5)])
        self.assertEqual(lines[1]["timing"],"estimated_native")
        self.assertEqual(r["status"],"speech_partial_mismatch")

    def test_receipt_reuse_failure_and_project_limit(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch
        from manju_agent.engine import Production
        from manju_agent.models import Settings
        from manju_agent.native_subtitles import check
        from manju_agent.speech_audit import recognition_attempts
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        p=Production(root,Settings())
        self.addCleanup(p.close)
        p.settings.quality.asr_model="offline"
        p.settings.quality.asr_max_calls=2
        audio=root/"tone.wav"
        p.media.run(["-f","lavfi","-i","sine=duration=2",audio])
        def run(sid,text="台词"):
            return asyncio.run(check(p,"fixture","rev",SimpleNamespace(shot_id=sid),
                               dict(native_audio=str(audio),duration=2),self.cues(text)))
        with patch("manju_agent.speech_audit.recognize",side_effect=[
                dict(sentences=[dict(text="台词",begin_time=250,end_time=1400)]),TimeoutError()]) as asr:
            self.assertEqual(run("first")[0]["start"],.25)
            self.assertEqual(run("second")[0]["timing"],"estimated_native")
            self.assertEqual(run("first","台词！")[0]["text"],"台词！")
            self.assertEqual(run("first")[0]["start"],.25)
            self.assertEqual(run("second")[0]["timing"],"estimated_native")
            self.assertEqual(run("third")[0]["timing"],"estimated_native")
            self.assertEqual(asr.call_count,2)
            self.assertEqual(recognition_attempts(p,"fixture"),2)

    def test_no_reliable_alignment(self):
        from manju_agent.native_subtitles import align
        expected=self.cues("往前走")
        for sentences in ([],[dict(text="往前走",begin_time=500,end_time=None)],
                          [dict(text="回头",begin_time=100,end_time=1300)]):
            result,r=align(expected,4,sentences)
            self.assertEqual(result,expected)
            self.assertEqual(r["status"],"estimated_fallback")


class NativeVoiceTests(unittest.TestCase):
    def setUp(self):
        self.options = CloudOptions.load(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.spec = Generation(production_mode="cloud",image_model=self.options.image_model,
                               video_model="wan3.0-video",video_resolution="480P",audio_mode=MODE)

    def test_legacy_and_native_share_model_not_payload(self):
        legacy = self.spec.model_copy(update={"audio_mode":"separate"})
        self.assertNotEqual(legacy.route(self.options), self.spec.route(self.options))
        self.assertEqual(legacy.validate_cloud(self.options).audio_mode, "separate")
        with self.assertRaises(AgentError):
            self.spec.model_copy(update={"video_model":"wan2.7-i2v"}).validate_cloud(self.options)

    def test_native_no_dialogue_uses_strict_frames_without_upload(self):
        client = BailianClient(self.spec, self.options, transport=httpx.MockTransport(self.fail))
        body = client.build_video("环境音", picture(), 4, last_frame=picture())
        self.assertEqual([m["type"] for m in body["input"]["media"]],["first_frame","last_frame"])
        self.assertTrue(body["parameters"]["audio"])
        self.assertFalse(body["parameters"]["prompt_extend"])
        with self.assertRaises(AgentError):
            client.build_video("对白",picture(),4,last_frame=picture(),voice_urls=["oss://temporary/a"],aspect="9:16")

    def test_line_order_pauses_and_tail_conflict(self):
        plan = facts_plan()
        shot = plan.shots[0]
        a,b = plan.characters[:2]
        plan.dialogue = [Dialogue(line_id="a", speaker_id=a.character_id, text="你好吗？"),
                         Dialogue(line_id="b", speaker_id=b.character_id, text="还好。",delivery="off_screen",pause_before_seconds=2)]
        shot.dialogue_ids = ["a","b"]
        shot.workflow_kind = "image_to_video"
        shot.estimated_duration_seconds = 2
        shot.action = "她问：“你好吗？”"
        seconds,cues = timing(shot,{line.line_id:line for line in plan.dialogue})
        self.assertGreaterEqual(seconds,6)
        self.assertAlmostEqual(cues[1]["start"]-cues[0]["end"],2)
        prompt = video_prompt(plan,shot,cues,MODE)
        self.assertEqual(prompt.count("你好吗"),1)
        self.assertIn("音频2",prompt)
        self.assertIn("画外音",prompt)
        shot.video_mode = "first_last"
        with self.assertRaisesRegex(AgentError,"尾帧"):
            check_shots(plan,self.spec,self.options,supports_last_frame=True)

    def test_delayed_speech_stays_covered_by_single_estimated_caption(self):
        shot = facts_plan().shots[0]
        shot.dialogue_ids = ["line"]
        shot.estimated_duration_seconds = 5
        line = Dialogue(line_id="line", speaker_id="actor", text="我要睡到自然醒。")
        seconds, (cue,) = timing(shot, {"line":line})
        self.assertEqual((seconds, cue["start"], cue["end"]), (5, 0, 5))
        self.assertEqual(cue["timing"], "estimated_native")

    def test_audio_bounds_and_malformed_file(self):
        for length in (1,2,8,9):
            b=io.BytesIO()
            with wave.open(b,"wb") as w:
                w.setparams((1,2,24000,0,"NONE",""))
                w.writeframes(bytes(length*48000))
            if length in (2,8):
                self.assertEqual(duration(b.getvalue()),length)
            else:
                with self.assertRaises(AgentError):
                    duration(b.getvalue())
        with self.assertRaises(AgentError):
            duration(b"invalid")

    def test_pause_before_sample_upload(self):
        requests = []
        def policy(req):
            requests.append(req.method)
            return httpx.Response(200,json={"data":{}})
        client = BailianClient(self.spec,self.options,transport=httpx.MockTransport(policy))
        def stop():
            if requests:
                raise AgentError("暂停",code="director_stopped")
        with self.assertRaisesRegex(AgentError,"暂停"):
            client.upload_voice(b"mock",stop)
        self.assertEqual(requests,["GET"])
