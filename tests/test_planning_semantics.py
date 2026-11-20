"""Grounded finite planning corrections; fake receipts are not content acceptance."""
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace
from test_pipeline import temporary_workspace
import test_correctness as fixture
from test_correctness import facts_plan
from manju_agent.planning_semantics import context,grounded,run,apply,Repair,semantic_frozen,SEMANTIC_CALL
from manju_agent.aliyun import AliyunClient
from manju_agent.models import Settings
from manju_agent.cli import story_plan
from manju_agent.store import Store
from manju_agent.util import AgentError,UnknownSubmission,digest,read_json,write_json,file_hash
from manju_agent.validation_budget import ValidationBudget,ValidationLimits,SCOPE

PASS={"decision":"pass","issues":[],"note":"injected independent pass"}

def finding(plan):
    return {"decision":"blocked","issues":[{"code":"prompt_conflict","objects":["s1"],"expected":"same source",
        "evidence":"injected contradiction","kind":"contradiction","grounds":[{"path":"/plan/shots/0/positive_prompt","quote":plan.shots[0].positive_prompt}]}],"note":"injected block"}

def edit(plan):
    return {"field":"positive_prompt","target_id":"s1","expected_sha256":digest(plan.shots[0].positive_prompt),
        "value":plan.shots[0].positive_prompt+" Keep the original key.","reason":"clarify original action",
        "provenance":{"basis":"creative","evidence":[],"note":"same original action"}}

