"""V3 behavior fixtures: isolated CPU files, injected SDK and Mock Comfy only."""
import asyncio
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
import websocket
from PIL import Image
from manju_agent.util import AgentError,UnknownSubmission,digest,file_hash,write_json,read_json
from manju_agent.store import Store
from manju_agent import director_memory as memory
from manju_agent.director import Director,VisualVerdict
from manju_agent.director_budget import Budget
from manju_agent.comfy import ComfyClient
from manju_agent.models import Settings,Shot,Plan
from manju_agent.media import artifact
from manju_agent.acceptance import record,adopt_token,current
from manju_agent.role_contracts import context,request_evidence
from manju_agent.text_contracts import TextRequirement,assess,composite_result,validate_evidence
from manju_agent.calibration import evaluate
from test_pipeline import temporary_workspace
import test_director as fixture

REPORTS=Path(__file__).resolve().parents[1]/"data/v3-judgment-verification/e2e"


class MemoryTests(unittest.TestCase):
    def test_summary_total_size_is_bounded_but_complete_failure_set_remains_enforced(self):
        from manju_agent.util import canonical
        with temporary_workspace() as f:
            store=Store(Path(f)/"db")
            try:
                for n in range(50):memory.claim(store,"p","s","image",["distortion"],{"prompt":"material "+str(n)},"d"+str(n),"rationale")
                store.db.execute("UPDATE repair_strategies SET state='ineffective'");store.db.commit()
                summary=memory.summary(store,"p","s",max_chars=2500)
                self.assertLessEqual(len(canonical(summary)),2500);self.assertEqual(summary["strategy_ledger"]["ineffective_count"],50)
                self.assertEqual(len(store.attempt_history("p")["strategies"]),50)
                with self.assertRaises(AgentError):memory.claim(store,"p","s","image",["distortion"],{"prompt":"material 0","seed":999,"shot_id":"renamed"},"new","rename")
            finally:store.close()

    def test_concurrent_connections_cannot_claim_one_strategy_twice(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        with temporary_workspace() as f:
            a=Store(Path(f)/"db");b=Store(Path(f)/"db");barrier=threading.Barrier(2)
            def attempt(store,owner):
                barrier.wait()
                try:return memory.claim(store,"p","s","image",["distortion"],{"prompt":"same"},owner,"fix")
                except AgentError as exc:return exc.problem["code"]
            try:
                with ThreadPoolExecutor(2) as pool:
                    futures=[pool.submit(attempt,a,"a"),pool.submit(attempt,b,"b")];values=[v.result() for v in futures]
                self.assertEqual(values.count("strategy_pending"),1)
                self.assertEqual(a.db.execute("SELECT COUNT(*) FROM repair_strategies").fetchone()[0],1)
            finally:a.close();b.close()
    def test_request_and_strategy_fingerprints_differ_on_seed_but_material_references_count(self):
        a={"prompt":"same  person","seed":1,"references":[{"sha256":"a","version":1},{"sha256":"b","version":1}],"workflow_hash":"wf"}
        b={**a,"prompt":" same person ","seed":9,"version":"v77","task_name":"new"}
        self.assertNotEqual(digest(a),digest(b));self.assertEqual(memory.strategy_fingerprint("image",["missing_subject"],a),memory.strategy_fingerprint("image",["missing_subject"],b))
        for changed in ({**a,"references":list(reversed(a["references"]))},{**a,"prompt":"show required person next to the key"},{**a,"workflow_hash":"different"}):
            self.assertNotEqual(memory.strategy_fingerprint("image",["missing_subject"],a),memory.strategy_fingerprint("image",["missing_subject"],changed))

    def test_failed_strategy_restart_and_split_do_not_refresh_random_retry_limit(self):
        with temporary_workspace() as f:
            path=Path(f)/"state.db";store=Store(path)
            payload={"prompt":"same person","seed":1}
            fp=memory.claim(store,"p","s1","image",["missing_subject"],payload,"d1","show person")
            store.db.execute("UPDATE repair_strategies SET state='ineffective'");store.db.commit();store.close();store=Store(path)
            try:
                with self.assertRaises(AgentError):memory.claim(store,"p","s1_p1","image",["missing_subject"],{**payload,"seed":2},"d2","seed changed")
                self.assertEqual(memory.claim(store,"p","s1_p1","image",["missing_subject"],{**payload,"seed":2},"d2","one authorized random trial",random_retry={"reason":"stochastic crop may show subject","max_retries":1}),fp)
                store.db.execute("UPDATE repair_strategies SET state='ineffective'");store.db.commit()
                with self.assertRaises(AgentError):memory.claim(store,"p","s1_p2","image",["missing_subject"],{**payload,"seed":3},"d3","retry",random_retry={"reason":"stochastic crop","max_retries":1})
                changed=memory.claim(store,"p","s1","image",["missing_subject"],{**payload,"prompt":"wider framing with required person visible"},"d4","material framing fix")
                self.assertNotEqual(changed,fp)
            finally:store.close()

    def test_pending_strategy_not_duplicate_dispatched_under_new_owner(self):
        with temporary_workspace() as f:
            store=Store(Path(f)/"db");payload={"prompt":"p"}
            try:
                memory.claim(store,"p","s","image",["missing_subject"],payload,"d","restore")
                memory.claim(store,"p","s","image",["missing_subject"],payload,"d","recover same owner")
                with self.assertRaises(AgentError) as caught:memory.claim(store,"p","s","image",["missing_subject"],payload,"other","duplicate")
                self.assertEqual(caught.exception.problem["category"],"submission_unknown")
            finally:store.close()

    def test_full_history_and_truncated_summary_preserve_counts_and_unknown_legacy(self):
        with temporary_workspace() as f:
            store=Store(Path(f)/"db")
            try:
                for n in range(15):
                    jid=store.ensure("p","rev","image_candidate","s1_p1",{"prompt":"changed "+str(n),"seed":n})
                    store.begin(jid);store.update(jid,"failed",error="injected failure")
                history=store.attempt_history("p","s1_p2");summary=memory.summary(store,"p","s1",limit=2,max_chars=2000)
                self.assertEqual(len(history["attempts"]),15);self.assertEqual(summary["actual_task_attempts"],15)
                self.assertGreater(summary["omitted_records"],0);self.assertTrue(all(r["snapshot_hash"] is None for r in history["attempts"]))
                self.assertEqual(store.attempt_history("p","s1"),history)
            finally:store.close()


class EndToEndTests(unittest.TestCase):
    def test_failed_repair_history_reaches_next_model_and_new_strategy_is_locally_adopted_after_restart(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));original=h.review;observations=[];pause=[True]
            def review(ctx,frames,refs):
                count=sum(s=="s1" for s,p in h.generations)
                if ctx["stage"]=="image" and ctx["requirements"]["shot_id"]=="s1" and count<3:
                    value=fixture.fake_visual(ctx,{**fixture.PASS,"decision":"rework","summary":"known injected missing-person fixture","issues":[{"code":"missing_subject","expected":"required woman and key visible","evidence":"person missing"},{"code":"prompt_conflict","expected":"wide clear composition","evidence":"narrow prompt crops required subject"}]})
                    if count==2 and pause[0]:
                        pause[0]=False;write_json(h.root/"pause-proof.json",value)
                        (h.root/"projects"/h.plan.project_id/"cancel.request").write_text("pause",encoding="utf8")
                    return value
                return original(ctx,frames,refs)
            def decide(obs):
                observations.append(obs);value=fixture.propose(obs)
                if obs["stage"]=="image" and obs["target_id"]=="s1" and obs.get("verdict",{}).get("decision")=="rework":
                    if not obs["attempt_history"]["ineffective_strategy_fingerprints"]:value["recipe"]="restore_subject"
                    else:
                        value["recipe"]="align_facts";value["replacement_prompt"]=h.plan.shots[0].positive_prompt+" Wide framing: the required woman and her key remain fully visible with the original face and dry outfit."
                return value
            h.d.review_provider=review;h.d.decide_provider=decide
            try:
                with self.assertRaises(AgentError):h.run(keyframes_only=True)
                self.assertEqual(h.d.report["result_state"],"paused")
                # Only the isolated user-pause fixture is resumed by this test.
                (h.root/"projects"/h.plan.project_id/"cancel.request").unlink()
                h.d=Director(h.p,decide_provider=decide,review_provider=review)
                result=h.run(keyframes_only=True,retry_failed=True)
                self.assertTrue(result["keyframes_only"])
                final_obs=next(o for o in observations if o["stage"]=="image" and o["target_id"]=="s1" and o["attempt_history"]["ineffective_strategy_fingerprints"])
                self.assertTrue(any(r["decision"]=="rework" for r in final_obs["attempt_history"]["recent"]))
                self.assertEqual(sum(s=="s1" for s,p in h.generations),3);self.assertEqual(sum(s=="s2" for s,p in h.generations),1)
                assessment=h.p.store.assessment(h.d.report["stage_results"]["s1"]["image"]["assessment"])
                self.assertTrue(current(h.p.store,assessment));self.assertEqual(assessment["status"],"accepted_agent")
                before=(len(h.generations),len(h.reviews),len(observations));h.run(keyframes_only=True,retry_failed=True)
                self.assertEqual((len(h.generations),len(h.reviews),len(observations)),before)
                history=h.p.store.attempt_history(h.plan.project_id,"s1")
                write_json(REPORTS/"repair-history.json",{"mode":"mock","new_real_calls":0,"generations":len(h.generations),"s1_generations":3,"s2_generations":1,"selected_sha256":assessment["binding"]["output_sha256"],"status":assessment["status"],"history":history,"next_observation":final_obs})
            finally:h.close()

    def test_conflict_bounded_and_kept_blocked_on_cold_restart_and_protocol_rename(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));original=h.review;calls=[]
            def review(ctx,frames,refs):
                if ctx["stage"]=="clip" and ctx["requirements"]["shot_id"]=="s1":
                    calls.append(ctx);return fixture.fake_visual(ctx,{**fixture.PASS,"decision":"rework","identity_passed":False,"summary":"unresolved fixture disagreement","issues":[{"code":"identity_mismatch","expected":"original guide","evidence":"injected negative"}]})
                return original(ctx,frames,refs)
            h.d.review_provider=review
            try:
                self.assertEqual(h.run()['result_state'],'needs_review')
                self.assertEqual(len(calls),2);self.assertEqual(h.d.report["judgment_state"],"review_conflict")
                h.d=Director(h.p,decide_provider=h.decide,review_provider=review)
                with patch("manju_agent.director_review.PROTOCOL","renamed-does-not-reset"):
                    self.assertEqual(h.run(retry_failed=True)['result_state'],'needs_review')
                self.assertEqual(len(calls),2);self.assertNotIn("clip",h.d.report["stage_results"]["s1"])
                reports=[json.loads(r[0]) for r in h.p.store.db.execute("SELECT report FROM assessments")]
                conflict=next(r for r in reports if r["status"]=="review_conflict")
                with self.assertRaises(AgentError):adopt_token(h.p.store,conflict["token"])
                write_json(REPORTS/"review-conflict.json",{"mode":"mock","new_real_calls":0,"review_calls":len(calls),"state":h.d.report["result_state"],"attribution":"undetermined","assessment":conflict,"evidence_audit":h.d.report["review_disagreements"][0]["details"]["evidence_audit"]})
            finally:h.close()

    def test_repeated_same_failed_strategy_blocks_without_third_generation(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));original=h.review
            def review(ctx,frames,refs):
                if ctx["stage"]=="image" and ctx["requirements"]["shot_id"]=="s1":return fixture.fake_visual(ctx,{**fixture.PASS,"decision":"rework","summary":"still missing","issues":[{"code":"missing_subject","expected":"one woman","evidence":"missing"}]})
                return original(ctx,frames,refs)
            h.d.review_provider=review
            try:
                with self.assertRaises(AgentError):h.run(keyframes_only=True)
                self.assertEqual(sum(s=="s1" for s,p in h.generations),2)
                problems=h.d.report["remaining_problems"]
                self.assertIn("strategy_ineffective",[p["code"] for p in problems])
            finally:h.close()


