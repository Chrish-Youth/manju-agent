"""Explicit user adjudication; original model verdict and budget remain intact."""
import asyncio
import copy
import json
import unittest
from pathlib import Path
from test_pipeline import temporary_workspace
from test_director import Harness
import test_review_preview as preview_fixture
from manju_agent.human_review import entries,decide,approved,valid_report
from manju_agent.acceptance import current,adopt_checked
from manju_agent.models import Plan
from manju_agent.util import AgentError,file_hash,read_json,write_json
from manju_agent.workbench import Workbench
from manju_agent.director import Director


class HumanReviewTests(unittest.TestCase):
    def fixture(self,root):
        h=Harness(root);preview_fixture.ReviewPreviewTests().conflict(h);h.run()
        return h

    def items(self,h):return entries(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report)

    def test_queue_explains_problem_and_displays_exact_locked_reference_and_candidate(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                items=self.items(h);self.assertEqual(len(items),1);item=items[0]
                self.assertTrue(item['can_decide'],item.get('disabled_reason'))
                self.assertEqual(item['stage'],'clip');self.assertEqual(item['status'],'pending')
                self.assertTrue(item['references']);self.assertEqual(item['issues'][0]['code'],'identity_mismatch')
                app=Workbench(h.root);ui=app.snapshot()['human_reviews'][0]
                self.assertTrue(ui['media']);self.assertTrue(ui['references'][0]['url'])
                self.assertNotIn('payload',ui);self.assertNotIn('files',ui)
            finally:h.close()

    def test_user_pass_resumes_without_regenerating_or_rechecking_rejected_clip(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                item=self.items(h)[0]
                model_before=copy.deepcopy(h.p.store.assessment(item['source_assessment']))
                old_budget=list(h.d.budget.rows());before=len(h.generations)
                report,_=decide(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report,item['review_id'],'pass','我已对照原定妆确认是同一个人物')
                self.assertEqual(report['status'],'accepted_manual');self.assertTrue(current(h.p.store,report))
                self.assertEqual(h.p.store.assessment(item['source_assessment']),model_before)
                with self.assertRaises(AgentError):adopt_checked(h.p.store,report,evidence={'fake':'cannot relabel human as model'})
                count=sum(c[0]['stage']=='clip' and c[0]['requirements']['shot_id']=='s1' for c in h.reviews)
                reviewer=h.d.review_provider;h.plan=h.d.plan.model_copy(deep=True)
                h.d=Director(h.p,decide_provider=h.decide,review_provider=reviewer)
                resumed=h.run(retry_failed=True)
                self.assertEqual(resumed['result_state'],'delivered',json.dumps(h.d.report.get('remaining_problems'),ensure_ascii=False))
                self.assertEqual(len(h.generations),before)
                self.assertEqual(sum(c[0]['stage']=='clip' and c[0]['requirements']['shot_id']=='s1' for c in h.reviews),count)
                self.assertTrue(all(r['key'] in {v['key'] for v in h.d.budget.rows()} for r in old_budget))
                accepted=h.p.store.assessment(h.d.report['stage_results']['s1']['clip']['assessment'])
                self.assertEqual(accepted['actor'],'user');self.assertNotIn('verdict',accepted['evidence'])
            finally:h.close()

    def test_approval_is_idempotent_and_keeps_source_model_conflict(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                item=self.items(h)[0];args=(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report,item['review_id'],'pass')
                first,_=decide(*args);second,_=decide(*args)
                self.assertEqual(first,second);self.assertEqual(self.items(h)[0]['status'],'passed')
                self.assertEqual(h.p.store.assessment(item['source_assessment'])['status'],'review_conflict')
            finally:h.close()

    def test_stale_candidate_frame_or_reference_cannot_keep_human_acceptance(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                item=self.items(h)[0]
                report,_=decide(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report,item['review_id'],'pass')
                self.assertTrue(valid_report(report))
                sample=Path(item['frames'][0]['path']);sample.write_bytes(sample.read_bytes()+b'changed')
                self.assertFalse(current(h.p.store,report))
                with self.assertRaises(AgentError):decide(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report,item['review_id'],'pass')
            finally:h.close()

    def test_settings_and_shot_change_invalidate_approval_but_unrelated_shot_edit_does_not(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                item=self.items(h)[0]
                report,_=decide(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report,item['review_id'],'pass')
                shot=h.d.plan.shots[0];extra={k:v for k,v in item['payload']['context'].items() if k in __import__('manju_agent.human_review',fromlist=['EXTRAS']).EXTRAS}
                def lookup():return approved(h.d,h.p,h.d.plan,shot,item['job_id'],'clip',extra)
                self.assertEqual(lookup()['token'],report['token'])
                h.d.plan.shots[1].generation+=1;self.assertEqual(lookup()['token'],report['token'])
                shot.generation+=1;self.assertIsNone(lookup());shot.generation-=1
                h.d.production_settings.quality.vision_model+='-new';self.assertIsNone(lookup())
            finally:h.close()

    def test_reject_only_queues_selected_shot_preserves_locks_and_other_assets(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                app=Workbench(h.root);before=app._plan();item=app.snapshot()['human_reviews'][0]
                count=len(h.generations);old_files={p:file_hash(p) for p in h.root.glob('projects/*/assets/*/attempt-*/*') if p.is_file()}
                app.command('human-review',{'review_id':item['review_id'],'decision':'reject','note':'保持定妆五官，修正鼻形'})
                after=app._plan()
                self.assertEqual(after.shots[0].generation,before.shots[0].generation+1)
                self.assertEqual(after.shots[1].model_dump(),before.shots[1].model_dump())
                self.assertEqual(after.visual_identities,before.visual_identities)
                self.assertEqual(after.shots[0].positive_prompt,before.shots[0].positive_prompt)
                self.assertNotEqual(after.shots[0].seed,before.shots[0].seed);self.assertEqual(len(h.generations),count)
                self.assertTrue(all(file_hash(p)==sha for p,sha in old_files.items()))
                with self.assertRaises(AgentError):app.command('human-review',{'review_id':item['review_id'],'decision':'pass'})
                h.plan=after;h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
                resumed=h.run(retry_failed=True)
                self.assertEqual(resumed['result_state'],'delivered',json.dumps(h.d.report.get('remaining_problems'),ensure_ascii=False))
                self.assertEqual(len(h.generations),count+1)
            finally:h.close()

    def test_unknown_submission_cannot_be_resolved_by_human_pass(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                h.d.report['remaining_problems'][0]['category']='submission_unknown'
                item=self.items(h)[0];self.assertFalse(item['can_decide'])
                self.assertIn('对账',item['disabled_reason'])
                with self.assertRaises(AgentError):decide(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report,'not-eligible','pass')
            finally:h.close()

    def test_unknown_parallel_review_of_same_output_cannot_be_overridden(self):
        with temporary_workspace() as f:
            h=self.fixture(Path(f))
            try:
                item=self.items(h)[0]
                payload=copy.deepcopy(h.p.store.get(item['review_job'])['payload'])
                payload['policy']['model']='other-review-version'
                jid=h.p.ensure(h.plan.project_id,'parallel','director_review','s1_clip',payload,[item['job_id']])
                h.p.store.update(jid,'unknown')
                with h.p.store.lock:
                    h.p.store.db.execute('UPDATE jobs SET attempts=1 WHERE job_id=?',(jid,));h.p.store.db.commit()
                blocked=self.items(h)[0];self.assertFalse(blocked['can_decide'])
                self.assertIn('未知审片请求',blocked['disabled_reason'])
                with self.assertRaises(AgentError):decide(h.root,h.p.store,h.d.production_settings,h.d.plan,h.d.report,item['review_id'],'pass')
            finally:h.close()


if __name__=='__main__':unittest.main()
