"""Isolated director fault injection: no paid service, no GPU inference."""
import asyncio
import contextlib
import json
import shutil
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import httpx
from PIL import Image
from manju_agent.models import Settings
from manju_agent.director import Director, Proposal, VisualVerdict
from manju_agent.director_budget import Budget
from manju_agent.engine import Production
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, read_json, write_json, digest, file_hash
from manju_agent.media import artifact
from manju_agent.demo import tts_provider
from test_pipeline import temporary_workspace
from test_correctness import facts_plan, pin
from test_correctness import approve_semantics

ROOT=Path(__file__).resolve().parents[1]
PASS={"decision":"pass","identity_passed":True,"state_passed":True,"style_passed":True,"person_count":1,"face_visible":True,"summary":"injected visual pass","issues":[]}


def fake_visual(context,value=PASS):
    """Explicit synthetic per-object observations; never real visual accuracy."""
    contract=context["visual_contract"];indices=[f["index"] for f in context["frame_catalog"]]
    subjects=[];missing=any(i["code"]=="missing_subject" for i in value.get("issues",[]))
    for index,basis in enumerate(contract["subjects"]):
        uncertain=value.get("identity_passed") is None
        required=basis["identity_required"] or (basis.get("identity_if_face_visible") and not uncertain and not missing)
        identity="not_applicable" if not required else "uncertain" if uncertain or missing else "mismatch" if value.get("identity_passed") is False else "match"
        state="not_applicable" if not basis["state_required"] else "uncertain" if missing else "mismatch" if value.get("state_passed") is False else "match"
        subjects.append({"character_id":basis["character_id"],"identity":identity,"state":state,"visibility":"missing" if missing else "occluded" if uncertain else "face_visible",
                         "position":"injected region "+str(index),"evidence":"independent injected program fixture, not an observation of the bitmap","frame_indices":indices,
                         "bbox":None if missing or uncertain else [index/len(contract["subjects"])+.01,.05,(index+1)/len(contract["subjects"])-.01,.95]})
        if identity in {'match','mismatch'}:
            subjects[-1]['face_comparison']={'observability':'clear','frame_index':indices[0],'face_bbox':subjects[-1]['bbox'],
                'features':[{'feature':feature,'reference':'explicit synthetic reference '+feature,
                             'result':('matching ' if identity=='match' else 'different ')+'synthetic '+feature} for feature in ('eyes','nose')],
                'limitations':'Injected fixture only; not a measurement or real visual observation.'}
    checks=[{"category":c,"status":"uncertain" if value.get("decision")=="uncertain" else "fail" if missing and c=="person_count" else "pass","evidence":"explicit injected coverage fixture","frame_indices":indices,"evaluation_scope":contract.get("check_scopes",{}).get(c)} for c in contract["required_checks"]]
    result={**value,"subjects":subjects,"checks":checks,"person_count":0 if missing else max(value.get("person_count") or 0,len(subjects))}
    if context.get('casting_audition'):result['identity_passed']=None
    if context.get("casting_audition") or context["stage"]=="outfit":
        result.setdefault("portrait", {
            "single_view":"match", "gender_age":"match", "hair":"match", "appearance":"match", "anatomy":"match",
            "clothing_type":"match", "clothing_color":"match", "clothing_state":"match", "specified_details":"match",
            "background":"match", "affected_parts":[], "variations":[],
            "reason":{"pass":"compliant","uncertain":"uncertain","rework":"defect"}[value["decision"]]})
    return result


def propose(obs):
    if "generate_look" in obs["allowed_actions"]:action,recipe="generate_look","original_basis"
    elif obs.get("verdict",{}).get("decision")=="pass":action,recipe="adopt","valid_pass"
    elif "supplement_evidence" in obs["allowed_actions"]:action,recipe="supplement_evidence","crop_review"
    elif "repair_image" in obs["allowed_actions"]:action,recipe="repair_image","restore_subject"
    elif "repair_video" in obs["allowed_actions"]:action,recipe="repair_video","reduce_motion"
    elif "repair_tail" in obs["allowed_actions"]:action,recipe="repair_tail","restore_state"
    elif "use_source_video" in obs["allowed_actions"]:action,recipe="use_source_video","original_video"
    else:action,recipe="stop","stop"
    return {"action":action,"recipe":recipe,"target_id":obs["target_id"],"candidate_id":obs.get("candidate_id"),"reason":"decision based on supplied test evidence","evidence_ids":obs["evidence_ids"],"segments":[]}