class SemanticPlanningTests(unittest.TestCase):
    def client(self,replies):return fixture.PlanningBoundaryTests().client(iter(replies))

    def test_projection_excludes_offscreen_world_state_without_deleting_it(self):
        plan=facts_plan();plan.shots[0].characters=[];plan.shots[0].prop_ids=[]
        doc=context(plan)
        self.assertEqual(doc["render_projection"][0]["visible_character_ids"],[])
        self.assertEqual(doc["render_projection"][0]["visible_prop_ids"],[])
        self.assertEqual(doc["plan"]["shots"][0]["continuity"]["start"]["outfits"],{"inside":"dry","outside":"wet"})

    def test_negative_requires_exact_grounding_and_speculation_is_uncertain(self):
        plan=facts_plan();v=finding(plan)
        result,_=grounded(v,context(plan));self.assertEqual(result.decision,"blocked")
        for change in ("missing","wrong_quote","speculation"):
            x=copy.deepcopy(v)
            if change=="missing":x["issues"][0]["grounds"]=[]
            elif change=="wrong_quote":x["issues"][0]["grounds"][0]["quote"]="not in plan"
            else:x["issues"][0]["evidence"]="手部可能被画成男性"
            result,audit=grounded(x,context(plan));self.assertEqual(result.decision,"uncertain");self.assertTrue(audit["unsupported"])
        with self.assertRaises(AgentError):grounded({**v,"decision":"pass"},context(plan))

    def test_finite_repair_rechecked_and_restart_reuses_all_receipts(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan=facts_plan();original=plan.model_dump()
            client,calls=self.client([finding(plan),{"edits":[edit(plan)],"note":"minimal"},PASS])
            revised=run(client,plan,root,allow_repair=True)
            self.assertEqual(len(calls),3);self.assertEqual(revised.semantic_review.decision,"pass")
            self.assertEqual(semantic_frozen(revised),semantic_frozen(plan));self.assertEqual(plan.model_dump(),original)
            self.assertIsNone(SEMANTIC_CALL.get());self.assertIsNone(SCOPE.get())
            restarted=run(client,plan,root,allow_repair=True)
            self.assertEqual(restarted.model_dump(),revised.model_dump());self.assertEqual(len(calls),3)

    def test_empty_or_failed_repair_never_forces_adoption_or_loops(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan=facts_plan();client,calls=self.client([finding(plan),{"edits":[],"note":"cannot fix safely"}])
            for _ in range(2):
                with self.assertRaises(AgentError) as got:run(client,plan,root,allow_repair=True)
                self.assertEqual(got.exception.problem["code"],"semantic_repair_unresolved")
            self.assertEqual(len(calls),2);self.assertFalse((root/"plan.json").exists())
        with temporary_workspace() as folder:
            root=Path(folder);plan=facts_plan();client,calls=self.client([finding(plan),{"edits":[edit(plan)],"note":"minimal"},finding(plan)])
            with self.assertRaises(AgentError):run(client,plan,root,allow_repair=True)
            self.assertEqual(len(calls),3);self.assertFalse((root/"plan.json").exists())

    def test_edits_cannot_change_ids_expand_aliases_or_fake_source_evidence(self):
        plan=facts_plan();base=edit(plan)
        for invalid in ({**base,"field":"character_id"},{**base,"field":"fact_entity_aliases","target_id":"inside","expected_sha256":digest([]),"value":["outside"]},
            {**base,"expected_sha256":"wrong"},
            {**base,"provenance":{"basis":"explicit","evidence":[{"start":0,"end":3,"quote":"fake"}],"note":""}}):
            with self.assertRaises((ValueError,AgentError)):apply(plan,Repair.model_validate({"edits":[invalid],"note":"invalid"}))

    def test_known_exact_receipt_reuse_keeps_raw_hash_and_bound_sidecar(self):
        with temporary_workspace() as folder:
            root=Path(folder);a=root/"old";b=root/"new";client,calls=self.client([{"ok":True}])
            args=("story-facts","system","source",{"type":"object"})
            client.structured_stage(a,*args)
            raw=a/"story-facts-response.json"
            write_json(a/"story-facts-evidence-overrides.json",{"response_sha256":file_hash(raw),"source_sha256":"hash","evidence":{}})
            client.planning_receipt_sources=[a]
            value,_=client.structured_stage(b,*args)
            self.assertEqual(value,{"ok":True});self.assertEqual(len(calls),1)
            self.assertEqual(file_hash(raw),file_hash(b/raw.name))
            self.assertTrue((b/"story-facts-evidence-overrides.json").exists())
            self.assertEqual(read_json(b/"story-facts-receipt-reuse.json")["new_calls"],0)

    def test_unknown_request_is_not_replaced_by_an_earlier_receipt(self):
        with temporary_workspace() as folder:
            root=Path(folder);a=root/"old";b=root/"new";client,calls=self.client([{"ok":True}])
            args=("story-facts","system","source",{"type":"object"});client.structured_stage(a,*args)
            write_json(b/"story-facts-request.json",{"state":"submitting"})
            client.planning_receipt_sources=[a]
            with self.assertRaises(UnknownSubmission):client.structured_stage(b,*args)
            self.assertEqual(len(calls),1)

    def test_larger_shot_plan_stream_skips_truncation_and_reuses_story_receipt(self):
        def response(text, reason, usage=None):
            return {"status_code": 200, "request_id": "fixture",
                    "output": {"choices": [{"finish_reason": reason, "message": {"content": text}}]},
                    "usage": usage or {}}

        with temporary_workspace() as folder:
            old, new = Path(folder) / "old", Path(folder) / "new"
            provider = Mock(side_effect=[
                response('{"facts": true}', "stop"),
                response('{"shots": [', "length"),
                iter([response('{"shots":', "null"), response([{"text": " []}"}], "stop", {"output_tokens": 15000})]),
            ])
            settings = Settings().aliyun
            settings.base_url = "https://fixture.example/api/v1"
            client = AliyunClient(settings, call=provider)
            context = ("system", '{"entities": []}', {"type": "object"})
            client.structured_stage(old, "story-facts", *context)
            with self.assertRaises(AgentError) as error:
                client.structured_stage(old, "shot-plan", *context)
            self.assertEqual(error.exception.problem["code"], "planning_truncated")

            settings.shot_plan_max_tokens = 48000
            client.planning_receipt_sources = [old]
            facts, _ = client.structured_stage(new, "story-facts", *context)
            plan, receipt = client.structured_stage(new, "shot-plan", *context)
            self.assertEqual(facts, {"facts": True})
            self.assertEqual(plan, {"shots": []})
            self.assertEqual(receipt["usage"]["output_tokens"], 15000)
            self.assertEqual(receipt["max_tokens"], 48000)
            self.assertEqual(provider.call_count, 3)
            self.assertEqual(provider.call_args.kwargs["max_tokens"], 48000)
            self.assertTrue(provider.call_args.kwargs["stream"])
            self.assertTrue(provider.call_args.kwargs["incremental_output"])
            self.assertFalse(provider.call_args_list[0].kwargs["stream"])
            self.assertEqual(file_hash(old / "story-facts-response.json"), file_hash(new / "story-facts-response.json"))
            self.assertEqual(read_json(old / "shot-plan-response.json")["finish_reason"], "length")
            client.structured_stage(new, "shot-plan", *context)
            self.assertEqual(provider.call_count, 3)

    def test_interrupted_shot_plan_stream_does_not_publish_or_resend_in_new_draft(self):
        with temporary_workspace() as folder:
            old, new = Path(folder) / "old", Path(folder) / "new"
            provider = Mock(return_value=iter([
                {"status_code": 200, "output": {"choices": [
                    {"finish_reason": "null", "message": {"content": '{"partial": true}'}}
                ]}}
            ]))
            settings = Settings().aliyun
            settings.base_url = "https://fixture.example/api/v1"
            settings.shot_plan_max_tokens = 24000
            client = AliyunClient(settings, call=provider)
            context = ("shot-plan", "system", '{"entities": []}', {"type": "object"})
            with self.assertRaises(UnknownSubmission):
                client.structured_stage(old, *context)
            self.assertFalse((old / "shot-plan-response.json").exists())
            settings.shot_plan_max_tokens = 48000
            client.planning_receipt_sources = [old]
            with self.assertRaises(UnknownSubmission):
                client.structured_stage(new, *context)
            self.assertEqual(provider.call_count, 1)

    def test_frozen_campaign_counts_finite_semantic_calls_and_cached_restart(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan=facts_plan();client,calls=self.client([finding(plan),{"edits":[edit(plan)],"note":"minimal"},PASS])
            budget=ValidationBudget(root/"budget.db","test",ValidationLimits(cloud_calls=3,writer_calls=3))
            original=client.call
            def metered(**kw):
                scope=SCOPE.get();self.assertIsNotNone(scope)
                return budget.call(scope["key"]+":"+digest(kw),"writer",lambda:original(**kw))
            client.call=metered
            try:
                run(client,plan,root/"planning",allow_repair=True)
                run(client,plan,root/"planning",allow_repair=True)
                self.assertEqual(budget.snapshot()["cloud_request_attempts"],3)
                with self.assertRaises(AgentError):budget.call("extra","writer",lambda:None)
            finally:budget.close()

    def test_exhausted_cli_job_keeps_failed_state_instead_of_resetting_it(self):
        with temporary_workspace() as folder:
            root=Path(folder);story=root/"story.txt";story.write_text("test story",encoding="utf-8")
            settings=Settings();settings.limits.max_retries=0
            args=SimpleNamespace(story=str(story),project="exhausted",seconds=15,aspect="9:16",strategy="manual",retry_failed=True,retry_unknown=False)
            with patch.object(AliyunClient,"ready",lambda *a:None),patch.object(AliyunClient,"plan",side_effect=AgentError("injected")):
                for _ in range(2):
                    with self.assertRaises(AgentError):story_plan(root,settings,args)
            with StoreContext(root/"data/state.db") as store:
                job=store.db.execute("SELECT state,attempts FROM jobs").fetchone()
                self.assertEqual(tuple(job),("failed",1))

class StoreContext(Store):
    def __enter__(self):return self
    def __exit__(self,*args):self.close()
