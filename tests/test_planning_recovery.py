"""Provider boundaries and workbench decisions for malformed writer receipts."""
import copy
import json
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_correctness as fixtures
from test_pipeline import temporary_workspace
from manju_agent.aliyun import AliyunClient
from manju_agent.cli import story_plan
from manju_agent.desktop import DesktopWorker, DesktopWorkspace
from manju_agent.director_budget import Budget
from manju_agent.models import Settings
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, file_hash, read_json, write_json
from manju_agent.workbench import Workbench


class WriterRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = temporary_workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        settings = self.settings = Settings()
        settings.quality.vision_model = "test-vision"
        settings.aliyun.llm_model = "test-writer"
        write_json(self.root/"config.json", settings.model_dump())
        project = DesktopWorkspace(self.root).prepare("test", fixtures.SOURCE, 30.0, "9:16", True, settings)
        self.args = SimpleNamespace(project=project.project_id, story=project.story_file, seconds=project.seconds,
                                    aspect=project.aspect, strategy=project.production_strategy,
                                    retry_failed=False, retry_unknown=False)
        facts, writer, review = fixtures.PlanningBoundaryTests().replies()
        writer["project_id"] = project.project_id
        self.valid = copy.deepcopy(writer)
        self.writer = writer
        self.replies = [facts, writer, review]
        self.calls = []
        def respond(client, **kw):
            self.calls.append(kw)
            value = self.replies.pop(0)
            if isinstance(value,Exception):
                raise value
            return {"request_id":str(len(self.calls)), "output":{"choices":[{
                "finish_reason":"stop" if value else "length",
                "message":{"content":json.dumps(value) if value else '{"shots":['}}]}}
        for mock in (patch.object(AliyunClient,"ready",lambda *_:None),patch.object(AliyunClient,"call",respond)):
            mock.start()
            self.addCleanup(mock.stop)

    def run_plan(self, failure=None):
        if failure:
            with self.assertRaises(AgentError) as error:
                story_plan(self.root,self.settings,self.args)
            self.assertEqual(error.exception.problem["code"],failure)
        else:
            story_plan(self.root,self.settings,self.args)
        self.args.retry_failed = True
        with closing(Store(self.root/"data/state.db")) as store:
            self.plan = Path(store.current(self.args.project)["path"])
            self.folder = self.plan.parent
            job, = store.listing(self.args.project)
            budget = Budget(store,self.args.project,self.settings.autonomy,preview=True)
            self.counts = (job["attempts"],budget.snapshot()["reserved"]["model"],len(self.calls))
            self.assertFalse(failure and self.plan.exists())

    def invalid(self, ambiguous=True):
        shot = self.writer["shots"][0]
        shot["characters"][0]["outfit_id"]="bad"
        if ambiguous:
            for side in ("start","end"):
                shot["continuity"][side]["outfits"]["inside"]="bad"

    def test_anchored_candidate_preserves_receipt_and_reviews_complete_plan(self):
        self.invalid(False)
        self.run_plan()
        self.assertEqual(self.counts,(1,3,3))
        original = json.loads(read_json(self.folder/"shot-plan-response.json")["text"])
        self.assertEqual(original,self.writer)
        self.assertEqual(read_json(self.plan)["shots"][0]["characters"][0]["outfit_id"],"dry")
        self.assertEqual(read_json(self.plan)["semantic_review"]["decision"],"pass")

    def test_unproven_singleton_requires_bound_choice_and_reuses_reserved_review_slot(self):
        self.invalid()
        for _ in range(4):
            self.run_plan("planning_reference_ambiguous")
            self.assertEqual(self.counts,(1,3,2))
        path = self.folder/"shot-plan-response.json"
        before = file_hash(path)
        app = Workbench(self.root)
        task = app.snapshot()["planning_review"]
        self.assertIsNone(task["issues"][0]["proven"])
        payload = dict(project_id=self.args.project, scope=task["scope"], confirm=True, choices={"0":"dry"})
        for change in ({"confirm":False},{"scope":"stale"},{"choices":{"0":"wet"}},{"project_id":"other"},
                       {"choices":{"0":"dry","1":"dry"}},{"bypass":True}):
            with self.assertRaises(AgentError):
                app.command("resolve-references",payload|change)
        self.assertFalse((self.folder/"reference-selection.json").exists())
        with patch.object(DesktopWorker,"run",autospec=True) as run:
            app.command("resolve-references",payload)
            app.thread.join()
            run.assert_called_once()
            self.assertEqual(app.worker.action,"plan")
            self.assertTrue(app.worker.retry_failed)
            self.assertFalse(app.worker.retry_unknown)
        with self.assertRaises(AgentError):
            Workbench(self.root).command("resolve-references",payload)
        self.run_plan()
        self.assertEqual(self.counts,(2,3,3))
        self.assertEqual(file_hash(path),before)
        self.assertEqual(read_json(self.plan)["semantic_review"]["decision"],"pass")
        self.assertEqual(read_json(self.folder/"reference-selection.json")["actor"],"user")

    def test_tampered_or_superseded_draft_cannot_be_applied(self):
        self.invalid()
        self.run_plan("planning_reference_ambiguous")
        app = Workbench(self.root)
        task = app.snapshot()["planning_review"]
        payload = dict(project_id=self.args.project,scope=task["scope"],confirm=True,choices={"0":"dry"})
        for filename in ("shot-plan-response.json","reference-review.json","story-facts-response.json","story-facts.json"):
            path = self.folder/filename
            raw = path.read_bytes()
            body = read_json(path)
            if filename=="story-facts.json":
                body["entities"][0]["name"]="changed"
            else:
                body["changed"]=True
            write_json(path,body)
            with self.assertRaises(AgentError):
                app.command("resolve-references",payload)
            path.write_bytes(raw)
        new = self.folder.parent/"new"/"plan.json"
        write_json(new,{"current":True})
        with closing(Store(self.root/"data/state.db")) as store:
            store.revision(self.args.project,"new",new)
        with self.assertRaises(AgentError):
            app.command("resolve-references",payload)
        with self.assertRaisesRegex(AgentError,"后续分镜"):
            story_plan(self.root,self.settings,self.args)
        self.assertEqual(read_json(new),{"current":True})
        self.assertEqual(len(self.calls),2)

    def test_whole_replacement_keeps_token_and_repair_limits_and_fresh_review(self):
        self.replies[1:2]=[None,self.valid]
        self.run_plan()
        self.assertEqual(self.counts,(1,4,4))
        for kw in self.calls[1:3]:
            self.assertEqual(kw["max_tokens"],self.settings.aliyun.shot_plan_max_tokens)
        self.assertEqual(read_json(self.folder/"shot-plan-response.json")["finish_reason"],"length")
        self.assertEqual(read_json(self.folder/"shot-plan-complete-response.json")["finish_reason"],"stop")
        self.assertEqual(read_json(self.plan)["semantic_review"]["decision"],"pass")

    def test_bounded_replacement_cannot_loop_on_another_truncation(self):
        self.replies[1:2]=[None,None]
        for _ in range(3):
            self.run_plan("planning_truncated")
            self.assertEqual(self.counts,(1,4,3))

    def test_no_completion_without_repair_authority(self):
        self.replies[1] = None
        self.settings.autonomy.max_episode_repairs=0
        for _ in range(2):
            self.run_plan("director_budget_exhausted")
            self.assertEqual(self.counts,(1,3,2))

    def test_missing_reply_does_not_authorize_resubmission(self):
        self.replies[1:2]=[None,UnknownSubmission("lost")]
        for _ in range(2):
            with self.assertRaises(UnknownSubmission):
                story_plan(self.root,self.settings,self.args)
            self.args.retry_failed=True
            self.assertEqual(len(self.calls),3)

    def test_bad_candidate_never_bypasses_whitelist_or_semantics(self):
        self.invalid(False)
        self.writer["characters"][0]["visual_identity_id"]="forged"
        self.run_plan("planning_operational_field")
        self.assertEqual(self.counts,(1,3,2))

    def test_zero_retries_allows_local_diagnosis_but_no_new_dispatch(self):
        self.settings.limits.max_retries=0
        self.replies[1] = None
        for _ in range(3):
            self.run_plan("planning_truncated")
            self.assertEqual(self.counts,(1,3,2))

    def test_declared_but_unfounded_costume_opens_readonly_conflicts(self):
        self.invalid()
        character=self.writer["characters"][0]
        extra=copy.deepcopy(character["outfits"][0])
        extra["outfit_id"]="bad"
        character["outfits"].append(extra)
        self.run_plan("planning_reference_missing_fact")
        app=Workbench(self.root)
        task=app.snapshot()["planning_review"]
        self.assertEqual(task["action"],"inspect_reference_conflicts")
        self.assertEqual(task["issues"][0]["conflict"],"missing_fact")
        self.assertEqual(task["issues"][0]["options"],{})
        with self.assertRaises(AgentError):
            app.command("resolve-references",dict(project_id=self.args.project,scope=task["scope"],
                                                 confirm=True,choices={"0":"dry"}))
        self.assertFalse((self.folder/"reference-selection.json").exists())
        self.assertEqual(len(self.calls),2)

    def test_bad_replay_without_new_information_does_not_duplicate_diagnostics(self):
        self.invalid()
        for _ in range(4):
            self.run_plan("planning_reference_ambiguous")
        with closing(Store(self.root/"data/state.db")) as db:
            self.assertEqual(len(db.problem_records(self.args.project)),1)
            self.assertEqual(len(Budget(db,self.args.project,self.settings.autonomy,preview=True).rows()),3)
        self.assertEqual(self.counts,(1,3,2))

    def test_all_foreign_keys_are_reported_before_model_validation(self):
        shot=self.writer["shots"][0]
        shot["characters"][0]["character_id"]="invalid"
        shot["prop_ids"]=["unknown-prop"]
        shot["dialogue_ids"]=["unknown-line"]
        shot["scene_id"]="unknown-scene"
        self.run_plan("planning_reference_missing_fact")
        issues=read_json(self.folder/"reference-review.json")["issues"]
        self.assertEqual({r["field"] for r in issues},{"character_id","scene_id","dialogue_ids","prop_ids"})
        self.assertTrue(all(r["object"]=="s1" for r in issues))
        self.assertEqual(self.counts,(1,3,2))

    def test_a_reference_correction_cannot_override_a_negative_semantic_verdict(self):
        self.invalid(False)
        self.replies[2]={"decision":"uncertain","issues":[],"note":"cannot establish event order"}
        with self.assertRaises(AgentError):
            story_plan(self.root,self.settings,self.args)
        self.assertEqual(len(self.calls),3)
        with closing(Store(self.root/"data/state.db")) as db:
            self.assertFalse(Path(db.current(self.args.project)["path"]).exists())

    def test_injected_local_selection_cannot_act_as_user_consent(self):
        self.invalid()
        self.run_plan("planning_reference_ambiguous")
        task=Workbench(self.root).snapshot()["planning_review"]
        write_json(self.folder/"reference-selection.json",{"scope":task["scope"],"actor":"user","choices":{"0":"dry"}})
        with self.assertRaises(AgentError) as error:
            story_plan(self.root,self.settings,self.args)
        self.assertEqual(error.exception.problem["code"],"planning_reference_stale")
        self.assertEqual(len(self.calls),2)
        self.assertFalse(self.plan.exists())
