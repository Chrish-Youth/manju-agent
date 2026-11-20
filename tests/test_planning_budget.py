"""Formal CLI budget/retry paths with fake SDK, plus bounded offline recovery."""
import contextlib
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_correctness as fixture
from test_pipeline import temporary_workspace
from manju_agent.aliyun import AliyunClient
from manju_agent.cli import story_plan
from manju_agent.director_budget import Budget
from manju_agent.models import Settings
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, digest, file_hash, read_json, write_json
from manju_agent.validation_budget import call_marked, pending_marker
from tools.repair_planning_budget import repair
from tools.repair_story_evidence import CacheOnlyClient


class PlanningBudgetTests(unittest.TestCase):
    def setup_cli(self,root):
        story=root/"story.txt";story.write_text(fixture.SOURCE,encoding="utf-8")
        settings=Settings();settings.quality.vision_model="fixture";settings.autonomy.max_model_calls=6
        args=SimpleNamespace(seconds=30,story=str(story),project="facts-test",aspect="9:16",
                             retry_failed=False,retry_unknown=False,strategy="casting_confirm")
        calls=[]
        def call(client,**kwargs):
            calls.append(kwargs)
            return {"request_id":"fake-"+str(len(calls)),"usage":{"fixture":True}}
        def plan(client,story,project,seconds,aspect,max_shots,directory,**kwargs):
            client.call(model="fixture",messages=[{"text":"same request across strategies"}])
            write_json(directory/"usage.json",{"fixture":True})
            return fixture.facts_plan()
        return settings,args,calls,call,plan

    def test_same_call_and_attempt_in_different_strategy_drafts_has_distinct_budget_owner(self):
        with temporary_workspace() as folder:
            root=Path(folder);settings,args,calls,call,plan=self.setup_cli(root)
            with patch.object(AliyunClient,"ready",lambda *args:None),patch.object(AliyunClient,"call",call),patch.object(AliyunClient,"plan",plan):
                story_plan(root,settings,args)
                args.strategy="autonomous"
                story_plan(root,settings,args)
                story_plan(root,settings,args)  # Completed job is reused.
                self.assertEqual(len(calls),2)
                with contextlib.closing(Store(root/"data/state.db")) as store:
                    budget=Budget(store,args.project,settings.autonomy)
                    children=[r for r in budget.rows() if r["parent"] is not None]
                    self.assertEqual(len(children),2)
                    self.assertEqual(len({r["key"] for r in children}),2)
                    self.assertEqual(len({r["parent"] for r in children}),2)
                    self.assertTrue(all(r["key"].startswith("planning-call-v2:") for r in children))
                    self.assertEqual(budget.snapshot()["reserved"]["model"],6)
                    self.assertEqual(budget.snapshot()["submitted"]["model"],2)
                args.seconds=31
                with self.assertRaises(AgentError) as got:story_plan(root,settings,args)
                self.assertEqual(got.exception.problem["code"],"director_budget_exhausted")
                self.assertEqual(len(calls),2)

    def test_failed_call_retry_keeps_old_reservations_and_new_attempt(self):
        with temporary_workspace() as folder:
            root=Path(folder);settings,args,calls,call,plan=self.setup_cli(root)
            def reject_once(client,**kwargs):
                if not calls:
                    calls.append(kwargs)
                    raise AgentError("injected rejection",code="aliyun_request_rejected")
                return call(client,**kwargs)
            with patch.object(AliyunClient,"ready",lambda *args:None),patch.object(AliyunClient,"call",reject_once),patch.object(AliyunClient,"plan",plan):
                with self.assertRaises(AgentError):story_plan(root,settings,args)
                args.retry_failed=True
                story_plan(root,settings,args)
            self.assertEqual(len(calls),2)
            with contextlib.closing(Store(root/"data/state.db")) as store:
                self.assertEqual(store.listing(args.project)[0]["attempts"],2)
                rows=Budget(store,args.project,settings.autonomy).rows()
                self.assertEqual(len([r for r in rows if r["parent"] is not None]),2)
                self.assertEqual(Budget(store,args.project,settings.autonomy).snapshot()["reserved"]["model"],6)

    def test_reservation_conflict_is_marked_not_submitted_before_provider(self):
        with temporary_workspace() as folder,contextlib.closing(Store(Path(folder)/"state.db")) as store:
            root=Path(folder);budget=Budget(store,"fixture",Settings().autonomy)
            budget.reserve("a",{"model":3});budget.reserve("b",{"model":3})
            budget.reserve("legacy",{"model":1},parent="a")
            calls=[]
            class Client:
                def call(self,**kwargs):
                    budget.reserve("legacy",{"model":1},parent="b")
                    calls.append(kwargs)
            marker=root/"request.json";write_json(marker,{"state":"submitting","request_hash":"bound"})
            with self.assertRaises(AgentError) as got:call_marked(Client(),marker,model="fixture")
            self.assertEqual(got.exception.problem["code"],"budget_reservation_conflict")
            self.assertFalse(pending_marker(marker));self.assertEqual(calls,[])
            self.assertEqual(read_json(marker)["request_hash"],"bound")
            self.assertEqual(budget.rows()[2]["parent"],"a")

    def test_real_unknown_and_unclassified_errors_preserve_pending_marker(self):
        for error in (UnknownSubmission("lost after send"),AgentError("unclassified failure")):
            with self.subTest(error=error),temporary_workspace() as folder:
                marker=Path(folder)/"request.json";write_json(marker,{"state":"submitting"})
                class Client:
                    def call(self,**kwargs):raise error
                with self.assertRaises(AgentError):call_marked(Client(),marker,model="fixture")
                self.assertTrue(pending_marker(marker))
                self.assertEqual(read_json(marker)["state"],"submitting")

    def scenario(self,root):
        project="budget-fixture"
        old_payload={"story_hash":digest(fixture.SOURCE),"strategy":"casting_confirm",
                     "model":"fixture","host":"https://fixture/api/v1"}
        new_payload={**old_payload,"strategy":"autonomous"}
        old_revision="draft-"+digest(old_payload)[:20]
        new_revision="draft-"+digest(new_payload)[:20]
        drafts=root/"projects"/project/"drafts"
        donor=drafts/old_revision;directory=drafts/new_revision
        donor.mkdir(parents=True);directory.mkdir(parents=True)
        for folder in (donor,directory):(folder/"story.txt").write_text(fixture.SOURCE,encoding="utf-8")
        client,calls=fixture.PlanningBoundaryTests().client(fixture.PlanningBoundaryTests().replies())
        client.story_facts(fixture.SOURCE,donor)
        write_json(directory/"story-facts-request.json",read_json(donor/"story-facts-request.json"))
        with contextlib.closing(Store(root/"data/state.db")) as store:
            old_jid=store.ensure(project,old_revision,"story","plan",old_payload)
            store.begin(old_jid);store.update(old_jid,"failed",error="故事引文或位置与原文不符")
            budget=Budget(store,project,Settings().autonomy)
            old_parent="planning:"+digest(old_payload)+":1"
            new_parent="planning:"+digest(new_payload)+":1"
            budget.reserve(old_parent,{"model":3});budget.reserve(new_parent,{"model":3})
            budget.reserve("planning-call:immutable-legacy",{"model":1},parent=old_parent)
            budget.submitted("planning-call:immutable-legacy",{"request_id":"fixture"})
            store.revision(project,new_revision,directory/"plan.json")
            jid=store.ensure(project,new_revision,"story","plan",new_payload)
            store.begin(jid);store.update(jid,"failed",error="预算预留对象发生变化")
            write_json(directory/"problem.json",{"code":"budget_reservation_conflict","evidence":{"job_id":jid}})
        return directory,donor,client.settings,jid

    def test_legacy_collision_recovery_reuses_response_without_changing_budget_or_attempts(self):
        with temporary_workspace() as folder:
            root=Path(folder);directory,donor,settings,jid=self.scenario(root)
            original_hash=file_hash(donor/"story-facts-response.json")
            before=read_json(directory/"story-facts-request.json")
            with patch.object(CacheOnlyClient,"ready",lambda *args:None),patch("dashscope.MultiModalConversation.call",side_effect=AssertionError("SDK forbidden")):
                report=repair(root,directory,donor,settings)
            self.assertTrue(report["budget_rows_unchanged"])
            self.assertTrue(report["original_response_unchanged"])
            self.assertEqual(report["new_model_calls"],0)
            self.assertEqual(file_hash(directory/"story-facts-response.json"),original_hash)
            self.assertFalse(pending_marker(directory/"story-facts-request.json"))
            self.assertIn(before,[read_json(p) for p in (directory/"evidence-history").glob("budget-conflict-*.json")])
            self.assertFalse((directory/"plan.json").exists())
            with contextlib.closing(Store(root/"data/state.db")) as store:
                self.assertEqual(store.get(jid)["state"],"failed")
                self.assertEqual(store.get(jid)["attempts"],1)

    def test_recovery_rejects_other_errors_or_mismatched_source_receipt_and_model(self):
        for change in ("problem","source","response","model","host","child"):
            with self.subTest(change=change),temporary_workspace() as folder:
                root=Path(folder);directory,donor,settings,jid=self.scenario(root)
                if change=="problem":write_json(directory/"problem.json",{"code":"submission_unknown","evidence":{"job_id":jid}})
                elif change=="source":(donor/"story.txt").write_text("changed source",encoding="utf-8")
                elif change=="response":
                    saved=read_json(donor/"story-facts-response.json");saved["request_hash"]="wrong"
                    write_json(donor/"story-facts-response.json",saved)
                elif change=="model":settings.llm_model="different-model"
                elif change=="host":settings.base_url="https://other-fixture/api/v1"
                else:
                    with contextlib.closing(Store(root/"data/state.db")) as store:
                        payload=store.get(jid)["payload"]
                        Budget(store,"budget-fixture",Settings().autonomy).reserve("prior-child",{"model":1},parent="planning:"+digest(payload)+":1")
                marker_hash=file_hash(directory/"story-facts-request.json")
                with patch.object(CacheOnlyClient,"ready",lambda *args:None):
                    with self.assertRaises(AgentError):repair(root,directory,donor,settings)
                self.assertEqual(file_hash(directory/"story-facts-request.json"),marker_hash)
                self.assertFalse((directory/"story-facts-response.json").exists())

    def test_recovery_refuses_other_project_and_outside_directory(self):
        with temporary_workspace() as folder:
            root=Path(folder);directory,donor,settings,_=self.scenario(root)
            for target in (root/"elsewhere",root/"projects/other/drafts/another"):
                with self.assertRaises(AgentError):repair(root,target,donor,settings)


if __name__=="__main__":unittest.main()
