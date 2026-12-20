"""Text protocol recovery and mode-specific inspection; no real inference."""
import asyncio
import copy
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from manju_agent.director import Director,VisualVerdict
from manju_agent.director_review import response_schema,protocol_error
from manju_agent.util import AgentError,UnknownSubmission,read_json
from manju_agent.visual_audit import contract,validate
from test_correctness import facts_plan,approve_semantics
from test_director import Harness,PASS,fake_visual,propose
from test_pipeline import temporary_workspace


TEXT=[{"text_id":"ui","kind":"story_free"},
      {"text_id":"metadata","kind":"forbidden_metadata","target":"seed="}]


def with_text(context,value):
    value['text_evidence']=[{'text_id':r['text_id'],'status':'pass','observed':'story UI',
        'evidence':'injected regional text check, not real OCR','frame_indices':[0],'region':[.1,.1,.5,.5]}
        for r in context['requirements'].get('text_requirements',[])]
    return value


class TextRecoveryTests(unittest.TestCase):
    def fixture(self,root,*,always_missing=False,unknown=False):
        h=Harness(root);h.plan.shots[0].text_requirements=copy.deepcopy(TEXT)
        original=h.review;calls=[]
        def review(context,frames,refs):
            value=with_text(context,original(context,frames,refs))
            if context['stage']=='clip' and context['requirements']['shot_id']=='s1':
                calls.append(context)
                if unknown:raise UnknownSubmission('injected lost review receipt')
                if always_missing or not context.get('protocol_feedback'):value['text_evidence']=[]
            return value
        h.d.review_provider=review
        return h,calls,review

    def test_text_schema_lists_all_ids_and_only_actual_frame_numbers(self):
        basis={'subjects':[],'required_checks':['person_count']}
        s=response_schema(VisualVerdict,basis,3,text_requirements=TEXT)['properties']['text_evidence']
        self.assertEqual((s['minItems'],s['maxItems']),(2,2))
        self.assertEqual(s['items']['properties']['text_id']['enum'],['ui','metadata'])
        self.assertEqual(s['items']['properties']['frame_indices']['items']['enum'],[0,1,2])
        self.assertEqual(response_schema(VisualVerdict,basis,1)['properties']['text_evidence']['maxItems'],0)
        self.assertTrue(protocol_error('text_evidence_missing'))
        for code in ('submission_unknown','reference_changed','director_budget_exhausted','director_visual_blocked'):
            self.assertFalse(protocol_error(code))

    def test_missing_text_rechecks_same_clip_then_adopts_and_cold_resumes(self):
        with temporary_workspace() as f:
            h,calls,review=self.fixture(Path(f))
            try:
                self.assertEqual(h.run()['result_state'],'delivered')
                self.assertEqual(len(calls),2)
                feedback=calls[-1]['protocol_feedback']
                self.assertEqual(feedback['code'],'text_evidence_missing')
                self.assertEqual(feedback['objects'],['metadata','ui'])
                self.assertEqual(sum(s=='s1' for s,p in h.generations),1)
                record=h.d.report['protocol_rechecks'][-1]
                failed=h.p.store.get(record['invalid_review_job'])
                file=h.root/'projects'/h.plan.project_id/'assets'/failed['job_id']/('attempt-'+str(failed['attempts']))/'provider-result.json'
                self.assertEqual(read_json(file)['value']['text_evidence'],[])
                before=(len(h.reviews),len(h.generations))
                h.d=Director(h.p,decide_provider=h.decide,review_provider=review)
                self.assertEqual(h.run(retry_failed=True)['result_state'],'delivered')
                self.assertEqual((len(h.reviews),len(h.generations)),before)
            finally:h.close()

    def test_known_old_text_failure_recovers_once_without_regeneration(self):
        with temporary_workspace() as f:
            h,calls,review=self.fixture(Path(f))
            try:
                with patch('manju_agent.director_review.protocol_error',lambda code:False):
                    result=h.run()
                    self.assertEqual(result['result_state'],'needs_review')
                    self.assertTrue(result['review_only'])
                    self.assertNotIn('clip',h.d.report['stage_results']['s1'])
                self.assertEqual(len(calls),1)
                h.d=Director(h.p,decide_provider=h.decide,review_provider=review)
                self.assertEqual(h.run(retry_failed=True)['result_state'],'delivered')
                self.assertEqual(len(calls),2)
                self.assertTrue(h.d.report['protocol_rechecks'][-1]['known_receipt_recovery'])
                self.assertEqual(sum(s=='s1' for s,p in h.generations),1)
            finally:h.close()

    def test_still_missing_is_blocked_and_restart_or_protocol_rename_does_not_reset_limit(self):
        with temporary_workspace() as f:
            h,calls,review=self.fixture(Path(f),always_missing=True)
            try:
                self.assertEqual(h.run()['result_state'],'needs_review')
                self.assertEqual(len(calls),2)
                self.assertNotIn('clip',h.d.report['stage_results']['s1'])
                h.d=Director(h.p,decide_provider=h.decide,review_provider=review)
                with patch('manju_agent.director_review.PROTOCOL','renamed-contract'):
                    self.assertEqual(h.run(retry_failed=True)['result_state'],'needs_review')
                self.assertEqual(len(calls),2)
                self.assertEqual(sum(s=='s1' for s,p in h.generations),1)
            finally:h.close()

    def test_missing_text_never_overrides_unknown_submission(self):
        with temporary_workspace() as f:
            h,calls,review=self.fixture(Path(f),unknown=True)
            try:
                for _ in range(2):
                    self.assertEqual(h.run(retry_failed=True)['result_state'],'needs_review')
                    h.d=Director(h.p,decide_provider=h.decide,review_provider=review)
                self.assertEqual(len(calls),1)
                self.assertFalse(h.d.report.get('protocol_rechecks'))
            finally:h.close()

    def test_unrequested_text_in_real_failure_shape_gets_bounded_recheck_not_image_repair(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));original=h.review;calls=[]
            def review(context,frames,refs):
                value=original(context,frames,refs)
                if context['stage']=='clip' and context['requirements']['shot_id']=='s1':
                    calls.append(context)
                    self.assertFalse(context['requirements'].get('text_requirements'))
                    if not context.get('protocol_feedback'):
                        value['text_evidence']=[{'text_id':'invented_spelling_rule','status':'undetermined','observed':None,
                            'evidence':'injected extra text item without a requested target','frame_indices':[0]}]
                return value
            h.d.review_provider=review
            try:
                self.assertEqual(h.run()['result_state'],'delivered')
                self.assertEqual(len(calls),2)
                self.assertEqual(calls[-1]['protocol_feedback']['objects'],['invented_spelling_rule'])
                self.assertEqual(sum(s=='s1' for s,p in h.generations),1)
                self.assertFalse(h.d.report.get('final_repairs'))
            finally:h.close()


