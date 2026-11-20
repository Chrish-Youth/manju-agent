import asyncio
import contextlib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from manju_agent.capabilities import Catalog, VERSION as CAPABILITY_VERSION, actual_profile, profile, require_job
from manju_agent.demo import demo_plan
from manju_agent.director import Director, CALL, settings_fingerprint
from manju_agent.director_budget import Budget
from manju_agent.engine import Production
from manju_agent.media import artifact
from manju_agent.models import Settings
from manju_agent.references import import_asset
from manju_agent.speech_audit import compare, recognition_attempts, run as audit_speech
from manju_agent.util import AgentError, digest, read_json, write_json
from manju_agent.validation_budget import ValidationBudget, ValidationLimits
from test_pipeline import temporary_workspace


class CapabilityDispatchTests(unittest.TestCase):
    @contextlib.contextmanager
    def fixture(self, mode, tail="generated"):
        with temporary_workspace(prefix="review-fix-") as directory:
            root=Path(directory); p=Production(root,Settings()); plan=demo_plan()
            first,last=root/"first.png",root/"last.png"
            Image.new("RGB",(180,320),"blue").save(first)
            Image.new("RGB",(360,640),"green").save(last)
            def completed(kind,path):
                jid=p.ensure(plan.project_id,"r",kind,plan.shots[0].shot_id,{"path":str(path)})
                p.store.begin(jid);p.store.update(jid,"succeeded",result={"path":str(path),"files":[artifact(path)]})
                return jid
            keyframe=completed("image",first);deps=[keyframe];refs=[]
            if mode=="first_last":
                if tail=="generated":deps.append(completed("end_frame",last))
                else:
                    item=import_asset(root,p.store,asset_id="fixed_tail",name="tail",kind="end_frame",description="offline fixture",content=last.read_bytes(),suffix=".png")
                    refs=[{**item,"purpose":"end_frame","target_id":plan.shots[0].shot_id}]
                    if tail=="asset_dependency":deps.append(completed("end_frame_asset",Path(item["path"])))
                    # A newer library version must never replace the pinned v1.
                    newer=root/"newer.png";Image.new("RGB",(540,960),"red").save(newer)
                    import_asset(root,p.store,asset_id="fixed_tail",name="newer",kind="end_frame",description="newer fixture",content=newer.read_bytes(),suffix=".png")
            payload={"workflow_hash":"fixture-workflow","mode":mode,"keyframe_job":keyframe,
                     "first_frame_sha256":artifact(first)["sha256"],"last_frame_sha256":artifact(last)["sha256"] if mode=="first_last" else None,
                     "references":refs,"duration":4,"megapixels":.1,"aspect_ratio":"9:16"}
            jid=p.ensure(plan.project_id,"r","video",plan.shots[0].shot_id,payload,deps)
            expected={**profile(payload,"video"),"input_geometry":[[180,320]]+([[360,640]] if mode=="first_last" else []),"input_geometry_known":True}
            wf=SimpleNamespace(hash="fixture-workflow")
            value={"id":"f"*32,"version":CAPABILITY_VERSION,"workflow_hash":wf.hash,"profile":expected,
                   "environment":{"fingerprint":"offline-fixture-env"},"cases":["motion_identity"],
                   "execution":{"status":"succeeded","proof":"fixture_saved_graph","mapping":"saved_input_graph_history_verified"},
                   "technical":{"status":"passed"},"content":{"status":"independent_pass"},"artifacts":[artifact(first)],"fixture_only":True}
            catalog=Catalog(root);write_json(catalog.directory/(value["id"]+".json"),value)
            d=Director(p);d.plan=plan;d.directory=root/"director";d.report={"snapshot_hash":"fixture-snapshot"}
            d.budget=Budget(p.store,plan.project_id,p.settings.autonomy)
            try:
                with patch("manju_agent.capabilities.workflow_for",return_value=(mode,wf)),patch("manju_agent.capabilities.environment",return_value={"fingerprint":"offline-fixture-env"}):
                    yield p,d,jid,first,last,catalog,expected
            finally:p.close()

    def test_pending_first_and_generated_or_explicit_last_reach_real_catalog(self):
        for mode,tail in (("first_frame","generated"),("first_last","generated"),("first_last","asset_dependency"),("first_last","legacy_library")):
            with self.subTest(mode=mode,tail=tail),self.fixture(mode,tail) as (p,d,jid,first,last,catalog,expected):
                job=p.store.get(jid);self.assertIsNone(job["result"])
                self.assertEqual(actual_profile(p.root,p.store,p.media,job),expected)
                # Production.simulated=False: record exact historical evidence
                # if present, but do not extrapolate it to a different profile.
                token=d.before_execute(p,job,"comfy",1)
                try:
                    self.assertEqual(d.report["capability_choices"][jid]["profile"],expected)
                    self.assertEqual(d.report["capability_choices"][jid]['independent_validation'],'matched_record')
                finally:CALL.reset(token)
                self.assertIsNone(p.store.get(jid)["result"])

    def test_missing_or_changed_input_stays_blocked_before_catalog(self):
        for fault in ("missing_tail","changed_first"):
            with self.subTest(fault=fault),self.fixture("first_last") as (p,d,jid,first,last,catalog,expected):
                if fault=="missing_tail":last.unlink()
                else:Image.new("RGB",(180,320),"red").save(first)
                with patch.object(Catalog,"find",wraps=catalog.find) as lookup:
                    with self.assertRaises(AgentError) as error:require_job(d,p,p.store.get(jid))
                    self.assertEqual(error.exception.problem["code"],"capability_input_geometry_unknown")
                    lookup.assert_not_called()

    def test_uncertified_formal_execute_dispatches_under_budget_without_certifying_or_adopting(self):
        with self.fixture("first_frame") as (p,d,jid,first,last,catalog,expected):
            value=read_json(catalog.directory/("f"*32+".json"));value["content"]={"status":"not_checked"}
            write_json(catalog.directory/("f"*32+".json"),value)
            original=(catalog.directory/("f"*32+".json")).read_bytes()
            d.install(p);calls=[]
            # Actual Production.execute with an injected Comfy handler and CPU media.
            import httpx
            p.comfy.transport=httpx.MockTransport(lambda request:None)
            def handler(directory):
                calls.append(directory);p.store.begin(jid)
                file=directory/'output.mp4';p.media.make_clip(first,file,.25,False,'fixed')
                return {'path':str(file),'files':[artifact(file)]}
            result=asyncio.run(p.execute(jid,handler,p.gpu_slot,external="comfy"))
            self.assertEqual(len(calls),1);self.assertTrue(Path(result['path']).is_file())
            self.assertEqual(p.store.get(jid)['attempts'],1)
            self.assertEqual(d.budget.snapshot()['submitted']['gpu'],1)
            self.assertEqual(d.report['capability_choices'][jid]['independent_validation'],'not_verified')
            self.assertEqual(read_json(calls[0]/'execution-evidence.json')['comfy_transport'],'injected')
            self.assertEqual((catalog.directory/("f"*32+".json")).read_bytes(),original)
            self.assertEqual(p.store.db.execute('SELECT COUNT(*) FROM assessments').fetchone()[0],0)
            self.assertEqual(read_json(calls[0]/'environment.json')['fingerprint'],'offline-fixture-env')

    def test_no_certificate_does_not_bypass_project_budget(self):
        with self.fixture("first_frame") as (p,d,jid,first,last,catalog,expected):
            (catalog.directory/("f"*32+".json")).unlink()
            d.budget.policy['max_gpu_tasks']=0;d.install(p);calls=[]
            with self.assertRaises(AgentError) as error:
                asyncio.run(p.execute(jid,lambda path:calls.append(path),p.gpu_slot,external="comfy"))
            self.assertEqual(error.exception.problem["code"],"director_budget_exhausted")
            self.assertEqual(calls,[]);self.assertEqual(p.store.get(jid)["attempts"],0)

    def test_changed_profile_proceeds_but_is_never_labelled_independently_verified(self):
        with self.fixture("first_frame") as (p,d,jid,first,last,catalog,expected):
            job=p.store.get(jid);job['payload']['megapixels']=.5
            require_job(d,p,job)
            choice=d.report['capability_choices'][jid]
            self.assertEqual(choice['profile']['megapixels'],.5)
            self.assertIsNone(choice['evidence']);self.assertEqual(choice['independent_validation'],'not_verified')

    def test_historical_upload_receipt_restores_order_and_missing_tail_dependency(self):
        with self.fixture("first_last") as (p,d,jid,first,last,catalog,expected):
            saved=p.root/"old-output.mp4";saved.write_bytes(b"historical fixture")
            job=p.store.get(jid);job["result"]={"path":str(saved)}
            p.store.db.execute("DELETE FROM dependencies WHERE job_id=?",(jid,))
            files=[{"semantic":"last_frame",**artifact(last)},{"semantic":"first_frame",**artifact(first)}]
            write_json(p.root/"submission.json",{"input_hash":job["input_hash"],"resolved_files":files})
            self.assertEqual(actual_profile(p.root,p.store,p.media,job),expected)
            job["payload"].pop("keyframe_job")
            self.assertEqual(actual_profile(p.root,p.store,p.media,job),expected)
            files[0]={"semantic":"first_frame",**artifact(last)}
            write_json(p.root/"submission.json",{"input_hash":job["input_hash"],"resolved_files":files})
            self.assertFalse(actual_profile(p.root,p.store,p.media,job)["input_geometry_known"])


