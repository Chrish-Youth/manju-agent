"""Stage-one fault injection. All model/Comfy transports are fake; no AI inference."""
import asyncio
import contextlib
import io
import json
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
from PIL import Image

from manju_agent.models import Plan, Settings, AssetRef, ShotCharacter
from manju_agent.story import StoryFacts, SemanticReview, validate_facts, issues_for, requirements, source_hash
from manju_agent.character_lock import bind, make_lock, image_payload
from manju_agent.references import resolve
from manju_agent.workflows import Workflow
from manju_agent.comfy import ComfyClient
from manju_agent.aliyun import AliyunClient, generation_schema
from manju_agent.store import Store
from manju_agent.engine import Production
from manju_agent.acceptance import record, current, attach, require_manual, adopt_token
from manju_agent.contracts import image_contract, validate_targets, validate_video
from manju_agent.correctness import migrate, review_manually
from manju_agent.keyframe_edit import report_for, adopt
from manju_agent.video_quality import VideoQuality
from manju_agent.util import AgentError, UnknownSubmission, digest, file_hash, read_json, write_json
from manju_agent.media import artifact
from test_pipeline import temporary_workspace
from test_character_lock import add_asset, locked
from test_upgrade import VideoHarness, VIDEO_PASS, VIDEO_REVIEW
from test_quality import Harness, PASS

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "屋内林晚穿干燥白毛衣。门外林晚与屋内林晚是同一张脸，白毛衣湿透。钥匙原在屋内林晚手中。她把钥匙交给门外林晚。门外林晚举起钥匙。"


def explicit(text):
    pos = SOURCE.index(text)
    return {"basis":"explicit","evidence":[{"start":pos,"end":pos+len(text),"quote":text}],"note":""}


def facts_plan():
    facts = StoryFacts.model_validate({"source_text":SOURCE,"source_sha256":source_hash(SOURCE),
        "entities":[{"entity_id":cid,"name":name,"aliases":[],"provenance":explicit(text)} for cid,name,text in (("inside","屋内林晚","屋内林晚"),("outside","门外林晚","门外林晚"))],
        "identity_relations":[{"entity_ids":["inside","outside"],"relation":"same_face","provenance":explicit("门外林晚与屋内林晚是同一张脸")}],
        "outfits":[{"entity_id":"inside","outfit_id":"dry","description":"白毛衣","state":"干燥","provenance":explicit("干燥白毛衣")}, {"entity_id":"outside","outfit_id":"wet","description":"白毛衣","state":"湿透","provenance":explicit("白毛衣湿透")}],
        "scenes":[{"scene_id":"door","description":"门口","provenance":{"basis":"creative","evidence":[],"note":"场景补充"}}],
        "props":[{"prop_id":"key","description":"钥匙","owner_id":"inside","provenance":explicit("钥匙原在屋内林晚手中")}],
        "dialogue":[],"events":[{"event_id":"handoff","order":0,"description":"交钥匙","provenance":explicit("她把钥匙交给门外林晚")},{"event_id":"raise","order":1,"description":"举起钥匙","provenance":explicit("门外林晚举起钥匙")}]})
    start={"scene_id":"door","outfits":{"inside":"dry","outside":"wet"},"prop_owners":{"key":"inside"},"prop_states":{"key":"完整"}}
    end={**start,"prop_owners":{"key":"outside"}}
    plan = Plan.model_validate({"project_id":"facts-test","title":"同脸不同状态","aspect_ratio":"9:16","characters":[{"character_id":o.entity_id,"name":o.entity_id,"appearance":"黑发女性","outfits":[{"outfit_id":o.outfit_id,"description":o.description,"state":o.state}]} for o in facts.outfits],"scenes":[{"scene_id":"door","description":"门口"}],"props":[{"prop_id":"key","description":"钥匙"}],"dialogue":[],"shots":[
        {"shot_id":"s1","scene_id":"door","characters":[{"character_id":"inside","outfit_id":"dry"}],"prop_ids":["key"],"positive_prompt":"Woman in a dry white sweater hands over the same key.","action":"交钥匙","continuity":{"start":start,"end":end,"changes":[{"field":"prop_owner","target_id":"key","before":"inside","after":"outside","provenance":explicit("她把钥匙交给门外林晚")}],"event_ids":["handoff"]}},
        {"shot_id":"s2","scene_id":"door","characters":[{"character_id":"outside","outfit_id":"wet"}],"prop_ids":["key"],"positive_prompt":"The same face with a wet white sweater raises the key.","action":"举起钥匙","continuity":{"start":end,"end":end,"event_ids":["raise"]}}
    ],"story_facts":facts.model_dump()})
    approve_semantics(plan)
    return plan