class InspectionScopeTests(unittest.TestCase):
    def fixture(self,stage='clip',mode='static_comic_camera'):
        plan=facts_plan();shot=plan.shots[0]
        shot.positive_prompt='over-the-shoulder; her hand is visible at the keyboard'
        refs={'inside':{'sha256':'original-face'},'outfit:inside/dry':{'sha256':'original-outfit'}}
        basis=contract(plan,shot,stage,refs,motion_mode=mode)
        context={'visual_contract':basis,'frame_catalog':[{'index':0},{'index':1}]}
        value=fake_visual(context)
        value['subjects'][0]['identity']='match'
        return plan,shot,basis,value

    def test_partial_is_a_blindspot_hint_and_visible_matching_face_can_pass(self):
        _,_,basis,value=self.fixture()
        self.assertEqual(basis['subjects'][0]['visibility_policy'],'face_optional_not_forbidden')
        validate(VisualVerdict.model_validate(value),basis,2,endpoints=[0,1])
        for key,item in [('identity','not_applicable'),('identity','uncertain'),('state','mismatch')]:
            broken=copy.deepcopy(value);broken['subjects'][0][key]=item
            with self.assertRaises(AgentError):validate(VisualVerdict.model_validate(broken),basis,2,endpoints=[0,1])

    def test_actual_hand_only_records_identity_blindspot_and_keeps_state_checks(self):
        _,_,basis,value=self.fixture()
        value.update(identity_passed=None,face_visible=False)
        value['subjects'][0].update(identity='not_applicable',visibility='partial')
        report=validate(VisualVerdict.model_validate(value),basis,2,endpoints=[0,1])
        self.assertEqual(report['identity_blindspots'],['inside'])
        self.assertEqual(report['motion_scope']['character_ui_animation'],'not_generated_not_checked')
        value['subjects'][0]['identity']='match'
        with self.assertRaises(AgentError):validate(VisualVerdict.model_validate(value),basis,2,endpoints=[0,1])

    def test_static_action_checks_pose_while_actual_crop_still_requires_endpoints(self):
        _,_,basis,value=self.fixture()
        action=next(c for c in value['checks'] if c['category']=='action');action['frame_indices']=[0]
        validate(VisualVerdict.model_validate(value),basis,2,endpoints=[0,1])
        continuity=next(c for c in value['checks'] if c['category']=='continuity');continuity['frame_indices']=[0]
        with self.assertRaises(AgentError) as caught:validate(VisualVerdict.model_validate(value),basis,2,endpoints=[0,1])
        self.assertEqual(caught.exception.problem['code'],'visual_endpoint_evidence')

    def test_static_animation_judgment_is_invalid_protocol_for_any_decision(self):
        _,_,basis,value=self.fixture()
        action=next(c for c in value['checks'] if c['category']=='action')
        action['evaluation_scope']='temporal_motion'
        for decision in ('pass','rework','uncertain'):
            broken={**value,'decision':decision}
            if decision!='pass':broken['issues']=[{'code':'wrong_state' if decision=='rework' else 'unclear','expected':'animated clicks','evidence':'static pose'}]
            with self.assertRaises(AgentError) as caught:validate(VisualVerdict.model_validate(broken),basis,2,endpoints=[0,1])
            self.assertEqual(caught.exception.problem['code'],'visual_check_scope')

    def test_dynamic_motion_still_requires_first_and_last_action_evidence(self):
        _,_,basis,value=self.fixture(mode='per_shot_generation')
        self.assertNotIn('check_scopes',basis)
        next(c for c in value['checks'] if c['category']=='action')['frame_indices']=[0]
        with self.assertRaises(AgentError) as caught:validate(VisualVerdict.model_validate(value),basis,2,endpoints=[0,1])
        self.assertEqual(caught.exception.problem['code'],'visual_endpoint_evidence')

    def test_animation_scope_error_triggers_one_same_clip_recheck(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));original=h.review;calls=[]
            def review(context,frames,refs):
                value=original(context,frames,refs)
                if context['stage']=='clip' and context['requirements']['shot_id']=='s1':
                    calls.append(context)
                    if not context.get('protocol_feedback'):
                        value.update(decision='rework',issues=[{'code':'wrong_state','expected':'continuous mouse clicks','evidence':'no UI animation'}])
                        next(c for c in value['checks'] if c['category']=='action').update(status='fail',evaluation_scope='temporal_motion')
                return value
            h.d.review_provider=review
            try:
                self.assertEqual(h.run()['result_state'],'delivered')
                self.assertEqual(len(calls),2)
                self.assertEqual(calls[-1]['protocol_feedback']['code'],'visual_check_scope')
                self.assertEqual(sum(s=='s1' for s,p in h.generations),1)
                self.assertFalse(h.d.report.get('final_repairs'))
            finally:h.close()

    def test_partial_contract_upgrade_invalidates_old_face_skip_but_reuses_generated_images(self):
        from manju_agent import director_review
        original_contract=director_review.contract
        def legacy_contract(*args,**kwargs):
            basis=original_contract(*args,**kwargs)
            for subject in basis['subjects']:
                for key in ('visibility_policy','identity_if_face_visible','visibility_rule'):subject.pop(key,None)
            return basis
        with temporary_workspace() as f:
            h=Harness(Path(f));h.plan.shots[0].positive_prompt='over-the-shoulder; her hand is visible'
            approve_semantics(h.plan)
            try:
                with patch('manju_agent.director_review.contract',legacy_contract):h.run(keyframes_only=True)
                first=h.d.report['stage_results']['s1']['image']['assessment']
                before=len(h.generations)
                h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
                h.run(keyframes_only=True,retry_failed=True)
                second=h.d.report['stage_results']['s1']['image']['assessment']
                self.assertNotEqual(first,second)
                self.assertEqual(len(h.generations),before)
                self.assertEqual(h.p.store.assessment(second)['evidence']['verdict']['subjects'][0]['identity'],'match')
            finally:h.close()