class ContractAndTextTests(unittest.TestCase):
    def test_legacy_shot_and_plan_dump_preserve_old_cache_fields(self):
        plan=fixture.facts_plan();raw=plan.model_dump()
        self.assertNotIn("text_requirements",raw["shots"][0]);self.assertEqual(Plan.model_validate(raw).model_dump(),raw)
        from manju_agent.aliyun import generation_schema
        self.assertNotIn("text_requirements",generation_schema()["properties"]["shots"]["items"]["properties"])

    def test_missing_role_context_rejected_before_sdk_dispatch(self):
        from manju_agent.aliyun import AliyunClient
        calls=[];client=AliyunClient(Settings().aliyun,call=lambda **kw:calls.append(kw))
        with temporary_workspace() as f:
            with self.assertRaises(AgentError) as caught:client.structured_stage(Path(f),"decision","system",json.dumps({"stage":"image"}),{})
            self.assertEqual(caught.exception.problem["code"],"role_context_missing");self.assertEqual(calls,[])
            self.assertFalse((Path(f)/"decision-request.json").exists())

    def test_role_subject_mix_and_untrusted_tool_overrides_rejected(self):
        with self.assertRaises(AgentError):context("director-review",{"stage":"image","requirements":{"characters":[{"character_id":"a"}]},"visual_contract":{"subjects":[{"character_id":"b"}]},"frame_catalog":[],"original_basis_only":True})
        from manju_agent.planning import validate_writer_output
        with self.assertRaises(AgentError):validate_writer_output({"budget":999,"reference_lock":{"path":"secret"}}, {"type":"object","properties":{"story":{"type":"string"}}})

    def test_model_code_expression_is_data_and_never_executed(self):
        from manju_agent.aliyun import AliyunClient
        client=AliyunClient(Settings().aliyun,call=lambda **kw:{"status_code":200,"output":{"choices":[{"message":{"content":"__import__('os').remove('do-not-execute')"}}]}})
        client.settings.base_url="https://dashscope.aliyuncs.com/api/v1";client.settings.llm_model="mock-writer"
        with temporary_workspace() as f:
            with self.assertRaises(AgentError):client.structured_stage(Path(f),"safe-fixture","system","story",{})
            self.assertTrue((Path(f)/"safe-fixture-response.json").exists())

    def test_request_manifest_binds_actual_jpeg_order_without_fake_supplier_receipt(self):
        from manju_agent.quality import image_data
        with temporary_workspace() as f:
            root=Path(f);a=root/"a.png";b=root/"b.png";Image.new("RGB",(16,16),"red").save(a);Image.new("RGB",(16,16),"blue").save(b)
            content=[{"image":image_data(a)},{"image":image_data(b)}]
            meta=request_evidence(root,"fixture",{"safe":"data"},"system",{},"mock",content=content,source_paths=[a,b])
            self.assertNotEqual(meta["request_summary"]["image_inputs"][0]["sha256"],file_hash(a))
            self.assertEqual([i["content_index"] for i in meta["request_summary"]["image_inputs"]],[0,1])
            self.assertEqual(meta["evidence_kind"],"local_request_manifest_not_supplier_receipt")

    def test_text_provenance_exact_ocr_and_free_word_rules(self):
        with temporary_workspace() as f:
            path=Path(f)/"image.png";Image.new("RGB",(100,100),"black").save(path)
            exact={"text_id":"title","kind":"exact","target":"Storyboard","provenance":{"source":"user_input","source_sha256":digest("Storyboard")},"region":[0,0,1,1],"geometry":"program_overlay"}
            self.assertEqual(assess(exact,path)["status"],"undetermined")
            self.assertEqual(assess(exact,path,ocr=lambda p,r:{"text":"Stayward","confidence":.99})["status"],"fail")
            self.assertEqual(assess(exact,path,ocr=lambda p,r:{"text":"Storyboard","confidence":.99})["status"],"pass")
            self.assertEqual(assess(exact,path,ocr=lambda p,r:{"text":"wrong","confidence":.5})["status"],"undetermined")
            free={"text_id":"ui","kind":"story_free","region":[0,0,1,1],"geometry":"program_overlay"}
            self.assertEqual(assess(free,path,ocr=lambda p,r:{"text":"Stayward","confidence":1})["status"],"undetermined")
            metadata={**free,"kind":"forbidden_metadata","target":"description"}
            self.assertEqual(assess(metadata,path,ocr=lambda p,r:{"text":"description","confidence":1})["status"],"fail")
            with self.assertRaises(ValueError):TextRequirement.model_validate({**exact,"provenance":{}})

    def test_program_text_composition_real_pixels_source_hash_and_complex_region_block(self):
        with temporary_workspace() as f:
            root=Path(f);path=root/"original.png";Image.new("RGB",(320,180),"blue").save(path);sha=file_hash(path)
            font=Path("C:/Windows/Fonts/arial.ttf")
            if not font.is_file():self.skipTest("existing font unavailable; never download")
            requirement={"text_id":"ui","kind":"exact","target":"OK","provenance":{"source":"user_input","source_sha256":digest("OK")},"region":[.1,.1,.8,.6],"geometry":"program_overlay"}
            result=composite_result({"path":str(path),"files":[artifact(path)]},[requirement],root,str(font))
            self.assertEqual(file_hash(path),sha);self.assertNotEqual(file_hash(Path(result["path"])),sha)
            proof=read_json(root/"text-composition.json");self.assertEqual(proof["output"]["sha256"],file_hash(Path(result["path"])))
            with self.assertRaises(AgentError):composite_result({"path":str(path),"files":[artifact(path)]},[{**requirement,"geometry":"unknown"}],root,str(font))

    def test_clothing_only_cannot_prove_face_and_missing_text_cannot_pass(self):
        from manju_agent.visual_audit import SubjectEvidence
        with self.assertRaises(ValueError):SubjectEvidence(character_id="a",visibility="face_visible",identity="match",state="match",position="left",evidence="shirt",frame_indices=[0],bbox=[0,0,1,1],state_evidence="shirt matches")
        verdict=VisualVerdict.model_validate({**fixture.PASS,"subjects":[],"checks":[]})
        req={"text_id":"screen","kind":"undetermined"}
        with self.assertRaises(AgentError):validate_evidence(verdict,[req],1)

    def test_critical_manual_and_defective_adoption_and_preview_never_bypass(self):
        from manju_agent.judgment import defect_eligible
        with temporary_workspace() as f:
            store=Store(Path(f)/"db");path=Path(f)/"x.png";Image.new("RGB",(16,16)).save(path)
            jid=store.ensure("p","r","image","s",{});store.begin(jid);store.update(jid,"succeeded",result={"path":str(path),"files":[artifact(path)]})
            try:
                for code in ("identity_mismatch","missing_subject","wrong_state","wrong_scene_prop","prompt_conflict","unclear","other"):
                    verdict={**fixture.PASS,"decision":"rework","issues":[{"code":code,"noncritical":True}]}
                    self.assertFalse(defect_eligible(verdict,True))
                    check=record(store,jid,{"code":code},{},scope="image_visual",status="needs_review",actor="test",evidence={"verdict":verdict})
                    with self.assertRaises(AgentError):adopt_token(store,check["token"])
                with self.assertRaises(AgentError):record(store,jid,{}, {},scope="image_visual",status="passed",actor="test",evidence={"review_only":True})
                check=record(store,jid,{"final":"conflict"},{},scope="clip_visual",status="review_conflict",actor="test",evidence={"review_conflict":True})
                with self.assertRaises(AgentError):record(store,jid,{"different":"entrypoint"},{},scope="keyframe_editorial",status="accepted_manual",actor="user")
            finally:store.close()