class Harness:
    def __init__(self,root,*,fail_image=False,fail_video=False):
        self.root=root;self.generations=[];self.reviews=[];self.decisions=[];self.fail_image=fail_image;self.fail_video=fail_video
        self.settings=Settings();self.settings.media.width=180;self.settings.media.height=320
        self.settings.quality.vision_model="fake-vision";self.settings.aliyun.llm_model="fake-writer"
        shutil.copytree(ROOT/"workflows",root/"workflows")
        write_json(root/"config.json",self.settings.model_dump())
        def image(shot,directory):
            self.generations.append((shot.shot_id,shot.positive_prompt))
            size=(256,256) if shot.shot_id.startswith("look_") else (180,320)
            path=directory/"image.png";Image.new("RGB",size,(50+len(self.generations),60,70)).save(path)
            return {"path":str(path),"files":[artifact(path)]}
        self.p=Production(root,self.settings.model_copy(deep=True),simulated=True,image_provider=image,tts_provider=tts_provider)
        def call(**kw):
            value={"decision":"pass","issues":[],"note":"fake independent semantic review"}
            if str(kw["messages"][0]["content"]).find("Rewrite a single continuous H3")>=0:
                value={"integrated_multimodal_description":"[Shot 1] The woman in <Picture 1> completes the supplied action with the same face, outfit and key.","overall_soundscape":"N/A","non_diegetic_music":"N/A"}
            return {"request_id":"fake","output":{"choices":[{"message":{"content":json.dumps(value)}}]}}
        self.p.aliyun.call=call
        self.p.comfy.preflight=lambda wf:None
        self.plan=facts_plan();self.plan.production_strategy="autonomous"
        self.d=Director(self.p,decide_provider=self.decide,review_provider=self.review)
    def decide(self,obs):self.decisions.append(obs);return propose(obs)
    def review(self,context,frames,refs):
        self.reviews.append((context,frames,refs))
        if self.fail_image and context["stage"]=="image" and context["requirements"]["shot_id"]=="s1" and sum(c[0]["stage"]=="image" and c[0]["requirements"]["shot_id"]=="s1" for c in self.reviews)==1:
            return fake_visual(context,{**PASS,"decision":"rework","summary":"missing person","issues":[{"code":"missing_subject","expected":"one woman","evidence":"no person in injected review"}]})
        if self.fail_video and context["stage"]=="video" and context["requirements"]["shot_id"]=="s2" and sum(c[0]["stage"]=="video" and c[0]["requirements"]["shot_id"]=="s2" for c in self.reviews)==1:
            return fake_visual(context,{**PASS,"decision":"rework","identity_passed":False,"summary":"injected motion drift","issues":[{"code":"motion_drift","expected":"original face remains","evidence":"last sampled frame changed face"}]})
        return fake_visual(context,PASS)
    def dynamic(self,*,no_voice=True,transport_hook=None):
        for shot in self.plan.shots:shot.workflow_kind="image_to_video"
        path=self.root/"fixture.mp4"
        self.p.media.run(["-f","lavfi","-i","color=c=blue:s=180x320:r=24:d=6","-c:v","libx264","-pix_fmt","yuv420p","-y",str(path)])
        self.posts=[];records={}
        upscaled=self.root/"fixture-upscaled.mp4"
        if self.d.production_settings.upscale.enabled:self.p.media.run(["-i",str(path),"-vf","scale=360:640","-c:v","libx264","-pix_fmt","yuv420p","-y",str(upscaled)])
        png=self.root/"fixture-tail.png";Image.new("RGB",(180,320),(100,60,70)).save(png)
        def transport(request):
            route=request.url.path
            if route=="/queue":return httpx.Response(200,json={"queue_pending":[],"queue_running":[]})
            if route=="/history":return httpx.Response(200,json=records)
            if route=="/upload/image":return httpx.Response(200,json={"name":"in.png","subfolder":"","type":"input"})
            if route=="/prompt":
                payload=json.loads(request.content);self.posts.append(payload);pid="fake"+str(len(self.posts));node=payload["partial_execution_targets"][0]
                image=payload["prompt"][node]["class_type"]=="SaveImage"
                upscale=any("SeedVR2" in n["class_type"] for n in payload["prompt"].values())
                filename="tail.png" if image else "upscaled.mp4" if upscale else "test.mp4"
                records[pid]={"prompt":[0,pid,payload["prompt"],payload["extra_data"],[node]],"status":{"completed":True,"status_str":"success"},"outputs":{node:{"images" if image else "gifs":[{"filename":filename,"type":"output","subfolder":""}]}}}
                return httpx.Response(200,json={"prompt_id":pid})
            if route.startswith("/history/"):return httpx.Response(200,json=records)
            if route=="/view":return httpx.Response(200,content=(png if request.url.params["filename"]=="tail.png" else upscaled if request.url.params["filename"]=="upscaled.mp4" else path).read_bytes())
            raise AssertionError("unmocked endpoint "+route)
        from manju_agent.comfy import ComfyClient
        self.p.comfy.close();self.p.comfy=ComfyClient(self.settings.comfyui,self.p.store,httpx.MockTransport(lambda request:transport_hook(request,transport) if transport_hook else transport(request)));self.p.comfy.preflight=lambda wf:None
        return asyncio.run(self.d.run(self.plan,no_voice=no_voice))
    def run(self,**kw):return asyncio.run(self.d.run(self.plan,no_voice=True,static_only=True,**kw))
    def close(self):self.p.close()