def approve_semantics(plan):
    plan.semantic_review = SemanticReview(decision="pass",actor="fixture",model="fake",requirements_hash=requirements(plan))


def pin(root, store, plan):
    from manju_agent.character_lock import enable
    p = enable(plan)
    face = make_lock(root,store,add_asset(root,store,"same_face","character","red"),"character")
    p.visual_identities[0].reference_lock=face
    for c,color in zip(p.characters,("green","blue")):
        c.visual_identity_id=p.visual_identities[0].visual_identity_id
        c.shared_identity_confirmed=True
        o=c.outfits[0]
        o.reference_lock=make_lock(root,store,add_asset(root,store,o.outfit_id,"outfit",color),"outfit")
    return bind(root,store,p)[0]


def generated(store, root, kind="video", logical="s1", content=b"A", payload=None):
    jid=store.ensure("facts-test","r",kind,logical,payload or {"prompt":"original","duration":4.5})
    path=root/"projects/facts-test/assets"/jid/"out.bin"
    path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(content)
    store.update(jid,"succeeded",result={"path":str(path),"files":[artifact(path)]})
    return jid,path


class StoryConstraintTests(unittest.TestCase):
    def test_transitive_explicit_same_face_evidence_is_a_proposal_not_an_adoption(self):
        from manju_agent.character_lock import enable
        from manju_agent.story import StoryEntity, IdentityRelation, Claim, Evidence
        p=facts_plan()
        extra="镜中林晚与门外林晚是同一张脸。"
        p.story_facts.source_text+=extra
        p.story_facts.source_sha256=source_hash(p.story_facts.source_text)
        start=len(SOURCE)
        claim=Claim(basis="explicit",evidence=[Evidence(start=start,end=start+len(extra),quote=extra)])
        p.story_facts.entities.append(StoryEntity(entity_id="mirror",name="镜中林晚",provenance=claim))
        p.story_facts.identity_relations.append(IdentityRelation(entity_ids=["outside","mirror"],relation="same_face",provenance=claim))
        p.characters.append(p.characters[1].model_copy(deep=True,update={"character_id":"mirror","name":"镜中林晚"}))
        for o in p.characters[-1].outfits:
            p.story_facts.outfits.append(p.story_facts.outfits[-1].model_copy(update={"entity_id":"mirror"}))
        p=enable(p)
        approve_semantics(p)
        self.assertEqual(len({c.visual_identity_id for c in p.characters}),1)
        self.assertFalse(any(c.shared_identity_confirmed for c in p.characters))
        self.assertEqual(issues_for(p),[])
        self.assertTrue(all(i.reference_lock is None for i in p.visual_identities))

    def test_source_evidence_and_hash_are_verified(self):
        p=facts_plan();self.assertEqual(issues_for(p),[])
        p.story_facts.identity_relations[0].provenance.evidence[0].quote="两个人很像"
        with self.assertRaises(AgentError) as got: validate_facts(p.story_facts)
        self.assertEqual(got.exception.problem["code"],"story_evidence_mismatch")

    def test_similar_names_do_not_merge_and_explicit_different_people_blocks_even_confirmed(self):
        from manju_agent.character_lock import enable
        p=facts_plan();p.story_facts.identity_relations=[];p=enable(p)
        self.assertNotEqual(p.characters[0].visual_identity_id,p.characters[1].visual_identity_id)
        for c in p.characters:c.visual_identity_id="inside"
        p.story_facts.identity_relations=[]
        self.assertIn("identity_merge_without_evidence",{i["code"] for i in issues_for(p)})

    def test_explicit_same_face_proposes_one_identity_but_never_confirms_an_asset(self):
        from manju_agent.character_lock import enable
        p=enable(facts_plan())
        self.assertEqual(p.characters[0].visual_identity_id,p.characters[1].visual_identity_id)
        self.assertFalse(any(c.shared_identity_confirmed for c in p.characters))
        self.assertIsNone(p.visual_identities[0].reference_lock)
        p.characters[1].visual_identity_id="another"
        self.assertIn("same_face_identity_split",{i["code"] for i in issues_for(p)})
        p=facts_plan();p.story_facts.identity_relations[0].relation="different_people"
        for c in p.characters:c.visual_identity_id="inside";c.shared_identity_confirmed=True
        self.assertIn("identity_merge_without_evidence",{i["code"] for i in issues_for(p)})

    def test_wrong_outfit_prop_owner_and_unexplained_transfer_are_found(self):
        p=facts_plan();p.shots[1].characters[0].outfit_id="dry"
        self.assertIn("shot_state_mismatch",{i["code"] for i in issues_for(p)})
        p=facts_plan();p.shots[0].continuity.changes=[]
        self.assertIn("unapproved_state_change",{i["code"] for i in issues_for(p)})
        p=facts_plan();p.shots[0].continuity.start.prop_owners["key"]="outside"
        self.assertIn("prop_owner_fact_mismatch",{i["code"] for i in issues_for(p)})

    def test_event_order_and_justified_time_jump(self):
        p=facts_plan();p.shots[1].continuity.event_ids=["handoff"];p.shots[0].continuity.event_ids=["raise"]
        self.assertIn("event_order",{i["code"] for i in issues_for(p)})
        p=facts_plan();p.shots[1].continuity.start.prop_states["key"]="断裂";p.shots[1].continuity.end.prop_states["key"]="断裂"
        self.assertIn("continuity_break",{i["code"] for i in issues_for(p)})
        p.shots[1].continuity.time_transition="jump"
        self.assertIn("time_jump_unjustified",{i["code"] for i in issues_for(p)})
        p.shots[1].continuity.transition_evidence=__import__('manju_agent.story',fromlist=['Claim']).Claim(basis="creative",note="一年之后")
        approve_semantics(p);self.assertEqual(issues_for(p),[])

    def test_voiceover_is_not_a_missing_on_screen_speaker(self):
        from manju_agent.models import Dialogue
        from manju_agent.story import StoryLine
        p=facts_plan();p.dialogue=[Dialogue(line_id="L1",speaker_id="outside",text="她递来钥匙",delivery="voiceover")]
        p.story_facts.dialogue=[StoryLine(line_id="L1",speaker_id="outside",text="她递来钥匙",delivery="voiceover",provenance={"basis":"creative","note":"旁白"})]
        p.shots[0].dialogue_ids=["L1"];approve_semantics(p);self.assertEqual(issues_for(p),[])
        p.dialogue[0].delivery=p.story_facts.dialogue[0].delivery="on_screen"
        self.assertIn("speaker_missing",{i["code"] for i in issues_for(p)})

    def test_changed_language_requires_semantic_review_before_any_dispatch(self):
        with temporary_workspace() as f:
            p=facts_plan();p.shots[0].positive_prompt="Replace her face with a different man."
            called=[];prod=Production(Path(f),Settings(),simulated=True,image_provider=lambda *a:called.append(a))
            try:
                with self.assertRaises(AgentError) as got:asyncio.run(prod.render(p,static_only=True,no_voice=True))
                self.assertEqual(got.exception.problem["code"],"semantic_review_stale");self.assertEqual(called,[])
                self.assertEqual(prod.store.problem_records(p.project_id)[0]["category"],"review_inconclusive")
            finally:prod.close()

    def test_migration_preserves_original_locks_and_blocks_missing_continuity(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);p=pin(root,store,facts_plan());p.story_facts=None;p.semantic_review=None
            p.shots[0].continuity=None
            source=root/"old.json";facts=root/"facts.json";out=root/"new.json"
            write_json(source,p.model_dump());original=source.read_bytes();write_json(facts,facts_plan().story_facts.model_dump())
            r=migrate(source,facts,out);new=Plan.model_validate(read_json(out))
            self.assertEqual(source.read_bytes(),original);self.assertEqual(new.visual_identities,p.visual_identities)
            self.assertEqual(new.shots[0].positive_prompt,p.shots[0].positive_prompt)
            self.assertIn("continuity_missing",{i["code"] for i in r["issues"]})
            with self.assertRaises(AgentError):migrate(source,facts,source)

    def test_manual_review_cannot_override_known_structural_or_semantic_error(self):
        with temporary_workspace() as f:
            root=Path(f);p=facts_plan();p.shots[0].continuity.changes=[];source=root/"p.json";write_json(source,p.model_dump())
            with self.assertRaises(AgentError):review_manually(source,root/"out.json","检查过了")
            p=facts_plan();p.semantic_review=SemanticReview(decision="blocked",issues=[{"code":"face_contradiction","expected":"同脸","evidence":"提示词换脸"}],requirements_hash=requirements(p))
            write_json(source,p.model_dump())
            with self.assertRaises(AgentError) as got:review_manually(source,root/"out.json","忽略问题")
            self.assertEqual(got.exception.problem["code"],"manual_review_known_error")


