"""Stage-three deterministic faults; no paid model or GPU generation."""
import json
import time
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from pydantic import ValidationError
from manju_agent.models import VideoSamplingSettings
from manju_agent.sampling import choose
from manju_agent.visual_audit import validate,SubjectEvidence
from manju_agent.director import VisualVerdict
from manju_agent.validation_budget import ValidationBudget,ValidationLimits
from manju_agent.util import AgentError,UnknownSubmission
from test_pipeline import temporary_workspace
from manju_agent.util import write_json,read_json,digest
from manju_agent.media import artifact


class RejectedFollowupTests(unittest.TestCase):
    def proof(self,root):
        folder=root/'attempt-1';folder.mkdir()
        write_json(folder/'submission.json',{'job_id':'failed','prompt_id':None})
        write_json(folder/'submission-error.json',{'error':{'type':'prompt_outputs_failed_validation'}})
        return folder/'submission-error.json'

    def test_release_unused_followups_preserves_failed_attempt_and_time(self):
        with temporary_workspace() as f:
            root=Path(f);proof=self.proof(root)
            b=ValidationBudget(root/'budget.db','release',ValidationLimits(cloud_calls=2,vision_calls=1,writer_calls=1,image_tasks=1,gpu_seconds=60))
            try:
                key='dispatch:failed:1:0';b.claim(key,'image',followup=True)
                original=b.db.execute('SELECT costs FROM validation_attempts WHERE key=?',(key,)).fetchone()[0]
                b.finish(key,state='failed',elapsed=2)
                after=b.release_rejected_followups(key,proof)
                self.assertEqual(after['reserved']['image_tasks'],1);self.assertEqual(after['reserved']['gpu_seconds'],2)
                self.assertEqual(after['reserved']['vision_calls'],0);self.assertEqual(after['cloud_request_attempts'],0)
                self.assertEqual(b.db.execute('SELECT costs FROM validation_attempts WHERE key=?',(key,)).fetchone()[0],original)
                self.assertEqual(b.release_rejected_followups(key,proof)['reserved'],after['reserved'])
                with self.assertRaises(AgentError):b.claim('old-slot','vision',parent=key)
                b.call('fresh-slot','vision',lambda:True)
                self.assertEqual(b.snapshot()['cloud_request_attempts'],1)
            finally:b.close()

    def test_paid_failed_review_is_never_refunded(self):
        with temporary_workspace() as f:
            root=Path(f);proof=self.proof(root)
            b=ValidationBudget(root/'budget.db','release',ValidationLimits(cloud_calls=2,vision_calls=1,writer_calls=1,image_tasks=1,gpu_seconds=60))
            try:
                key='dispatch:failed:1:0';b.claim(key,'image',followup=True)
                b.claim('paid-review','vision',parent=key);b.finish('paid-review',state='failed')
                b.finish(key,state='failed',elapsed=2);s=b.release_rejected_followups(key,proof)
                self.assertEqual(s['reserved']['vision_calls'],1);self.assertEqual(s['reserved']['cloud_calls'],1)
                self.assertEqual(s['cloud_request_attempts'],1);self.assertEqual(s['states']['failed'],2)
            finally:b.close()

    def test_unknown_generation_cannot_release_followups(self):
        with temporary_workspace() as f:
            root=Path(f);proof=self.proof(root)
            b=ValidationBudget(root/'budget.db','release',ValidationLimits(cloud_calls=2,vision_calls=1,writer_calls=1,image_tasks=1,gpu_seconds=60))
            try:
                key='dispatch:failed:1:0';b.claim(key,'image',followup=True);b.finish(key,state='unknown')
                with self.assertRaises(AgentError):b.release_rejected_followups(key,proof)
                self.assertEqual(b.snapshot()['reserved']['vision_calls'],1)
            finally:b.close()