class DirectorTests(unittest.TestCase):
    def test_upgrade_recovers_known_invalid_receipt_without_repeating_its_model_call(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));original=h.review;check=h.d.check_stage;bad=[]
            def review(context,frames,refs):
                value=original(context,frames,refs)
                if context["stage"]=="image" and context["requirements"]["shot_id"]=="s1" and not context.get("protocol_feedback"):
                    next(c for c in value["checks"] if c["category"]=="props")["status"]="not_applicable";bad.append(context)
                return value
            h.d.review_provider=review
            async def previous(p,plan,shot,jid,stage,**kw):
                if stage=="image" and shot.shot_id=="s1":return await h.d.review(p,plan,shot,jid,stage)
                return await check(p,plan,shot,jid,stage,**kw)
            h.d.check_stage=previous
            try:
                with self.assertRaises(AgentError):h.run(keyframes_only=True)
                h.d.check_stage=check;h.run(keyframes_only=True,retry_failed=True)
                self.assertEqual(len(bad),1);self.assertEqual(len(h.generations),5)
                recovery=h.d.report["protocol_rechecks"][-1]
                self.assertTrue(recovery["known_receipt_recovery"])
                preserved=h.root/"projects"/h.plan.project_id/"assets"/recovery["invalid_review_job"]
                self.assertTrue(list(preserved.glob("attempt-*/provider-result.json")))
                before=len(h.reviews);h.run(keyframes_only=True,retry_failed=True)
                self.assertEqual(len(h.reviews),before)
            finally:h.close()

    def test_inconsistent_saved_visual_receipt_is_rechecked_once_without_new_image(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));original=h.review;bad=[]
            def review(context,frames,refs):
                value=original(context,frames,refs)
                if context["stage"]=="image" and context["requirements"]["shot_id"]=="s1" and not context.get("protocol_feedback"):
                    next(c for c in value["checks"] if c["category"]=="props")["status"]="not_applicable";bad.append(context)
                return value
            h.d.review_provider=review
            try:
                h.run(keyframes_only=True)
                self.assertEqual(len(bad),1);self.assertEqual(len(h.generations),5)
                self.assertEqual(len(h.d.report["protocol_rechecks"]),1)
                self.assertTrue(any(c[0].get("protocol_feedback") for c in h.reviews))
                checked=h.p.store.assessment(h.d.report["stage_results"]["s1"]["image"]["assessment"])
                self.assertEqual(checked["evidence"]["verdict"]["decision"],"pass")
                before=len(h.reviews);h.run(keyframes_only=True)
                self.assertEqual(len(h.reviews),before);self.assertEqual(len(h.generations),5)
            finally:h.close()

    def test_casting_prompt_uses_style_values_and_excludes_rendered_metadata(self):
        from manju_agent.director import casting_prompt
        plan=facts_plan();plan.style={"description":"轻写实"}
        prompt=casting_prompt(plan,plan.characters[0])
        self.assertIn("轻写实",prompt);self.assertNotIn('"description"',prompt)
        self.assertIn("no typography",prompt)
        self.assertIn("original face",casting_prompt(plan,plan.characters[0],plan.characters[0].outfits[0]))

    def test_full_static_production_protocol_adopts_without_model_and_resumes_without_calls(self):
        from manju_agent.aliyun import AliyunClient
        with temporary_workspace() as f:
            h=Harness(Path(f));calls=[]
            h.p.aliyun.settings.base_url="https://dashscope.aliyuncs.com/api/v1"
            def sdk(**kw):
                calls.append(kw)
                text=kw["messages"][1]["content"][0]["text"]
                context=json.loads(text)
                value=propose(context) if "allowed_actions" in context else fake_visual(context,PASS)
                return {"status_code":200,"request_id":"fake-full-static","output":{"choices":[{"finish_reason":"stop","message":{"content":[{"text":json.dumps(value)}]}}]}}
            h.p.aliyun._call=sdk;h.p.aliyun.call=AliyunClient.call.__get__(h.p.aliyun,AliyunClient);h.p.aliyun.ready=lambda *a:None
            h.d=Director(h.p)
            try:
                result=h.run();self.assertEqual(result["result_state"],"delivered")
                count=len(calls);generated=len(h.generations)
                self.assertTrue(list(h.d.directory.glob("decisions/*/program-decision.json")))
                model_decisions=[json.loads(c["messages"][1]["content"][0]["text"]) for c in calls if "allowed_actions" in json.loads(c["messages"][1]["content"][0]["text"])]
                self.assertEqual(model_decisions,[])
                self.assertEqual(h.d.report["motion_mode"],"static_comic_camera")
                restarted=h.run();self.assertEqual(restarted["path"],result["path"])
                self.assertEqual(len(calls),count);self.assertEqual(len(h.generations),generated)
            finally:h.close()

    def test_explicit_unknown_planning_retry_gets_new_project_budget_reservation(self):
        from types import SimpleNamespace
        from manju_agent.cli import story_plan
        from manju_agent.aliyun import AliyunClient
        with temporary_workspace() as f:
            root=Path(f);story=root/"story.txt";story.write_text("A woman waits.",encoding="utf-8")
            settings=Settings();settings.quality.vision_model="fake-vision";settings.autonomy.max_model_calls=7
            args=SimpleNamespace(seconds=30,story=str(story),project="budgeted-planning",aspect="9:16",retry_failed=False,retry_unknown=True,strategy="autonomous")
            calls=[]
            def lose(**kw):calls.append(kw);raise UnknownSubmission("injected planning uncertainty")
            def plan(client,*args,**kw):return client.call(model="fake",messages=[])
            with patch.object(AliyunClient,"ready",lambda *a:None),patch.object(AliyunClient,"call",lambda self,**kw:lose(**kw)),patch.object(AliyunClient,"plan",plan):
                for _ in range(3):
                    with self.assertRaises(AgentError):story_plan(root,settings,args)
            self.assertEqual(len(calls),2)
            with contextlib.closing(Store(root/"data/state.db")) as store:
                budget=Budget(store,args.project,settings.autonomy)
                self.assertEqual(budget.snapshot()["reserved"]["model"],6)
                self.assertEqual(len([r for r in budget.rows() if r["parent"] is not None]),2)
    def test_production_sdk_protocol_uses_structured_decisions_and_actual_image_content(self):
        from manju_agent.aliyun import AliyunClient
        with temporary_workspace() as f:
            h=Harness(Path(f));calls=[]
            h.p.aliyun.settings.base_url="https://dashscope.aliyuncs.com/api/v1"
            h.p.aliyun.settings.llm_output_mode="json_schema"
            def sdk(**kw):
                calls.append(kw)
                system=kw["messages"][0]["content"][0]["text"]
                if "allowed_actions" in system:
                    schema=kw["response_format"]["json_schema"]["schema"]
                    self.assertEqual(schema["additionalProperties"],False)
                    self.assertIn("line_chunks",schema["properties"]["segments"]["items"]["properties"])
                    observation=json.loads(kw["messages"][1]["content"][0]["text"])
                    value=propose(observation)
                else:
                    content=kw["messages"][1]["content"]
                    images=[v["image"] for v in content if "image" in v]
                    self.assertTrue(images);self.assertTrue(all(v.startswith("data:image/") for v in images))
                    context=json.loads(content[0]["text"])
                    if context["stage"] in {"outfit","image"}:self.assertGreaterEqual(len(images),2)
                    value=fake_visual(context,PASS)
                return {"status_code":200,"request_id":"injected-sdk-receipt","usage":{"test":True},"output":{"choices":[{"finish_reason":"stop","message":{"content":[{"text":json.dumps(value)}]}}]}}
            h.p.aliyun._call=sdk;h.p.aliyun.call=AliyunClient.call.__get__(h.p.aliyun,AliyunClient);h.p.aliyun.ready=lambda *args:None
            h.d=Director(h.p)
            try:
                result=h.run(keyframes_only=True)
                self.assertTrue(result["keyframes_only"]);self.assertTrue(calls)
                self.assertTrue(list(h.d.directory.glob("decisions/*/program-decision.json")))
                self.assertTrue(h.p.store.db.execute("SELECT report FROM assessments WHERE report LIKE '%accepted_agent%'").fetchall())
            finally:h.close()

    def test_casting_confirm_checks_candidate_but_does_not_lock_or_impersonate_user(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.plan.production_strategy="casting_confirm"
            try:
                with self.assertRaises(AgentError):h.run()
                self.assertEqual(h.d.report["result_state"],"needs_confirmation")
                self.assertTrue(h.d.report["pending_casting"]["reference"])
                self.assertTrue(all(i.reference_lock is None for i in h.d.plan.visual_identities))
                self.assertFalse(h.p.store.db.execute("SELECT report FROM assessments WHERE report LIKE '%accepted_manual%'").fetchall())
                self.assertEqual(len(h.generations),1)
            finally:h.close()

    def test_proposal_cannot_write_identity_references_budget_or_arbitrary_tools(self):
        base=propose({"allowed_actions":["generate_look"],"target_id":"inside","evidence_ids":["facts"]})
        for field in ("identity_lock","image_references","budget","tool_name","shell","workflow"):
            with self.subTest(field=field),self.assertRaises(ValueError):Proposal.model_validate({**base,field:"invented"})
    def test_known_upscale_server_failure_can_use_checked_original(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.d.production_settings.upscale.enabled=True
            def failed(request,normal):
                response=normal(request)
                if request.url.path.startswith("/history"):
                    records=response.json()
                    for record in records.values():
                        if any("SeedVR2" in n["class_type"] for n in record["prompt"][2].values()):record["status"]={"completed":True,"status_str":"error"}
                    return httpx.Response(200,json=records)
                return response
            try:
                result=h.dynamic(transport_hook=failed)
                self.assertEqual(result["result_state"],"delivered");self.assertEqual(len(h.posts),4)
                self.assertTrue(all(e["problem"]["code"]=="external_execution_failed" for e in result["director"]["exceptions"]))
                self.assertEqual(sum(s in {"s1","s2"} for s,p in h.generations),2)
            finally:h.close()
    def test_known_not_submitted_transport_failure_retries_within_budget(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));failed=[]
            def transient(request,normal):
                if request.url.path=="/queue" and not failed:
                    failed.append(1);raise httpx.ConnectError("injected pre-submission failure",request=request)
                return normal(request)
            try:
                result=h.dynamic(transport_hook=transient)
                self.assertEqual(result["result_state"],"delivered");self.assertEqual(len(h.posts),2)
                self.assertEqual(result["director"]["budget"]["reserved"]["repair"],1)
                self.assertEqual(h.p.store.db.execute("SELECT COUNT(*) FROM jobs WHERE state='unknown'").fetchone()[0],0)
                self.assertEqual(h.p.store.db.execute("SELECT COUNT(*) FROM events WHERE detail LIKE '%known_not_submitted_retry%'").fetchone()[0],1)
            finally:h.close()

    def test_unknown_comfy_post_is_not_repeated_on_director_restart(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));lost=[]
            def unknown(request,normal):
                if request.url.path=="/prompt" and not lost:
                    lost.append(json.loads(request.content));raise httpx.ReadTimeout("injected uncertain POST",request=request)
                return normal(request)
            try:
                with self.assertRaises(UnknownSubmission):
                    h.dynamic(transport_hook=unknown)
                self.assertEqual(h.d.report["result_state"],"blocked")
                self.assertEqual(h.d.report["last_problem"]["code"],"submission_unknown")
                self.assertNotIn("delivery_job",h.d.report)
                completed=len(h.posts);reserved=h.d.budget.snapshot()["reserved"]
                self.assertEqual(len(lost),1)
                self.assertEqual(h.p.store.db.execute("SELECT COUNT(*) FROM jobs WHERE kind='video' AND state='unknown'").fetchone()[0],1)
                with self.assertRaises(UnknownSubmission):
                    asyncio.run(h.d.run(h.plan,no_voice=True,retry_failed=True))
                self.assertEqual(len(lost),1);self.assertEqual(len(h.posts),completed)
                self.assertEqual(h.d.budget.snapshot()["reserved"],reserved)
            finally:h.close()

    def test_autonomous_workbench_uses_current_selected_results_and_settings_save(self):
        from manju_agent.workbench import Workbench
        with temporary_workspace() as f:
            h=Harness(Path(f),fail_image=True)
            try:
                h.run();app=Workbench(Path(f));snapshot=app.snapshot()
                self.assertEqual(snapshot["image_count"],2)
                self.assertTrue(snapshot["output"])
                self.assertTrue(all(v["clip"] and not v["stale"] and v["director_assessment"]["actor"]=="agent" for v in snapshot["shots"]))
                app.save_settings({"autonomy":{"max_gpu_tasks":30}})
                self.assertEqual(app.settings.autonomy.max_gpu_tasks,30)
                self.assertEqual(h.d.budget.policy["max_gpu_tasks"],60)
                self.assertFalse(app.snapshot()["output"])
            finally:h.close()
    def test_upscale_distortion_uses_checked_original_without_regenerating_images(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.d.production_settings.upscale.enabled=True
            def distorted(context,frames,refs):
                if context["stage"]=="upscale":return fake_visual(context,{**PASS,"decision":"rework","identity_passed":False,"summary":"distorted upscale","issues":[{"code":"distortion","expected":"same details","evidence":"smudged face"}]})
                return fake_visual(context,PASS)
            h.d.review_provider=distorted
            try:
                result=h.dynamic();self.assertEqual(result["result_state"],"delivered")
                self.assertEqual(len(h.posts),4)
                self.assertEqual(sum(s in {"s1","s2"} for s,p in h.generations),2)
                self.assertEqual(len([e for e in result["director"]["exceptions"] if e["resolution"]=="used_checked_original"]),2)
            finally:h.close()

    def test_repaired_tail_is_the_actual_video_dependency_and_input(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.plan.shots[0].video_mode="first_last";h.plan.shots[0].end_frame_prompt="Same woman after handing over the key."
            approve_semantics(h.plan);seen=[]
            def review(context,frames,refs):
                if context["stage"]=="tail":
                    seen.append(context)
                    if len(seen)==1:return fake_visual(context,{**PASS,"decision":"rework","state_passed":False,"summary":"wrong end state","issues":[{"code":"wrong_state","expected":"requested end","evidence":"unchanged pose"}]})
                return fake_visual(context,PASS)
            h.d.review_provider=review
            try:
                try:h.dynamic()
                except AgentError as exc:self.fail(str(exc.problem))
                video=h.p.store.get(h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='video' AND logical_id='s1'").fetchone()[0])
                tail=h.p.store.get(h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='end_frame' AND payload LIKE '%director_decision%'").fetchone()[0])
                self.assertEqual(video["payload"]["last_frame_sha256"],tail["result"]["files"][0]["sha256"])
                self.assertIn(tail["job_id"],[r[0] for r in h.p.store.db.execute("SELECT dependency FROM dependencies WHERE job_id=?",(video["job_id"],))])
            finally:h.close()
    def test_actual_voice_duration_triggers_validated_split_without_truncating_dialogue(self):
        from manju_agent.models import Dialogue
        from manju_agent.story import StoryLine,Claim
        import wave
        with temporary_workspace() as f:
            h=Harness(Path(f));text="钥匙给你。别进屋。"
            h.plan.dialogue=[Dialogue(line_id="l1",speaker_id="inside",text=text)]
            h.plan.story_facts.dialogue=[StoryLine(line_id="l1",speaker_id="inside",text=text,delivery="on_screen",provenance=Claim(basis="creative",note="fixture"))]
            h.plan.shots[0].dialogue_ids=["l1"];approve_semantics(h.plan)
            h.d.production_settings.aliyun.voices={"inside":"fake-voice"}
            def voice(line,directory):
                seconds=11 if line.text==text else 3
                path=directory/"voice.wav"
                with wave.open(str(path),"wb") as out:out.setparams((1,2,16000,0,"NONE","not compressed"));out.writeframes(b"\0\0"*16000*seconds)
                return {"path":str(path),"duration":seconds,"files":[artifact(path)]}
            h.p.tts_provider=voice
            def split_decision(obs):
                if obs["stage"]!="constraints":return propose(obs)
                self.assertEqual(obs["dialogue"][0]["text"],text)
                return {**propose({**obs,"allowed_actions":["stop"]}),"action":"split_shot","recipe":"split_duration","segments":[{"character_ids":["inside"],"duration":4,"event_ids":[],"line_chunks":[{"line_id":"l1","text":text[:5]}]},{"character_ids":["inside"],"duration":4,"event_ids":["handoff"],"line_chunks":[{"line_id":"l1","text":text[5:]}]}]}
            h.d.decide_provider=split_decision
            try:
                result=h.dynamic(no_voice=False)
                self.assertEqual(result["result_state"],"delivered")
                self.assertEqual("".join(d.text for d in h.d.plan.dialogue),text)
                self.assertEqual([s.shot_id for s in h.d.plan.shots],["s1_p1","s1_p2","s2"])
                self.assertEqual(len(h.posts),3)
                self.assertEqual(Path(h.p.store.current(h.plan.project_id)["path"]),h.d.directory/"plan.json")
            finally:h.close()
    def test_defective_delivery_is_explicit_and_requires_verified_local_execution(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.d.production_settings.autonomy.allow_defective_delivery=True;h.d.production_settings.autonomy.max_episode_repairs=0
            original=h.review
            def residual(context,frames,refs):
                if context["stage"] in {"video","export"} and context["requirements"]["shot_id"]=="s2":
                    return fake_visual(context,{**PASS,"decision":"rework","summary":"noncritical local motion softness","issues":[{"code":"motion_drift","expected":"stable noncritical background motion","evidence":"injected minor background softness","noncritical":True}]})
                return original(context,frames,refs)
            h.d.review_provider=residual
            try:
                result=h.dynamic();self.assertEqual(result["result_state"],"delivered_with_defects")
                self.assertTrue(result["residual_defects"]);self.assertEqual(len(h.posts),2)
                reports=[json.loads(r[0]) for r in h.p.store.db.execute("SELECT report FROM assessments")]
                defects=[r for r in reports if r["status"]=="accepted_defective"]
                self.assertTrue(defects);self.assertTrue(all(r["evidence"]["identity_consistency_passed"] is True for r in defects))
                self.assertTrue(all(r["evidence"]["generation_proof"]["prompt_id"] for r in defects))
            finally:h.close()

    def test_budget_failure_without_local_execution_proof_cannot_be_relabeled_model_limit(self):
        with temporary_workspace() as f:
            h=Harness(Path(f),fail_image=True);h.d.production_settings.autonomy.allow_defective_delivery=True;h.d.production_settings.autonomy.max_episode_repairs=0
            try:
                self.assertEqual(h.run()["result_state"],"needs_review")
                self.assertFalse(any(e.get("resolution")=="residual_local_generation" for e in h.d.report["exceptions"]))
            finally:h.close()

    def test_contradictory_visual_response_stops_adoption(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.d.review_provider=lambda *args:{**PASS,"identity_passed":False}
            try:
                with self.assertRaises(AgentError) as got:h.run()
                self.assertEqual(got.exception.problem["code"],"director_review_invalid")
                self.assertFalse(h.p.store.db.execute("SELECT token FROM assessments WHERE report LIKE '%accepted_agent%'").fetchall())
            finally:h.close()

    def test_unknown_director_decision_is_not_called_again_after_restart(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));calls=[]
            def lost(obs):calls.append(obs);raise UnknownSubmission("lost decision")
            h.d.decide_provider=lost
            try:
                for _ in range(2):
                    with self.assertRaises(AgentError):h.run()
                self.assertEqual(len(calls),1);self.assertFalse(h.generations)
            finally:h.close()

    def test_runtime_allowance_persists_but_excludes_process_downtime(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            settings=Settings().autonomy;settings.max_runtime_seconds=10
            budget=Budget(store,"p",settings);budget.tick-=6;self.assertGreaterEqual(budget.runtime(),6)
            restarted=Budget(store,"p",settings);self.assertLess(restarted.runtime(),7)
            restarted.tick-=5
            with self.assertRaises(AgentError):restarted.reserve("new",{"gpu":1})

    def test_dialogue_splitting_is_exact_and_cannot_drop_words_or_swap_speakers(self):
        from manju_agent.models import Dialogue
        from manju_agent.story import StoryLine,Claim
        from manju_agent.director_split import split
        plan=facts_plan();plan.dialogue=[Dialogue(line_id="l1",speaker_id="inside",text="钥匙给你。别进屋。")]
        plan.story_facts.dialogue=[StoryLine(line_id="l1",speaker_id="inside",text=plan.dialogue[0].text,delivery="on_screen",provenance=Claim(basis="creative",note="fixture"))]
        plan.shots[0].dialogue_ids=["l1"];approve_semantics(plan)
        parts=[{"character_ids":["inside"],"duration":4,"event_ids":[],"line_chunks":[{"line_id":"l1","text":"钥匙给你。"}]},{"character_ids":["inside"],"duration":4,"event_ids":["handoff"],"line_chunks":[{"line_id":"l1","text":"别进屋。"}]}]
        result=split(plan,"s1",parts,8)
        self.assertEqual("".join(d.text for d in result.dialogue),plan.dialogue[0].text)
        self.assertTrue(all(d.speaker_id=="inside" for d in result.dialogue))
        parts[1]["line_chunks"][0]["text"]="进屋。"
        with self.assertRaises(AgentError):split(plan,"s1",parts,8)
    def test_dynamic_episode_repairs_video_only_after_accepted_keyframe(self):
        with temporary_workspace() as f:
            h=Harness(Path(f),fail_image=True,fail_video=True)
            try:
                result=h.dynamic()
                self.assertEqual(result["director"]["result_state"],"delivered")
                self.assertEqual(len(h.posts),3)
                self.assertEqual(sum(s=="s1" for s,p in h.generations),2)
                self.assertEqual(sum(s=="s2" for s,p in h.generations),1)
                repaired=h.p.store.get(h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='video_candidate'").fetchone()[0])
                original=h.p.store.get(repaired["payload"]["repair_basis_job"])
                for key in ("keyframe_job","first_frame_sha256","references","seed"):
                    self.assertEqual(repaired["payload"][key],original["payload"][key])
                before=len(h.posts);asyncio.run(h.d.run(h.plan,no_voice=True));self.assertEqual(len(h.posts),before)
            finally:h.close()
    def test_autocasting_missing_person_repair_and_export_need_no_manual_adoption(self):
        with temporary_workspace() as f:
            h=Harness(Path(f),fail_image=True)
            try:
                result=h.run()
                self.assertTrue(Path(result["path"]).is_file())
                self.assertEqual(result["director"]["result_state"],"delivered")
                self.assertTrue(all(i.reference_lock.actor=="agent" for i in h.d.plan.visual_identities))
                self.assertTrue(all(o.reference_lock.actor=="agent" for c in h.d.plan.characters for o in c.outfits))
                self.assertEqual(sum(s=="s1" for s,p in h.generations),2)
                self.assertEqual(sum(s=="s2" for s,p in h.generations),1)
                self.assertTrue(any(o["allowed_actions"]==["stop","repair_image"] for o in h.decisions))
                rows=h.p.store.db.execute("SELECT report FROM assessments").fetchall()
                self.assertFalse(any(json.loads(r[0])["status"]=="accepted_manual" for r in rows))
                self.assertTrue(any(json.loads(r[0])["status"]=="accepted_agent" for r in rows))
                before=(len(h.generations),len(h.reviews),len(h.decisions))
                h.run()
                self.assertEqual(before,(len(h.generations),len(h.reviews),len(h.decisions)))
            finally:h.close()

    def test_missing_vision_stops_before_generation(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.d.production_settings.quality.vision_model=""
            try:
                with self.assertRaises(AgentError) as got:h.run()
                self.assertEqual(got.exception.problem["code"],"autonomy_vision_missing");self.assertFalse(h.generations)
            finally:h.close()

    def test_existing_user_face_is_retained_and_not_relabelled_as_agent(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.plan=pin(Path(f),h.p.store,h.plan)
            old=h.plan.visual_identities[0].reference_lock.model_dump()
            try:
                h.run(keyframes_only=True)
                self.assertEqual(h.d.plan.visual_identities[0].reference_lock.model_dump(),old)
                self.assertFalse(any(s.startswith("look_") for s,p in h.generations))
            finally:h.close()

    def test_invalid_visual_pass_is_rejected(self):
        with self.assertRaises(ValueError):VisualVerdict.model_validate({**PASS,"identity_passed":False})
        with self.assertRaises(ValueError):Proposal.model_validate({**propose({"allowed_actions":["adopt"],"target_id":"s1","evidence_ids":["e"],"verdict":{"decision":"pass"}}),"shell":"evil"})

    def test_budget_atomic_across_versions_concurrency_and_restarts(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            policy=Settings().autonomy;policy.max_gpu_tasks=2
            budget=Budget(store,"p",policy)
            def take(n):
                try:budget.reserve("new-version-"+str(n),{"gpu":1});return True
                except AgentError:return False
            with ThreadPoolExecutor(max_workers=6) as pool:self.assertEqual(sum(pool.map(take,range(6))),2)
            policy.max_gpu_tasks=100
            restarted=Budget(store,"p",policy)
            with self.assertRaises(AgentError):restarted.reserve("new-seed",{"gpu":1})
            self.assertEqual(restarted.snapshot()["reserved"]["gpu"],2)

    def test_candidates_hold_recheck_budget_before_dispatch(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            policy=Settings().autonomy;policy.max_model_calls=1
            budget=Budget(store,"p",policy)
            with self.assertRaises(AgentError):budget.bundle("candidate",shot="s1")
            self.assertEqual(budget.snapshot()["reserved"]["gpu"],0)

    def test_uncertain_review_adds_crop_once_and_does_not_assume_face_drift(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));seen=[]
            def unclear(context,frames,refs):
                if context["stage"]=="image" and context["requirements"]["shot_id"]=="s1":
                    seen.append((context["supplement"],len(frames)))
                    if not context["supplement"]:return fake_visual(context,{**PASS,"decision":"uncertain","identity_passed":None,"summary":"face too small","issues":[{"code":"unclear","expected":"visible face","evidence":"small view"}]})
                return fake_visual(context,PASS)
            h.d.review_provider=unclear
            try:
                h.run(keyframes_only=True);self.assertEqual(seen,[(0,1),(1,2)])
                self.assertEqual(sum(s=="s1" for s,p in h.generations),1)
            finally:h.close()

    def test_uncertainty_is_bounded_and_independent_shot_completes(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));seen=[]
            def unclear(context,frames,refs):
                if context["stage"]=="image" and context["requirements"]["shot_id"]=="s1":
                    seen.append(context["supplement"])
                    return fake_visual(context,{**PASS,"decision":"uncertain","identity_passed":None,"summary":"cannot see","issues":[{"code":"unclear","expected":"face","evidence":"occluded"}]})
                return fake_visual(context,PASS)
            h.d.review_provider=unclear
            try:
                result=h.run()
                self.assertEqual(result["result_state"],"needs_review")
                self.assertTrue(result["review_preview"])
                self.assertEqual(seen,[0,1])
                self.assertIsNotNone(h.p.store.db.execute("SELECT job_id FROM jobs WHERE logical_id='s2' AND kind='clip' AND state='succeeded'").fetchone())
                self.assertIsNone(h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='export'").fetchone())
            finally:h.close()

    def test_pause_resume_reuses_saved_candidates_and_decisions(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));calls=[]
            def pause(context,frames,refs):
                calls.append(context["stage"])
                if context["stage"]=="identity":
                    path=Path(f)/"projects"/h.plan.project_id/"cancel.request";path.parent.mkdir(parents=True,exist_ok=True);path.write_text("pause")
                return fake_visual(context,PASS)
            h.d.review_provider=pause
            try:
                with self.assertRaises(AgentError):h.run()
                self.assertEqual(h.d.report["result_state"],"paused")
                self.assertEqual(len(h.generations),1)
                (Path(f)/"projects"/h.plan.project_id/"cancel.request").unlink()
                h.d.review_provider=h.review;h.run(keyframes_only=True)
                self.assertEqual(sum(s==h.generations[0][0] for s,p in h.generations),1)
                self.assertEqual(calls,["identity"])
            finally:h.close()

    def test_unknown_visual_request_never_blindly_resubmits_on_restart(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));calls=[]
            def lost(*args):calls.append(1);raise UnknownSubmission("injected lost response")
            h.d.review_provider=lost
            try:
                for _ in range(2):
                    with self.assertRaises(UnknownSubmission):h.run()
                    self.assertEqual(h.d.report["result_state"],"blocked")
                    self.assertEqual(h.d.report["last_problem"]["code"],"submission_unknown")
                    self.assertNotIn("delivery_job",h.d.report)
                self.assertEqual(calls,[1]);self.assertEqual(len(h.generations),1)
            finally:h.close()

    def test_model_cannot_adopt_wrong_job_or_use_unregistered_evidence(self):
        with temporary_workspace() as f:
            h=Harness(Path(f))
            obs={"target_id":"s1","candidate_id":"current","evidence_ids":["e"],"verdict":{"decision":"pass"},"stage":"image"}
            try:
                for changes in ({"candidate_id":"made_up"},{"target_id":"another"},{"evidence_ids":["invented"]},{"action":"repair_video","recipe":"reduce_motion"}):
                    proposal=Proposal.model_validate({**propose({**obs,"allowed_actions":["adopt"]}),**changes})
                    with self.assertRaises(AgentError):h.d.validate_proposal(proposal,obs,["adopt"])
            finally:h.close()

    def test_split_preserves_events_and_rejects_operational_fields_or_omissions(self):
        from manju_agent.director_split import split
        plan=facts_plan();parts=[{"character_ids":["inside"],"duration":4,"event_ids":[]},{"character_ids":["inside"],"duration":4,"event_ids":["handoff"]}]
        result=split(plan,"s1",parts,8)
        self.assertEqual([e for s in result.shots for e in s.continuity.event_ids],["handoff","raise"])
        self.assertEqual(result.shots[1].continuity.end.prop_owners,{"key":"outside"})
        for bad in ([{**parts[0],"reference_lock":{"asset_id":"invented"}},parts[1]],[parts[0],{**parts[1],"event_ids":[]}]):
            with self.assertRaises(AgentError):split(plan,"s1",bad,8)

    def test_split_children_cannot_reset_shot_repair_budget(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            settings=Settings().autonomy;settings.max_repairs_per_shot=1
            budget=Budget(store,"p",settings);budget.reserve("old",{"repair":1},shot="s1",problem="a")
            with self.assertRaises(AgentError):budget.reserve("child",{"repair":1},shot="s1_p1_p2",problem="b")

    def test_runtime_edit_creates_pending_draft_without_mixing_execution_snapshot(self):
        from test_workbench import populated
        from manju_agent.workbench import Workbench
        from manju_agent.desktop import DesktopWorker
        with temporary_workspace() as f:
            root=Path(f);plan,path=populated(root);app=Workbench(root)
            app.project.production_strategy="autonomous";app.busy=True
            worker=DesktopWorker(app.workspace,app.project,"render",lambda *args:None);app.worker=worker
            before=file_hash(path);app.command("edit",{"shot_id":plan.shots[0].shot_id,"camera":"gentle pan"})
            self.assertEqual(worker.project.plan_path,str(path));self.assertEqual(file_hash(path),before)
            self.assertNotEqual(app.project.plan_path,str(path));self.assertTrue(app.snapshot()["newer_draft_pending"])
            pending=app.project.plan_path;worker.project.output_path="old-run.mp4";self.assertFalse(worker.publish())
            self.assertEqual(app.project.plan_path,pending);self.assertEqual(app.project.output_path,"")