def trim(value, schema):
    if isinstance(value,dict):return {k:trim(v,schema["properties"][k]) for k,v in value.items() if k in schema.get("properties",{})}
    if isinstance(value,list):return [trim(v,schema["items"]) for v in value]
    return value


class PlanningBoundaryTests(unittest.TestCase):
    def client(self, replies):
        called=[];settings=Settings().aliyun;settings.llm_model="fixture";settings.base_url="https://fixture/api/v1"
        def call(**kw):
            called.append(kw);value=next(replies)
            if isinstance(value,Exception):raise value
            return {"status_code":200,"request_id":"fixture","output":{"choices":[{"message":{"content":json.dumps(value,ensure_ascii=False)}}]}}
        client=AliyunClient(settings,call=call);client.ready=lambda *a:None
        return client,called
    def replies(self, *, inject=False, review=None):
        p=facts_plan();f=p.story_facts.model_dump(exclude={"source_text","source_sha256","version"})
        writer=trim(p.model_dump(),generation_schema(p.story_facts))
        if inject:writer["characters"][0]["visual_identity_id"]="made_up"
        return iter([f,writer,review or {"decision":"pass","issues":[],"note":"独立语义审查替身"}])

    def test_facts_precede_plan_and_independent_semantic_review_receipts_recover(self):
        with temporary_workspace() as f:
            c,calls=self.client(self.replies());folder=Path(f)
            p=c.plan(SOURCE,"facts-test",30,"9:16",10,folder)
            self.assertEqual(len(calls),3);self.assertEqual(p.semantic_review.actor,"cloud_reviewer")
            self.assertIn("identity_relations",calls[1]["messages"][1]["content"][0]["text"])
            self.assertEqual(c.plan(SOURCE,"facts-test",30,"9:16",10,folder).model_dump(),p.model_dump())
            self.assertEqual(len(calls),3)

    def test_writer_cannot_fabricate_identity_or_asset_operations(self):
        with temporary_workspace() as f:
            c,calls=self.client(self.replies(inject=True))
            with self.assertRaises(AgentError) as got:c.plan(SOURCE,"facts-test",30,"9:16",10,Path(f))
            self.assertEqual(got.exception.problem["code"],"planning_operational_field");self.assertEqual(len(calls),2)

    def test_cloud_semantic_error_is_not_local_model_limitation(self):
        with temporary_workspace() as f:
            c,calls=self.client(self.replies(review={"decision":"uncertain","issues":[{"code":"identity_uncertain","objects":["outside"],"expected":"同脸","evidence":"无法确定指代"}],"note":"需要判断"}))
            with self.assertRaises(AgentError) as got:c.plan(SOURCE,"facts-test",30,"9:16",10,Path(f))
            self.assertEqual(got.exception.problem["category"],"review_inconclusive")
            self.assertEqual(got.exception.problem["attribution"],"undetermined");self.assertEqual(len(calls),3)

    def test_unknown_story_call_is_not_blindly_repeated_after_restart(self):
        with temporary_workspace() as f:
            c,calls=self.client(iter([UnknownSubmission("lost")]))
            with self.assertRaises(UnknownSubmission):c.plan(SOURCE,"facts-test",30,"9:16",10,Path(f))
            with self.assertRaises(UnknownSubmission):c.plan(SOURCE,"facts-test",30,"9:16",10,Path(f))
            self.assertEqual(len(calls),1)


