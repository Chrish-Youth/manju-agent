"""Phase 1 fault injection. Temporary stores, local FFmpeg, no inference."""
import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from manju_agent import h3, reconciliation
from manju_agent.aliyun import AliyunClient
from manju_agent.director import Director, status
from manju_agent.director_budget import Budget
from manju_agent.offline_guard import forbid_inference
from manju_agent.util import AgentError, UnknownSubmission, read_json, write_json
from manju_agent.workbench import Workbench
from test_director import Harness, PASS, fake_visual
from test_p0_repairs import finding, set_up_shot
from test_pipeline import temporary_workspace


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.blocked=self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse,self.blocked)
        self.h=Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(self.h.close)
        set_up_shot(self.h.plan)

    def jobs(self,kind):
        store=self.h.p.store
        return [store.get(row[0]) for row in store.db.execute("SELECT job_id FROM jobs WHERE kind=?",(kind,))]

    def assert_blocked(self,code,*,no_adoption=False):
        h=self.h
        saved=read_json(h.d.directory/"state.json")
        self.assertEqual(saved,status(h.p.store,h.plan.project_id))
        self.assertEqual(saved["result_state"],"blocked")
        self.assertEqual(saved["last_problem"]["code"],code)
        self.assertNotIn("delivery",saved)
        self.assertFalse(self.jobs("export"))
        self.assertFalse((h.d.directory/"delivery.json").exists())
        if no_adoption:
            self.assertFalse(saved.get("shot_warnings"))
            self.assertFalse(h.p.store.db.execute(
                "SELECT 1 FROM assessments WHERE json_extract(report,'$.status')='accepted_defective'").fetchone())
        return saved["last_problem"]

    def lose_review(self,stage,*,candidate=False):
        h=self.h
        contexts=[]
        def review(context,*args):
            if context["stage"]==stage and context["requirements"]["shot_id"]=="s1":
                contexts.append(context)
                if candidate and len(contexts)==1:
                    return fake_visual(context,finding("extra_subject"))
                raise UnknownSubmission("synthetic lost response")
            return h.review(context,*args)
        h.d.review_provider=review
        return contexts

    def recover_projected_review(self,stage):
        h=self.h
        contexts=self.lose_review(stage)
        dynamic=stage=="video"
        with self.assertRaises(UnknownSubmission):
            h.dynamic() if dynamic else h.run()
        problem=self.assert_blocked("submission_unknown",no_adoption=True)
        job,=[j for j in self.jobs("director_review") if j["state"]=="unknown"]
        self.assertEqual(job["job_id"],problem["evidence"]["job_id"])
        folder=h.root/"projects"/h.plan.project_id/"assets"/job["job_id"]/"attempt-1"
        self.assertEqual(len(contexts),1)
        self.assertNotEqual(contexts[0]["requirements"],job["payload"]["context"]["requirements"])
        raw={"text":json.dumps(fake_visual(contexts[0],PASS)),"request_id":"synthetic",
             "finish_reason":"stop","request":read_json(folder/"request.json"),
             "attempt":1,"job_id":job["job_id"]}
        generation_count=len(h.generations)
        posts=len(h.posts) if dynamic else 0
        def resume():
            h.d=Director(h.p,decide_provider=h.decide,review_provider=h.d.review_provider)
            return asyncio.run(h.d.run(h.plan,no_voice=True,static_only=not dynamic,retry_failed=True))
        for wrong in ({"attempt":2},{"job_id":"other"},{"request":{}}):
            write_json(folder/"raw-response.json",{**raw,**wrong})
            self.assertFalse(reconciliation.local_receipt(h.root,h.p.store,job))
        with self.assertRaises(UnknownSubmission):
            resume()
        self.assertEqual(h.p.store.get(job["job_id"])["attempts"],1)
        self.assertEqual(len(contexts),1)
        write_json(folder/"raw-response.json",raw)
        self.assertTrue(reconciliation.local_receipt(h.root,h.p.store,job))
        manifest=read_json(folder/"frames.json")
        write_json(folder/"frames.json",{**manifest,"coverage":{}})
        self.assertFalse(reconciliation.local_receipt(h.root,h.p.store,job))
        write_json(folder/"frames.json",manifest)
        result=resume()
        self.assertEqual(result["result_state"],"delivered")
        self.assertEqual(len(contexts),1)
        self.assertEqual(len(h.generations),generation_count)
        if dynamic:
            self.assertEqual(len(h.posts),posts)
        recovered=h.p.store.get(job["job_id"])
        self.assertEqual((recovered["attempts"],recovered["state"]),(1,"succeeded"))

    def test_image_review_reuses_only_bound_reply(self):
        self.recover_projected_review("image")

    def test_video_review_reuses_only_bound_reply(self):
        self.recover_projected_review("video")

    def test_pending_supplement_does_not_reserve_or_dispatch_again(self):
        h=self.h
        h.run(keyframes_only=True)
        source=h.d.report["stage_results"]["s1"]["image"]["job_id"]
        contexts=self.lose_review("image")
        def supplement():
            return asyncio.run(h.d.review(h.p,h.plan,h.plan.shots[0],source,"image",supplement=1))
        with self.assertRaises(UnknownSubmission):
            supplement()
        before=h.d.budget.rows()
        h.p.dispatch_block=None
        with self.assertRaises(UnknownSubmission):
            supplement()
        self.assertEqual(h.d.budget.rows(),before)
        self.assertEqual([ctx["supplement"] for ctx in contexts],[1])

    def test_cached_defective_image_cannot_hide_an_unsettled_review(self):
        h=self.h
        def reject(ctx,*args):
            if ctx["stage"]=="image" and ctx["requirements"]["shot_id"]=="s1":
                return fake_visual(ctx,finding("extra_subject"))
            return h.review(ctx,*args)
        h.d.review_provider=reject
        h.run(keyframes_only=True)
        selected=h.d.report["stage_results"]["s1"]["image"]
        store=h.p.store
        assessment=store.assessment(selected["assessment"])
        self.assertEqual(assessment["status"],"accepted_defective")
        payload=store.get(assessment["evidence"]["review_job"])["payload"]
        payload["policy"]["version"]="earlier-contract"
        pending=store.ensure(h.plan.project_id,"prior","director_review","s1_image",payload,[selected["job_id"]])
        store.begin(pending)
        store.update(pending,"unknown")
        with self.assertRaises(UnknownSubmission):
            h.run(retry_failed=True)
        problem=self.assert_blocked("submission_unknown")
        self.assertEqual(problem["evidence"]["job_id"],pending)
        self.assertFalse(self.jobs("clip"))

    def test_unclassified_repair_error_stops_delivery(self):
        h=self.h
        self.lose_review("image",candidate=True)
        error=AgentError("unclassified repair failure")
        with patch.object(h.d,"repaired_image",side_effect=error),self.assertRaises(AgentError):
            h.run()
        self.assert_blocked(error.problem["code"],no_adoption=True)

    def test_paired_redraw_review_loss_stops_before_editing(self):
        h=self.h
        seen=[]
        def review(ctx,*args):
            if ctx["requirements"].get("shot_id")=="s1":
                if ctx["stage"]=="image":
                    seen.append("image")
                    if len(seen)>1:
                        raise UnknownSubmission("paired redraw")
                    return fake_visual(ctx,{**finding("wrong_state"),"decision":"uncertain"})
                if ctx["stage"]=="video":
                    return fake_visual(ctx,finding("motion_drift",at_seconds=0.,end_seconds=2.))
            return h.review(ctx,*args)
        h.d.review_provider=review
        with self.assertRaises(UnknownSubmission):
            h.dynamic()
        self.assert_blocked("submission_unknown")
        self.assertFalse(self.jobs("clip"))
        candidate,=self.jobs("image_candidate")
        self.assertEqual(h.d.report["repair_attempts"][candidate["job_id"]]["outcome"],"submission_unknown")

    def test_unknown_recheck_never_adopts_previous_candidate(self):
        contexts=self.lose_review("image",candidate=True)
        with self.assertRaises(UnknownSubmission):
            self.h.run()
        self.assert_blocked("submission_unknown",no_adoption=True)
        self.assertEqual(len(contexts),2)
        entry,=self.h.d.report["repair_attempts"].values()
        self.assertEqual(entry["outcome"],"submission_unknown")
        self.assertFalse(entry["adopted"])

    def test_outfit_unknown_is_not_a_casting_rejection(self):
        h=self.h
        def review(ctx,*args):
            if ctx["stage"]=="outfit":
                raise UnknownSubmission("lost outfit reply")
            return h.review(ctx,*args)
        h.d.review_provider=review
        with self.assertRaises(UnknownSubmission):
            h.run()
        self.assert_blocked("submission_unknown",no_adoption=True)
        self.assertFalse(h.d.report.get("casting_problems"))

    def test_review_budget_denial_keeps_job_and_budget_action(self):
        h=self.h
        reserve=Budget.reserve
        def deny(ledger,key,*args,**kw):
            if key.endswith(":review") and h.p.store.get(key.split(":")[1])["logical_id"]=="s1_image":
                raise AgentError("budget",code="director_budget_exhausted",actions=["inspect_budget"])
            return reserve(ledger,key,*args,**kw)
        with patch.object(Budget,"reserve",deny), self.assertRaises(AgentError):
            h.run()
        problem=self.assert_blocked("director_budget_exhausted",no_adoption=True)
        self.assertEqual(h.p.store.get(problem["evidence"]["job_id"])["state"],"failed")
        self.assertTrue(any(t["kind"]=="budget" for t in Workbench(h.root).snapshot()["recovery_tasks"]))

    def test_gpu_budget_denial_precedes_video_submission(self):
        h=self.h
        reserve=Budget.reserve
        def deny(ledger,key,*args,**kw):
            if key.startswith("job:") and h.p.store.get(key.split(":")[1])["kind"]=="video":
                raise AgentError("budget",code="director_budget_exhausted")
            return reserve(ledger,key,*args,**kw)
        with patch.object(Budget,"reserve",deny), self.assertRaises(AgentError):
            h.dynamic()
        self.assert_blocked("director_budget_exhausted",no_adoption=True)
        self.assertFalse(h.posts or self.jobs("clip"))
        self.assertTrue(all(j["attempts"]==0 for j in self.jobs("video")))

    def test_video_prompt_unknown_survives_retry_failed(self):
        h=self.h
        sent=[]
        def lose(**kwargs):
            sent.append(1)
            raise UnknownSubmission("writer interrupted")
        h.d.original_call=lose
        h.p.settings.aliyun.api_concurrency=1
        with self.assertRaises(UnknownSubmission):
            h.dynamic()
        self.assert_blocked("submission_unknown",no_adoption=True)
        self.assertFalse(h.posts)
        before=len(sent)
        self.assertEqual(before,1)
        with self.assertRaises(UnknownSubmission):
            asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))
        self.assertEqual(len(sent),before)

    def spoil_writer(self,bad):
        """Return an unusable reply for s1 while bad(count) is true. Count calls per shot."""
        h=self.h
        calls={"s1":0,"s2":0}
        original=h.d.original_call
        def write(**kwargs):
            reply=original(**kwargs)
            context=json.loads(kwargs["messages"][1]["content"][0]["text"])
            sid="s1" if "小雨" in context["action"] and "钥匙" in context["action"] else "s2"
            calls[sid]+=1
            if sid=="s1" and bad(calls[sid]):
                reply["output"]["choices"][0]["message"]["content"]="sorry, not JSON"
            return reply
        h.d.original_call=write
        return calls

    def resume_dynamic(self,**kwargs):
        h=self.h
        original=h.d.original_call
        h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
        h.d.original_call=original
        return asyncio.run(h.d.run(h.plan,no_voice=True,**kwargs))

    def test_rejected_instruction_requires_explicit_retry_even_if_next_reply_would_pass(self):
        calls=self.spoil_writer(lambda n:n==1)
        with self.assertRaises(AgentError):
            self.h.dynamic()
        problem=self.assert_blocked("video_prompt_incomplete",no_adoption=True)
        self.assertIn("retry_failed",problem["actions"])
        self.assertNotIn("两次",problem["message"])
        self.assertEqual(calls,{"s1":1,"s2":1})
        self.assertEqual(len(self.h.posts),1)
        self.assertEqual(self.resume_dynamic(retry_failed=True)["result_state"],"delivered")
        self.assertEqual(calls,{"s1":2,"s2":1})
        self.assertEqual(len(self.h.posts),2)
        self.assertEqual(self.h.d.report["fallback_shots"],[])

    def test_rejected_shot_waits_while_the_others_finish(self):
        h=self.h
        broken=[True]
        calls=self.spoil_writer(lambda n:broken[0])
        with self.assertRaises(AgentError):
            h.dynamic()
        problem=self.assert_blocked("video_prompt_incomplete",no_adoption=True)
        self.assertEqual(problem["objects"],["s1"])
        self.assertIn("第 1 镜",problem["message"])
        self.assertEqual(calls,{"s1":1,"s2":1})
        self.assertEqual([j["logical_id"] for j in self.jobs("video") if j["state"]=="succeeded"],["s2"])
        self.assertEqual(len(h.posts),1)
        # A plain restart neither pays again nor hides the shot behind a still.
        with self.assertRaises(AgentError):
            self.resume_dynamic()
        self.assert_blocked("video_prompt_incomplete",no_adoption=True)
        self.assertEqual(calls,{"s1":1,"s2":1})
        self.assertEqual(len(h.posts),1)
        # Even a failed explicit retry must not trigger a second automatic request.
        with self.assertRaises(AgentError):
            self.resume_dynamic(retry_failed=True)
        self.assert_blocked("video_prompt_incomplete",no_adoption=True)
        self.assertEqual(calls,{"s1":2,"s2":1})
        self.assertEqual(len(h.posts),1)
        broken[0]=False
        self.assertEqual(self.resume_dynamic(retry_failed=True)["result_state"],"delivered")
        self.assertEqual(calls,{"s1":3,"s2":1})
        self.assertEqual(len(h.posts),2)

    def test_service_error_while_writing_still_stops_every_video(self):
        h=self.h
        sent=[]
        def refuse(**kwargs):
            sent.append(1)
            raise AgentError("service rejected the credentials")
        h.d.original_call=refuse
        h.p.settings.aliyun.api_concurrency=1
        with self.assertRaises(AgentError):
            h.dynamic()
        self.assert_blocked("agent_error",no_adoption=True)
        self.assertFalse(h.posts)
        self.assertLessEqual(len(sent),2)

    def test_writer_reply_cannot_clear_missing_translation(self):
        h=self.h
        sent=[]
        original=h.d.original_call
        def translate(**kwargs):
            system=kwargs["messages"][0]["content"][0]["text"]
            if system.startswith("Translate only"):
                sent.append("translation")
                raise UnknownSubmission("lost translation")
            sent.append("writer")
            reply=original(**kwargs)
            message=reply["output"]["choices"][0]["message"]
            body=json.loads(message["content"])
            body["integrated_multimodal_description"]+=" 红色"
            message["content"]=json.dumps(body)
            return reply
        h.d.original_call=translate
        h.p.settings.aliyun.api_concurrency=1
        with self.assertRaises(UnknownSubmission):
            h.dynamic()
        job,=[j for j in self.jobs("video_prompt") if j["state"]=="unknown"]
        folder=h.root/"projects"/h.plan.project_id/"assets"/job["job_id"]/"attempt-1"
        self.assertTrue((folder/"provider-result.json").is_file())
        self.assertEqual(read_json(folder/"translations.json")["state"],"pending")
        self.assertFalse(reconciliation.local_receipt(h.root,h.p.store,job))
        with self.assertRaises(UnknownSubmission):
            asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))
        self.assertEqual(sent,["writer","translation"])
        self.assertFalse(h.posts)
        self.assert_blocked("submission_unknown",no_adoption=True)

    def test_review_adapter_timeout_blocks_without_injected_verdict(self):
        h=self.h
        h.d.review_provider=None
        h.p.aliyun.settings.base_url="https://fixture.invalid/api/v1"
        h.d.original_call=AliyunClient.call.__get__(h.p.aliyun)
        with patch.object(h.p.aliyun,"ready"),patch.object(h.p.aliyun,"_call",side_effect=TimeoutError("lost")) as sdk:
            for retry in (False,True):
                with self.assertRaises(UnknownSubmission):
                    h.run(retry_failed=retry)
                self.assert_blocked("submission_unknown",no_adoption=True)
        self.assertEqual(sdk.call_count,1)
        job,=self.jobs("director_review")
        self.assertEqual((job["state"],job["attempts"]),("unknown",1))

    def test_disconnected_video_review_is_not_a_static_clip(self):
        h=self.h
        def review(ctx,*args):
            if ctx["stage"]=="video":
                raise httpx.ReadTimeout("transport after send")
            return h.review(ctx,*args)
        h.d.review_provider=review
        with self.assertRaises(UnknownSubmission):
            h.dynamic()
        self.assert_blocked("submission_unknown",no_adoption=True)
        self.assertFalse(self.jobs("clip"))
        self.assertTrue(any(j["state"]=="unknown" for j in self.jobs("director_review")))

    def test_unreadable_comfy_post_cannot_trigger_second_post(self):
        h=self.h
        posts=[]
        def invalid(request,normal):
            if request.url.path=="/prompt":
                posts.append(1)
                return httpx.Response(200,content=b"broken")
            return normal(request)
        with self.assertRaises(UnknownSubmission):
            h.dynamic(transport_hook=invalid)
        with self.assertRaises(UnknownSubmission):
            asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))
        self.assert_blocked("submission_unknown",no_adoption=True)
        self.assertEqual(posts,[1])

    def test_service_execution_failure_blocks_video(self):
        def failed(request,normal):
            response=normal(request)
            if request.url.path.startswith("/history/"):
                records=response.json()
                for item in records.values():
                    item["status"]={"completed":True,"status_str":"error"}
                return httpx.Response(200,json=records)
            return response
        with self.assertRaises(AgentError):
            self.h.dynamic(transport_hook=failed)
        self.assert_blocked("external_execution_failed",no_adoption=True)
        self.assertFalse(self.jobs("clip"))

    def test_missing_history_preserves_prompt_id_through_lookup_and_restart(self):
        h=self.h
        def missing(request,normal):
            if request.url.path.startswith("/history"):
                return httpx.Response(200,json={})
            return normal(request)
        with self.assertRaises(UnknownSubmission):
            h.dynamic(transport_hook=missing)
        job,=[j for j in self.jobs("video") if j["state"]=="unknown"]
        self.assertEqual(job["prompt_id"],"fake1")
        self.assertIsNone(h.p.comfy.reconcile(job["job_id"],verify=True))
        with self.assertRaises(UnknownSubmission):
            asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))
        self.assert_blocked("submission_unknown",no_adoption=True)
        saved=h.p.store.get(job["job_id"])
        self.assertEqual((len(h.posts),saved["attempts"],saved["prompt_id"]),(1,1,"fake1"))

    def test_system_clip_failure_does_not_retry_as_still(self):
        h=self.h
        with patch.object(h.p.media,"make_clip",side_effect=OSError("disk full")),self.assertRaises(OSError):
            h.dynamic()
        self.assert_blocked("unexpected_failure",no_adoption=True)
        self.assertTrue(all(j["payload"]["is_video"] for j in self.jobs("clip")))

    def test_known_short_source_can_use_only_its_own_keyframe(self):
        h=self.h
        make=h.p.media.make_clip
        def broken(source,target,duration,is_video,*args,**kw):
            if is_video and h.p.store.get(source.parent.parent.name)["logical_id"]=="s1":
                raise AgentError("short source",code="video_too_short")
            return make(source,target,duration,is_video,*args,**kw)
        with patch.object(h.p.media,"make_clip",broken):
            result=h.dynamic()
        self.assertEqual(result["result_state"],"delivered_with_defects")
        self.assertEqual(h.d.report["fallback_shots"],["s1"])
        self.assertEqual(h.d.report["dynamic_shots"],1)
        self.assertIn("short source",h.d.report["shot_warnings"]["s1"]["clip"]["summary"])
        self.assertEqual(h.d.report["delivery_audit"]["status"],"technical_passed")

    def test_h3_translation_does_not_swallow_budget_or_unknown(self):
        h=self.h
        for error in (UnknownSubmission("translation"),AgentError("limited",code="director_budget_exhausted")):
            path=h.root/error.problem["code"]
            path.mkdir()
            with patch.object(h.p.aliyun,"call",side_effect=error),self.assertRaises(AgentError) as raised:
                h3._english_fields(h.p.aliyun,"fake",{"summary":"红色"},path)
            self.assertIs(raised.exception,error)

    def test_bound_client_lost_response_not_retried_inside_sdk_wrapper(self):
        h=self.h
        for kind in ("director_review","video_prompt","image_review","video_review","prompt_semantic_review"):
            jid=h.p.store.ensure("fixture","revision",kind,"s1",{})
            with patch.object(AliyunClient,"_call_once",side_effect=UnknownSubmission("lost")) as call, \
                    patch("manju_agent.aliyun.time.sleep"),self.assertRaises(UnknownSubmission):
                asyncio.run(h.p.execute(jid,lambda folder: h.p.aliyun.__class__.call(
                    h.p.aliyun,model="fake",messages=[]),h.p.api_slots,external="vision"))
            self.assertEqual(call.call_count,1)
            self.assertEqual(h.p.store.get(jid)["state"],"unknown")