class SamplingTests(unittest.TestCase):
    def test_default_sampling_policy_survives_json_round_trip_without_invalidating_adoption(self):
        import json
        from manju_agent.models import Settings
        original=Settings();loaded=Settings.model_validate(json.loads(json.dumps(original.model_dump())))
        self.assertEqual(digest(original.quality.model_dump()),digest(loaded.quality.model_dump()))

    def test_actual_endpoints_and_high_risk_regions_are_present(self):
        result=choose(6,24,VideoSamplingSettings(),action="她转头，两个角色交叉并短暂遮挡")
        points=result["points"]
        self.assertEqual(points[0]["at"],0)
        self.assertAlmostEqual(points[-1]["at"],6-1/24,places=5)
        self.assertGreater(len(points),6)
        self.assertFalse(result["all_frames_checked"])
        self.assertTrue(result["intervals"])

    def test_problem_interval_gets_more_samples_without_dropping_baseline(self):
        policy=VideoSamplingSettings(base_frames=4,max_frames=9,interval_frames=5)
        result=choose(5,24,policy,offset=10,issues=[{"at_seconds":2,"end_seconds":2.2}])
        self.assertTrue(any("observed_problem_interval" in p["reasons"] for p in result["points"]))
        self.assertEqual(result["points"][0]["at"],10)
        self.assertLessEqual(len(result["points"]),9)

    def test_capacity_truncation_is_disclosed_and_invalid_intervals_rejected(self):
        policy=VideoSamplingSettings(base_frames=4,max_frames=4)
        self.assertTrue(choose(5,24,policy,issues=[{"at_seconds":2}])["uncovered_requested_intervals"])
        with self.assertRaises(AgentError):choose(5,24,policy,issues=[{"at_seconds":6}])
        with self.assertRaises(ValidationError):VideoSamplingSettings(base_frames=10,max_frames=9)


class VisualContractTests(unittest.TestCase):
    def test_explicit_partial_shot_reports_identity_blindspot_and_keeps_outfit_check(self):
        from manju_agent.visual_audit import contract
        from test_correctness import facts_plan
        plan=facts_plan();shot=plan.shots[0];shot.framing="手部特写"
        basis=contract(plan,shot,"image",{"inside":{"sha256":"face"},"outfit:inside/dry":{"sha256":"outfit"}})
        self.assertFalse(basis["subjects"][0]["identity_required"])
        self.assertTrue(basis["subjects"][0]["state_required"])
        value={"decision":"pass","identity_passed":None,"state_passed":True,"style_passed":True,"person_count":1,"face_visible":False,"summary":"injected hand only, face unobserved","issues":[],
            "subjects":[{"character_id":"inside","identity":"not_applicable","state":"match","visibility":"partial","position":"hand","evidence":"injected white sleeve","frame_indices":[0],"bbox":[.1,.1,.9,.9]}],
            "checks":[{"category":c,"status":"pass","evidence":"injected frame","frame_indices":[0]} for c in basis["required_checks"]]}
        validate(VisualVerdict.model_validate(value),basis,1)
        value["subjects"][0]["identity"]="match"
        with self.assertRaises(AgentError):validate(VisualVerdict.model_validate(value),basis,1)
        self.assertTrue(contract(plan,shot,"outfit",{})["subjects"][0]["identity_required"])

    def fixture(self):
        subjects=[{"character_id":cid,"identity_required":True,"identity_sha256":"original-"+cid,"state_required":True} for cid in ("a","b")]
        contract={"subjects":subjects,"required_checks":["person_count","scene","props","continuity"],"applicable_checks":{"person_count":True,"scene":True,"props":True,"continuity":True},"temporal":True}
        verdict={"decision":"pass","identity_passed":True,"state_passed":True,"style_passed":True,"person_count":2,"face_visible":True,"summary":"injected complete observations","issues":[],
                 "subjects":[{"character_id":cid,"identity":"match","state":"match","visibility":"face_visible","position":cid,"evidence":"injected observed region","frame_indices":[0,3],"bbox":[.01+i*.5,.1,.49+i*.5,.9]} for i,cid in enumerate(("a","b"))],
                 "checks":[{"category":c,"status":"pass","evidence":"injected corresponding start and end","frame_indices":[0,3]} for c in contract["required_checks"]]}
        return contract,verdict

    def test_multi_person_requires_separate_regions_and_baselines(self):
        contract,value=self.fixture()
        evidence=validate(VisualVerdict.model_validate(value),contract,4,endpoints=[0,3])
        self.assertEqual(len(evidence["subjects"]),2)
        self.assertEqual(evidence["subjects"][0]["unobserved_frame_indices"],[1,2])
        self.assertFalse(evidence["all_frames_checked"])
        value["subjects"][1]["bbox"]=value["subjects"][0]["bbox"]
        with self.assertRaises(AgentError):validate(VisualVerdict.model_validate(value),contract,4,endpoints=[0,3])

    def test_missing_person_or_whole_image_only_pass_is_rejected(self):
        contract,value=self.fixture();value["subjects"].pop()
        with self.assertRaises(AgentError):validate(VisualVerdict.model_validate(value),contract,4,endpoints=[0,3])
        value["subjects"]=[]
        with self.assertRaises(AgentError):validate(VisualVerdict.model_validate(value),contract,4,endpoints=[0,3])

    def test_occluded_or_back_view_cannot_be_asserted_same_or_different_face(self):
        _,value=self.fixture()
        for visibility in ("occluded","back_view"):
            for identity in ("match","mismatch"):
                with self.assertRaises(ValidationError):SubjectEvidence.model_validate({**value["subjects"][0],"identity":identity,"visibility":visibility})

    def test_skipped_props_fictional_frame_and_missing_endpoint_do_not_pass(self):
        for fault in ("props","frame","endpoint"):
            contract,value=self.fixture()
            if fault=="props":value["checks"][2]["status"]="not_applicable"
            elif fault=="frame":value["subjects"][0]["frame_indices"]=[99]
            else:value["checks"][3]["frame_indices"]=[0]
            with self.assertRaises(AgentError):validate(VisualVerdict.model_validate(value),contract,4,endpoints=[0,3])