class SubmissionContractTests(unittest.TestCase):
    def test_independent_fake_transport_sees_shared_face_and_distinct_dry_wet_slots(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);plan=pin(root,store,facts_plan());wf=Workflow(ROOT/"workflows/reference-image.json")
            uploads=[];graphs=[];current_pid=None
            face=Path(store.library_asset("same_face",1)["path"]).read_bytes()
            dry=Path(store.library_asset("dry",1)["path"]).read_bytes();wet=Path(store.library_asset("wet",1)["path"]).read_bytes()
            def transport(req):
                nonlocal current_pid
                if req.url.path=="/queue":return httpx.Response(200,json={})
                if req.url.path=="/history":return httpx.Response(200,json={})
                if req.url.path=="/upload/image":
                    body=req.content;label="face" if face in body else "dry" if dry in body else "wet" if wet in body else "unknown"
                    uploads.append(label);return httpx.Response(200,json={"name":f"server-{len(uploads)}.png"})
                if req.url.path=="/prompt":
                    body=json.loads(req.content);graphs.append(body["prompt"]);current_pid="p"+str(len(graphs));return httpx.Response(200,json={"prompt_id":current_pid})
                if req.url.path.startswith("/history/"):return httpx.Response(200,json={current_pid:{"status":{"completed":True},"outputs":{"save":{"images":[{"filename":"output.png"}]}}}})
                if req.url.path=="/view":return httpx.Response(200,content=dry)
                return httpx.Response(404)
            client=ComfyClient(Settings().comfyui,store,httpx.MockTransport(transport))
            try:
                for shot in plan.shots:
                    items=resolve(root,store,shot.image_references,media_type="image")
                    contract=image_contract(plan,shot,wf,items,shot.positive_prompt)
                    jid=store.ensure(plan.project_id,"r","image",shot.shot_id,image_payload(Settings(),plan,shot,wf,items))
                    out=root/shot.shot_id
                    result=client.run(jid,wf,{"prompt":contract["prompt"],"seed":1,"aspect_ratio":"9:16","megapixels":.5},out,references=[Path(i["path"]) for i in items])
                    audit=read_json(out/"submission.json")
                    self.assertEqual(audit["outputs"][0]["sha256"],file_hash(Path(result["path"])))
                    self.assertEqual(audit["prompt_id"],current_pid)
                # Expected input order is authored independently of input_map/build.
                self.assertEqual(uploads,["face","dry","face","wet"])
                for index,g in enumerate(graphs):
                    self.assertEqual(g["positive"]["inputs"]["image1"],["ref1",0])
                    self.assertEqual(g["positive"]["inputs"]["image2"],["ref2",0])
                    self.assertEqual(g["negative"]["inputs"]["image1"],["ref1",0])
                    self.assertEqual(g["ref1"]["inputs"]["image"],f"server-{index*2+1}.png")
                    self.assertEqual(g["ref2"]["inputs"]["image"],f"server-{index*2+2}.png")
                    self.assertNotIn("image3",g["positive"]["inputs"])
                    self.assertIn("干燥" if index==0 else "湿透",g["positive"]["inputs"]["prompt"])
            finally:client.close()

    def test_wrong_outfit_prop_reference_and_workflow_order_fail_before_submission(self):
        p=facts_plan();shot=p.shots[0]
        for kind,target in (("outfit","wet"),("prop","missing")):
            with self.subTest(kind=kind),self.assertRaises(AgentError) as got:
                validate_targets(p,shot,[{"asset_id":"bad","purpose":kind,"target_id":target}])
            self.assertEqual(got.exception.problem["code"],"reference_wrong_target")
        w=Workflow(ROOT/"workflows/reference-image.json")
        w.graph["positive"]["inputs"]["image2"]=["ref1",0]
        with self.assertRaises(AgentError):w.require_reference_count(2)
        w=Workflow(ROOT/"workflows/h3-ref2va.json");w.graph["143:131"]["inputs"]["ref_images.ref_image_2"]=["agent_ref_1",0]
        with self.assertRaises(AgentError) as got:w.require_media_slots("reference",2)
        self.assertEqual(got.exception.problem["category"],"execution_mapping")

    def test_missing_tampered_capacity_and_unsupported_route_have_zero_dispatch(self):
        for fault in ("missing","tampered","overflow","workflow"):
            with self.subTest(fault=fault),temporary_workspace() as f:
                root=Path(f);p=Production(root,Settings(),simulated=True,image_provider=lambda *a:self.fail("unexpected dispatch"))
                try:
                    plan=pin(root,p.store,facts_plan())
                    if fault in {"missing","tampered"}:
                        path=Path(p.store.library_asset("same_face",1)["path"])
                        path.unlink() if fault=="missing" else path.write_bytes(b"tamper")
                    elif fault=="overflow":
                        plan.visual_identities[0].supplemental=[make_lock(root,p.store,add_asset(root,p.store,"side"),"character"),make_lock(root,p.store,add_asset(root,p.store,"full"),"character")]
                    else:
                        p.simulated=False;p.settings.comfyui.reference_image_workflow="workflows/local-image.json";shutil.copytree(ROOT/"workflows",root/"workflows")
                        p.media.doctor=lambda:{"subtitle_filter":True,"h264_encoder":True,"font_file_exists":True}
                        p.comfy.preflight=lambda *a:None
                    with self.assertRaises(AgentError):asyncio.run(p.render(plan,no_voice=True,static_only=True))
                    self.assertEqual(p.store.quality_attempts(plan.project_id,"image"),0)
                finally:p.close()

    def test_tail_capacity_reserves_actual_first_frame_before_image_dispatch(self):
        with temporary_workspace() as f:
            root=Path(f);p=Production(root,Settings(),simulated=True,image_provider=lambda *a:self.fail("dispatch"))
            try:
                plan=pin(root,p.store,facts_plan());plan.story_facts=None;plan.semantic_review=None
                shot=plan.shots[0];shot.characters.append(ShotCharacter(character_id="outside",outfit_id="wet"))
                shot.workflow_kind="image_to_video";shot.video_mode="first_last";shot.end_frame_prompt="Close the door."
                p.media.doctor=lambda:{"subtitle_filter":True,"h264_encoder":True,"font_file_exists":True}
                with self.assertRaises(AgentError) as got:asyncio.run(p.render(plan,no_voice=True))
                self.assertEqual(got.exception.problem["code"],"tail_reference_capacity")
            finally:p.close()

    def test_duration_resolution_and_original_audio_policy_are_explicit(self):
        p=facts_plan();shot=p.shots[0];w=Workflow(ROOT/"workflows/local-video.json");settings=Settings()
        shot.native_audio="duck"
        with self.assertRaises(AgentError) as got:validate_video(p,shot,w,[],4.5,settings,voice_active=True)
        self.assertEqual(got.exception.problem["code"],"native_audio_conflict")
        shot.native_audio="mute"
        with self.assertRaises(AgentError):validate_video(p,shot,w,[],9,settings)
        settings.comfyui.megapixels=1
        with self.assertRaises(AgentError):validate_video(p,shot,w,[],4.5,settings)

    def test_swapped_or_omitted_actual_reference_never_uploads_or_posts(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);p=pin(root,store,facts_plan());s=p.shots[0];w=Workflow(ROOT/"workflows/reference-image.json")
            refs=resolve(root,store,s.image_references,media_type="image");payload=image_payload(Settings(),p,s,w,refs)
            jid=store.ensure(p.project_id,"r","image",s.shot_id,payload)
            calls=[]
            def fake(req):
                calls.append((req.method,req.url.path));return httpx.Response(200,json={})
            client=ComfyClient(Settings().comfyui,store,httpx.MockTransport(fake))
            try:
                values={"prompt":payload["compiled_prompt"],"seed":1,"aspect_ratio":"9:16","megapixels":.5}
                for paths,code in (([Path(i["path"]) for i in reversed(refs)],"submitted_reference_mismatch"),([Path(refs[0]["path"])],"submitted_media_missing")):
                    with self.assertRaises(AgentError) as got:client.run(jid,w,values,root/"out",references=paths)
                    self.assertEqual(got.exception.problem["code"],code)
                self.assertFalse(any(method=="POST" for method,path in calls))
            finally:client.close()

    def test_generated_tail_selects_end_outfit_not_opening_outfit(self):
        from manju_agent.character_lock import endpoint_references
        from manju_agent.models import Outfit
        from manju_agent.story import Change
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);p=pin(root,store,facts_plan());s=p.shots[0]
            p.characters[0].outfits.append(Outfit(outfit_id="after_wet",description="白毛衣",state="湿透",reference_lock=make_lock(root,store,add_asset(root,store,"after_wet","outfit","yellow"),"outfit")))
            s.continuity.end.outfits["inside"]="after_wet"
            s.continuity.changes.append(Change(field="outfit",target_id="inside",before="dry",after="after_wet",provenance={"basis":"creative","note":"镜内淋雨"}))
            end,items=endpoint_references(root,store,p,s)
            self.assertEqual(end.characters[0].outfit_id,"after_wet")
            self.assertEqual([i["asset_id"] for i in items],["same_face","after_wet"])
            self.assertEqual(s.characters[0].outfit_id,"dry")