class SpeechOwnershipTests(unittest.TestCase):
    def expected(self):
        return [{"line_id":"l1","text":"你好","start":0,"end":1},{"line_id":"l2","text":"你好","start":1.2,"end":2.2}]

    def test_one_sentence_cannot_match_two_repeated_utterances(self):
        result=compare(self.expected(),[{"begin_time":800,"end_time":1200,"text":"你好"}])
        self.assertEqual(result["status"],"needs_review")
        self.assertEqual([line["sentence_indices"] for line in result["lines"]],[[0],[]])
        self.assertEqual(result["lines"][1]["status"],"missing")

    def test_two_actual_repetitions_match_despite_overlapping_tolerance_windows(self):
        result=compare(self.expected(),[{"begin_time":100,"end_time":900,"text":"你好"},{"begin_time":1300,"end_time":2100,"text":"你好"}])
        self.assertEqual(result["status"],"matched")
        self.assertEqual([line["sentence_indices"] for line in result["lines"]],[[0],[1]])

    def test_merged_sentence_is_uncertain_without_verified_word_split(self):
        result=compare(self.expected(),[{"begin_time":100,"end_time":2100,"text":"你好你好"}])
        self.assertEqual(result["status"],"needs_review")
        self.assertTrue(all(line["status"]=="alignment_uncertain" for line in result["lines"]))
        self.assertTrue(all(not line["sentence_indices"] for line in result["lines"]))
        self.assertEqual(len(result["unassigned_sentences"]),1)

    def test_split_sentences_match_one_line_in_time_order(self):
        result=compare([{"line_id":"l","text":"你好世界","start":0,"end":2}],
                       [{"begin_time":1000,"end_time":1900,"text":"世界"},{"begin_time":100,"end_time":900,"text":"你好"}])
        self.assertEqual(result["status"],"matched");self.assertEqual(result["lines"][0]["sentence_indices"],[1,0])

    def test_order_conflict_and_equally_near_gap_are_uncertain(self):
        expected=self.expected()
        result=compare(expected[::-1],[{"begin_time":100,"end_time":900,"text":"你好"},{"begin_time":1300,"end_time":2100,"text":"你好"}])
        self.assertEqual(result["status"],"needs_review");self.assertFalse(result["alignment_order_valid"])
        result=compare(expected,[{"begin_time":1000,"end_time":1200,"text":"你好"}])
        self.assertTrue(all(line["status"]=="alignment_uncertain" for line in result["lines"]))

    def test_alignment_version_invalidates_only_configured_asr_delivery_settings(self):
        settings=Settings()
        with patch("manju_agent.speech_audit.VERSION","old-policy"):disabled=settings_fingerprint(settings)
        self.assertEqual(settings_fingerprint(settings),disabled)
        settings.quality.asr_model="fixture-asr";settings.quality.asr_max_calls=1
        with patch("manju_agent.speech_audit.VERSION","old-policy"):previous=settings_fingerprint(settings)
        self.assertNotEqual(settings_fingerprint(settings),previous)

    def test_old_valid_receipt_is_realigned_without_asr_or_budget_charge(self):
        with temporary_workspace(prefix="asr-realign-") as directory:
            root=Path(directory);settings=Settings();settings.quality.asr_model="fixture-asr";settings.quality.asr_max_calls=1
            budget=ValidationBudget(root/"budget.db","no-new-calls",ValidationLimits())
            p=Production(root,settings,validation_budget=budget);plan=demo_plan();source=root/"final.mp4";source.write_bytes(b"existing source fixture")
            try:
                jid=p.ensure(plan.project_id,"r","export","film",{});p.store.begin(jid);p.store.update(jid,"succeeded",result={"path":str(source),"files":[artifact(source)]})
                dialogue=self.expected();payload={"source_job":jid,"source_sha256":artifact(source)["sha256"],"dialogue":dialogue,"model":"fixture-asr","endpoint":"injected","policy":"speech-audit-v1"}
                previous=p.ensure(plan.project_id,"r","speech_audit","film",payload,[jid]);p.store.begin(previous)
                folder=root/"projects"/plan.project_id/"assets"/previous/"attempt-1";folder.mkdir(parents=True)
                raw=folder/"provider-result.json";marker=folder/"request.json";audit=folder/"speech-audit.json"
                write_json(raw,{"sentences":[{"begin_time":800,"end_time":1200,"text":"你好"}],"request_id":"old-fixture-receipt"})
                write_json(marker,{"state":"submitting"});write_json(audit,{"status":"matched"})
                p.store.update(previous,"succeeded",result={"path":str(audit),"files":[artifact(audit),artifact(raw),artifact(marker)]})
                d=SimpleNamespace(p=p,production_settings=settings,plan=plan,report={"snapshot_hash":"new"},budget=None)
                calls=[];result=asyncio.run(audit_speech(d,jid,{"path":str(source)},dialogue,provider=lambda path:calls.append(path)))
                self.assertEqual(result["status"],"needs_review");self.assertEqual(result["policy"],"speech-audit-v2")
                self.assertEqual(result["request_id"],"old-fixture-receipt");self.assertEqual(calls,[])
                self.assertEqual(budget.snapshot()["attempts"],0);self.assertEqual(recognition_attempts(p,plan.project_id),1)
            finally:p.close();budget.close()
