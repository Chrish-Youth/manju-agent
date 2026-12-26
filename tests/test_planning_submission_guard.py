"""Exercise the SDK boundary and real planning ledger with synthetic replies only."""
import contextlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_pipeline import temporary_workspace
from manju_agent.aliyun import AliyunClient
from manju_agent.cli import story_plan
from manju_agent.director_budget import Budget
from manju_agent.models import Settings
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, read_json
from manju_agent.validation_budget import SCOPE


def response():
    return {"status_code": 200, "request_id": "fixture",
            "output": {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}}


class PlanningSubmissionGuardTests(unittest.TestCase):
    def setUp(self):
        workspace = temporary_workspace()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.settings = Settings()
        self.settings.aliyun.base_url = "https://fixture.example/api/v1"
        self.settings.quality.vision_model = "fixture"
        self.settings.autonomy.max_model_calls = 6
        source = self.root / "fixture.txt"
        source.write_text("A woman waits.", encoding="utf-8")
        self.args = SimpleNamespace(project="fixture", seconds=15, aspect="9:16", story=str(source),
                                    strategy="autonomous", retry_unknown=False, retry_failed=False)
        self.provider = Mock()

    def run_planning(self):
        provider = self.provider
        def ready(client, *args):
            client._call = provider
        with patch.object(AliyunClient, "ready", ready):
            story_plan(self.root, self.settings, self.args)

    def check_ledger(self, state, attempts):
        with contextlib.closing(Store(self.root / "data/state.db")) as store:
            job, = store.listing(self.args.project)
            self.assertEqual((job["state"], job["attempts"]), (state, attempts))
            account = Budget(store, self.args.project, self.settings.autonomy).snapshot()
            self.assertEqual(account["submitted"]["model"], attempts)
            self.assertEqual(account["reserved"]["model"], 3 * attempts)
        self.assertEqual(self.provider.call_count, attempts)

    @property
    def marker(self):
        return next(self.root.glob("projects/fixture/drafts/*/story-facts-request.json"))

    def test_manual_pause_before_first_request_restores_attempt_without_problem(self):
        self.args.strategy = "manual"
        def pause_before_send(client, *args, **kwargs):
            (self.root / "projects/fixture/cancel.request").write_text("pause", encoding="utf-8")
            client.before_planning_send()

        with patch.object(AliyunClient, "plan", pause_before_send), self.assertRaises(AgentError) as stopped:
            self.run_planning()
        self.assertEqual(stopped.exception.problem["code"], "director_stopped")
        self.check_ledger("planned", 0)
        with contextlib.closing(Store(self.root / "data/state.db")) as store:
            self.assertFalse(store.problem_records(self.args.project))

    def test_timeout_cannot_resend_on_restart_or_known_failure_retry(self):
        self.provider.side_effect = TimeoutError("simulated lost response")
        for retry_failed in (False, False, True):
            self.args.retry_failed = retry_failed
            with self.assertRaises(UnknownSubmission):
                self.run_planning()
            self.check_ledger("unknown", 1)
            self.assertEqual(read_json(self.marker)["state"], "submitting")
        self.args.retry_unknown = True
        with self.assertRaises(UnknownSubmission):
            self.run_planning()
        self.check_ledger("unknown", 2)
        self.assertEqual(read_json(self.marker)["attempt"], 2)

    def test_preflight_denial_does_not_erase_first_uncertain_send(self):
        self.settings.autonomy.max_model_calls = 3
        self.provider.return_value = {"status_code": 503}
        with self.assertRaises(UnknownSubmission):
            self.run_planning()
        before = read_json(self.marker)
        self.args.retry_unknown = True
        with self.assertRaises(AgentError):
            self.run_planning()
        self.assertEqual(read_json(self.marker), before)
        self.check_ledger("unknown", 1)

    def test_inconclusive_status_is_not_a_confirmed_rejection(self):
        for status in (None, 408, 500):
            with self.subTest(status=status):
                directory = self.root / str(status)
                provider = Mock(return_value={"status_code": status})
                client = AliyunClient(self.settings.aliyun, call=provider)
                for _ in range(2):
                    with self.assertRaises(UnknownSubmission):
                        client.structured_stage(directory, "story-facts", "system", "source", {})
                self.assertEqual(provider.call_count, 1)
                self.assertEqual(read_json(directory / "story-facts-request.json")["state"], "submitting")

    def test_confirmed_rejection_is_retryable_only_as_known_failure(self):
        self.provider.return_value = {"status_code": 429, "code": "throttled", "request_id": "denied"}
        with self.assertRaises(AgentError) as error:
            self.run_planning()
        self.assertEqual(error.exception.problem["code"], "aliyun_request_rejected")
        self.check_ledger("failed", 1)
        self.assertEqual(read_json(self.marker)["state"], "rejected")
        self.args.retry_unknown = True
        with self.assertRaises(AgentError):
            self.run_planning()
        self.check_ledger("failed", 1)
        self.args.retry_unknown, self.args.retry_failed = False, True
        with self.assertRaises(AgentError) as error:
            self.run_planning()
        self.assertEqual(error.exception.problem["code"], "aliyun_request_rejected")
        self.check_ledger("failed", 2)

    def test_interrupted_stream_in_an_outer_scope_blocks_second_draft(self):
        self.settings.aliyun.shot_plan_max_tokens = 24000
        self.provider.side_effect = lambda **kw: iter([
            {"status_code": 200, "output": {"choices": [
                {"finish_reason": "null", "message": {"content": "{}"}}]}}])
        client = AliyunClient(self.settings.aliyun, call=self.provider)
        draft = self.root / "old"
        scope = SCOPE.set({"key": "parent", "kind": "story"})
        try:
            for target in (draft, self.root / "new"):
                with self.assertRaises(UnknownSubmission):
                    client.structured_stage(target, "shot-plan", "system", '{"entities":[]}', {})
                self.assertFalse((target / "shot-plan-response.json").exists())
                self.assertEqual(self.provider.call_count, 1)
                client.planning_receipt_sources = [draft]
        finally:
            SCOPE.reset(scope)

    def test_complete_receipt_survives_restart_and_draft_change_without_resend(self):
        self.provider.return_value = response()
        client = AliyunClient(self.settings.aliyun, call=self.provider)
        old = self.root / "old"
        for target in (old, old, self.root / "new"):
            data, saved = client.structured_stage(target, "story-facts", "system", "source", {})
            self.assertEqual(data, {})
            self.assertEqual(saved["request_id"], "fixture")
            client.planning_receipt_sources = [old]
        self.assertEqual(self.provider.call_count, 1)
