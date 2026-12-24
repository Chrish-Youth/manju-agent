"""Isolated casting, disclosure, provenance and repeat-run regressions."""
import copy
import json
import unittest
from pathlib import Path

from manju_agent.character_lock import bind, make_lock
from manju_agent.delivery_audit import approved_export
from manju_agent.director import Director, status
from manju_agent.director_repair import disclosure, visible_problems
from manju_agent.human_review import decide, review_queue
from manju_agent.offline_guard import forbid_inference
from manju_agent.references import review_references
from manju_agent.util import AgentError, digest, read_json, write_json
from manju_agent.workbench import Workbench
from test_character_lock import add_asset
from test_correctness import approve_semantics
from test_director import Harness, PASS, fake_visual
from test_p0_repairs import finding, set_up_shot
from test_pipeline import temporary_workspace


class PhaseTwoTests(unittest.TestCase):
    def setUp(self):
        blocked=self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse,blocked)
        self.h=h=Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(h.close)
        set_up_shot(h.plan)
        self.store=h.p.store

    def independent(self):
        self.h.plan.story_facts.identity_relations=[]
        approve_semantics(self.h.plan)

    def require_casting(self,stage):
        h=self.h
        def review(ctx,*args):
            if ctx["stage"]==stage and ctx["visual_contract"]["subjects"][0]["character_id"]=="inside":
                return fake_visual(ctx,finding("extra_subject") if stage=="identity" else finding("wrong_state"))
            return h.review(ctx,*args)
        h.d.review_provider=review
        with self.assertRaises(AgentError) as stopped:
            h.run()
        self.assertEqual(stopped.exception.problem["code"],"director_casting_unresolved")
        self.assertEqual(h.d.report["result_state"],"needs_confirmation")
        self.assertFalse(h.d.report.get("delivery") or h.d.report.get("shot_warnings"))
        self.assertFalse(any(j["kind"] in {"image","video","clip","export"} for j in self.store.listing(h.plan.project_id)))
        app=Workbench(h.root)
        view=app.snapshot()
        task,=view["casting_tasks"]
        self.assertFalse(task["can_confirm"])
        self.assertTrue(task["media"] and task["issues"])
        self.assertEqual(view["next_action"],"casting")
        self.assertEqual([t["action"] for t in view["recovery_tasks"]],["casting"])
        self.assertEqual(task["character_id"],"inside")
        return app,task

    def resume_with_upload(self,app,kind,task):
        h=self.h
        ref=add_asset(h.root,self.store,"manual_fix",kind)
        app.command("confirm-identity" if kind=="character" else "confirm-outfit",
                    dict(character_id=task["character_id"],outfit_id=task["outfit_id"],reference=ref.model_dump()))
        h.plan=app._plan()
        h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
        self.assertEqual(h.run()["result_state"],"delivered")
        self.assertFalse(h.d.report.get("casting_problems"))
        self.assertFalse(Workbench(h.root).snapshot()["casting_tasks"])
        return h.d.plan

    def test_only_failed_identity_waits_then_reuses_other_success(self):
        self.independent()
        h=self.h
        app,task=self.require_casting("identity")
        self.assertFalse(task["outfit_id"])
        self.assertIsNone(h.d.plan.visual_identities[0].reference_lock)
        other=h.d.plan.visual_identities[1].reference_lock
        self.assertEqual(other.actor,"agent")
        before=len(h.generations)
        with self.assertRaises(AgentError):
            h.run(retry_failed=True)
        self.assertEqual(len(h.generations),before)
        self.assertEqual(h.d.report["repair_summary"]["attempts"],0)
        plan=self.resume_with_upload(app,"character",task)
        self.assertEqual(plan.visual_identities[0].reference_lock.actor,"user")
        self.assertEqual(plan.visual_identities[1].reference_lock,other)

    def test_failed_outfit_only_waits_for_its_own_replacement(self):
        app,task=self.require_casting("outfit")
        self.assertEqual(task["outfit_id"],"dry")
        face=self.h.d.plan.visual_identities[0].reference_lock
        self.assertTrue(face)
        self.assertIsNone(self.h.d.plan.characters[0].outfits[0].reference_lock)
        self.assertTrue(self.h.d.plan.characters[1].outfits[0].reference_lock)
        plan=self.resume_with_upload(app,"outfit",task)
        self.assertEqual(plan.visual_identities[0].reference_lock,face)
        self.assertEqual(plan.characters[0].outfits[0].reference_lock.actor,"user")

    def test_passed_cast_needs_no_click_and_shared_face_keeps_two_costumes(self):
        h=self.h
        self.assertEqual(h.run()["result_state"],"delivered")
        plan=h.d.plan
        self.assertEqual(len(plan.visual_identities),1)
        self.assertFalse(Workbench(h.root).snapshot()["casting_tasks"])
        a,b=[review_references(h.root,self.store,plan,s) for s in plan.shots]
        self.assertEqual(a["inside"]["sha256"],b["outside"]["sha256"])
        self.assertNotEqual(a["outfit:inside/dry"]["source_job"],b["outfit:outside/wet"]["source_job"])
        self.assertEqual(h.d.report["delivery_audit"]["disclosure"]["status"],"no_warnings")

    def test_wrong_identity_is_rejected_at_lock_binding_and_review(self):
        self.independent()
        h=self.h
        h.run(keyframes_only=True)
        plan=h.d.plan.model_copy(deep=True)
        first,other=plan.visual_identities
        lock=other.reference_lock
        with self.assertRaises(AgentError):
            make_lock(h.root,self.store,lock.reference,"character",plan=plan,character=plan.characters[0])
        first.reference_lock=lock
        plan.characters[0].outfits[0].reference_lock=lock
        with self.assertRaises(AgentError):
            bind(h.root,self.store,plan)
        with self.assertRaises(AgentError):
            review_references(h.root,self.store,plan,plan.shots[0])
        with self.assertRaises(AgentError):
            Workbench(h.root).command("confirm-identity",dict(character_id="inside",reference=lock.reference.model_dump()))

    def test_wrong_costume_rejected_even_when_face_matches(self):
        h=self.h
        h.run(keyframes_only=True)
        plan=h.d.plan.model_copy(deep=True)
        plan.characters[0].outfits[0].reference_lock=plan.characters[1].outfits[0].reference_lock
        with self.assertRaises(AgentError):
            bind(h.root,self.store,plan)
        with self.assertRaises(AgentError):
            review_references(h.root,self.store,plan,plan.shots[0])

    def test_source_mismatch_rejected_even_with_correct_file_hash(self):
        h=self.h
        h.run(keyframes_only=True)
        plan=h.d.plan
        ref=plan.visual_identities[0].reference_lock.reference
        original=self.store.library_asset(ref.asset_id,ref.version)
        self.assertEqual(original["casting_origin"]["character_id"],"inside")
        wrong=plan.characters[0].outfits[0].reference_lock.evidence["source_job"]
        for patch in ({"source_job":wrong},{"source_job":None},
                      {"casting_origin":{**original["casting_origin"],"visual_identity_id":"other"}}):
            with self.subTest(patch=patch),self.store.db:
                self.store.db.execute("UPDATE library_assets SET metadata=? WHERE asset_id=? AND version=?",
                    (json.dumps({**original,**patch}),ref.asset_id,ref.version))
                with self.assertRaises(AgentError):
                    review_references(h.root,self.store,plan,plan.shots[0])

    def test_warning_in_audit_queue_and_reload_does_not_grant_approval(self):
        h=self.h
        def review(ctx,*args):
            if ctx["stage"]=="image" and ctx["requirements"]["shot_id"]=="s1":
                return fake_visual(ctx,finding("extra_subject"))
            return h.review(ctx,*args)
        h.d.review_provider=review
        result=h.run()
        report=status(self.store,h.plan.project_id)
        audit=read_json(Path(result["delivery_audit"]["path"]))
        self.assertEqual(audit["status"],"technical_passed")
        self.assertEqual(audit["disclosure"]["items"],report["remaining_problems"])
        self.assertEqual(audit["disclosure"]["severity_counts"],{"critical":1})
        self.assertEqual(audit["disclosure"]["status"],"needs_review")
        self.assertEqual(report["result_state"],"delivered_with_defects")
        self.assertEqual(report["delivery_audit"],audit)
        self.assertEqual(read_json(h.d.directory/"delivery.json")["director"]["remaining_problems"],report["remaining_problems"])
        for _ in range(2):
            view=Workbench(h.root).snapshot()
            task,=view["recovery_tasks"]
            row,=view["human_reviews"]
            self.assertEqual(task["review_id"],row["review_id"])
            self.assertFalse(row["can_decide"] or task["blocking"])
            self.assertTrue(view["output"])
        for action in ("pass","reject"):
            with self.assertRaises(AgentError):
                decide(h.root,self.store,h.d.production_settings,h.d.plan,report,row["review_id"],action)
        for changes in ({"remaining_problems":[]},{"shot_warnings":{}},{"result_state":"delivered"}):
            self.assertIsNone(approved_export(self.store,h.d.production_settings,h.d.plan,{**report,**changes}))
        changed=h.d.plan.model_copy(deep=True)
        changed.source_revision+=1
        self.assertFalse(review_queue(h.root,self.store,h.d.production_settings,changed,report))

    def test_legacy_warning_projection_is_read_only(self):
        h=self.h
        h.run(keyframes_only=True)
        old={**h.d.report,"shot_warnings":{"s1":{"image":"旧版告警","video":"旧版视频告警"}},
             "remaining_problems":[],"result_state":"delivered_with_defects"}
        old.pop("run_id")
        before=digest(old)
        self.assertEqual(len(visible_problems(old)),2)
        rows=review_queue(h.root,self.store,h.d.production_settings,h.d.plan,old)
        self.assertEqual(len({v["review_id"] for v in rows}),2)
        self.assertTrue(all(not v["can_decide"] and v["severity"]=="unverified" for v in rows))
        self.assertEqual(digest(old),before)

    def test_two_stages_on_one_shot_count_once_per_stage_and_clear_on_regeneration(self):
        h=self.h
        def review(ctx,*args):
            if ctx["requirements"]["shot_id"]=="s1":
                if ctx["stage"]=="image":
                    return fake_visual(ctx,{**finding("unclear"),"decision":"uncertain"})
                if ctx["stage"]=="video":
                    return fake_visual(ctx,{**finding("identity_mismatch"),"identity_passed":False})
            return h.review(ctx,*args)
        h.d.review_provider=review
        h.dynamic()
        view=Workbench(h.root).snapshot()
        data=disclosure(h.d.report)
        self.assertEqual((data["shot_count"],len(data["items"])),(1,2))
        self.assertEqual(data["severity_counts"],{"critical":1,"unverified":1})
        self.assertEqual(data["items"][0]["severity"],"critical")
        self.assertEqual(len(view["human_reviews"]),2)
        tasks=view["recovery_tasks"]
        self.assertEqual({t["stage"] for t in tasks},{"image","video"})
        self.assertEqual(len({t["review_id"] for t in tasks}),2)
        self.assertTrue(view["output"])
        h.plan=h.d.plan.model_copy(deep=True)
        h.plan.shots[0].generation+=1
        h.plan.shots[0].video_generation+=1
        h.plan.shots[0].seed+=1
        h.plan.source_revision+=1
        approve_semantics(h.plan)
        h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
        result=h.dynamic()
        self.assertEqual(result["result_state"],"delivered")
        # The director harness does not run the desktop worker's publish step.
        desktop=Workbench(h.root)
        self.assertFalse(desktop.snapshot()["director_current"])
        desktop.project.plan_path=result["plan"]
        desktop.workspace.save(desktop.project)
        fresh=Workbench(h.root).snapshot()
        self.assertTrue(fresh["output"])
        self.assertFalse(fresh["human_reviews"] or fresh["recovery_tasks"] or h.d.report["remaining_problems"])

    def test_repeat_run_archives_previous_records_but_spending_is_cumulative(self):
        h=self.h
        h.fail_image=True
        h.run(keyframes_only=True)
        first=read_json(h.d.directory/"state.json")
        self.assertEqual(first["repair_summary"]["attempts"],1)
        first["human_resolutions"]={"stale":{"video":{"job_id":"old"}}}
        write_json(h.d.directory/"state.json",first)
        charges=first["budget"]["reserved"]
        before=len(h.generations)
        h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
        h.run(keyframes_only=True)
        second=h.d.report
        self.assertEqual(len(h.generations),before)
        self.assertNotEqual(first["run_id"],second["run_id"])
        self.assertFalse(second["repair_attempts"] or second["human_resolutions"])
        self.assertEqual(second["repair_summary"]["attempts"],0)
        self.assertEqual(second["repair_summary"]["manual_adoptions"],0)
        self.assertEqual(second["budget"]["reserved"],charges)
        path,=(h.d.directory/"rounds").glob("*.json")
        self.assertEqual(read_json(path)["repair_attempts"],first["repair_attempts"])
        self.assertEqual(read_json(path)["human_resolutions"],first["human_resolutions"])

    def test_video_repair_cache_not_counted_as_another_attempt(self):
        h=self.h
        def review(ctx,*args):
            if ctx["stage"]=="video" and ctx["requirements"]["shot_id"]=="s1" and not getattr(self,"sent",False):
                self.sent=True
                return fake_visual(ctx,finding("motion_drift",at_seconds=.2,end_seconds=3.))
            return h.review(ctx,*args)
        h.d.review_provider=review
        h.dynamic()
        self.assertEqual(h.d.report["repair_summary"]["attempts"],1)
        original=h.d.report["stage_results"]["s1"]["video"]["job_id"]
        charges=h.d.report["budget"]["reserved"]
        h.dynamic()
        self.assertFalse(h.posts)
        self.assertEqual(h.d.report["repair_summary"]["attempts"],0)
        self.assertEqual(h.d.report["budget"]["reserved"],charges)
        self.assertEqual(h.d.report["stage_results"]["s1"]["video"]["job_id"],original)
