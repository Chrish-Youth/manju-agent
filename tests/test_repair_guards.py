"""Bounded decisions, verified reference roles and admission on a nearly full episode."""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from manju_agent.aliyun import AliyunClient
from manju_agent.director import Director, RECIPES
from manju_agent.director_actions import video_correction, recipes
from manju_agent.director_budget import Budget
from manju_agent.h3 import assemble
from manju_agent.offline_guard import forbid_inference
from manju_agent.util import AgentError, UnknownSubmission
from manju_agent.workbench import Workbench
from test_director import Harness, PASS, fake_visual
from test_directed_repair import eligible, reject
from test_pipeline import temporary_workspace


class RepairGuardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        self.root=Path(self.enterContext(temporary_workspace()))

    def harness(self):
        h=Harness(self.root)
        self.addCleanup(h.close)
        h.d.decide_provider=eligible
        return h

    def test_sdk_structured_proposals_have_an_evidence_bound_alternative(self):
        h=self.harness()
        h.p.aliyun.settings.base_url="https://dashscope.aliyuncs.com/api/v1"
        h.p.aliyun.settings.llm_output_mode="json_schema"
        decisions=[]
        semantic=[]
        def sdk(**kw):
            system=kw["messages"][0]["content"][0]["text"]
            context=json.loads(kw["messages"][1]["content"][0]["text"])
            if "allowed_actions" in system:
                choices=kw["response_format"]["json_schema"]["schema"]["properties"]
                self.assertIn("stop",choices["action"]["enum"])
                self.assertNotIn("adopt",choices["action"]["enum"])
                value=eligible(context)
                self.assertIn(value["recipe"],choices["recipe"]["enum"])
                decisions.append(value["recipe"])
            elif "prompt" in context and "requirements" in context:
                semantic.append(context["prompt"])
                value={"decision":"pass","issues":[],"note":"synthetic semantic check"}
            elif (context["stage"]=="image" and context["requirements"]["shot_id"]=="s1"
                  and len(decisions)<2):
                value=reject(context,"wrong_state")
            else:
                value=fake_visual(context,PASS)
            return {"status_code":200,"request_id":"offline-sdk","output":{"choices":[
                {"finish_reason":"stop","message":{"content":[{"text":json.dumps(value)}]}}]}}
        h.p.aliyun._call=sdk
        h.p.aliyun.call=AliyunClient.call.__get__(h.p.aliyun,AliyunClient)
        h.p.aliyun.settings.api_key_env="MANJU_OFFLINE_FIXTURE"
        self.enterContext(patch.dict(os.environ,{"MANJU_OFFLINE_FIXTURE":"isolated-test"}))
        h.d=Director(h.p)
        self.assertEqual(h.run()["result_state"],"delivered")
        self.assertEqual(decisions,["restore_state","match_reference"])
        self.assertEqual(len(set(semantic)),2)
        self.assertIn("garment region",semantic[1])
        self.assertEqual(h.d.report["repair_summary"]["passed_recheck"],1)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],2)
        self.assertEqual(sum(s=="s2" for s,_ in h.generations),1)
        self.assertEqual(h.run()["result_state"],"delivered")
        self.assertEqual(len(decisions),2)
        self.assertEqual(len(semantic),2)

    def test_concurrent_repair_forecast_allows_only_one_complete_repair(self):
        h=self.harness()
        h.p.settings.limits.max_jobs=h.d.production_settings.limits.max_jobs=15
        def review(ctx, frames, refs):
            if ctx["stage"]=="image" and sum(s==ctx["requirements"]["shot_id"] for s,_ in h.generations)==1:
                return reject(ctx,"missing_subject")
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        self.assertEqual(h.run()["result_state"],"needs_review")
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],1)
        self.assertEqual(sum(s in {"s1","s2"} for s,_ in h.generations),3)
        problem,=h.d.report["remaining_problems"]
        self.assertEqual(problem["code"],"director_job_budget")
        self.assertEqual(problem["evidence"]["estimated_jobs"],18)
        self.assertEqual(problem["evidence"]["shortfall"],3)
        self.assertEqual(h.p.store.db.execute("SELECT COUNT(*) FROM jobs WHERE kind='image_candidate'").fetchone()[0],1)

    def test_semantic_rejection_blocks_dispatch_and_adoption(self):
        h=self.harness()
        h.fail_image=True
        with patch("manju_agent.director.review_compiled_prompt",side_effect=AgentError(
                "injected contradiction",code="compiled_prompt_semantics",category="review_inconclusive")):
            self.assertEqual(h.run()["result_state"],"needs_review")
        self.assertEqual(sum(s=="s1" for s,_ in h.generations),1)
        self.assertNotIn("image",h.d.report["stage_results"].get("s1",{}))
        issue,=h.d.report["remaining_problems"]
        self.assertEqual(issue["code"],"compiled_prompt_semantics")
        self.assertIn("repair_source_assessment",issue["evidence"])
        self.assertFalse(h.p.store.db.execute("SELECT 1 FROM jobs WHERE kind='image_candidate'").fetchone())

    def test_insufficient_model_budget_rolls_back_undispatchable_repair(self):
        h=self.harness()
        h.fail_image=True
        # The first rejection in this serial fixture has two model slots
        # remaining. A new prompt also needs a separate semantic review.
        h.d.production_settings.autonomy.shot_concurrency=1
        h.d.production_settings.autonomy.max_model_calls=13
        self.assertEqual(h.run()["result_state"],"needs_review")
        problem=next(p for p in h.d.report["remaining_problems"] if "s1" in p["objects"])
        self.assertEqual(problem["code"],"director_budget_exhausted")
        self.assertIn("assessment",problem["evidence"])
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],0)
        self.assertFalse(h.p.store.db.execute("SELECT 1 FROM jobs WHERE kind='prompt_semantic_review'").fetchone())
        self.assertFalse(h.p.store.db.execute("SELECT 1 FROM repair_strategies WHERE shot='s1'").fetchone())
        self.assertEqual(sum(s=="s1" for s,_ in h.generations),1)

    def test_identical_failed_solution_not_retried_on_different_evidence_wording(self):
        h=self.harness()
        calls=[]
        def review(ctx, frames, refs):
            if ctx["stage"]=="image" and ctx["requirements"]["shot_id"]=="s1":
                calls.append(ctx)
                result=reject(ctx,"missing_subject")
                result["issues"][0]["expected"]="same person, different phrasing "+str(len(calls))
                return result
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        for _ in range(2):
            self.assertEqual(h.run(retry_failed=True)["result_state"],"needs_review")
            self.assertEqual(h.d.report["remaining_problems"][0]["code"],"strategy_ineffective")
        self.assertEqual(len(calls),2)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],1)
        self.assertEqual(sum(s=="s1" for s,_ in h.generations),2)

    def test_video_repairs_preserve_alignment_references_and_existing_nonvisual_sections(self):
        for mode in ("first_frame","first_last","ref2va"):
            labels=[{"label":"<Picture 1>"}]
            fields={"integrated_multimodal_description":"[Shot 1] One actor raises a key.",
                    "overall_soundscape":"N/A","non_diegetic_music":"N/A"}
            if mode=="first_last":
                labels.append({"label":"<Picture 2>"})
            if mode=="ref2va":
                fields["detailed_description"]=fields.pop("integrated_multimodal_description")
                fields.update(subject_definitions="<Subject 1> from <Picture 1>",
                              summary="[reference generation] single subject",
                              retention_analysis="Preserve <Subject 1>")
            payload={"mode":mode,"duration":6,"references":labels,"prompt":assemble(mode,6,fields,labels)}
            prompts=[video_correction(payload,recipe) for recipe in RECIPES["repair_video"]]
            self.assertEqual(len(prompts),len(set(prompts)))
            for prompt in prompts:
                self.assertIn("[Shot 1] One actor raises a key.",prompt)
                self.assertIn("<Picture 1>" if mode!="first_last" else "Picture 2",prompt)
                self.assertTrue(prompt.endswith("overall_soundscape: N/A\n\nnon_diegetic_music: N/A"))
                self.assertNotIn("[Shot 2]",prompt)
            with self.assertRaises(AgentError):
                video_correction({**payload,"prompt":payload["prompt"].replace("[Shot 1]","[Shot 2]")},"restore_state")

    def test_no_reference_strategy_from_an_issue_code_or_guess_alone(self):
        for code in ("identity_mismatch","wrong_state","unclear","other"):
            obs={"stage":"image","verdict":{"decision":"rework","issues":[{"code":code}]},
                 "failed_recipes":["restore_state","restore_identity"]}
            available=recipes(obs,["stop","repair_image"],RECIPES)
            self.assertFalse(available["repair_image"])
            self.assertEqual(available["stop"],["stop"])

    def test_changed_recipe_cannot_send_past_an_unknown_request_for_the_same_video(self):
        h=self.harness()
        store=h.p.store
        pid=h.plan.project_id
        budget=Budget(store,pid,h.p.settings.autonomy)
        first={"repair_basis_job":"same-video","director_bundle":"bundle:d1","director_decision":"d1",
               "prompt":"first instructions"}
        first["strategy_fingerprint"]=budget.claim_candidate("s1","video",["motion_drift"],first,"d1","initial")
        jid=store.ensure(pid,"rev","video_candidate","s1",first)
        store.begin(jid)
        store.update(jid,"unknown")
        second={**first,"director_bundle":"bundle:d2","director_decision":"d2","prompt":"changed instructions"}
        with self.assertRaises(UnknownSubmission):
            budget.claim_candidate("s1","video",["motion_drift"],second,"d2","new recipe")
        self.assertEqual(budget.snapshot()["reserved"]["repair"],1)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM repair_strategies").fetchone()[0],1)
        self.assertEqual(budget.claim_candidate("s1","video",["motion_drift"],first,"d1","initial"),
                         first["strategy_fingerprint"])

    def test_cached_repaired_image_cannot_mask_an_unresolved_review(self):
        h=self.harness()
        h.fail_image=True
        h.run(keyframes_only=True)
        store=h.p.store
        selected=h.d.report["stage_results"]["s1"]["image"]
        accepted=store.assessment(selected["assessment"])
        payload=store.get(accepted["evidence"]["review_job"])["payload"]
        payload["policy"]["version"]="unresolved-older-contract"
        unknown=store.ensure(h.plan.project_id,"other","director_review","s1_image",payload,[selected["job_id"]])
        store.begin(unknown)
        store.update(unknown,"unknown")
        before=len(h.generations)
        self.assertEqual(h.run(retry_failed=True)["result_state"],"needs_review")
        self.assertEqual(h.d.report["remaining_problems"][0]["category"],"submission_unknown")
        self.assertEqual(len(h.generations),before)
        self.assertEqual(store.get(unknown)["attempts"],1)
        self.assertFalse(store.db.execute("SELECT 1 FROM jobs WHERE logical_id='s1' AND kind='clip'").fetchone())

    def test_manual_drawing_is_preserved_and_a_later_clip_rejection_is_actionable(self):
        h=self.harness()
        def review(ctx,frames,refs):
            if ctx["requirements"]["shot_id"]=="s1" and sum(s=="s1" for s,_ in h.generations)==1:
                if ctx["stage"]=="image":
                    return reject(ctx,"other")
                if ctx["stage"]=="clip":
                    return reject(ctx,"wrong_state")
            return h.review(ctx,frames,refs)
        h.d.review_provider=review
        self.assertEqual(h.run()["result_state"],"needs_review")
        app=Workbench(h.root)
        item,=app.snapshot()["human_reviews"]
        self.assertEqual(item["stage"],"image")
        app.command("human-review",{"review_id":item["review_id"],"decision":"pass"})
        h.plan=app._plan()
        h.d=Director(h.p,decide_provider=eligible,review_provider=review)
        self.assertEqual(h.run()["result_state"],"needs_review")
        issue,=app.snapshot()["human_reviews"]
        self.assertTrue(issue["can_decide"],issue.get("disabled_reason"))
        self.assertEqual((issue["stage"],issue["issues"][0]["code"]),("clip","wrong_state"))
        self.assertNotIn("clip",h.d.report["stage_results"]["s1"])
        token=h.d.report["human_resolutions"]["s1"]["image"]["assessment"]
        self.assertEqual(h.p.store.assessment(token)["status"],"accepted_manual")
        self.assertEqual(sum(s=="s1" for s,_ in h.generations),1)
        app.command("human-review",{"review_id":issue["review_id"],"decision":"reject"})
        h.plan=app._plan()
        h.d=Director(h.p,decide_provider=eligible,review_provider=review)
        self.assertEqual(h.run()["result_state"],"delivered")
        self.assertEqual(sum(s=="s1" for s,_ in h.generations),2)
        self.assertEqual(sum(s=="s2" for s,_ in h.generations),1)
        self.assertEqual(h.p.store.assessment(token)["status"],"accepted_manual")
