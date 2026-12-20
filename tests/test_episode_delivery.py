"""Two-shot production with real local media and isolated service fixtures."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from manju_agent import cli, speech_audit
from manju_agent.director import Director
from manju_agent.media import Media, artifact
from manju_agent.models import Dialogue
from manju_agent.offline_guard import forbid_inference
from manju_agent.story import Claim, StoryLine, issues_for
from manju_agent.util import AgentError, UnknownSubmission, write_json
from manju_agent.workbench import Workbench
from test_correctness import approve_semantics
from test_director import Harness
from test_pipeline import temporary_workspace


class EpisodeDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        root = Path(self.enterContext(temporary_workspace()))
        self.h = h = Harness(root)
        self.addCleanup(h.close)
        self.calls = []
        self.recognitions = []
        self.changed = set()
        for n, (shot, text) in enumerate(zip(h.plan.shots, ["到了门口", "先看钥匙"]), 1):
            line = Dialogue(line_id=f"line{n}", speaker_id=shot.characters[0].character_id, text=text)
            h.plan.dialogue.append(line)
            h.plan.story_facts.dialogue.append(StoryLine(
                line_id=line.line_id, speaker_id=line.speaker_id, text=text, delivery="on_screen",
                provenance=Claim(basis="creative", note="offline fixture")))
            shot.dialogue_ids = [line.line_id]
            shot.estimated_duration_seconds = 1
        approve_semantics(h.plan)
        self.assertFalse(issues_for(h.plan))

        def voice(line, directory):
            self.calls.append(line.line_id)
            path = directory / "test.wav"
            with wave.open(str(path), "wb") as output:
                output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                pcm = b"\0\0" * 16000 * 3
                if line.line_id in self.changed:
                    pcm = b"\0\x20" * 512 + pcm[1024:]  # Same duration, different samples.
                output.writeframes(pcm)
            return {"path": str(path), "duration": 3, "files": [artifact(path)]}
        h.p.tts_provider = voice

    def run_episode(self):
        return asyncio.run(self.h.d.run(self.h.plan, static_only=True))

    def restart(self, *, change_image=False):
        h = self.h
        h.plan = h.d.plan.model_copy(deep=True)
        if change_image:
            h.plan.shots[1].seed += 1
            h.plan.shots[1].generation += 1
            h.plan.source_revision += 1
            approve_semantics(h.plan)
        settings = h.d.production_settings.model_copy(deep=True)
        h.d = Director(h.p, decide_provider=h.decide, review_provider=h.review)
        h.d.production_settings = settings

    def test_character_total_fails_before_casting_or_voice(self):
        self.h.d.production_settings.aliyun.max_tts_characters_per_run = 6
        with self.assertRaises(AgentError) as exc:
            self.run_episode()
        self.assertEqual(exc.exception.problem["code"], "episode_tts_budget")
        self.assertEqual(self.h.d.report["job_estimate"]["tts_characters"], 8)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.h.generations, [])

    def test_measured_duration_checked_across_workers_before_export(self):
        self.h.d.production_settings.limits.max_project_seconds = 5
        with self.assertRaises(AgentError) as exc:
            self.run_episode()
        self.assertEqual(exc.exception.problem["code"], "episode_duration_budget")
        self.assertGreater(exc.exception.problem["evidence"]["actual_seconds"], 7)
        self.assertCountEqual(self.calls, ["line1", "line2"])
        self.assertFalse(self.h.p.store.db.execute("SELECT 1 FROM jobs WHERE kind='export'").fetchone())
        self.assertEqual(self.h.d.report["result_state"], "blocked")
        self.restart()
        with self.assertRaises(AgentError):
            self.run_episode()
        self.assertEqual(len(self.calls), 2)
        self.assertGreater(self.h.d.report["last_problem"]["evidence"]["actual_seconds"], 7)

    def test_cached_voice_excluded_from_next_run_and_only_one_line_redone(self):
        self.assertEqual(self.run_episode()["result_state"], "delivered")
        self.restart()
        self.h.d.production_settings.aliyun.max_tts_characters_per_run = 4
        self.h.plan.dialogue[0].generation += 1
        self.h.plan.source_revision += 1
        approve_semantics(self.h.plan)
        self.assertEqual(self.run_episode()["result_state"], "delivered")
        self.assertEqual(self.h.d.report["job_estimate"]["tts_characters"], 4)
        self.assertEqual(self.calls.count("line1"), 2)
        self.assertEqual(self.calls.count("line2"), 1)

    def test_encoded_overrun_within_drift_tolerance_is_still_blocked(self):
        h = self.h
        h.d.production_settings.limits.max_project_seconds = 7.2
        probe = Media.probe_video
        measured = []

        def overrun(media, path, *args, **kwargs):
            result = probe(media, path, *args, **kwargs)
            if Path(path).name == "preview.mp4":
                measured.append(result["duration"])
                result["duration"] = 7.21
            return result

        with patch.object(Media, "probe_video", overrun), self.assertRaises(AgentError) as exc:
            self.run_episode()
        self.assertEqual(exc.exception.problem["code"], "episode_duration_budget")
        self.assertTrue(exc.exception.problem["evidence"]["measured"])
        self.assertLess(abs(7.21 - measured[0]), 2 / h.settings.media.fps)
        self.assertNotIn("delivery_job", h.d.report)

    def enable_recognition(self, *, matching=False, lost=False):
        quality = self.h.d.production_settings.quality
        quality.asr_model = "offline-asr"
        quality.asr_max_calls = 1
        audit = speech_audit.run

        def recognize(pcm):
            self.recognitions.append(artifact(pcm)["sha256"])
            if lost:
                raise TimeoutError("synthetic transport error")
            return {"request_id": "offline-response", "sentences": self.sentences if matching else []}

        async def with_provider(d, jid, result, dialogue):
            self.sentences = [{"begin_time": round(l["start"] * 1000), "end_time": round(l["end"] * 1000),
                               "text": l["text"]} for l in dialogue]
            return await audit(d, jid, result, dialogue, provider=recognize)
        self.enterContext(patch.object(speech_audit, "run", with_provider))

    def test_unresolved_audio_survives_reexport_and_restart(self):
        self.enable_recognition()
        for turn in range(3):
            if turn:
                self.restart(change_image=turn == 2)
            with self.assertRaises(AgentError) as exc:
                self.run_episode()
            self.assertEqual(exc.exception.problem["code"], "speech_content_uncertain")
            audit = self.h.d.report["speech_audit"]
            self.assertEqual(audit["status"], "needs_review")
            self.assertEqual([l["status"] for l in audit["lines"]], ["missing", "missing"])
            self.assertNotIn("delivery_job", self.h.d.report)
        self.assertEqual(len(self.recognitions), 1)
        self.assertEqual(self.h.d.report["speech_audit"]["audio_sha256"], self.recognitions[0])
        self.assertEqual(speech_audit.recognition_attempts(self.h.p, self.h.plan.project_id), 1)
        self.assertEqual(self.h.p.store.db.execute("SELECT count(*) FROM jobs WHERE kind='export'").fetchone()[0], 2)

    def test_disable_after_known_conflict_does_not_turn_it_into_delivery(self):
        self.enable_recognition()
        with self.assertRaises(AgentError):
            self.run_episode()
        self.restart()
        self.h.d.production_settings.quality.asr_model = ""
        self.h.d.production_settings.quality.asr_max_calls = 0
        with self.assertRaises(AgentError):
            self.run_episode()
        self.assertEqual(self.h.d.report["speech_audit"]["status"], "needs_review")
        self.assertEqual(len(self.recognitions), 1)

    def change_voice(self):
        self.restart()
        self.changed.add("line1")
        self.h.plan.dialogue[0].generation += 1
        self.h.plan.source_revision += 1
        approve_semantics(self.h.plan)

    def test_matched_pcm_can_be_realigned_but_new_samples_cannot_reuse_a_pass(self):
        self.enable_recognition(matching=True)
        self.assertEqual(self.run_episode()["result_state"], "delivered")
        self.restart(change_image=True)
        self.assertEqual(self.run_episode()["result_state"], "delivered")
        previous = self.h.d.report["speech_audit"]
        self.assertEqual(self.h.d.report["job_estimate"]["gpu_tasks"], 1)
        self.assertGreaterEqual(self.h.d.report["job_estimate"]["model_breakdown"]["visual"], 2)
        self.assertTrue(previous["reused_from"])
        self.assertEqual(len(self.recognitions), 1)
        self.change_voice()
        with self.assertRaises(AgentError) as exc:
            self.run_episode()
        self.assertEqual(exc.exception.problem["code"], "speech_content_uncertain")
        self.assertEqual(self.h.d.report["speech_audit"]["reason"], "project_recognition_cap_reached")
        self.assertNotIn("delivery", self.h.d.report)
        self.assertEqual(len(self.recognitions), 1)
        self.assertEqual(self.calls.count("line2"), 1)
        self.restart()
        self.h.d.production_settings.quality.asr_max_calls = 2
        self.assertEqual(self.run_episode()["result_state"], "delivered")
        self.assertEqual(len(set(self.recognitions)), 2)
        self.assertIsNone(self.h.d.report["speech_audit"]["reused_from"])

    def test_unknown_asr_is_held_across_new_picture_without_resend(self):
        self.enable_recognition(lost=True)
        self.h.d.production_settings.quality.asr_max_calls = 2
        with self.assertRaises(UnknownSubmission):
            self.run_episode()
        self.assertEqual(self.h.d.report["speech_audit"]["reason"], "submission_unknown")
        rows = [r for r in self.h.d.budget.rows() if r["key"].startswith("asr:")]
        self.assertEqual([r["state"] for r in rows], ["reserved"])
        self.restart(change_image=True)
        with self.assertRaises(AgentError):
            self.run_episode()
        self.assertEqual(self.h.d.report["speech_audit"]["reason"], "submission_unknown")
        self.assertEqual(len(self.recognitions), 1)
        self.assertNotIn("delivery_job", self.h.d.report)

    def test_configured_zero_allowance_and_silent_preview_never_publish(self):
        self.enable_recognition()
        self.h.d.production_settings.quality.asr_max_calls = 0
        with self.assertRaises(AgentError):
            self.run_episode()
        self.assertEqual(self.h.d.report["speech_audit"]["reason"], "no_recognition_budget")
        self.restart()
        preview = asyncio.run(self.h.d.run(self.h.plan, static_only=True, no_voice=True))
        self.assertEqual(preview["result_state"], "preview")
        self.assertFalse(preview["adopted"])
        self.assertNotIn("delivery_job", self.h.d.report)
        self.assertEqual(self.recognitions, [])

    def test_tampered_marker_cannot_free_an_attempt_or_preserve_delivery(self):
        self.enable_recognition(matching=True)
        write_json(self.h.root / "config.json", self.h.d.production_settings.model_dump())
        self.run_episode()
        app = Workbench(self.h.root)
        self.assertTrue(app.snapshot()["output"])
        args = SimpleNamespace(project=self.h.plan.project_id)
        copies = []
        with patch.object(cli, "emit", copies.append):
            cli.export_existing(self.h.root, self.h.d.production_settings, args)
        original = self.h.d.report["delivery"]
        self.assertNotEqual(copies[0]["path"], original["path"])
        self.assertEqual([f["sha256"] for f in copies[0]["files"]], [f["sha256"] for f in original["files"]])
        audit = self.h.d.report["speech_audit"]
        job = self.h.p.store.get(audit["audit_job"])
        marker = Path(job["result"]["path"]).with_name("request.json")
        write_json(marker, {"state": "cached_response"})
        self.assertEqual(speech_audit.recognition_attempts(self.h.p, self.h.plan.project_id), 1)
        self.assertFalse(app.snapshot()["output"])
        from manju_agent.gui import DesktopBridge
        with patch("manju_agent.gui.os.startfile", create=True) as opened:
            with self.assertRaises(AgentError):
                DesktopBridge(app).open("output")
            opened.assert_not_called()
        with self.assertRaises(AgentError) as exc:
            cli.export_existing(self.h.root, self.h.d.production_settings, args)
        self.assertEqual(exc.exception.problem["code"], "delivery_evidence_invalid")
        self.restart(change_image=True)
        with self.assertRaises(AgentError):
            self.run_episode()
        self.assertEqual(len(self.recognitions), 1)

    def test_only_the_current_pending_line_is_allowed_from_the_listening_panel(self):
        self.enable_recognition()
        self.h.d.production_settings.quality.asr_max_calls = 2
        write_json(self.h.root / "config.json", self.h.d.production_settings.model_dump())
        with self.assertRaises(AgentError):
            self.run_episode()
        app = Workbench(self.h.root)
        reply = app.command("listening-review", {})
        self.assertEqual(reply["remaining"], 1)
        self.assertTrue(reply["media"].startswith("/media/"))
        self.assertFalse(app.snapshot()["output"])
        for lid, jid in (("line1", "stale"), ("foreign", reply["speech"]["source_job"])):
            with self.assertRaises(AgentError):
                app.command("regenerate-voice", {"line_id": lid, "listening_source": jid})
        self.assertFalse(app.busy)
        self.assertEqual(len(self.calls), 2)

    def test_listening_survives_scheduling_and_quota_only_with_original_receipt(self):
        h = self.h
        self.enable_recognition()
        settings = h.d.production_settings
        write_json(h.root / "config.json", settings.model_dump())
        with self.assertRaises(AgentError):
            self.run_episode()
        app = Workbench(h.root)
        initial = app.command("listening-review", {})
        self.assertEqual(initial["remaining"], 0)
        before = h.d.budget.rows()
        with patch.object(app, "check_connection"):
            app.command("settings", {"quality": {"asr_max_calls": 2}})
        for extra in (False, True):
            if extra:
                app.settings.aliyun.timeout_seconds += 1
                write_json(h.root / "config.json", app.settings.model_dump())
            app = Workbench(h.root)
            state = app.snapshot()
            self.assertFalse(state["director_current"] or state["output"])
            self.assertIn("listening-review", [t["action"] for t in state["recovery_tasks"]])
            review = app.command("listening-review", {})
            self.assertEqual(review["speech"], initial["speech"])
            self.assertEqual(review["remaining"], 1)
        self.assertEqual(h.d.budget.rows(), before)
        self.assertEqual(len(self.recognitions), 1)
        self.assertEqual(len(self.calls), 2)
        speech = initial["speech"]
        request = {"line_id": "line1", "listening_source": speech["source_job"]}
        # Operational edits never make a changed model, mix or receipt current.
        for group, field, value in (("quality", "asr_model", "different"),
                                    ("media", "ambience_gain", .37)):
            changed = app.settings.model_copy(deep=True)
            setattr(getattr(changed, group), field, value)
            write_json(h.root / "config.json", changed.model_dump())
            with self.assertRaises(AgentError):
                app.command("listening-review", {})
            with self.assertRaises(AgentError):
                app.command("regenerate-voice", request)
        write_json(h.root / "config.json", app.settings.model_dump())
        marker = Path(h.p.store.get(speech["audit_job"])["result"]["path"]).with_name("request.json")
        write_json(marker, {"state": "cached_response"})
        with self.assertRaises(AgentError):
            app.command("regenerate-voice", request)
        self.assertFalse(app.busy)
        self.assertEqual(len(self.calls), 2)

    def test_listening_quota_change_neither_resends_unknown_nor_allows_delivery(self):
        self.enable_recognition(lost=True)
        h = self.h
        with self.assertRaises(UnknownSubmission):
            self.run_episode()
        cfg = h.d.production_settings.model_copy(deep=True)
        cfg.quality.asr_max_calls += 1
        write_json(h.root / "config.json", cfg.model_dump())
        app = Workbench(h.root)
        reply = app.command("listening-review", {})
        self.assertEqual(reply["speech"]["reason"], "submission_unknown")
        with self.assertRaises(AgentError):
            app.command("regenerate-voice", {"line_id":"line1","listening_source":reply["speech"]["source_job"]})
        self.assertFalse(app.busy or app.snapshot()["output"])
        self.assertEqual(len(self.recognitions), 1)

    def test_listening_after_quota_edit_dispatches_only_the_selected_line(self):
        from manju_agent.desktop import DesktopWorker
        self.enable_recognition()
        h = self.h
        write_json(h.root/"config.json", h.d.production_settings.model_dump())
        with self.assertRaises(AgentError):
            self.run_episode()
        app = Workbench(h.root)
        before = app._plan()
        source = app.command("listening-review",{})["speech"]["source_job"]
        request = {"listening_source":source,"line_id":"line1"}
        with patch.object(DesktopWorker,"run",autospec=True) as worker:
            with self.assertRaises(AgentError):
                app.command("regenerate-voice",request)
            worker.assert_not_called()
            with patch.object(app,"check_connection"):
                app.command("settings",{"quality":{"asr_max_calls":2}})
            app = Workbench(h.root)
            app.command("regenerate-voice",request)
            app.thread.join()
            worker.assert_called_once()
            self.assertFalse(app.worker.retry_unknown)
        after = app._plan()
        self.assertEqual(after.shots,before.shots)
        self.assertEqual([b.generation-a.generation for a,b in zip(before.dialogue,after.dialogue)],[1,0])
        self.assertEqual(len(self.recognitions),1)
        self.assertFalse(app.snapshot()["output"])
