"""Offline regressions for mixed routes and per-segment evidence accounting."""
import asyncio
from contextlib import closing
from pathlib import Path
import unittest
from unittest.mock import patch

from manju_agent.director import Director
from manju_agent.director_review import review_inputs
from manju_agent.judgment import additional_review_count
from manju_agent.offline_guard import forbid_inference
from manju_agent.store import Store
from manju_agent.util import AgentError
from test_correctness import approve_semantics
from test_director import Harness, PASS, fake_visual, propose
from test_pipeline import temporary_workspace


class ShotReviewScopeTests(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_inference())
        self.root=Path(self.enterContext(temporary_workspace()))

    def harness(self):
        h=Harness(self.root)
        self.addCleanup(h.close)
        return h

    def test_export_rechecks_each_segment_once_and_reuses_results_after_restart(self):
        h=self.harness()
        calls=[]
        def review(ctx,frames,refs):
            if ctx['stage']=='export':
                calls.append((ctx['requirements']['shot_id'],ctx['supplement']))
                if not ctx['supplement']:
                    return fake_visual(ctx,{**PASS,'decision':'uncertain','identity_passed':None,
                        'issues':[{'code':'unclear','expected':'visible face','evidence':'synthetic occlusion'}]})
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        self.assertEqual(h.run()['result_state'],'delivered')
        self.assertEqual(calls,[('s1',0),('s1',1),('s2',0),('s2',1)])
        parents=[r for r in h.d.budget.rows() if r['key'].startswith('evidence:export:')]
        self.assertEqual(sorted(r['shot'] for r in parents),['s1','s2'])
        reserved=h.d.budget.snapshot()['reserved']
        h.d=Director(h.p,decide_provider=h.decide,review_provider=review)
        self.assertEqual(h.run()['result_state'],'delivered')
        self.assertEqual(h.d.budget.snapshot()['reserved'],reserved)
        self.assertEqual(len(calls),4)
        # A stale report cannot borrow the neighbouring clip's motion policy.
        report=h.d.report
        report['shot_results']['s1']=report['shot_results']['s2']
        segment=next(ctx['segment'] for ctx,_,_ in h.reviews if ctx['stage']=='export')
        with self.assertRaises(AgentError) as caught:
            review_inputs(h.d,h.p,h.d.plan,h.d.plan.shots[0],report['delivery_job'],'export',
                          context_extra={'segment':segment})
        self.assertEqual(caught.exception.problem['code'],'review_clip_stale')

    def test_same_export_window_shares_limit_across_renames_and_unscoped_history_counts(self):
        with closing(Store(self.root/'state.db')) as store:
            def record(segment,version):
                context={'stage':'export','supplement':1,'segment':segment}
                payload={'source_job':'old','source_sha256':'same','context':context,'policy':{'version':version}}
                jid=store.ensure('project','old','director_review','old_export',payload)
                store.begin(jid)
                store.update(jid,'unknown')
            def count(start):
                return additional_review_count(store,'project','new','same','export',
                    segment={'shot_id':'renamed','start':start,'duration':2.0})
            record({'shot_id':'old','start':0,'duration':2},'older protocol')
            self.assertEqual((count(0),count(2)),(1,0))
            self.assertEqual(count(1),1)  # overlapping window is not a fresh allowance
            record(None,'no segment recorded')
            self.assertEqual((count(0),count(2)),(2,1))

    def test_mixed_sources_keep_dynamic_motion_and_recheck_static_identity(self):
        h=self.harness()
        seen={}
        def review(ctx,frames,refs):
            sid=ctx['requirements']['shot_id']
            if ctx['stage'] in ('clip','export'):
                seen[sid,ctx['stage']]=ctx
                if sid=='s1' and ctx['stage']=='clip' and not ctx.get('review_disagreement'):
                    return fake_visual(ctx,{**PASS,'decision':'rework','identity_passed':False,
                        'issues':[{'code':'identity_mismatch','expected':'locked face','evidence':'synthetic difference'}]})
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        # Harness.dynamic installs a fake video backend and initially marks all
        # shots dynamic. Select a still for the first shot before dispatch.
        run=h.d.run
        async def mixed(plan,**kwargs):
            plan.shots[0].workflow_kind='text_to_image'
            approve_semantics(plan)
            return await run(plan,**kwargs)
        with patch.object(h.d,'run',mixed):
            result=h.dynamic()
        self.assertEqual(result['result_state'],'delivered')
        self.assertEqual(len(h.posts),1)
        self.assertEqual(seen['s1','clip']['supplement'],1)
        self.assertIn('review_disagreement',seen['s1','clip'])
        for stage in ('clip','export'):
            static=seen['s1',stage]
            self.assertEqual(static['motion_mode'],'static_comic_camera')
            self.assertEqual(static['visual_contract']['check_scopes']['action'],'representative_pose')
            dynamic=seen['s2',stage]
            self.assertEqual(dynamic['motion_mode'],'per_shot_generation')
            self.assertIn('action',dynamic['visual_contract'].get('endpoint_checks',['action','continuity']))

    def test_per_shot_still_repairs_clip_and_export_and_rechecks_both(self):
        h=self.harness()
        for shot in h.plan.shots:shot.workflow_kind='text_to_image'
        def review(ctx,frames,refs):
            sid=ctx['requirements']['shot_id']
            if (sid,ctx['stage']) in [('s1','clip'),('s2','export')] and sum(s==sid for s,_ in h.generations)==1:
                return fake_visual(ctx,{**PASS,'decision':'rework','state_passed':False,
                    'issues':[{'code':'wrong_state','expected':'dry outfit','evidence':'synthetic wet outfit'}]})
            return h.review(ctx,frames,refs)
        def decide(obs):
            proposal=propose(obs)
            if obs.get('origin_stage') in ('clip','export'):proposal['recipe']='restore_state'
            return proposal
        h.d.review_provider=review
        h.d.decide_provider=decide
        result=asyncio.run(h.d.run(h.plan,no_voice=True))
        self.assertEqual(result['result_state'],'delivered')
        self.assertEqual({sid:v['origin_stage'] for sid,v in h.d.report['final_repairs'].items()},
                         {'s1':'clip','s2':'export'})
        self.assertTrue(all(sum(s==sid for s,_ in h.generations)==2 for sid in ('s1','s2')))

    def test_still_or_keyframe_only_ignores_inactive_video_constraints(self):
        h=self.harness()
        shot=h.plan.shots[0]
        shot.workflow_kind='image_to_video'
        shot.estimated_duration_seconds=h.d.production_settings.comfyui.max_video_seconds+1
        shot.video_mode='first_last'
        shot.end_frame_prompt=''
        approve_semantics(h.plan)
        for options,expected in (({'keyframes_only':True},'keyframes_complete'),({'static_only':True},'delivered')):
            with self.subTest(options=options):
                result=asyncio.run(h.d.run(h.plan,no_voice=True,**options))
                self.assertEqual(result['director']['result_state'],expected)
        self.assertFalse(any(d['stage']=='constraints' for d in h.decisions))
        with self.assertRaises(AgentError) as caught:
            asyncio.run(h.d.run(h.plan,no_voice=True))
        self.assertEqual(caught.exception.problem['code'],'director_constraint_blocked')


if __name__=='__main__':unittest.main()