class CampaignBudgetTests(unittest.TestCase):
    def test_explicit_top_up_keeps_original_caps_attempts_and_failed_charges_across_restart(self):
        with temporary_workspace() as f:
            path=Path(f)/"budget.db";base=ValidationLimits(cloud_calls=1,vision_calls=1,image_tasks=1,gpu_seconds=30)
            budget=ValidationBudget(path,"top-up",base)
            authorization={"actor":"user","explicit_approval":True,"message":"injected approval, not real account authorization"}
            try:
                def failed():raise AgentError("injected provider rejection")
                with self.assertRaises(AgentError):budget.call("first","vision",failed)
                with self.assertRaises(AgentError):budget.claim("second","vision")
                extra=ValidationLimits(cloud_calls=1,vision_calls=1,image_tasks=1)
                snapshot=budget.authorize_extension("approval-1",extra,authorization)
                self.assertEqual(snapshot["base_limits"],base.model_dump());self.assertEqual(snapshot["limits"]["cloud_calls"],2)
                self.assertEqual(snapshot["cloud_request_attempts"],1);self.assertEqual(snapshot["states"],{"failed":1})
                budget.authorize_extension("approval-1",extra,authorization)
                self.assertEqual(len(budget.snapshot()["extensions"]),1)
                with self.assertRaises(AgentError):budget.authorize_extension("approval-1",ValidationLimits(cloud_calls=10),authorization)
                self.assertEqual(budget.db.execute("SELECT limits FROM validation_limits").fetchone()[0],__import__('manju_agent.util',fromlist=['canonical']).canonical(base.model_dump()))
            finally:budget.close()
            resumed=ValidationBudget(path,"top-up",base)
            try:
                self.assertEqual(resumed.snapshot()["limits"]["cloud_calls"],2)
                resumed.call("second","vision",lambda:None)
                with self.assertRaises(AgentError):resumed.call("third","vision",lambda:None)
                self.assertEqual(resumed.snapshot()["cloud_request_attempts"],2)
                with self.assertRaises(UnknownSubmission):resumed.call("first","vision",lambda:None)
            finally:resumed.close()

    def test_model_or_missing_approval_cannot_extend_validation_budget(self):
        with temporary_workspace() as f:
            budget=ValidationBudget(Path(f)/"budget.db","top-up",ValidationLimits())
            try:
                for authorization in ({},{"actor":"agent","explicit_approval":True,"message":"model asks"},{"actor":"user","message":"ambiguous"}):
                    with self.assertRaises(AgentError):budget.authorize_extension("new",ValidationLimits(cloud_calls=10),authorization)
                self.assertEqual(budget.snapshot()["limits"]["cloud_calls"],0);self.assertEqual(budget.extensions(),[])
            finally:budget.close()

    def test_receipt_reconciliation_closes_unknown_timer_without_refunding_or_reposting(self):
        with temporary_workspace() as f:
            budget=ValidationBudget(Path(f)/"budget.db","phase3",ValidationLimits(image_tasks=2,gpu_seconds=30))
            try:
                budget.claim("dispatch:original:1:0","image");budget.finish("dispatch:original:1:0",state="unknown",elapsed=.2)
                before=budget.snapshot()['attempts'];budget.reconcile('original',state='succeeded',evidence={'prompt_id':'known receipt'})
                snapshot=budget.snapshot();self.assertEqual(snapshot['attempts'],before);self.assertEqual(snapshot['reserved']['image_tasks'],1);self.assertEqual(snapshot['states']['succeeded'],1)
                budget.claim('dispatch:next:1:0','image');self.assertEqual(budget.snapshot()['reserved']['image_tasks'],2)
            finally:budget.close()
    def test_zero_defaults_block_every_external_provider(self):
        with temporary_workspace() as f:
            budget=ValidationBudget(Path(f)/"budget.db","phase3",ValidationLimits());calls=[]
            try:
                for kind in ("vision","writer","asr","tts","image","video","upscale"):
                    with self.assertRaises(AgentError):budget.call(kind,kind,lambda:calls.append(kind))
                self.assertEqual(calls,[]);self.assertEqual(budget.snapshot()["attempts"],0)
            finally:budget.close()

    def test_failed_unknown_and_restarts_keep_counts_and_frozen_caps(self):
        with temporary_workspace() as f:
            path=Path(f)/"budget.db";limits=ValidationLimits(cloud_calls=1,vision_calls=1)
            budget=ValidationBudget(path,"phase3",limits)
            try:
                def lose():raise UnknownSubmission("injected response lost")
                with self.assertRaises(UnknownSubmission):budget.call("request-1","vision",lose)
            finally:budget.close()
            resumed=ValidationBudget(path,"phase3",limits)
            try:
                with self.assertRaises(AgentError):resumed.call("request-2","vision",lambda:None)
                with self.assertRaises(UnknownSubmission):resumed.call("request-1","vision",lambda:None)
                self.assertEqual(resumed.snapshot()["reserved"]["vision_calls"],1)
                with self.assertRaises(AgentError):ValidationBudget(path,"phase3",ValidationLimits(cloud_calls=9,vision_calls=9))
            finally:resumed.close()

    def test_atomic_bundle_holds_review_and_adoption_before_gpu_dispatch(self):
        with temporary_workspace() as f:
            budget=ValidationBudget(Path(f)/"budget.db","phase3",ValidationLimits(cloud_calls=2,vision_calls=1,writer_calls=1,image_tasks=2,gpu_seconds=30))
            try:
                budget.call("dispatch:image:1:0","image",lambda:None,followup=True)
                with self.assertRaises(AgentError):budget.claim("dispatch:other:1:0","image",followup=True)
                self.assertEqual(budget.parent_for("image","vision"),"dispatch:image:1:0")
                budget.call("review","vision",lambda:None,parent="dispatch:image:1:0")
                budget.call("adopt","writer",lambda:None,parent="dispatch:image:1:0")
                self.assertEqual(budget.snapshot()["reserved"]["cloud_calls"],2)
                self.assertEqual(budget.snapshot()["cloud_request_attempts"],2)
            finally:budget.close()

    def test_concurrent_claims_and_gpu_timeout_stop_only_next_dispatch(self):
        with temporary_workspace() as f:
            budget=ValidationBudget(Path(f)/"budget.db","phase3",ValidationLimits(cloud_calls=2,writer_calls=2,image_tasks=2,gpu_seconds=3))
            def request(n):
                try:budget.claim("m"+str(n),"writer");return True
                except AgentError:return False
            try:
                with ThreadPoolExecutor(max_workers=6) as pool:self.assertEqual(sum(pool.map(request,range(6))),2)
                budget.claim("image","image");budget.finish("image",state="succeeded",elapsed=4)
                with self.assertRaises(AgentError):budget.claim("image2","image")
                self.assertEqual(budget.snapshot()["states"]["succeeded_over_time_budget"],1)
            finally:budget.close()


