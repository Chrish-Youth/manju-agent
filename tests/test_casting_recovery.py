"""Completed/inconclusive casting is distinct from unknown submissions. Offline."""
import asyncio
import json
import unittest
from unittest.mock import patch
from pathlib import Path
from PIL import Image
from manju_agent import director_memory as memory
from manju_agent.acceptance import record,output_sha
from manju_agent.director import Director,VisualVerdict
from manju_agent.director_review import PRIMARY_AUDITION,response_schema,review_inputs
from manju_agent.media import artifact
from manju_agent.store import Store
from manju_agent.util import AgentError,digest,read_json,write_json
from manju_agent.visual_audit import contract
from test_pipeline import temporary_workspace
from test_director import Harness,PASS,fake_visual


class CompletedCastingTests(unittest.TestCase):
    def complete(self,store,root,owner,seed):
        payload={'prompt':'one primary portrait','seed':seed,'casting_decision':owner}
        fp=memory.claim(store,'p','person','identity_generation',['casting_requirements'],payload,owner,'primary candidate',random_retry={'max_retries':1,'reason':'frozen two-candidate casting policy'})
        jid=store.ensure('p','r','look_candidate','look_person',payload)
        store.event(jid,{'type':'director_strategy','strategy_fingerprint':fp,'decision':owner})
        file=root/(owner+'.png');Image.new('RGB',(32,32),'blue').save(file)
        store.begin(jid);store.update(jid,'succeeded',result={'path':str(file),'files':[artifact(file)]})
        review=store.ensure('p','r','director_review','look_person_identity',{'source_job':jid,'source_sha256':output_sha(store,jid)})
        reviewfile=root/(owner+'-review.json');write_json(reviewfile,{'decision':'uncertain'})
        store.begin(review);store.update(review,'succeeded',result={'path':str(reviewfile),'files':[artifact(reviewfile)]})
        verdict={'decision':'uncertain','issues':[{'code':'unclear'}]}
        assessment=record(store,jid,{}, {},scope='director_identity',status='needs_review',actor='injected',evidence={'review_job':review,'verdict':verdict})
        memory.outcome(store,'p',jid,verdict,assessment)
        return jid,review,fp

    def test_completed_uncertain_candidate_can_retry_once_across_restart(self):
        with temporary_workspace() as f:
            root=Path(f);store=Store(root/'state.db')
            try:
                first,review,fp=self.complete(store,root,'first',1)
                store.close();store=Store(root/'state.db')
                second,_,same=self.complete(store,root,'second',2);self.assertEqual(fp,same)
                self.assertNotEqual(first,second)
                with self.assertRaises(AgentError) as caught:self.complete(store,root,'third',3)
                self.assertEqual(caught.exception.problem['code'],'strategy_review_retry_limit')
                self.assertEqual(store.db.execute('SELECT attempts FROM repair_strategies').fetchone()[0],2)
            finally:store.close()

    def test_unknown_or_changed_receipts_never_authorize_another_candidate(self):
        for fault in ('generation_unknown','review_unknown','changed_output','changed_review','missing_outcome','wrong_owner'):
            with self.subTest(fault=fault),temporary_workspace() as f:
                root=Path(f);store=Store(root/'state.db')
                try:
                    jid,review,_=self.complete(store,root,'first',1)
                    if fault=='generation_unknown':store.update(jid,'unknown')
                    elif fault=='review_unknown':store.update(review,'unknown')
                    elif fault=='changed_output':Path(store.get(jid)['result']['path']).write_bytes(b'changed')
                    elif fault=='changed_review':Path(store.get(review)['result']['path']).write_bytes(b'changed')
                    elif fault=='wrong_owner':store.db.execute("UPDATE repair_strategies SET owner='unrelated-claim'");store.db.commit()
                    else:store.db.execute('UPDATE repair_strategies SET outcome=NULL');store.db.commit()
                    with self.assertRaises(AgentError) as caught:self.complete(store,root,'second',2)
                    self.assertEqual(caught.exception.problem['code'],'strategy_pending')
                    self.assertEqual(store.db.execute('SELECT attempts FROM repair_strategies').fetchone()[0],1)
                finally:store.close()

    def test_uncertain_completion_without_random_permission_reports_review_not_unknown(self):
        with temporary_workspace() as f:
            root=Path(f);store=Store(root/'state.db')
            try:
                self.complete(store,root,'first',1)
                with self.assertRaises(AgentError) as caught:memory.claim(store,'p','person','identity_generation',['casting_requirements'],{'prompt':'one primary portrait','seed':2},'next','retry')
                self.assertEqual(caught.exception.problem['category'],'review_inconclusive')
            finally:store.close()