class ProgressTests(unittest.TestCase):
    def run_transport(self,ws_sequence,history_error=False,stop=False,finish_after=3):
        from manju_agent.workflows import Workflow
        with temporary_workspace() as f:
            root=Path(f);store=Store(root/"db");settings=Settings().comfyui;settings.poll_seconds=.01
            wf=Workflow(Path(__file__).resolve().parents[1]/"workflows/local-image.json")
            jid=store.ensure("p","r","image","s",{});posts=[];polls=[]
            stream=io.BytesIO();Image.new("RGB",(16,16)).save(stream,"PNG")
            def transport(req):
                if req.url.path=="/queue":return httpx.Response(200,json={})
                if req.url.path=="/history":return httpx.Response(200,json={})
                if req.url.path=="/prompt":posts.append(req);return httpx.Response(200,json={"prompt_id":"pid"})
                if req.url.path=="/view":return httpx.Response(200,content=stream.getvalue())
                if req.url.path=="/history/pid":
                    polls.append(req)
                    if len(polls)<finish_after:return httpx.Response(200,json={})
                    return httpx.Response(200,json={"pid":{"status":{"completed":not history_error,"status_str":"error" if history_error else "success"},"outputs":{wf.target:{"images":[{"filename":"test.png"}]}}}})
                raise AssertionError("unexpected Mock route "+req.url.path)
            class WS:
                closed=False
                def recv(self):
                    item=ws_sequence.pop(0) if ws_sequence else TimeoutError("idle")
                    if isinstance(item,Exception):raise item
                    return item
                def close(self):self.closed=True
            socket=WS();client=ComfyClient(settings,store,httpx.MockTransport(transport));connections=[]
            client.connect_ws=lambda cid:(connections.append(cid) or socket)
            if stop:
                client.stop_check=lambda:(_ for _ in ()).throw(AgentError("pause",code="director_stopped"))
            try:
                error=None
                try:client.run(jid,wf,{"prompt":"test","seed":1,"aspect_ratio":"9:16","megapixels":.5},root/"output")
                except AgentError as exc:error=exc
                events=[json.loads(r[0]) for r in store.db.execute("SELECT detail FROM events")]
                return posts,events,connections,error
            finally:client.close();store.close()

    def test_idle_timeout_keeps_progress_then_history_success_single_submission(self):
        posts,events,connections,error=self.run_transport([websocket.WebSocketTimeoutException("idle"),json.dumps({"type":"progress","data":{"prompt_id":"pid","value":1,"max":2}})])
        self.assertIsNone(error);self.assertEqual(len(posts),1);self.assertEqual(len(connections),1)
        self.assertTrue(any(e.get("type")=="progress" for e in events));self.assertFalse(any(e.get("type")=="progress_channel_error" for e in events))

    def test_disconnect_protocol_error_do_not_resubmit_and_history_failure_is_known(self):
        for event in (ConnectionError("closed"),"invalid-json"):
            posts,events,connections,error=self.run_transport([event],history_error=True)
            self.assertEqual(len(posts),1);self.assertEqual(error.problem["code"],"external_execution_failed")
            self.assertTrue(any(e.get("type")=="progress_channel_error" for e in events))

    def test_pause_responsive_after_submission_no_fake_completion(self):
        posts,events,connections,error=self.run_transport([],stop=True)
        self.assertEqual(len(posts),1);self.assertEqual(error.problem["code"],"director_stopped")

    def test_reconnections_bounded_and_history_still_completes(self):
        ticks=iter(n*.5 for n in range(200))
        with patch("manju_agent.comfy.time.monotonic",lambda:next(ticks)):
            posts,events,connections,error=self.run_transport([ConnectionError("lost")]*20,finish_after=10)
        self.assertIsNone(error);self.assertEqual(len(posts),1);self.assertEqual(len(connections),3)