class CapabilityTests(unittest.TestCase):
    def fixture(self,root):
        from manju_agent.capabilities import Catalog,VERSION
        from types import SimpleNamespace
        output=root/"real-file.png";output.write_bytes(b"actual bytes for evidence integrity")
        value={"id":"a"*32,"version":VERSION,"workflow_hash":"wf1","profile":{"references":1,"megapixels":.5,"duration":4,"input_geometry_known":True},"cases":["single_identity_pose"],"environment":{"fingerprint":"env1"},"execution":{"status":"succeeded","proof":"saved_graph_and_history_audited","mapping":"saved_input_graph_history_verified"},"technical":{"status":"passed"},"content":{"status":"independent_pass"},"artifacts":[artifact(output)]}
        catalog=Catalog(root);write_json(catalog.directory/(value['id']+'.json'),value)
        return catalog,value,SimpleNamespace(hash="wf1")

    def test_reference_count_resolution_duration_environment_workflow_never_extrapolate(self):
        with temporary_workspace() as f:
            catalog,value,wf=self.fixture(Path(f));catalog.require(wf,{"fingerprint":"env1"},value["profile"],"single_identity_pose")
            for field,v in (("references",3),("megapixels",1),("duration",8)):
                with self.assertRaises(AgentError):catalog.require(wf,{"fingerprint":"env1"},{**value['profile'],field:v},"single_identity_pose")
            for env,workflow in (("env2",wf),("env1",type(wf)(hash="wf2"))):
                with self.assertRaises(AgentError):catalog.require(workflow,{"fingerprint":env},value['profile'],"single_identity_pose")
            with self.assertRaises(AgentError):catalog.require(wf,{"fingerprint":"env1"},value['profile'],"two_independent_people")

    def test_registration_execution_or_technical_pass_does_not_authorize_content(self):
        with temporary_workspace() as f:
            catalog,value,wf=self.fixture(Path(f))
            for field,change in (("content",{"status":"not_checked"}),("execution",{"status":"succeeded","proof":"legacy_missing"}),("technical",{"status":"failed"})):
                candidate={**value,field:change};write_json(catalog.directory/(value['id']+'.json'),candidate)
                with self.assertRaises(AgentError):catalog.require(wf,{"fingerprint":"env1"},value['profile'],"single_identity_pose")

    def test_route_diagnosis_reports_missing_proof_without_approving_or_mutating_it(self):
        with temporary_workspace() as f:
            catalog,value,wf=self.fixture(Path(f));path=catalog.directory/(value['id']+'.json')
            value.update(environment={"fingerprint":None},content={"status":"not_checked"},execution={"status":"succeeded","proof":"legacy_missing","mapping":"not_recorded"})
            write_json(path,value);before=path.read_bytes()
            report=catalog.route_readiness(wf,{"fingerprint":"env1"})
            self.assertEqual(report['records'],1);self.assertEqual(report['eligible_records'],0)
            self.assertEqual(set(report['record_gaps'][0]['missing']),{'environment_not_recorded','execution_evidence_incomplete','input_mapping_not_verified','independent_content_not_passed'})
            self.assertEqual(path.read_bytes(),before)

    def test_route_readiness_does_not_replace_exact_profile_case_or_environment_gate(self):
        with temporary_workspace() as f:
            catalog,value,wf=self.fixture(Path(f))
            self.assertEqual(catalog.route_readiness(wf,{"fingerprint":"env1"})['eligible_records'],1)
            with self.assertRaises(AgentError):catalog.require(wf,{"fingerprint":"env1"},{**value['profile'],'references':3},'two_independent_people')
            report=catalog.route_readiness(wf,{"fingerprint":"env2"})
            self.assertEqual(report['eligible_records'],0)
            self.assertIn('environment_changed',report['record_gaps'][0]['missing'])

    def test_independent_annotation_and_file_tamper_invalidate_record(self):
        with temporary_workspace() as f:
            root=Path(f);catalog,value,wf=self.fixture(root);annotation=root/"independent.json"
            write_json(annotation,{"capability_id":value['id'],"output_sha256":value['artifacts'][0]['sha256'],"verdict":"pass","independent_observer":"fixture_human_annotation"})
            approved=catalog.confirm(value['id'],annotation_path=annotation,note="Injected annotation tests binding, not real model accuracy")
            self.assertTrue(catalog.current(approved));annotation.write_text("changed",encoding="utf-8");self.assertFalse(catalog.current(approved))
            with self.assertRaises(AgentError):catalog.confirm("../escape",annotation_path=annotation,note="no")
            Path(value['artifacts'][0]['path']).write_bytes(b"changed")
            with self.assertRaises(AgentError):catalog.require(wf,{"fingerprint":"env1"},value['profile'],"single_identity_pose")

    def test_simulated_provider_or_non_uuid_receipt_cannot_be_registered_real(self):
        from manju_agent.capabilities import Catalog
        from manju_agent.store import Store
        with temporary_workspace() as f:
            root=Path(f);s=Store(root/"state.db");file=root/"a.png";file.write_bytes(b"fixture")
            try:
                jid=s.ensure("p","r","image","s",{"workflow_hash":"wf"});s.begin(jid);s.update(jid,"succeeded",prompt_id="fake",result={"path":str(file),"files":[artifact(file)]})
                with self.assertRaises(AgentError):Catalog(root).record_job(s,s.get(jid),None)
            finally:s.close()