class PrimaryAuditionTests(unittest.TestCase):
    def test_legacy_uncertain_receipts_are_preserved_and_original_image_gets_current_audition(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));h.d.decide_provider=None;h.p.aliyun.ready=lambda *args:None
            original_check=Director.check_stage;generate=h.d.generate_look
            async def legacy_check(d,p,plan,shot,jid,stage,**kwargs):
                if stage=='identity':kwargs['context_extra']={'appearance':plan.characters[0].appearance}
                return await original_check(d,p,plan,shot,jid,stage,**kwargs)
            async def stop_before_second(c,outfit,did,index,*,checked=None):
                if index==1:raise AgentError('simulated old process stopped',code='legacy_fixture_stop')
                return await generate(c,outfit,did,index,checked=checked)
            def legacy_review(ctx,frames,refs):
                value=fake_visual(ctx,PASS)
                if not ctx['supplement']:value['style_passed']=None
                else:
                    value.update(decision='uncertain',identity_passed=None,style_passed=None,issues=[{'code':'unclear','expected':'no nonexistent prior face','evidence':'legacy bootstrap ambiguity'}])
                    for person in value['subjects']:person['identity']='uncertain'
                return value
            h.d.review_provider=legacy_review;h.d.generate_look=stop_before_second
            try:
                with patch.object(Director,'check_stage',legacy_check):
                    with self.assertRaises(AgentError) as caught:h.run(keyframes_only=True)
                self.assertEqual(caught.exception.problem['code'],'legacy_fixture_stop')
                candidate=h.p.store.get(h.p.store.db.execute("SELECT job_id FROM jobs WHERE project_id=? AND kind='look_candidate'",(h.plan.project_id,)).fetchone()[0])
                old_sha=output_sha(h.p.store,candidate['job_id']);old_generation=len(h.generations)
                old_files={p:p.read_bytes() for p in Path(f).glob('projects/*/assets/*/attempt-*/provider-result.json')}
                fresh=[]
                def current_review(ctx,frames,refs):
                    if ctx['stage']=='identity':fresh.append(ctx);self.assertEqual(ctx['supplement'],0)
                    return fake_visual(ctx,PASS)
                h.d.generate_look=generate;h.d.review_provider=current_review
                h.run(keyframes_only=True)
                self.assertEqual(len(fresh),1);self.assertEqual(output_sha(h.p.store,candidate['job_id']),old_sha)
                # Only outfits/episode images were added; no new identity candidate.
                same_looks=h.p.store.db.execute("SELECT COUNT(*) FROM jobs WHERE project_id=? AND kind='look_candidate' AND logical_id=?",(h.plan.project_id,candidate['logical_id'])).fetchone()[0]
                self.assertEqual(same_looks,1)
                self.assertTrue(h.d.plan.visual_identities[0].reference_lock)
                self.assertTrue(all(p.read_bytes()==content for p,content in old_files.items()))
            finally:h.close()

    def test_real_casting_loop_retries_uncertain_then_adopts_and_resumes_without_repeating(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));primary=[]
            h.d.production_settings.autonomy.max_evidence_reviews=0
            def review(ctx,frames,refs):
                h.reviews.append((ctx,frames,refs))
                if ctx['stage']=='identity':
                    primary.append(ctx)
                    self.assertEqual(ctx['casting_audition'],PRIMARY_AUDITION)
                    self.assertIn('appearance',ctx['visual_contract']['required_checks'])
                    if len(primary)==1:return fake_visual(ctx,{**PASS,'decision':'uncertain','style_passed':None,'summary':'injected appearance uncertain','issues':[{'code':'unclear','expected':'clear appearance','evidence':'injected uncertainty'}]})
                return fake_visual(ctx,PASS)
            h.d.review_provider=review
            try:
                h.run(keyframes_only=True)
                self.assertEqual(len(primary),2)
                identity=h.d.plan.visual_identities[0];self.assertIsNotNone(identity.reference_lock)
                # The director records each attempt in jobs, including the adopted output.
                selected=identity.reference_lock.evidence["source_job"]
                logical=h.p.store.get(selected)["logical_id"]
                rows=h.p.store.db.execute("SELECT job_id,attempts,state FROM jobs WHERE project_id=? AND kind='look_candidate' AND logical_id=? ORDER BY json_extract(payload,'$.redraw')",(h.plan.project_id,logical)).fetchall()
                self.assertEqual([(r["attempts"],r["state"]) for r in rows],[(1,"succeeded"),(1,"succeeded")])
                self.assertEqual(rows[-1]["job_id"],selected)
                before=(len(h.generations),len(h.reviews))
                h.d=Director(h.p,decide_provider=h.decide,review_provider=review);h.d.production_settings.autonomy.max_evidence_reviews=0
                h.run(keyframes_only=True);self.assertEqual((len(h.generations),len(h.reviews)),before)
            finally:h.close()

    def test_schema_and_runtime_never_claim_cross_face_match_for_first_primary(self):
        from manju_agent.director import VisualVerdict
        from manju_agent.visual_audit import validate
        with temporary_workspace() as f:
            h=Harness(Path(f))
            try:
                basis=contract(h.plan,h.plan.shots[0],'identity',{})
                schema=response_schema(VisualVerdict,primary_audition=True)
                self.assertEqual(schema['properties']['identity_passed']['enum'],[None])
                self.assertEqual(schema['properties']['subjects']['items']['properties']['identity']['enum'],['not_applicable'])
                # Existing locked-face checks keep their original obligations.
                self.assertFalse(basis['subjects'][0]['identity_required'])
                self.assertTrue(contract(h.plan,h.plan.shots[0],'outfit',{'inside':{'sha256':'a'*64}})['subjects'][0]['identity_required'])
            finally:h.close()

    def test_primary_still_rejects_wrong_appearance_hidden_face_and_false_identity_pass(self):
        for fault in ('appearance','hidden_face','identity_claim'):
            with self.subTest(fault=fault),temporary_workspace() as f:
                h=Harness(Path(f));h.d.production_settings.autonomy.max_evidence_reviews=0
                def review(ctx,frames,refs):
                    value=fake_visual(ctx,PASS)
                    if fault=='appearance':next(c for c in value['checks'] if c['category']=='appearance')['status']='fail'
                    elif fault=='hidden_face':value['face_visible']=False
                    else:value['identity_passed']=True
                    return value
                h.d.review_provider=review
                try:
                    with self.assertRaises(AgentError) as caught:h.run(keyframes_only=True)
                    self.assertEqual(caught.exception.problem['code'],'director_casting_unresolved')
                    self.assertEqual(h.d.report['result_state'],'needs_confirmation')
                    problem,=h.d.report['casting_problems'].values()
                    self.assertEqual(problem['character_id'],'inside')
                    self.assertEqual(len(problem['portrait_jobs']),h.d.budget.policy['max_cast_candidates'])
                    self.assertFalse(h.d.plan.visual_identities[0].reference_lock)
                finally:h.close()