class BoundaryTests(unittest.TestCase):
    def test_lowering_severity_never_turns_wrong_identity_or_fact_into_legacy_pass(self):
        from manju_agent.quality import Verdict
        from manju_agent.video_quality import VideoVerdict
        from manju_agent.judgment import cached_visual_valid
        for code in ("identity_mismatch","missing_subject","missing_prop","wrong_outfit"):
            value={"decision":"pass","summary":"minor cannot excuse required fact","issues":[{"type":code,"severity":"minor","expected":"fixed requirement","evidence":"known fixture error"}]}
            with self.assertRaises(ValueError):Verdict.model_validate(value)
            self.assertFalse(cached_visual_valid({"status":"passed","selected_job":"x","candidates":[{"job_id":"x","verdict":value}]},Verdict))
        for code in ("identity_change","prop_change","action_incomplete","uncertain"):
            with self.assertRaises(ValueError):VideoVerdict.model_validate({"decision":"pass","summary":"cannot pass","issues":[{"type":code,"severity":"minor","expected":"fixed fact","evidence":"fixture","at_seconds":0}]})

    def test_old_pass_token_cannot_borrow_cached_minor_identity_failure(self):
        with temporary_workspace() as f:
            store=Store(Path(f)/"db");path=Path(f)/"image.png";Image.new("RGB",(20,20)).save(path)
            jid=store.ensure("p","r","image","s",{});store.begin(jid);store.update(jid,"succeeded",result={"path":str(path),"files":[artifact(path)]})
            try:
                check=record(store,jid,{}, {},scope="keyframe_visual",status="passed",actor="fixture",evidence={"run_id":"old"})
                legacy={"run_id":"old","status":"passed","selected_job":jid,"candidates":[{"job_id":jid,"verdict":{"decision":"pass","summary":"known historic invalid pass","issues":[{"type":"identity_mismatch","severity":"minor","expected":"original face","evidence":"changed"}]}}]}
                store.put_quality("p","r","s",legacy)
                self.assertFalse(current(store,check))
            finally:store.close()

    def test_failed_identity_with_valid_local_execution_cannot_take_defective_delivery(self):
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));h.d.production_settings.autonomy.allow_defective_delivery=True;h.d.production_settings.autonomy.max_episode_repairs=0
            original=h.review
            def review(ctx,frames,refs):
                if ctx["stage"]=="video" and ctx["requirements"]["shot_id"]=="s2":return fixture.fake_visual(ctx,{**fixture.PASS,"decision":"rework","identity_passed":False,"summary":"known negative identity fixture","issues":[{"code":"motion_drift","expected":"locked face","evidence":"changed face","noncritical":True}]})
                return original(ctx,frames,refs)
            h.d.review_provider=review
            try:
                self.assertEqual(h.dynamic()['result_state'],'needs_review')
                reports=[json.loads(r[0]) for r in h.p.store.db.execute("SELECT report FROM assessments")]
                self.assertFalse(any(r["status"]=="accepted_defective" for r in reports))
                self.assertEqual(sum(s=="s2" for s,p in h.generations),1)
            finally:h.close()

    def test_arbitrary_provenance_digest_is_not_an_exact_text_source(self):
        with self.assertRaises(ValueError):TextRequirement.model_validate({"text_id":"x","kind":"exact","target":"OK","provenance":{"source":"user_input","source_sha256":"0"*64}})

    def test_url_text_or_corrupt_image_cannot_become_succeeded_media(self):
        from manju_agent.engine import Production
        for content in (b"https://provider.example/image.png",b"corrupt PNG bytes"):
            with temporary_workspace() as f:
                root=Path(f);p=Production(root,Settings(),simulated=True)
                jid=p.store.ensure("p","r","image","s",{})
                def provider(directory):
                    path=directory/"image.png";path.write_bytes(content)
                    return {"path":str(path),"files":[artifact(path)]}
                try:
                    with self.assertRaises(AgentError):asyncio.run(p.execute(jid,provider,p.gpu_slot))
                    self.assertEqual(p.store.get(jid)["state"],"failed");self.assertFalse(p.store.reusable(jid))
                finally:p.close()

    def test_random_retry_requires_frozen_program_configuration_not_model_reason(self):
        settings=Settings().autonomy
        self.assertNotIn("max_strategy_random_retries",settings.model_dump())
        with self.assertRaises(ValueError):type(settings).model_validate({"max_strategy_random_retries":1})

    def test_illegal_action_gets_no_protocol_correction_call(self):
        from test_director_actions import OBS,GOOD,ActionProtocolTests
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));calls=[]
            def provider(obs):calls.append(obs);return {**GOOD,"action":"use_source_video","recipe":"original_video"}
            d=ActionProtocolTests().setup_director(h,provider)
            try:
                with self.assertRaises(AgentError):asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))
                self.assertEqual(len(calls),1);self.assertFalse(list(d.directory.glob("decisions/*/decision-correction-request.json")))
            finally:h.close()

    def test_invalid_structure_feedback_field_paths_and_one_correction_survive_restart(self):
        from test_director_actions import OBS,GOOD,ActionProtocolTests
        with temporary_workspace() as f:
            h=fixture.Harness(Path(f));calls=[]
            def provider(obs):calls.append(obs);return {**GOOD,"recipe":"not_registered"} if len(calls)==1 else GOOD
            d=ActionProtocolTests().setup_director(h,provider)
            try:
                asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))
                errors=calls[-1]["protocol_feedback"]["evidence"]["validation_errors"]
                self.assertTrue(any(e["field_path"]=="recipe" and e["allowed_values"] for e in errors))
                asyncio.run(d.decision(copy.deepcopy(OBS),["repair_image","stop"]))
                self.assertEqual(len(calls),2)
            finally:h.close()


