"""Nonblocking shot queue and real local FFmpeg previews; synthetic providers."""
import asyncio
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from test_pipeline import temporary_workspace
from test_director import Harness, fake_visual, PASS
from manju_agent.acceptance import record, adopt_token
from manju_agent.desktop import DesktopWorker, DesktopWorkspace
from manju_agent.review_preview import specification, render
from manju_agent.util import AgentError, file_hash, read_json, write_json
from manju_agent.workbench import Workbench
from manju_agent.models import Settings


class ReviewPreviewTests(unittest.TestCase):
    def conflict(self,h):
        original=h.review
        def review(context,frames,refs):
            if context['stage']=='clip' and context['requirements']['shot_id']=='s1':
                return fake_visual(context,{**PASS,'decision':'rework','identity_passed':False,'summary':'synthetic unresolved identity dispute','issues':[{'code':'identity_mismatch','expected':'original face','evidence':'synthetic different nose and eyes'}]})
            return original(context,frames,refs)
        h.d.review_provider=review

    def test_clip_dispute_outputs_marked_episode_without_adopting_and_resumes_from_cache(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));self.conflict(h)
            try:
                result=h.run();preview=result['review_preview']
                self.assertEqual(result['result_state'],'needs_review');self.assertFalse(result['adopted'])
                self.assertTrue(preview);folder=Path(preview['path']).parent
                spec=read_json(folder/'review-preview.json')
                self.assertEqual([s['shot_id'] for s in spec['segments']],['s1','s2'])
                self.assertEqual([s['state'] for s in spec['segments']],['pending_candidate','ready'])
                self.assertAlmostEqual(h.p.media.probe_video(Path(preview['path']))['duration'],sum(s['duration'] for s in spec['segments']),delta=.1)
                self.assertIn('候选待审',(folder/'subtitles.ass').read_text('utf-8'))
                self.assertIn('未正式采用',(folder/'subtitles.ass').read_text('utf-8'))
                self.assertEqual(read_json(folder/'qa.json')['quality_status'],'needs_review')
                self.assertNotIn('clip',h.d.report['stage_results']['s1'])
                self.assertIsNone(h.p.store.db.execute("SELECT job_id FROM jobs WHERE kind='export'").fetchone())
                budget=copy.deepcopy(h.d.budget.snapshot()['reserved']);counts=(len(h.generations),len(h.reviews))
                jid=h.d.report['review_preview']['job_id'];before=file_hash(Path(preview['path']))
                again=h.run(retry_failed=True)
                self.assertEqual(again['review_preview']['path'],preview['path'])
                self.assertEqual(file_hash(Path(preview['path'])),before)
                self.assertEqual(h.p.store.get(jid)['attempts'],1)
                self.assertEqual(h.d.budget.snapshot()['reserved'],budget)
                self.assertEqual((len(h.generations),len(h.reviews)),counts)
            finally:h.close()

    def test_missing_image_keeps_slot_and_other_shot_and_no_fake_quality_pass(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));normal=h.review
            def unclear(context,frames,refs):
                if context['stage']=='image' and context['requirements']['shot_id']=='s1':
                    return fake_visual(context,{**PASS,'decision':'uncertain','identity_passed':None,'summary':'hidden face','issues':[{'code':'unclear','expected':'visible face','evidence':'synthetic occlusion'}]})
                return normal(context,frames,refs)
            h.d.review_provider=unclear
            try:
                result=h.run();spec=read_json(Path(result['review_preview']['path']).parent/'review-preview.json')
                self.assertEqual([s['state'] for s in spec['segments']],['placeholder','ready'])
                self.assertEqual(spec['segments'][1]['start'],h.plan.shots[0].estimated_duration_seconds)
                self.assertEqual(len(spec['segments']),len(h.plan.shots))
                self.assertNotIn('image',h.d.report['stage_results'].get('s1',{}))
                self.assertIn('clip',h.d.report['stage_results']['s2'])
            finally:h.close()

    def test_preview_failure_preserves_queue_and_does_not_hide_completed_shot(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));self.conflict(h)
            try:
                with patch('manju_agent.review_preview.render',side_effect=AgentError('injected encoder error')):
                    result=h.run()
                self.assertEqual(result['result_state'],'needs_review');self.assertIsNone(result['review_preview'])
                self.assertTrue(h.d.report['remaining_problems']);self.assertIn('encoder error',h.d.report['review_preview_problem']['message'])
                self.assertIn('clip',h.d.report['stage_results']['s2'])
                self.assertNotIn('review_preview',h.d.report)
            finally:h.close()

    def test_preview_cannot_be_adopted_and_changed_source_invalidates_it(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));self.conflict(h)
            try:
                h.run();jid=h.d.report['review_preview']['job_id']
                with self.assertRaises(AgentError) as error:
                    record(h.p.store,jid,{}, {},scope='manual',status='accepted_manual',actor='user')
                self.assertEqual(error.exception.problem['code'],'review_preview_not_adoptable')
                saved=record(h.p.store,jid,{}, {},scope='manual',status='needs_review',actor='system')
                with self.assertRaises(AgentError):adopt_token(h.p.store,saved['token'])
                spec=h.p.store.get(jid)['payload'];candidate=Path(spec['segments'][0]['clip']['path'])
                candidate.write_bytes(candidate.read_bytes()+b'changed')
                self.assertFalse(h.p.store.reusable(jid))
                directory=Path(f)/'invalid-preview';directory.mkdir()
                with self.assertRaises(AgentError):render(h.p.media,spec,directory,'fixture')
            finally:h.close()

    def test_final_review_collects_all_failed_shots_and_keeps_formal_delivery_unadopted(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));checked=[];normal=h.d.check_stage
            async def review(p,plan,shot,jid,stage,**kw):
                if stage=='export':
                    checked.append(shot.shot_id)
                    raise AgentError('synthetic final dispute',code='review_conflict',objects=[shot.shot_id])
                return await normal(p,plan,shot,jid,stage,**kw)
            h.d.check_stage=review
            try:
                result=h.run();self.assertEqual(checked,['s1','s2'])
                self.assertEqual(result['result_state'],'needs_review');self.assertTrue(result['review_preview'])
                self.assertEqual(len(h.d.report['remaining_problems']),2)
                self.assertFalse((h.d.directory/'delivery.json').exists())
                self.assertTrue(all('export' not in s for s in h.d.report['stage_results'].values()))
            finally:h.close()

    def test_workbench_exposes_current_review_separately_and_hides_changed_plan_or_settings(self):
        with temporary_workspace() as f:
            h=Harness(Path(f));self.conflict(h)
            try:
                h.run();app=Workbench(Path(f));data=app.snapshot()
                self.assertTrue(data['review_preview']['url']);self.assertEqual(data['output'],'')
                self.assertTrue(data['director_current']);self.assertFalse(data['review_preview']['adopted'])
                app.settings.media.fps+=1
                self.assertIsNone(app.snapshot()['review_preview'])
                app.settings.media.fps-=1
                plan=read_json(Path(app.project.plan_path));plan['shots'][0]['action']+=' modified'
                write_json(Path(app.project.plan_path),plan)
                self.assertIsNone(app.snapshot()['review_preview'])
            finally:h.close()

    def test_desktop_partial_completion_does_not_publish_review_as_formal_output(self):
        with temporary_workspace() as f:
            root=Path(f);workspace=DesktopWorkspace(root)
            project=workspace.prepare('fixture','story',15,'9:16',True,Settings())
            from manju_agent.demo import demo_plan
            plan=demo_plan();plan.project_id=project.project_id
            path=root/'projects'/project.project_id/'plan.json';write_json(path,plan.model_dump());project.plan_path=str(path)
            events=[]
            def invoke(root,args,on_line):
                if args[0]=='doctor':return 0,{'ready':True},'{}'
                return 0,{'path':str(path),'plan':str(path),'result_state':'needs_review','review_only':True,'review_preview':{'path':'local-review.mp4'}},'{}'
            worker=DesktopWorker(workspace,project,'make',lambda k,v:events.append((k,v)),invoke=invoke)
            worker.run()
            self.assertEqual(project.output_path,'');self.assertIn('审片预览就绪',project.stage)
            self.assertFalse([e for e in events if e[0]=='failed'])
            self.assertEqual(next(e[1] for e in events if e[0]=='complete')['result_state'],'needs_review')


if __name__=='__main__':unittest.main()