class AcceptanceValidityTests(unittest.TestCase):
    def test_cannot_borrow_another_jobs_pass_even_if_the_bytes_match(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);a,path=generated(store,root,logical="a");b,other=generated(store,root,logical="b")
            report=record(store,a,{}, {},scope="video_visual",status="passed",actor="fixture")
            down=store.ensure("facts-test","r","clip","s1",{},[b])
            attach(store,down,b,report)
            with self.assertRaises(AgentError) as got:store.begin(down)
            self.assertEqual(got.exception.problem["code"],"dependency_acceptance_stale")

    def test_local_failure_with_known_prompt_recovers_without_a_new_submission(self):
        with temporary_workspace() as f:
            root=Path(f);b=io.BytesIO();Image.new("RGB",(90,160),"red").save(b,format="PNG")
            calls=[]
            def fake(req):
                calls.append((req.method,req.url.path))
                if req.url.path=="/history/known":return httpx.Response(200,json={"known":{"status":{"completed":True},"outputs":{"9":{"images":[{"filename":"output.png"}]}}}})
                if req.url.path=="/view":return httpx.Response(200,content=b.getvalue())
                raise AssertionError(str(req.url))
            p=Production(root,Settings(),comfy_transport=httpx.MockTransport(fake));p.retry_failed=True
            try:
                w=Workflow(ROOT/"workflows/local-image.json")
                jid=p.store.ensure("facts-test","r","image","s1",{"prompt":"test"})
                p.store.begin(jid);p.store.update(jid,"failed",prompt_id="known",error="local decoder interrupted")
                asyncio.run(p.execute(jid,lambda directory:p.comfy.run(jid,w,{"prompt":"test"},directory),p.gpu_slot,external="comfy"))
                self.assertFalse(any(method=="POST" for method,path in calls));self.assertEqual(p.store.get(jid)["attempts"],1)
                self.assertEqual(p.store.get(jid)["prompt_id"],"known")
            finally:p.close()

    def test_derived_outfit_from_an_old_face_version_is_not_silently_bound(self):
        from manju_agent.references import import_asset
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);p=pin(root,store,facts_plan());face=p.visual_identities[0].reference_lock
            content=Path(store.library_asset("dry",1)["path"]).read_bytes()
            item=import_asset(root,store,asset_id="derived_dry",name="derived",kind="outfit",description="干燥白毛衣",content=content,suffix=".png",identity_origin={"asset_id":face.reference.asset_id,"version":face.reference.version,"sha256":face.sha256})
            p.characters[0].outfits[0].reference_lock=make_lock(root,store,AssetRef(asset_id=item["asset_id"],version=1,purpose="outfit"),"outfit")
            bind(root,store,p)
            new=add_asset(root,store,"same_face","character","yellow")
            p.visual_identities[0].reference_lock=make_lock(root,store,new,"character")
            with self.assertRaisesRegex(AgentError,"另一身份版本"):bind(root,store,p)

    def test_same_job_id_new_video_invalidates_old_pass_and_old_manual_choice(self):
        with temporary_workspace() as f:
            h=VideoHarness(Path(f),[VIDEO_PASS,VIDEO_REVIEW])
            try:
                h.run();old=h.report();job=h.p.store.get(old["source_job"]);path=Path(job["result"]["path"])
                path.write_bytes(b"a different valid fake video");h.p.store.update(job["job_id"],"succeeded",result={"path":str(path),"files":[artifact(path)]})
                with self.assertRaises(AgentError):asyncio.run(VideoQuality(h.p,h.plan,digest(h.plan.model_dump())[:20]).run_shot(h.plan.shots[0],job["job_id"],lambda *a:self.fail("redo")))
                new=h.report();self.assertNotEqual(old["run_id"],new["run_id"]);self.assertEqual(new["status"],"needs_review");self.assertEqual(len(h.reviews),2)
                self.assertFalse(current(h.p.store,old["assessment"]))
            finally:h.close()

    def test_dependency_needs_adoption_even_when_upstream_succeeded(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);up,path=generated(store,root)
            with self.assertRaises(AgentError) as got:require_manual(store,up,{"face":"v1"},{"scope":"manual"},scope="video_visual")
            token=got.exception.problem["evidence"]["token"]
            store.revision("facts-test","r",root/"plan.json")
            pending=store.pending_assessments("facts-test")
            self.assertEqual(pending[0]["output_path"],str(path))
            self.assertTrue(pending[0]["output_matches_binding"])
            down=store.ensure("facts-test","r","clip","s1",{"source":"A"},[up]);store.gate(down,up,file_hash(path),token)
            with self.assertRaises(AgentError):store.begin(down)
            adopted=adopt_token(store,token);store.begin(down)
            path.write_bytes(b"B");store.update(up,"succeeded",result={"path":str(path),"files":[artifact(path)]})
            self.assertFalse(current(store,adopted))
            with self.assertRaises(AgentError):store.begin(down)
            with self.assertRaises(AgentError):adopt_token(store,token)
            store.put_assessment({**adopted,"status":"needs_review"})
            self.assertFalse(store.pending_assessments("facts-test")[0]["output_matches_binding"])

    def test_same_id_changed_candidate_cannot_be_adopted_using_old_comparison(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            root=Path(f);plan=locked(root,store);shot=plan.shots[0]
            jid,path=generated(store,root,kind="image",logical=shot.shot_id)
            b=io.BytesIO();Image.new("RGB",(90,160),"red").save(b,format="PNG");path.write_bytes(b.getvalue())
            store.update(jid,"succeeded",result={"path":str(path),"files":[artifact(path)]})
            # Adjust the fixture project to its owned test asset directory.
            plan.project_id="facts-test"
            report=report_for(root,store,Settings(),plan,shot,jid)
            Image.new("RGB",(90,160),"blue").save(path,format="PNG")
            store.update(jid,"succeeded",result={"path":str(path),"files":[artifact(path)]})
            with self.assertRaises(AgentError) as got:adopt(root,store,plan,shot,report,jid)
            self.assertEqual(got.exception.problem["code"],"adoption_stale")

    def test_content_requirements_policy_and_workflow_all_bind_acceptance(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            jid,path=generated(store,Path(f),payload={"workflow_hash":"wf1"})
            a=record(store,jid,{"identity":"face-v1"},{"vision_model":"vl1"},scope="video_visual",status="passed",actor="fixture")
            b=record(store,jid,{"identity":"face-v2"},{"vision_model":"vl1"},scope="video_visual",status="passed",actor="fixture")
            c=record(store,jid,{"identity":"face-v1"},{"vision_model":"vl2"},scope="video_visual",status="passed",actor="fixture")
            self.assertEqual(len({a["token"],b["token"],c["token"]}),3)
            path.write_bytes(b"changed");self.assertFalse(current(store,a))

    def test_unused_outfit_and_voice_edit_do_not_redraw_unaffected_shots(self):
        with temporary_workspace() as f,contextlib.closing(Store(Path(f)/"state.db")) as store:
            from manju_agent.models import Outfit
            root=Path(f);p=pin(root,store,facts_plan());w=Workflow(ROOT/"workflows/reference-image.json")
            def inputs():return [digest(image_payload(Settings(),p,s,w,resolve(root,store,s.image_references,media_type="image"))) for s in p.shots]
            before=inputs();p.characters[0].voice_id="new_voice"
            p.characters[0].outfits.append(Outfit(outfit_id="unused",description="红衣",state="新衣"))
            self.assertEqual(before,inputs())
            p.shots[0].positive_prompt+=" closer shot";after=inputs()
            self.assertNotEqual(before[0],after[0]);self.assertEqual(before[1],after[1])

    def test_affected_review_changes_do_not_redraw_episode_or_borrow_old_pass(self):
        with temporary_workspace() as f:
            h=Harness(Path(f),[PASS]*8)
            try:
                h.run();old=h.reports();h.plan.shots[0].positive_prompt+=" closer view"
                h.run();new=h.reports()
                self.assertEqual(len(h.generations),4);self.assertEqual(len(h.calls),4)
                self.assertNotEqual(old["S001"]["run_id"],new["S001"]["run_id"])
                self.assertEqual(old["S002"]["run_id"],new["S002"]["run_id"])
            finally:h.close()

    def test_provider_output_hash_is_recomputed_from_real_file(self):
        with temporary_workspace() as f:
            p=Production(Path(f),Settings(),simulated=True)
            try:
                jid=p.store.ensure("facts-test","r","image","s1",{})
                def fake(directory):
                    # The hash boundary now also requires a real decodable image.
                    path=directory/"image.png";Image.new("RGB",(90,160),"red").save(path)
                    return {"path":str(path),"files":[{"path":str(path),"sha256":"0"*64}]}
                result=asyncio.run(p.execute(jid,fake,p.gpu_slot))
                self.assertEqual(result["files"][0]["sha256"],file_hash(Path(result["path"])))
            finally:p.close()


if __name__=="__main__":unittest.main()