class ClipRepairTests(unittest.TestCase):
    def fixture(self,root):
        h=Harness(root);original=h.review
        def review(context,frames,refs):
            if context['stage']=='clip' and context['requirements']['shot_id']=='s1' and sum(s=='s1' for s,p in h.generations)==1:
                return fake_visual(context,{**PASS,'decision':'rework','state_passed':False,'summary':'injected real clothing mismatch',
                    'issues':[{'code':'wrong_state','expected':'locked dry outfit','evidence':'visible state differs in synthetic check'}]})
            return original(context,frames,refs)
        def decide(obs):
            h.decisions.append(obs);value=propose(obs)
            if obs.get('origin_stage')=='clip':value['recipe']='restore_state'
            return value
        h.d.review_provider=review;h.d.decide_provider=decide
        return h,review,decide

    def test_clip_failure_repairs_only_that_keyframe_and_rechecks_clip(self):
        with temporary_workspace() as f:
            h,review,decide=self.fixture(Path(f))
            try:
                result=h.run();self.assertEqual(result['result_state'],'delivered')
                self.assertEqual(sum(s=='s1' for s,p in h.generations),2)
                self.assertEqual(sum(s=='s2' for s,p in h.generations),1)
                self.assertEqual(h.d.report['final_repairs']['s1']['origin_stage'],'clip')
                self.assertEqual(len(h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='clip' AND logical_id='s1'").fetchall()),2)
                self.assertEqual(len(h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='export'").fetchall()),1)
                before=(len(h.generations),len(h.reviews))
                h.d=Director(h.p,decide_provider=decide,review_provider=review)
                h.run(retry_failed=True)
                self.assertEqual((len(h.generations),len(h.reviews)),before)
            finally:h.close()

    def test_pending_clip_repair_resumes_without_repeating_decision(self):
        with temporary_workspace() as f:
            h,review,decide=self.fixture(Path(f))
            async def pause(*args):raise AgentError('injected interruption',code='director_stopped')
            h.d.finish_final_repair=pause
            try:
                with self.assertRaises(AgentError):h.run()
                self.assertEqual(h.d.report['final_repairs']['s1']['state'],'pending')
                h.d=Director(h.p,decide_provider=decide,review_provider=review)
                self.assertEqual(h.run(retry_failed=True)['result_state'],'delivered')
                self.assertEqual(sum(o.get('origin_stage')=='clip' for o in h.decisions),1)
                self.assertEqual(sum(s=='s1' for s,p in h.generations),2)
            finally:h.close()

    def test_pause_drains_in_flight_review_before_closing_the_other_shot(self):
        root=Path(self.enterContext(temporary_workspace()))
        h,review,decide=self.fixture(root)
        self.addCleanup(h.close)
        marker=root/"projects"/h.plan.project_id/"cancel.request"
        started,release=threading.Event(),threading.Event()
        calls=[]
        def delayed(ctx,frames,refs):
            if ctx["stage"]=="clip" and ctx["requirements"]["shot_id"]=="s2":
                calls.append("s2")
                started.set()
                self.assertTrue(release.wait(30))
            return review(ctx,frames,refs)
        async def interrupted():
            paused=asyncio.Event()
            async def pause(*args):
                self.assertTrue(await asyncio.to_thread(started.wait,30))
                marker.write_text("pause",encoding="utf8")
                paused.set()
                h.d.stop_check()
            h.d.finish_final_repair=pause
            h.d.review_provider=delayed
            run=asyncio.create_task(h.d.run(h.plan,no_voice=True,static_only=True))
            try:
                await asyncio.wait_for(paused.wait(),60)
                # The parent must still own the worker while the response is outstanding.
                done,_=await asyncio.wait([run],timeout=.1)
            finally:
                release.set()
            with self.assertRaises(AgentError) as stopped:
                await run
            self.assertEqual(stopped.exception.problem["code"],"director_stopped")
            self.assertFalse(done)
        asyncio.run(interrupted())
        self.assertEqual(h.d.report["result_state"],"paused")
        db=h.p.store.db
        def second():
            return tuple(db.execute("SELECT state,attempts FROM jobs WHERE kind='director_review' AND logical_id='s2_clip'").fetchone())
        self.assertEqual(second(),("succeeded",1))
        self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind IN ('export','image_candidate')").fetchone())
        marker.unlink()
        h.d=Director(h.p,decide_provider=decide,review_provider=delayed)
        self.assertEqual(h.run(retry_failed=True)["result_state"],"delivered")
        self.assertEqual(second(),("succeeded",1))
        self.assertEqual(calls,["s2"])
        self.assertEqual(sum(o.get("origin_stage")=="clip" for o in h.decisions),1)

    def test_clip_repair_budget_is_not_bypassed(self):
        with temporary_workspace() as f:
            h,_,_=self.fixture(Path(f));h.d.production_settings.autonomy.max_episode_repairs=0
            try:
                self.assertEqual(h.run()['result_state'],'needs_review')
                self.assertEqual(sum(s=='s1' for s,p in h.generations),1)
                self.assertNotIn('clip',h.d.report['stage_results']['s1'])
                self.assertIn('clip',h.d.report['stage_results']['s2'])
            finally:h.close()


if __name__=='__main__':unittest.main()