class FinalAuditTests(unittest.TestCase):
    def fixture(self,root):
        from test_correctness import facts_plan
        plan=facts_plan();audio=root/"audio.wav";audio.write_bytes(b"fixture")
        from manju_agent.models import Dialogue
        plan.dialogue=[Dialogue(line_id="line1",speaker_id=plan.characters[0].character_id,text="今晚不要开门")];plan.shots[0].dialogue_ids=["line1"]
        clips=[{"shot_id":s.shot_id,"start":i*5,"duration":5} for i,s in enumerate(plan.shots)]
        lines=[{"line_id":l.line_id,"text":l.text,"start":0,"end":1,"audio_path":str(audio)} for l in plan.dialogue]
        return plan,{"clips":clips,"dialogue":lines,"fps":24}

    def test_wrong_order_missing_duplicate_and_wrong_subtitle_text_are_detected(self):
        import copy
        from manju_agent.delivery_audit import timelines
        with temporary_workspace() as f:
            plan,base=self.fixture(Path(f));self.assertEqual(timelines(plan,base)["status"],"passed")
            for fault in ("order","missing","duplicate","text","time"):
                t=copy.deepcopy(base)
                if fault=="order":t["clips"].reverse()
                elif fault=="missing":t["dialogue"].pop()
                elif fault=="duplicate":t["dialogue"].append(t["dialogue"][0])
                elif fault=="text":t["dialogue"][0]["text"]="wrong sentence"
                else:t["dialogue"][0]["end"]=99
                self.assertEqual(timelines(plan,t)["status"],"failed",fault)

    def test_audio_duration_never_implies_content_pass_and_native_overlap_disclosed(self):
        from manju_agent.delivery_audit import timelines
        with temporary_workspace() as f:
            p,t=self.fixture(Path(f));t["clips"][0]["native_audio"]="joint.wav";report=timelines(p,t)
            self.assertEqual(report["audio_content"],"not_checked");self.assertEqual(report["lip_sync"],"not_checked");self.assertTrue(report["warnings"])

    def test_transcript_detects_missing_repeated_wrong_and_keeps_occluded_alignment_uncertain(self):
        from manju_agent.speech_audit import compare
        expected=[{"line_id":"a","start":0,"end":2,"text":"今晚不要开门"}]
        for text,status in (("今晚不要开门。","matched"),("今晚不要开门今晚不要开门","repeated"),("现在打开门","different_or_alignment_uncertain"),("","missing")):
            value=compare(expected,[{"begin_time":0,"end_time":1900,"text":text}]);self.assertEqual(value["lines"][0]["status"],status)
        with self.assertRaises(AgentError):compare(expected,[{"begin_time":float('nan'),"end_time":2000,"text":"a"}])

    def test_real_cpu_sampling_and_black_frame_detection_without_inference(self):
        from manju_agent.models import Settings
        from manju_agent.media import Media
        from manju_agent.sampling import extract
        from manju_agent.delivery_audit import audit
        from manju_agent.demo import demo_plan
        with temporary_workspace() as f:
            root=Path(f);settings=Settings();settings.media.width=160;settings.media.height=284;media=Media(settings.media)
            source=root/"black.mp4";media.run(["-f","lavfi","-i","color=c=black:s=160x284:r=24:d=1","-an","-c:v","libx264","-pix_fmt","yuv420p",str(source)])
            frames,coverage=extract(media,source,root/"samples",settings.quality.video_sampling,action="turn and occlusion")
            self.assertEqual(coverage["scope"],"selected_frames_only");self.assertEqual(frames[0]["relative_at"],0);self.assertAlmostEqual(frames[-1]["relative_at"],23/24,places=6)
            p=demo_plan();p.shots=p.shots[:1];p.dialogue=[];p.shots[0].dialogue_ids=[]
            clip={"shot_id":p.shots[0].shot_id,"path":str(source),"start":0,"duration":1}
            result=media.export([clip],[],root/"export",p.title,preview=True,simulated=True)
            report=audit(media,p,Path(result['path']),root/"export",no_voice=True)["report"]
            self.assertEqual(report["status"],"needs_review");self.assertTrue(report["black_intervals"]["intervals"]);self.assertFalse(report["encoded_order"]["all_frames_checked"])


