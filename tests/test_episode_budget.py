"""Episode preflight and atomic repair reservations. No service or GPU calls."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
import unittest

from manju_agent.director_budget import Budget, check_episode_jobs
from manju_agent.models import AssetRef, Dialogue, Settings
from manju_agent.store import Store
from manju_agent.util import AgentError, digest
from test_correctness import facts_plan
from test_director import Harness, PASS, fake_visual
from test_pipeline import temporary_workspace


class EpisodeBudgetTests(unittest.TestCase):
    def setUp(self):
        temp = temporary_workspace()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'budget.db')
        self.addCleanup(self.store.close)
        self.settings = Settings()
        self.plan = facts_plan()

    def estimate(self, **options):
        return check_episode_jobs(self.store, self.settings, self.plan, **options)

    def test_default_static_job_limit_counts_all_final_reviews(self):
        shot = self.plan.shots[0]
        self.plan.shots = [shot.model_copy(update={'shot_id':f's{i}'}) for i in range(30)]
        with self.assertRaises(AgentError) as caught:
            self.estimate(static_only=True)
        problem = caught.exception.problem
        self.assertEqual(problem['code'], 'director_job_budget')
        self.assertEqual(problem['evidence']['estimated_jobs'], 152)
        self.assertEqual(problem['evidence']['shortfall'], 2)
        self.assertEqual(self.settings.limits.max_jobs, 150)
        self.assertEqual(self.estimate(keyframes_only=True)['estimated_jobs'], 60)
        self.plan.shots.pop()
        self.assertEqual(self.estimate(static_only=True)['estimated_jobs'], 147)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0], 0)

    def test_episode_rejected_before_casting_when_under_budget(self):
        h = Harness(self.root)
        self.addCleanup(h.close)
        h.d.production_settings.limits.max_jobs = 11
        with self.assertRaises(AgentError) as caught:
            h.run()
        self.assertEqual(caught.exception.problem['code'], 'director_job_budget')
        self.assertEqual(caught.exception.problem['evidence']['estimated_jobs'], 12)
        self.assertFalse(h.generations or h.reviews or h.decisions)
        self.assertEqual(h.d.budget.rows(), [])

    def test_job_slots_match_selected_routes_and_optional_audio(self):
        shot = self.plan.shots[0]
        shot.workflow_kind = 'image_to_video'
        shot.video_mode = 'first_last'
        self.plan.dialogue = [Dialogue(line_id='hello',speaker_id='inside',text='你好')]
        shot.dialogue_ids = ['hello']
        self.settings.upscale.enabled = True
        self.settings.quality.asr_model = 'recognizer'
        self.settings.quality.asr_max_calls = 1
        estimate = self.estimate()
        self.assertEqual(estimate['estimated_jobs'], 22)
        self.assertEqual(estimate['additional_by_kind']['end_frame'], 1)
        shot.end_frame = AssetRef(asset_id='last',version=1,purpose='end_frame')
        self.assertEqual(self.estimate()['additional_by_kind']['end_frame_asset'], 1)
        self.assertEqual(self.estimate(simulated=True)['estimated_jobs'], 21)
        self.assertEqual(self.estimate(no_voice=True)['estimated_jobs'], 20)
        self.assertEqual(self.estimate(static_only=True)['estimated_jobs'], 14)
        self.assertEqual(self.estimate(keyframes_only=True)['estimated_jobs'], 4)

    def test_existing_slots_count_once_and_historical_retries_still_count(self):
        rev = digest(self.plan.model_dump())[:20]
        pid = self.plan.project_id
        self.settings.limits.max_jobs = 12
        self.store.ensure(pid, 'other', 'image', 's1', {'seed':1})
        self.store.ensure(pid, rev, 'image', 's1', {'seed':1})
        self.store.ensure(pid, rev, 'director_review', 's1_image', {'supplement':0})
        estimate = self.estimate()
        self.assertEqual(estimate['registered'], 2)
        self.assertEqual(estimate['additional_jobs'], 10)
        self.assertEqual(estimate['estimated_jobs'], 12)
        self.store.ensure(pid, rev, 'director_review', 's1_image', {'supplement':1})
        with self.assertRaises(AgentError) as caught:
            self.estimate()
        self.assertEqual(caught.exception.problem['evidence']['shortfall'], 1)

    def test_prior_image_adoption_can_save_a_slot_but_changed_seed_cannot(self):
        shot = self.plan.shots[0]
        pid = self.plan.project_id
        self.settings.limits.max_jobs = 11
        source = self.store.ensure(pid, 'earlier', 'image', shot.shot_id, {
            'prompt':shot.positive_prompt,'generation':shot.generation,'seed':shot.seed})
        self.store.update(source,'succeeded')
        self.store.put_keyframe_edit(pid,shot.shot_id,{
            'review_id':'previous','source_job':source,'status':'accepted_agent'})
        self.assertEqual(self.estimate()['possible_review_reuse'],1)
        shot.seed+=1
        with self.assertRaises(AgentError):self.estimate()

    def test_repeating_an_ineffective_candidate_does_not_hold_a_second_bundle(self):
        h = Harness(self.root)
        self.addCleanup(h.close)
        def review(context, frames, refs):
            if context['stage']=='image' and context['requirements']['shot_id']=='s1':
                return fake_visual(context, {**PASS,'decision':'rework','issues':[
                    {'code':'missing_subject','expected':'one visible person','evidence':'missing'}]})
            return h.review(context,frames,refs)
        h.d.review_provider = review
        with self.assertRaises(AgentError):
            h.run(keyframes_only=True)
        self.assertIn('strategy_ineffective', [p['code'] for p in h.d.report['remaining_problems']])
        self.assertEqual(sum(s=='s1' for s,_ in h.generations), 2)
        snapshot = h.d.budget.snapshot()
        self.assertEqual(snapshot['reserved']['repair'], 1)
        self.assertEqual(snapshot['reserved']['gpu'], snapshot['submitted']['gpu'])

    @staticmethod
    def claim(budget, owner, prompt='same prompt', **options):
        payload = {'director_bundle':budget.bundle_key(owner), 'prompt':prompt}
        return budget.claim_candidate('s1','image',['missing_subject'],payload,owner,'restore',**options)

    def test_duplicate_claim_across_connections_never_borrows_another_bundle(self):
        other = Store(self.store.path)
        self.addCleanup(other.close)
        budgets = [Budget(store,'p',self.settings.autonomy) for store in (self.store,other)]
        barrier = Barrier(2)
        def claim(index):
            barrier.wait()
            try:
                self.claim(budgets[index],str(index))
                return 'claimed'
            except AgentError as exc:
                return exc.problem['code']
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(claim,range(2)), ['claimed','strategy_pending'])
        budget = budgets[0]
        owner = self.store.db.execute('SELECT owner FROM repair_strategies').fetchone()[0]
        self.claim(budget, owner)
        self.assertEqual([r['key'] for r in budget.rows()], [budget.bundle_key(owner)])
        self.assertEqual(budget.snapshot()['reserved'], {'model':2,'gpu':1,'repair':1})

    def test_denied_bundle_rolls_back_strategy_and_preserves_history(self):
        self.settings.autonomy.max_episode_repairs = 1
        budget = Budget(self.store,'p',self.settings.autonomy)
        self.claim(budget,'first')
        with self.store.db:
            self.store.db.execute("UPDATE repair_strategies SET state='ineffective'")
        history = budget.rows()
        with self.assertRaises(AgentError) as caught:
            self.claim(budget,'second',prompt='different framing')
        self.assertEqual(caught.exception.problem['code'], 'director_budget_exhausted')
        with self.assertRaises(AgentError):
            self.claim(budget,'third',random_retry={'max_retries':1,'reason':'stochastic'})
        rows = self.store.db.execute('SELECT owner,state,attempts FROM repair_strategies').fetchall()
        self.assertEqual([tuple(row) for row in rows], [('first','ineffective',1)])
        self.assertEqual(budget.rows(),history)
