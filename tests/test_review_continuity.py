"""Reviewed artifacts remain visible across scheduling edits, never new visual evidence."""
import unittest
from pathlib import Path

import test_review_queue as queue
from test_director import Director, Harness, fake_visual, PASS
from test_pipeline import temporary_workspace
from manju_agent.director import settings_fingerprint
from manju_agent.human_review import review_queue
from manju_agent.util import AgentError, read_json, write_json
from manju_agent.workbench import Workbench


class ReviewContinuityTests(unittest.TestCase):
    def queue(self):
        case=queue.ReviewQueueTests("test_queue_refuses_plan_setting_or_candidate_changes")
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_operational_edits_do_not_drop_unrelated_pending_and_accepted_reviews(self):
        case=self.queue()
        app=case.app
        case.submit(case.first,"reject")
        settings=app.settings
        settings.limits.max_jobs=1
        settings.limits.max_retries=0
        settings.aliyun.timeout_seconds=30
        settings.comfyui.poll_seconds=.5
        settings.autonomy.max_model_calls=1
        settings.autonomy.max_gpu_tasks=1
        settings.autonomy.shot_concurrency=1
        settings.quality.black_min_seconds=1
        settings.quality.asr_model="changed"
        settings.quality.asr_max_calls=2
        write_json(case.h.root/"config.json",settings.model_dump())
        recovered=Workbench(case.h.root)
        first, second = recovered.snapshot()["human_reviews"]
        self.assertEqual((first["status"],second["status"]),("rejected","pending"))
        self.assertEqual(second["review_id"],case.second["review_id"])
        recovered.command("human-review",{"review_id":second["review_id"],"decision":"pass"})
        self.assertEqual(Workbench(case.h.root).snapshot()["human_reviews"][1]["status"],"passed")
        self.assertEqual(len(case.h.generations),case.before)
        self.assertFalse(recovered.snapshot()["director_current"])

    def test_required_graph_and_visual_model_invalidate_buttons_but_optional_graph_does_not(self):
        case=self.queue()
        app=case.app
        settings=app.settings
        for field,active in (("video_workflow",False),("reference_image_workflow",True)):
            manifest=case.h.root/getattr(settings.comfyui,field)
            body=read_json(manifest)
            write_json(manifest,{**body,"revision":"changed"})
            view=app.snapshot()
            if active:
                self.assertFalse(view["human_reviews"])
                self.assertIn("工作流",view["review_stale_reason"])
                with self.assertRaises(AgentError):
                    case.submit(case.first,"pass")
            else:
                self.assertEqual(view["human_reviews"][0]["review_id"],case.first["review_id"])
        self.assertEqual(len(case.h.generations),case.before)

    def test_legacy_proof_must_reconstruct_original_full_hash_and_body(self):
        case=self.queue()
        h=case.h
        report=h.d.report.copy()
        report.pop("settings_scopes",None)
        report.pop("review_basis",None)
        settings=case.app.settings.model_copy(deep=True)
        settings.limits.max_jobs+=1
        args=(h.root,h.p.store,settings,h.d.plan,report)
        self.assertEqual(len(review_queue(*args)),2)
        report["settings_hash"]="0"*64
        self.assertFalse(review_queue(*args))
        report["settings_hash"]=settings_fingerprint(h.d.production_settings)
        settings.media.fps+=1
        self.assertFalse(review_queue(*args))

    def test_execution_problem_never_grants_adjudication_even_with_a_review_id(self):
        case=self.queue()
        h=case.h
        for problem in h.d.report["remaining_problems"]:
            problem.update(category="execution_mapping",code="workflow_input_missing")
        h.d.persist()
        self.assertTrue(all(not x["can_decide"] for x in case.app.snapshot()["human_reviews"]))
        with self.assertRaises(AgentError):
            case.submit(case.first,"pass")

    def test_export_checks_keep_delivery_settings_in_scope(self):
        tmp=temporary_workspace()
        self.addCleanup(tmp.cleanup)
        h=Harness(Path(tmp.name))
        self.addCleanup(h.close)
        def reviewer(context,frames,refs):
            if context["stage"]=="export" and context["requirements"]["shot_id"]=="s1":
                return fake_visual(context,{**PASS,"decision":"uncertain","identity_passed":None,
                    "issues":[{"code":"unclear","expected":"visible","evidence":"fixture"}]})
            return h.review(context,frames,refs)
        h.d=Director(h.p,decide_provider=h.decide,review_provider=reviewer)
        self.assertEqual(h.run()["result_state"],"needs_review")
        app=Workbench(h.root)
        item,=app.snapshot()["human_reviews"]
        self.assertTrue(item["can_decide"])
        app.settings.quality.black_min_seconds+=.5
        stale,=app.snapshot()["human_reviews"]
        self.assertFalse(stale["can_decide"])
        self.assertIn("交付",stale["disabled_reason"])
        with self.assertRaises(AgentError):
            app.command("human-review",{"review_id":item["review_id"],"decision":"pass"})

    def test_reopening_frozen_plan_after_refusal_keeps_queue_and_rejection_routes(self):
        c=self.queue()
        app,h=c.app,c.h
        app.command("human-review",{"review_id":c.first["review_id"],"decision":"reject"})
        before=h.d.budget.snapshot()["reserved"]
        for _ in range(2):
            h.plan=app._plan()
            h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
            h.d.production_settings.limits.max_jobs=1
            write_json(h.root/"config.json",h.d.production_settings.model_dump())
            with self.assertRaises(AgentError) as exc:
                h.run()
            self.assertEqual(exc.exception.problem["code"],"director_job_budget")
            app=Workbench(h.root)
            first,second=app.snapshot()["human_reviews"]
            self.assertEqual(first["status"],"rejected")
            self.assertEqual(second["review_id"],c.second["review_id"])
            self.assertTrue(second["can_decide"])
            self.assertEqual(h.d.budget.snapshot()["reserved"],before)
        app.command("human-review",{"review_id":second["review_id"],"decision":"pass"})
        project={"project_id":h.plan.project_id}
        self.assertTrue(app.command("resume-preview",project)["blockers"])
        write_json(h.root/"config.json",h.settings.model_dump())
        self.assertFalse(app.command("resume-preview",project)["blockers"])
        self.assertEqual(len(h.generations),c.before)