class ProviderGuardTests(unittest.TestCase):
    def test_decision_sdk_scoped_budget_rejection_is_known_unsubmitted(self):
        import asyncio
        from manju_agent.engine import Production
        from manju_agent.models import Settings
        from manju_agent.director import Director
        from test_correctness import facts_plan
        with temporary_workspace() as f:
            root=Path(f);settings=Settings();settings.quality.vision_model="fixture-vision";settings.aliyun.llm_model="fixture-writer"
            budget=ValidationBudget(root/"budget.db","phase3",ValidationLimits());p=Production(root,settings,validation_budget=budget);calls=[]
            p.aliyun.ready=lambda *a:None;p.aliyun._call=lambda **kw:calls.append(kw);d=Director(p)
            try:
                from manju_agent.director_budget import Budget
                d.plan=facts_plan();d.budget=Budget(p.store,d.plan.project_id,settings.autonomy)
                d.directory=root/'projects'/d.plan.project_id/'director/test';d.directory.mkdir(parents=True)
                d.report={"snapshot_hash":digest(d.plan.model_dump()),"exceptions":[]};d.install(p)
                obs={"stage":"image","target_id":"s1","evidence_ids":["fixture"],"candidate_id":None,"failed_recipes":[]}
                with self.assertRaises(AgentError) as got:asyncio.run(d.decision(obs,["supplement_evidence","stop"]))
                self.assertEqual(got.exception.problem['code'],'validation_budget_exhausted');self.assertEqual(calls,[])
                marker=next((root/'projects').rglob('decision-request.json'));self.assertEqual(read_json(marker)['state'],'not_submitted')
            finally:p.close();budget.close()

    def test_sampling_policy_invalidates_reviews_without_resubmitting_gpu(self):
        from test_director import Harness
        with temporary_workspace() as f:
            h=Harness(Path(f))
            try:
                h.run(keyframes_only=True);before=len(h.generations);reviews=len(h.reviews)
                h.d.production_settings.quality.video_sampling.base_frames=10
                h.run(keyframes_only=True)
                self.assertEqual(len(h.generations),before);self.assertGreater(len(h.reviews),reviews)
            finally:h.close()

    def test_production_real_adapter_zero_budget_blocks_before_sdk_or_gpu_handler(self):
        import asyncio
        from manju_agent.engine import Production
        from manju_agent.models import Settings
        with temporary_workspace() as f:
            root=Path(f);budget=ValidationBudget(root/"budget.db","phase3",ValidationLimits());p=Production(root,Settings(),validation_budget=budget);calls=[]
            try:
                for external,kind in (("vision","director_review"),("comfy","image"),("tts","tts")):
                    payload={"text":"hello","workflow_hash":"unregistered"};jid=p.ensure("validation-case","r",kind,kind,payload,[])
                    def handler(directory):
                        if external=="vision":return p.aliyun.call(model="fake",messages=[])
                        calls.append(external);return {}
                    with self.assertRaises(AgentError):asyncio.run(p.execute(jid,handler,p.api_slots,external=external))
                self.assertEqual(calls,[]);self.assertEqual(budget.snapshot()["attempts"],0)
            finally:p.close();budget.close()

    def test_uncertified_routes_are_observational_and_real_configuration_errors_still_block(self):
        from test_director import Harness
        from manju_agent.capabilities import precheck
        from unittest.mock import patch
        with temporary_workspace() as f:
            h=Harness(Path(f));h.p.simulated=False
            h.d.plan=h.plan;h.d.report={}
            try:
                with patch("manju_agent.capabilities.environment",return_value={"fingerprint":"fixture-env"}):
                    precheck(h.d,keyframes_only=True)
                self.assertFalse(h.generations);self.assertFalse(h.decisions)
                self.assertEqual(h.d.report['route_readiness']['reference']['eligible_records'],0)
                # A missing node/model is still rejected, independently of certificates.
                with patch("manju_agent.capabilities.environment",side_effect=AgentError('missing model',code='comfy_missing_model')):
                    with self.assertRaises(AgentError) as got:precheck(h.d,keyframes_only=True)
                self.assertEqual(got.exception.problem['code'],'comfy_missing_model')
                h.d.production_settings.comfyui.reference_image_workflow='workflows/local-image.json'
                with patch('manju_agent.capabilities.environment') as inspect:
                    with self.assertRaises(AgentError) as got:precheck(h.d,keyframes_only=True)
                self.assertEqual(got.exception.problem['code'],'workflow_capability');inspect.assert_not_called()
            finally:h.close()

    def test_legacy_certificate_block_resumes_same_snapshot_without_resetting_budget_or_history(self):
        from test_director import Harness
        with temporary_workspace() as f:
            h=Harness(Path(f))
            try:
                h.run(keyframes_only=True);before=len(h.generations);reviews=len(h.reviews)
                counts=h.d.budget.snapshot()['submitted'];directory=h.d.directory
                original={'code':'capability_route_unverified','message':'saved old block','objects':['reference']}
                h.d.persist(stage='blocked',result_state='blocked',last_problem=original)
                h.run(keyframes_only=True)
                self.assertEqual(h.d.directory,directory);self.assertEqual(len(h.generations),before);self.assertEqual(len(h.reviews),reviews)
                self.assertEqual(h.d.budget.snapshot()['submitted'],counts)
                self.assertEqual(h.d.report['result_state'],'keyframes_complete')
                self.assertEqual(h.d.report['historical_blocks'],[original]);self.assertNotIn('last_problem',h.d.report)
                h.run(keyframes_only=True);self.assertEqual(h.d.report['historical_blocks'],[original])
            finally:h.close()


if __name__=="__main__":unittest.main()