class CalibrationTests(unittest.TestCase):
    def fixture(self):
        frozen={"model":"mock","prompt_hash":"fixed","sampling":{},"thresholds":{}}
        rows=[("bad","wrong_person","reject","accept"),("good","normal","accept","reject"),("hidden","occluded","undetermined","undetermined")]
        samples=[{"sample_id":sid,"category":cid,"label":label,"recorded_decision":decision,"split":"validation","label_source":{"kind":"known_construction","evidence":"injected"},"config_hash":digest(frozen)} for sid,cid,label,decision in rows]
        return {"mode":"mock","frozen":frozen,"samples":samples}

    def test_metrics_have_correct_denominators_unknowns_and_never_certify_mock(self):
        manifest=self.fixture();manifest["samples"].append({"sample_id":"historic","category":"image_static_pair","label":None,"split":"exploration","config_hash":digest(manifest["frozen"])})
        report=evaluate(manifest)
        self.assertEqual(report["categories"]["wrong_person"]["false_accept_rate"],1)
        self.assertEqual(report["categories"]["normal"]["false_reject_rate"],1)
        self.assertEqual(report["categories"]["occluded"]["unknown_truth"],1)
        self.assertEqual(report["exploratory"],["historic"]);self.assertFalse(report["production_certified"])

    def test_model_self_label_is_excluded_and_config_mismatch_blocked(self):
        manifest=self.fixture();manifest["samples"][0]["label_source"]={"kind":"model_under_test","evidence":"self"}
        self.assertEqual(len(evaluate(manifest)["excluded"]),1)
        manifest["samples"][1]["config_hash"]="changed"
        with self.assertRaises(AgentError):evaluate(manifest)

    def test_pair_train_validation_leak_blocked(self):
        manifest=self.fixture();manifest["samples"][0]["pair_id"]="same-pair";manifest["samples"][1].update(pair_id="same-pair",split="tuning")
        with self.assertRaises(AgentError):evaluate(manifest)


if __name__=="__main__":unittest.main()
