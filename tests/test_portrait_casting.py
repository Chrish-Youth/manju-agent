"""Autonomous casting has its own composition, not the first story shot."""
import json
import unittest
from pathlib import Path

from test_correctness import approve_semantics
from test_character_lock import add_asset
from test_director import Harness, PASS, fake_visual
from test_pipeline import temporary_workspace
from manju_agent.casting_queue import check_pending_look, current_casting_report
from manju_agent.character_lock import enable, make_lock
from manju_agent.director import portrait_plan
from manju_agent.util import AgentError, UnknownSubmission, digest


class PortraitCastingTests(unittest.TestCase):
    def setUp(self):
        tmp=temporary_workspace()
        self.addCleanup(tmp.cleanup)
        self.h=h=Harness(Path(tmp.name))
        self.addCleanup(h.close)
        h.plan.scenes[0].description="在茶水间隔着圆桌对坐"
        h.plan.story_facts.scenes[0].description=h.plan.scenes[0].description
        approve_semantics(h.plan)

    def test_studio_applies_to_generation_repair_and_review_but_never_episode(self):
        h=self.h
        first=[]
        def review(context,frames,refs):
            if context["stage"]=="outfit" and not first:
                first.append(context)
                return fake_visual(context,{**PASS,"decision":"rework","summary":"two copies",
                    "issues":[{"code":"missing_subject","expected":"single subject","evidence":"duplicate"}]})
            return h.review(context,frames,refs)
        h.d.review_provider=review
        h.run(keyframes_only=True)
        self.assertTrue(first)
        self.assertEqual(h.d.plan.scenes,h.plan.scenes)
        self.assertEqual(h.d.plan.aspect_ratio,"9:16")
        seen=set()
        for context in first+[r[0] for r in h.reviews]:
            stage=context["stage"]
            seen.add(stage)
            req=context["requirements"]
            if stage in {"identity","outfit"}:
                self.assertEqual(req["aspect_ratio"],"1:1")
                self.assertIn("单人定妆",req["cast"]["scene"]["description"])
                self.assertEqual(req["facts"]["scene"],[])
                self.assertNotIn("茶水间",json.dumps(req,ensure_ascii=False))
                self.assertIn("person_count",context["visual_contract"]["portrait_layout"])
            elif stage=="image":
                self.assertEqual(req["cast"]["scene"]["description"],h.plan.scenes[0].description)
                self.assertEqual(req["aspect_ratio"],h.plan.aspect_ratio)
                self.assertNotIn("portrait_layout",context["visual_contract"])
        self.assertTrue({"image","identity","outfit"} <= seen)
        rows=h.p.store.db.execute("SELECT kind,payload FROM jobs WHERE kind IN ('look_candidate','image_candidate')").fetchall()
        self.assertTrue(any(row["kind"]=="image_candidate" for row in rows))
        for row in rows:
            payload=json.loads(row["payload"])
            self.assertEqual(payload["aspect_ratio"],"1:1")
            self.assertNotIn("茶水间",payload["compiled_prompt"])
            self.assertIn("one person shown once",payload["compiled_prompt"])
            if payload["refs"]:
                self.assertIn("单人定妆",payload["compiled_prompt"])
                self.assertEqual(payload["refs"][0]["sha256"],h.d.plan.visual_identities[0].reference_lock.sha256)

    def test_studio_does_not_collide_with_an_episode_location(self):
        plan=self.h.plan
        plan.scenes[0].scene_id="portrait_0"
        plan.story_facts.scenes[0].scene_id="portrait_1"
        studio=portrait_plan(plan)
        self.assertNotIn(studio.scenes[0].scene_id,{"portrait_0","portrait_1"})
        self.assertEqual(len(plan.scenes),1)

    def test_unknown_older_generation_does_not_trigger_a_new_layout_request(self):
        h=self.h
        lid="look_"+digest([h.plan.characters[0].character_id,None])[:16]
        jid=h.p.store.ensure(h.plan.project_id,"prior","look_candidate",lid,{"aspect_ratio":"16:9"})
        h.p.store.begin(jid)
        h.p.store.update(jid,"unknown")
        with self.assertRaises(UnknownSubmission):
            h.run(keyframes_only=True)
        self.assertEqual(h.generations,[])
        self.assertEqual(h.p.store.get(jid)["attempts"],1)

    def test_pending_repair_and_review_only_allow_reconciliation_of_same_generation(self):
        store=self.h.p.store
        old={"aspect_ratio":"16:9"}
        jid=store.ensure("p","r","look_candidate","face",old)
        store.update(jid,"succeeded")
        other=store.ensure("p","r","image_candidate","face",{"repair_basis_job":jid})
        store.update(other,"unknown")
        for stage in ("repair","review"):
            if stage=="review":
                store.update(other,"succeeded")
                review=store.ensure("p","r","director_review","face_outfit",{"source_job":other})
                store.update(review,"submitting")
            check_pending_look(store,"p","face",old)
            check_pending_look(store,"p","another",{"aspect_ratio":"1:1"})
            with self.assertRaises(UnknownSubmission):
                check_pending_look(store,"p","face",{"aspect_ratio":"1:1"})
        store.update(review,"succeeded")
        check_pending_look(store,"p","face",{"aspect_ratio":"1:1"})

    def test_two_portraits_cannot_be_adopted_based_on_a_pass_label(self):
        h=self.h
        h.d.review_provider=lambda ctx,frames,refs:fake_visual(ctx,{**PASS,"person_count":2})
        with self.assertRaises(AgentError) as got:
            h.run(keyframes_only=True)
        self.assertIn(got.exception.problem["code"],{"visual_missing_subject","director_review_insufficient","director_casting_unresolved"})
        self.assertFalse(any(i.reference_lock for i in h.d.plan.visual_identities))

    def test_only_a_verified_changed_face_supersedes_its_failed_outfit_in_the_view(self):
        h=self.h
        store=h.p.store
        plan=enable(h.plan)
        identity=plan.visual_identities[0]
        identity.reference_lock=make_lock(h.root,store,add_asset(h.root,store),"character")
        ref={"purpose":"character","target_id":"inside","sha256":identity.reference_lock.sha256}
        jid=store.ensure(plan.project_id,"prior","image_candidate","look_costume",{"refs":[ref]})
        store.update(jid,"succeeded")
        failed={"job_id":jid,"character_id":"inside","outfit_id":"dry","code":"strategy_ineffective"}
        report={"snapshot_hash":digest(plan.model_dump()),"casting_problems":{jid:failed},
                "last_problem":{"code":"strategy_ineffective","objects":["look_costume"]}}
        plan.source_revision+=1
        self.assertIs(current_casting_report(h.root,store,plan,report),report)
        identity.reference_lock=make_lock(h.root,store,add_asset(h.root,store,"changed",color="blue"),"character")
        view=current_casting_report(h.root,store,plan,report)
        self.assertEqual(view["casting_problems"],{})
        self.assertNotIn("last_problem",view)
        self.assertEqual(view["historical_blocks"],[report["last_problem"]])
        self.assertEqual(report["casting_problems"],{jid:failed})
        identity.reference_lock.sha256="0"*64
        self.assertIs(current_casting_report(h.root,store,plan,report),report)
