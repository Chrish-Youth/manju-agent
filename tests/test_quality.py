from __future__ import annotations
import asyncio
import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from pydantic import ValidationError

from manju_agent.demo import demo_plan
from manju_agent.engine import Production
from manju_agent.media import Media, artifact
from manju_agent.models import QualitySettings, Settings, ShotCharacter
from manju_agent.quality import Verdict, technical_review
from manju_agent.util import AgentError, UnknownSubmission, digest, read_json, write_json
from manju_agent.workbench import Workbench
from test_pipeline import temporary_workspace

PASS = {"decision": "pass", "summary": "关键主体、服装与道具符合分镜", "issues": []}
REPAIR = {"decision": "repair", "summary": "缺少信封", "issues": [{"type": "missing_prop", "severity": "major", "expected": "手持一个信封", "evidence": "双手可见但没有信封"}]}
REVIEW = {"decision": "review", "summary": "人物脸部被遮挡，需要人工判断", "issues": [{"type": "identity_mismatch", "severity": "major", "expected": "与用户参考人物一致", "evidence": "无法辨认当前人物面部"}]}


class Harness:
    def __init__(self, root, verdicts):
        self.root, self.calls, self.generations, self.exports = root, [], [], []
        self.settings = Settings(quality=QualitySettings(enabled=True, vision_model="fixture-vl"))
        self.settings.aliyun.base_url = "https://example.com/api/v1"
        self.verdicts = iter(verdicts)
        self.plan = demo_plan()
        self.plan.shots[0].characters = [ShotCharacter(character_id="C001")]
        self.p = Production(root, self.settings, simulated=True, image_provider=self.image)
        self.p.aliyun._call = self.call
        self.p.media.doctor = lambda: {"subtitle_filter": True, "h264_encoder": True, "font_file_exists": True}
        self.p.media.make_clip = self.clip
        self.p.media.export = self.export
        write_json(root / "config.json", self.settings.model_dump())

    def image(self, shot, directory):
        self.generations.append(shot.model_dump())
        path = directory / "image.png"
        Image.new("RGB", (90, 160), (shot.seed % 255, 40, 90)).save(path)
        return {"path": str(path), "files": [artifact(path)]}

    def call(self, **kwargs):
        self.calls.append(kwargs)
        verdict = next(self.verdicts)
        if isinstance(verdict, Exception):
            raise verdict
        text = verdict if isinstance(verdict, str) else json.dumps(verdict, ensure_ascii=False)
        return {"status_code": 200, "request_id": "fixture-review", "usage": {"input_tokens": 12}, "output": {"choices": [{"finish_reason": "stop", "message": {"content": [{"text": text}]}}]}}

    def clip(self, source, target, duration, *args):
        return Media.make_clip(self.p.media, source, target, duration, *args)

    def export(self, clips, dialogue, directory, title, **kwargs):
        self.exports.append(kwargs)
        return Media.export(self.p.media, clips, dialogue, directory, title, **kwargs)

    def run(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(self.p.render(self.plan, no_voice=True, static_only=True, **kwargs))

    def reports(self):
        return self.p.store.quality_reports(self.plan.project_id, digest(self.plan.model_dump())[:20])

    def close(self):
        self.p.close()


class QualityTests(unittest.TestCase):
    def test_legacy_export_duration_field_cannot_authorize_invalid_media(self):
        with temporary_workspace() as folder, contextlib.closing(Harness(Path(folder), [PASS, PASS, PASS])) as h:

            def broken(clips, dialogue, directory, title, **kwargs):
                path = directory / "final.mp4"
                path.write_bytes(b"isolated-export")
                return {"path": str(path), "duration": sum(c["duration"] for c in clips),
                        "files": [artifact(path)]}

            h.p.media.export = broken
            with self.assertRaisesRegex(AgentError, "FFmpeg|视频"):
                h.run()
            self.assertFalse(list((h.root / "projects").rglob("delivery.json")))

    def test_configuration_and_verdict_reject_unsafe_or_contradictory_data(self):
        with self.assertRaises(ValidationError):
            QualitySettings(enabled=True)
        with self.assertRaises(ValidationError):
            QualitySettings(max_review_calls=0)
        with self.assertRaises(ValidationError):
            Verdict.model_validate({**PASS, "issues": REPAIR["issues"]})
        with self.assertRaises(ValidationError):
            Verdict.model_validate({**REPAIR, "command": "run arbitrary code"})

    def test_disabled_quality_does_not_call_vision(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [])
            try:
                h.settings.quality.enabled = False
                h.run()
                self.assertEqual(h.calls, [])
                self.assertEqual(h.reports(), {})
            finally: h.close()

    def test_repair_pass_selects_candidate_and_restart_reuses_everything(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [REPAIR, PASS, PASS, PASS])
            try:
                original = h.plan.model_dump()
                h.run()
                reports = h.reports(); first = reports["S001"]
                self.assertEqual(first["status"], "passed")
                self.assertEqual(len(first["candidates"]), 2)
                self.assertNotEqual(first["source_job"], first["selected_job"])
                self.assertEqual(h.plan.model_dump(), original)
                self.assertEqual(len(h.generations), 4)
                candidate = h.p.store.get(first["selected_job"])
                clips = [h.p.store.get(j["job_id"]) for j in h.p.store.listing(h.plan.project_id) if j["kind"] == "clip" and j["logical_id"] == "S001"]
                self.assertEqual(clips[0]["payload"]["source_sha256"], candidate["result"]["files"][0]["sha256"])
                self.assertFalse(first["identity_checked"])
                h.close()
                h.p = Production(h.root, h.settings, simulated=True, image_provider=h.image)
                h.p.aliyun._call = h.call
                h.p.media.doctor = lambda: {"subtitle_filter": True, "h264_encoder": True, "font_file_exists": True}
                h.p.media.make_clip, h.p.media.export = h.clip, h.export
                h.run()
                self.assertEqual(len(h.calls), 4)
                self.assertEqual(len(h.generations), 4)
                self.assertEqual(len(h.exports), 1)
                self.assertTrue(h.exports[0]["quality"]["enabled"])
            finally: h.close()

    def test_failed_candidate_keeps_original_and_manual_adoption_resumes(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [REPAIR, REPAIR, PASS, PASS])
            try:
                with self.assertRaisesRegex(AgentError, "质检待确认"): h.run()
                first = h.reports()["S001"]
                self.assertEqual(first["status"], "needs_review")
                self.assertEqual(first["selected_job"], first["source_job"])
                self.assertEqual(h.exports, [])
                app = Workbench(h.root)
                before = app.snapshot()["shots"][0]
                self.assertEqual(len(before["quality"]["candidates"]), 2)
                candidate = first["candidates"][1]["job_id"]
                app.command("approve-quality", {"shot_id": "S001", "run_id": first["run_id"], "job_id": candidate})
                after = app.snapshot()["shots"][0]
                self.assertEqual(after["quality"]["status"], "accepted_manual")
                self.assertNotEqual(before["image"], after["image"])
                h.run()
                self.assertEqual(len(h.calls), 4)
                self.assertEqual(len(h.generations), 4)
                self.assertEqual(h.reports()["S001"]["status"], "accepted_manual")
            finally: h.close()

    def test_uncertain_identity_does_not_trigger_automatic_generation(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [REVIEW, PASS, PASS])
            try:
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.generations), 3)
                self.assertEqual(h.reports()["S001"]["status"], "needs_review")
                self.assertEqual(h.p.store.quality_attempts(h.plan.project_id, "image_candidate"), 0)
            finally: h.close()

    def test_project_budget_survives_resume_and_prevents_unreviewable_repair(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [REPAIR])
            try:
                h.settings.quality.max_review_calls = 1
                with self.assertRaises(AgentError): h.run()
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.calls), 1)
                self.assertEqual(len(h.generations), 3)
                self.assertIn("预算", h.reports()["S001"]["note"])
            finally: h.close()

    def test_unknown_request_is_not_automatically_resubmitted(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [RuntimeError("timeout"), PASS, PASS])
            try:
                with self.assertRaises(AgentError): h.run()
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.calls), 3)
                jobs = [j for j in h.p.store.listing(h.plan.project_id) if j["kind"] == "image_review" and j["logical_id"] == "S001"]
                self.assertEqual(jobs[0]["state"], "unknown")
            finally: h.close()

    def test_invalid_model_output_preserves_raw_response_and_does_not_repair(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), ['{"decision":"repair","command":"oops"}', PASS, PASS])
            try:
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.generations), 3)
                self.assertTrue(list(h.root.glob("projects/**/provider-result.json")))
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.calls), 3)
            finally: h.close()

    def test_reference_invalidates_related_review_and_tamper_blocks_cached_pass(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [PASS, PASS, PASS, PASS])
            try:
                h.run(); original = h.reports()["S001"]["run_id"]
                reference = h.root / "projects" / h.plan.project_id / "reference.png"
                Image.new("RGB", (90, 160), "blue").save(reference)
                h.p.store.set_reference(h.plan.project_id, "C001", artifact(reference))
                h.run()
                first = h.reports()["S001"]
                self.assertNotEqual(original, first["run_id"])
                self.assertEqual(len(h.calls), 4)
                self.assertTrue(first["identity_checked"])
                Image.new("RGB", (90, 160), "red").save(reference)
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.calls), 4)
                self.assertEqual(h.reports()["S001"]["status"], "needs_review")
            finally: h.close()

    def test_approval_rejects_changed_plan_busy_or_unlisted_candidate(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [REVIEW, PASS, PASS])
            try:
                with self.assertRaises(AgentError): h.run()
                first = h.reports()["S001"]
                app = Workbench(h.root)
                body = {"shot_id": "S001", "run_id": first["run_id"], "job_id": first["source_job"]}
                app.busy = True
                with self.assertRaises(AgentError): app.command("approve-quality", body)
                app.busy = False
                with self.assertRaises(AgentError): app.command("approve-quality", {**body, "job_id": "unlisted"})
                app.command("edit", {"shot_id": "S001", "positive_prompt": "changed requirements"})
                with self.assertRaises(AgentError): app.command("approve-quality", body)
            finally: h.close()

    def test_reference_and_quality_settings_roundtrip_without_paid_calls(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [PASS, PASS, PASS])
            try:
                h.run(); app = Workbench(h.root)
                app.command("set-reference", {"character_id": "C001", "shot_id": "S001"})
                self.assertTrue(app.snapshot()["characters"][0]["reference"])
                self.assertIsNone(app.snapshot()["shots"][0]["quality"])
                app.command("clear-reference", {"character_id": "C001"})
                self.assertFalse(app.snapshot()["characters"][0]["reference"])
                before = (h.root / "config.json").read_bytes()
                with self.assertRaises(ValidationError): app.command("settings", {"quality": {"enabled": True}})
                self.assertEqual(before, (h.root / "config.json").read_bytes())
                with patch.object(app, "check_connection"):
                    app.command("settings", {"quality": {"enabled": True, "vision_model": "new-vl", "auto_repair": False, "max_review_calls": 12, "max_project_repairs": 0}})
                self.assertEqual(app.snapshot()["settings"]["quality"]["max_review_calls"], 12)
                self.assertEqual(len(h.calls), 3)
            finally: h.close()

    def test_technical_checks_detect_corrupt_and_wrong_aspect_images(self):
        with temporary_workspace() as folder:
            path = Path(folder) / "test.png"
            path.write_bytes(b"corrupt")
            self.assertEqual(technical_review(path, "9:16").issues[0].type, "invalid_image")
            Image.new("RGB", (160, 90), "black").save(path)
            self.assertEqual(technical_review(path, "9:16").issues[0].type, "wrong_aspect")

    def test_saved_review_response_recovers_at_budget_limit_without_new_call(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [PASS, PASS, PASS])
            try:
                h.run()
                first = h.reports()["S001"]
                first["status"] = "needs_review"
                revision = digest(h.plan.model_dump())[:20]
                h.p.store.put_quality(h.plan.project_id, revision, "S001", first)
                job = next(j for j in h.p.store.listing(h.plan.project_id) if j["kind"] == "image_review" and j["logical_id"] == "S001")
                h.p.store.update(job["job_id"], "unknown")
                h.settings.quality.max_review_calls = 3
                h.run()
                self.assertEqual(len(h.calls), 3)
                self.assertEqual(h.reports()["S001"]["status"], "passed")
            finally: h.close()

    def test_zero_repair_budget_and_changed_candidate_cannot_be_adopted(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [REPAIR, PASS, PASS])
            try:
                h.settings.quality.max_project_repairs = 0
                write_json(h.root / "config.json", h.settings.model_dump())
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.generations), 3)
                first = h.reports()["S001"]
                image = Path(h.p.store.get(first["source_job"])["result"]["path"])
                Image.new("RGB", (90, 160), "green").save(image)
                app = Workbench(h.root)
                with self.assertRaises(AgentError):
                    app.command("approve-quality", {"shot_id": "S001", "run_id": first["run_id"], "job_id": first["source_job"]})
            finally: h.close()

    def test_cancellation_during_review_does_not_dispatch_repair(self):
        with temporary_workspace() as folder:
            h = Harness(Path(folder), [REPAIR])
            try:
                original_call = h.call
                def cancel(**kwargs):
                    h.p.cancel_path.write_text("stop", encoding="utf-8")
                    return original_call(**kwargs)
                h.p.aliyun._call = cancel
                with self.assertRaises(AgentError): h.run()
                self.assertEqual(len(h.calls), 1)
                self.assertEqual(len(h.generations), 3)
                self.assertEqual(h.exports, [])
            finally: h.close()


if __name__ == "__main__": unittest.main()
