"""Finite proposal correction and exact registered fields; no real providers."""
import asyncio
import copy
import json
import unittest
from pathlib import Path
import test_director as fixture
from test_pipeline import temporary_workspace
from manju_agent.director import Director,Proposal,RECIPES
from manju_agent.director_actions import recipes,schema,correction_prompt
from manju_agent.director_budget import Budget
from manju_agent.util import AgentError,UnknownSubmission,digest,read_json,write_json
from manju_agent.aliyun import AliyunClient
from manju_agent.validation_budget import call_marked,pending_marker

OBS={"stage":"image","target_id":"s1","candidate_id":"candidate","evidence_ids":["fixture"],"failed_recipes":[],
     "verdict":{"decision":"rework","issues":[{"code":"wrong_scene_prop","expected":"same key visible","evidence":"key missing"}]}}
GOOD={"action":"repair_image","recipe":"restore_scene_prop","target_id":"s1","candidate_id":"candidate","reason":"restore original prop","evidence_ids":["fixture"],"segments":[],"replacement_prompt":None}
BAD={**GOOD,"segments":[{"character_ids":["inside"],"duration":2}],"replacement_prompt":"unregistered rewrite"}

class ActionProtocolTests(unittest.TestCase):
    def test_static_clip_disagreement_rechecked_once_and_cached(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));original=h.review;calls=[]
            def review(context,frames,refs):
                calls.append(context)
                if context['stage']=='clip' and context['requirements']['shot_id']=='s1' and not context.get('review_disagreement'):
                    return fixture.fake_visual(context,{**fixture.PASS,'decision':'rework','identity_passed':False,'summary':'injected clip judgment conflicts with current drawing pass','issues':[{'code':'identity_mismatch','expected':'original face','evidence':'injected negative'}]})
                return original(context,frames,refs)
            h.d.review_provider=review
            try:
                h.run();self.assertEqual(len(h.d.report['review_disagreements']),1)
                self.assertEqual(len([c for c in calls if c['stage']=='clip' and c['requirements']['shot_id']=='s1']),2)
                self.assertEqual(sum(s=='s1' for s,p in h.generations),1)
                before=len(calls);h.run(retry_failed=True);self.assertEqual(len(calls),before)
            finally:h.close()

    def test_static_clip_recheck_still_negative_is_blocked_without_more_calls(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));original=h.review;calls=[]
            def review(context,frames,refs):
                if context['stage']=='clip' and context['requirements']['shot_id']=='s1':
                    calls.append(context)
                    return fixture.fake_visual(context,{**fixture.PASS,'decision':'rework','identity_passed':False,'summary':'still wrong in independent fixture','issues':[{'code':'identity_mismatch','expected':'original face','evidence':'injected negative'}]})
                return original(context,frames,refs)
            h.d.review_provider=review
            try:
                for _ in range(2):
                    result=h.run(retry_failed=True)
                    self.assertEqual(result["result_state"],"needs_review")
                    self.assertTrue(result["review_only"])
                    self.assertIsNotNone(result["review_preview"])
                self.assertEqual(len(calls),2);self.assertNotIn('clip',h.d.report['stage_results']['s1'])
            finally:h.close()

    def test_budget_rows_wait_for_store_transaction(self):
        import threading
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));d=self.setup_director(h);started=threading.Event();done=threading.Event()
            def read():started.set();d.budget.rows();done.set()
            try:
                with h.p.store.lock:
                    thread=threading.Thread(target=read);thread.start();self.assertTrue(started.wait(1));self.assertFalse(done.wait(.05))
                thread.join(1);self.assertTrue(done.is_set())
            finally:h.close()

    def test_known_failed_gpu_retry_has_new_budget_without_resetting_prior_attempt(self):
        from manju_agent.director import CALL
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));d=self.setup_director(h)
            try:
                d.budget.reserve("old-bundle",{"gpu":1,"model":2})
                d.budget.reserve("job:failed:1",{"gpu":1},parent="old-bundle")
                job={"job_id":"failed","kind":"image_candidate","logical_id":"s1","attempts":1,"prompt_id":None,"payload":{"director_bundle":"old-bundle"}}
                token=d.before_execute(h.p,job,None,2);CALL.reset(token)
                self.assertEqual(d.budget.snapshot()["reserved"]["gpu"],2)
                token=d.before_execute(h.p,job,None,2);CALL.reset(token)
                self.assertEqual(d.budget.snapshot()["reserved"]["gpu"],2)
                old=next(r for r in d.budget.rows() if r["key"]=="job:failed:1")
                new=next(r for r in d.budget.rows() if r["key"]=="job:failed:2")
                self.assertEqual(old["parent"],"old-bundle");self.assertNotEqual(new["parent"],"old-bundle")
            finally:h.close()

    def test_repaired_image_preflights_actual_workflow_before_submission(self):
        from manju_agent.director import CALL
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));d=self.setup_director(h);calls=[]
            # Stop exactly at preflight: no real renderer or service is reached.
            class Workflow:enums={}
            wf=Workflow()
            def preflight(value):
                calls.append(value);value.enums[("resolution","aspect_ratio")]=["9:16 (Portrait Widescreen)"]
                raise AgentError("injected stop after actual workflow preflight",code="workflow_unavailable")
            h.p.simulated=False;h.p.comfy.preflight=preflight
            try:
                with self.assertRaises(AgentError):asyncio.run(d.repaired_image(h.p,h.plan,h.plan.shots[0],"unused-source",wf,[],Proposal.model_validate(GOOD),OBS["verdict"],"bundle","did"))
                self.assertEqual(calls,[wf]);self.assertEqual(wf.enums[("resolution","aspect_ratio")],["9:16 (Portrait Widescreen)"])
                self.assertEqual(h.generations,[])
            finally:h.close()

    def final_fault(self,h):
        original=h.review
        def review(context,frames,refs):
            if context["stage"]=="export" and context["requirements"]["shot_id"]=="s1" and sum(s=="s1" for s,p in h.generations)==1:
                value={**fixture.PASS,"decision":"rework","state_passed":False,"summary":"injected final clothing error","issues":[{"code":"wrong_state","expected":"original dry outfit","evidence":"independent injected final mismatch"}]}
                return fixture.fake_visual(context,value)
            return original(context,frames,refs)
        def decision(obs):
            h.decisions.append(obs)
            value=fixture.propose(obs)
            if obs.get("origin_stage")=="export":value["recipe"]="restore_state"
            return value
        h.d.review_provider=review;h.d.decide_provider=decision

    def test_final_rejection_repairs_one_shot_and_rechecks_new_export(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));self.final_fault(h)
            try:
                result=h.run()
                self.assertEqual(result["result_state"],"delivered")
                self.assertEqual(sum(s=="s1" for s,p in h.generations),2)
                self.assertEqual(sum(s=="s2" for s,p in h.generations),1)
                exports=h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='export'").fetchall()
                self.assertEqual(len(exports),2)
                self.assertEqual(h.d.report["final_repairs"]["s1"]["state"],"image_adopted")
                before=(len(h.generations),len(h.reviews));h.run(retry_failed=True)
                self.assertEqual((len(h.generations),len(h.reviews)),before)
            finally:h.close()

    def test_final_repair_budget_blocks_without_adopting_or_generating(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));self.final_fault(h)
            h.d.production_settings.autonomy.max_episode_repairs=0
            try:
                result=h.run()
                self.assertEqual(result["result_state"],"needs_review")
                self.assertTrue(result["review_preview"])
                self.assertEqual(sum(s=="s1" for s,p in h.generations),1)
                self.assertEqual(h.d.report["result_state"],"needs_review")
                export=h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='export'").fetchone()[0]
                self.assertTrue(h.p.store.reusable(export))
                self.assertNotIn("export",h.d.report["stage_results"]["s1"])
            finally:h.close()

    def test_final_repair_pending_checkpoint_resumes_without_repeating_decision(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));self.final_fault(h);finish=h.d.finish_final_repair
            async def pause(*args):raise AgentError("injected pause before final repair",code="director_stopped")
            h.d.finish_final_repair=pause
            try:
                with self.assertRaises(AgentError):h.run()
                self.assertEqual(h.d.report["final_repairs"]["s1"]["state"],"pending")
                h.d.finish_final_repair=finish
                result=h.run(retry_failed=True)
                self.assertEqual(result["result_state"],"delivered")
                self.assertEqual(sum(s=="s1" for s,p in h.generations),2)
                self.assertEqual(sum(1 for o in h.decisions if o.get("origin_stage")=="export"),1)
            finally:h.close()

    def test_completed_export_recheck_reuses_adoption_after_producer_upgrade(self):
        from unittest.mock import patch
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));original=h.review
            def review(context,frames,refs):
                value=original(context,frames,refs)
                if context["stage"]=="export" and context["requirements"]["shot_id"]=="s1" and not context.get("protocol_feedback"):
                    value["checks"][0]["status"]="rework"
                return value
            h.d.review_provider=review
            try:
                h.run();before=len(h.reviews)
                with patch("manju_agent.director_review.PROTOCOL","producer-only-upgrade"):
                    h.run(retry_failed=True)
                self.assertEqual(len(h.reviews),before)
            finally:h.close()

    def test_adopted_repair_resumes_without_revisiting_rejected_source_on_protocol_upgrade(self):
        from unittest.mock import patch
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f),fail_image=True)
            try:
                h.run(keyframes_only=True)
                before=(len(h.generations),len(h.reviews))
                selected=h.d.report["stage_results"]["s1"]["image"]
                with patch("manju_agent.director_review.PROTOCOL","next-protocol"):
                    h.run(keyframes_only=True,retry_failed=True)
                self.assertEqual((len(h.generations),len(h.reviews)),before)
                self.assertEqual(h.d.report["stage_results"]["s1"]["image"],selected)
            finally:h.close()

    def test_review_policy_change_does_not_reuse_image_adoption(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f))
            try:
                h.run(keyframes_only=True);before=len(h.reviews)
                h.d.production_settings.quality.video_sampling.base_frames+=1
                h.run(keyframes_only=True,retry_failed=True)
                self.assertGreater(len(h.reviews),before)
            finally:h.close()

    def test_visual_schema_has_only_current_shot_subjects_and_actual_frames(self):
        from manju_agent.director import VisualVerdict
        from manju_agent.director_review import response_schema
        basis={"subjects":[],"required_checks":["person_count","scene"]}
        value=response_schema(VisualVerdict,basis,8)["properties"]
        self.assertEqual(value["subjects"]["maxItems"],0)
        self.assertEqual(value["checks"]["minItems"],2)
        self.assertEqual(value["checks"]["items"]["properties"]["frame_indices"]["items"]["enum"],list(range(8)))
        basis["subjects"]=[{"character_id":"inside"},{"character_id":"outside"}]
        value=response_schema(VisualVerdict,basis,1)["properties"]
        self.assertEqual(value["subjects"]["minItems"],2)
        self.assertEqual(value["subjects"]["items"]["properties"]["character_id"]["enum"],["inside","outside"])
        self.assertEqual(value["subjects"]["items"]["properties"]["frame_indices"]["minItems"],1)
        timed=response_schema(VisualVerdict,basis,8,3)["properties"]["issues"]["items"]["properties"]
        self.assertEqual(next(v for v in timed["at_seconds"]["anyOf"] if v["type"]=="number")["maximum"],3)

    def test_protocol_feedback_distinguishes_static_camera_and_actual_motion(self):
        from manju_agent.director_review import protocol_feedback
        static=protocol_feedback("director_review_invalid",["issues.0.code"],"invalid","static_comic_camera")
        dynamic=protocol_feedback("director_review_invalid",[],"invalid","per_shot_generation")
        self.assertEqual(static["motion_scope"]["character_ui_animation"],"not_generated_not_checked")
        self.assertEqual(dynamic["motion_scope"]["character_ui_animation"],"required")

    def test_new_repaired_output_has_its_own_protocol_recheck_and_resumes_cached(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f),fail_image=True);original=h.review;invalid=[]
            def review(context,frames,refs):
                value=original(context,frames,refs)
                repaired=sum(s=="s1" for s,p in h.generations)>1
                if context["stage"]=="image" and context["requirements"]["shot_id"]=="s1" and repaired and not context["supplement"]:
                    value["checks"].append({"category":"continuity","status":"rework","evidence":"injected invalid status","frame_indices":[0]});invalid.append(context)
                return value
            h.d.review_provider=review
            try:
                import traceback
                from unittest.mock import patch
                from manju_agent.diagnostics import from_exception
                def detail(exc,**kwargs):
                    value=from_exception(exc,**kwargs)
                    if value['code']=='unexpected_failure':value['evidence']['debug_trace']=traceback.format_exc()
                    return value
                try:
                    with patch('manju_agent.director.from_exception',detail):h.run(keyframes_only=True)
                except AgentError as exc:self.fail(json.dumps(exc.problem,ensure_ascii=False))
                self.assertEqual(len(invalid),1);self.assertEqual(sum(s=="s1" for s,p in h.generations),2)
                self.assertEqual(len(h.d.report["protocol_rechecks"]),1)
                generation_count=len(h.generations);reviews=len(h.reviews)
                h.run(keyframes_only=True,retry_failed=True)
                self.assertEqual(len(h.generations),generation_count);self.assertEqual(len(h.reviews),reviews)
            finally:h.close()

    def setup_director(self,h,provider=None):
        d=Director(h.p,decide_provider=provider);d.plan=h.plan
        d.budget=Budget(h.p.store,h.plan.project_id,h.settings.autonomy)
        d.directory=h.root/"projects"/h.plan.project_id/"director/action-test";d.directory.mkdir(parents=True)
        d.report={"snapshot_hash":digest(h.plan.model_dump()),"exceptions":[]};d.install(h.p)
        return d

    def test_schema_excludes_irrelevant_parameters_and_ungrounded_recipes(self):
        obs={**OBS,"allowed_actions":["repair_image","stop"]}
        obs["allowed_recipes"]=recipes(obs,obs["allowed_actions"],RECIPES)
        actual=schema(Proposal,obs)["properties"]
        self.assertEqual(actual["segments"]["maxItems"],0)
        self.assertEqual(actual["replacement_prompt"],{"type":"null"})
        self.assertEqual(actual["candidate_id"]["const"],"candidate")
        self.assertEqual(set(actual["recipe"]["enum"]),{"restore_scene_prop","stop"})
        obs["verdict"]={"decision":"rework","issues":[{"code":"prompt_conflict"}]}
        obs["allowed_recipes"]=recipes(obs,obs["allowed_actions"],RECIPES)
        self.assertIn("anyOf",schema(Proposal,obs)["properties"]["replacement_prompt"])
        obs["allowed_actions"]=["split_shot","stop"];obs["allowed_recipes"]=recipes(obs,obs["allowed_actions"],RECIPES)
        self.assertEqual(schema(Proposal,obs)["properties"]["segments"]["maxItems"],6)

    def test_invalid_known_proposal_corrected_once_and_cached_after_restart(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));calls=[]
            def provider(obs):calls.append(obs);return copy.deepcopy(BAD if len(calls)==1 else GOOD)
            d=self.setup_director(h,provider)
            try:
                did,choice=asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))
                self.assertEqual(choice.segments,[]);self.assertIsNone(choice.replacement_prompt)
                self.assertEqual(len(calls),2);self.assertTrue(calls[1]["protocol_feedback"])
                self.assertTrue((d.directory/"decisions"/did/"invalid-proposal.json").exists())
                self.assertEqual(asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))[1],choice)
                self.assertEqual(len(calls),2);self.assertEqual(d.budget.snapshot()["submitted"]["model"],2)
            finally:h.close()

    def test_invalid_correction_is_blocked_without_unlimited_requests(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));calls=[]
            d=self.setup_director(h,lambda obs:(calls.append(obs) or copy.deepcopy(BAD)))
            try:
                for _ in range(2):
                    with self.assertRaises(AgentError):asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))
                self.assertEqual(len(calls),2);self.assertTrue(list(d.directory.glob("decisions/*/correction-failed.json")))
            finally:h.close()

    def test_unknown_decision_is_not_sent_again_or_corrected(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));calls=[]
            def lost(obs):calls.append(obs);raise UnknownSubmission("injected lost receipt")
            d=self.setup_director(h,lost)
            try:
                for _ in range(2):
                    with self.assertRaises(UnknownSubmission):asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))
                self.assertEqual(len(calls),1)
            finally:h.close()

    def test_sdk_request_gets_fresh_budget_when_original_bundle_is_consumed(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));calls=[]
            h.p.aliyun.settings.base_url="https://dashscope.aliyuncs.com/api/v1"
            def sdk(**kw):
                calls.append(kw);self.assertIn('"maxItems": 0',kw["messages"][0]["content"][0]["text"])
                return {"status_code":200,"request_id":"fake-scope","output":{"choices":[{"finish_reason":"stop","message":{"content":[{"text":json.dumps(GOOD)}]}}]}}
            h.p.aliyun._call=sdk;h.p.aliyun.call=AliyunClient.call.__get__(h.p.aliyun,AliyunClient)
            d=self.setup_director(h)
            d.budget.reserve("original",{"model":2});d.budget.reserve("old-calls",{"model":2},parent="original")
            try:
                _,choice=asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"],parent="original"))
                self.assertEqual(choice.recipe,"restore_scene_prop");self.assertEqual(len(calls),1)
                self.assertEqual(d.budget.snapshot()["reserved"]["model"],3)
            finally:h.close()

    def test_correction_request_cannot_exceed_project_budget(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));h.settings.autonomy.max_model_calls=1;calls=[]
            d=self.setup_director(h,lambda obs:(calls.append(obs) or copy.deepcopy(BAD)))
            try:
                with self.assertRaises(AgentError) as got:asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))
                self.assertEqual(got.exception.problem["code"],"director_budget_exhausted");self.assertEqual(len(calls),1)
            finally:h.close()

    def test_repair_keeps_scene_and_props_and_does_not_render_json_protocol(self):
        plan=fixture.facts_plan();before=plan.model_dump()
        prompt=correction_prompt(plan,plan.shots[0],plan.shots[0].positive_prompt,Proposal.model_validate(GOOD),OBS["verdict"])
        self.assertIn("钥匙",prompt);self.assertIn("门口",prompt)
        self.assertIn("same key visible",prompt);self.assertNotIn('"code"',prompt);self.assertNotIn('"expected"',prompt)
        self.assertEqual(plan.model_dump(),before)

    def test_paused_pre_dispatch_is_known_unsubmitted_not_unknown(self):
        with temporary_workspace() as f:
            marker=Path(f)/"request.json";write_json(marker,{"state":"submitting"})
            class Client:
                def call(self,**kwargs):raise AgentError("paused before dispatch",code="director_stopped")
            with self.assertRaises(AgentError):call_marked(Client(),marker)
            self.assertFalse(pending_marker(marker));self.assertEqual(read_json(marker)["state"],"not_submitted")
