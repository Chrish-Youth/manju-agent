"""Complete a frozen export review before changing any inputs to the next one."""
import json
import unittest
from pathlib import Path

from manju_agent.offline_guard import forbid_inference
from manju_agent.util import AgentError
from test_directed_repair import eligible, reject
from test_director import Director, Harness
from test_pipeline import temporary_workspace


class ExportRepairTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        self.h = h = Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(h.close)
        self.history = []
        self.seen = set()
        self.codes = {"s1":"distortion", "s2":"distortion"}

        def review(ctx, frames, refs):
            sid = ctx["requirements"]["shot_id"]
            if ctx["stage"] == "export":
                self.history.append((len(self.jobs("export")), sid, len(self.jobs("image_candidate"))))
                if sid in self.codes and sid not in self.seen:
                    self.seen.add(sid)
                    return reject(ctx, self.codes[sid])
            return h.review(ctx,frames,refs)
        h.d.decide_provider = eligible
        h.d.review_provider = review

    def jobs(self, kind):
        store = self.h.p.store
        return [store.get(r[0]) for r in store.db.execute(
            "SELECT job_id FROM jobs WHERE kind=? ORDER BY rowid", (kind,))]

    def test_two_independent_errors_one_new_export_and_a_complete_new_audit(self):
        h = self.h
        self.assertEqual(h.run()["result_state"], "delivered", h.d.report["remaining_problems"])
        self.assertEqual(self.history, [(1,"s1",0),(1,"s2",0),(2,"s1",2),(2,"s2",2)])
        self.assertEqual(len(self.jobs("export")), 2)
        self.assertEqual(len(self.jobs("delivery_audit")), 2)
        self.assertEqual(len(self.jobs("image_candidate")), 2)
        self.assertEqual(h.d.report["repair_summary"]["passed_recheck"], 2)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 2)
        forecasts = [json.loads(r["evidence"])["forecast"] for r in h.d.budget.rows()
                     if r["evidence"] and "forecast" in json.loads(r["evidence"])]
        revision = h.d.report["snapshot_hash"][:20]
        self.assertEqual(max(f["estimated_jobs"] for f in forecasts),
                         h.p.store.job_count(h.plan.project_id, revision))
        jobs = [f["repair_jobs"] for f in forecasts]
        self.assertEqual(sum(j.get("segment_reviews",0) for j in jobs),2)
        self.assertEqual(sum(j.get("candidate_review",0) for j in jobs),2)
        self.assertEqual(sum(j.get("clip_review",0) for j in jobs),2)
        h.d = Director(h.p, decide_provider=eligible, review_provider=h.d.review_provider)
        self.assertEqual(h.run(retry_failed=True)["result_state"], "delivered")
        self.assertEqual(len(self.history),4)
        self.assertEqual(len(self.jobs("image_candidate")),2)

    def test_adjacent_state_error_must_be_reconfirmed_after_first_clip_changes(self):
        self.codes["s2"] = "wrong_state"
        # It is gone on the second cut. No stale state repair is authorized.
        self.assertEqual(self.h.run()["result_state"], "delivered")
        self.assertEqual(self.history, [(1,"s1",0),(1,"s2",0),(2,"s1",1),(2,"s2",1)])
        self.assertEqual([j["logical_id"] for j in self.jobs("image_candidate")], ["s1"])

    def test_second_repair_is_refused_before_dispatch_when_one_job_short(self):
        h = self.h
        # 12 base jobs on this cast-bound revision, 5 per new drawing
        # including its clip, and 4 shared final jobs (export, audit, two reviews).
        required = 12 + 2*5 + 4
        h.d.production_settings.limits.max_jobs = required-1
        self.assertEqual(h.run()["result_state"],"needs_review")
        issue, = h.d.report["remaining_problems"]
        self.assertEqual(issue["code"],"director_job_budget")
        self.assertEqual(issue["evidence"]["estimated_jobs"],required)
        self.assertEqual(issue["evidence"]["shortfall"],1)
        self.assertEqual(len(self.jobs("image_candidate")),1)
        self.assertEqual(len(self.jobs("export")),1)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],1)

    def test_zero_repair_budget_preserves_both_pending_segments_and_no_new_export(self):
        h = self.h
        h.d.production_settings.autonomy.max_episode_repairs = 0
        result = h.run()
        self.assertEqual(result["result_state"], "needs_review")
        self.assertEqual(self.history, [(1,"s1",0),(1,"s2",0)])
        self.assertEqual(len(self.jobs("export")),1)
        self.assertFalse(self.jobs("image_candidate"))
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],0)
        self.assertEqual(len(h.d.report["remaining_problems"]),2)
        self.assertFalse(h.d.report.get("delivery"))

    def test_partial_budget_does_not_publish_the_stale_cut(self):
        h = self.h
        h.d.production_settings.autonomy.max_episode_repairs = 1
        result = h.run()
        self.assertEqual(result["result_state"],"needs_review")
        self.assertEqual(self.history[:2],[(1,"s1",0),(1,"s2",0)])
        self.assertLessEqual(len(self.jobs("image_candidate")),1)
        self.assertLessEqual(h.d.budget.snapshot()["reserved"]["repair"],1)
        self.assertFalse(h.d.report.get("delivery"))
        self.assertEqual([p["code"] for p in h.d.report["remaining_problems"]], ["director_budget_exhausted"])
        self.assertEqual(len(self.jobs("export")), 1)
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"], 1)

    def test_incomplete_review_cannot_trigger_early_render_or_formal_adoption(self):
        h = self.h
        review = h.d.check_stage

        async def uncertain(p,plan,shot,jid,stage,**kw):
            if shot.shot_id=="s2" and stage=="export":
                raise AgentError("unknown second segment",code="submission_unknown",category="submission_unknown")
            return await review(p,plan,shot,jid,stage,**kw)

        h.d.check_stage = uncertain
        self.assertEqual(h.run()["result_state"],"needs_review")
        self.assertEqual(len(self.jobs("export")),1)
        self.assertFalse(self.jobs("image_candidate"))
        self.assertFalse(h.d.report.get("delivery"))

    def test_failed_candidate_in_an_independent_group_cannot_trigger_a_second_export(self):
        h = self.h
        review = h.d.review_provider
        def reject_candidate(ctx, frames, refs):
            if (ctx["stage"]=="image" and ctx["requirements"]["shot_id"]=="s2"
                    and any(j["logical_id"]=="s2" for j in self.jobs("image_candidate"))):
                return reject(ctx,"other")
            return review(ctx,frames,refs)
        h.d.review_provider = reject_candidate
        self.assertEqual(h.run()["result_state"],"needs_review")
        self.assertEqual(self.history,[(1,"s1",0),(1,"s2",0)])
        self.assertEqual(len(self.jobs("image_candidate")),2)
        self.assertEqual(len(self.jobs("delivery_audit")),1)
        self.assertEqual([e["code"] for e in h.d.report["remaining_problems"]],["director_visual_blocked"])
        self.assertFalse(h.d.report.get("delivery"))
        from manju_agent.workbench import Workbench
        app = Workbench(h.root)
        item, = app.snapshot()["human_reviews"]
        self.assertTrue(item["can_decide"],item.get("disabled_reason"))
        candidate = next(j["job_id"] for j in self.jobs("image_candidate") if j["logical_id"]=="s2")
        self.assertEqual(item["job_id"],candidate)
        app.command("human-review", {"review_id":item["review_id"],"decision":"pass"})
        h.plan = app._plan()
        h.d = Director(h.p, decide_provider=eligible,review_provider=reject_candidate)
        self.assertEqual(h.run(retry_failed=True)["result_state"],"delivered")
        self.assertEqual(h.d.report["stage_results"]["s2"]["image"]["job_id"],candidate)
        self.assertEqual(h.d.report["human_resolutions"]["s2"]["image"]["job_id"],candidate)
        self.assertEqual(len(self.jobs("image_candidate")),2)

    def pause_between_independent_repairs(self, limit=25):
        from manju_agent.util import write_json
        from manju_agent.workbench import Workbench
        h = self.h
        h.d.production_settings.limits.max_jobs = limit
        write_json(h.root/"config.json", h.d.production_settings.model_dump())
        previous = h.d.review_provider
        def review(ctx, frames, refs):
            if ctx["stage"]=="export" and ctx["requirements"]["shot_id"]=="s2":
                if not any(j["logical_id"]=="s2" for j in self.jobs("image_candidate")):
                    return reject(ctx, "distortion")
                return h.review(ctx, frames, refs)
            return previous(ctx, frames, refs)
        h.d.review_provider = review
        self.assertEqual(h.run()["result_state"], "needs_review")
        self.assertEqual(len(self.jobs("export")), 1)
        return Workbench(h.root)

    def resume_budget(self, app):
        h = self.h
        h.plan = app._plan()
        h.d = Director(h.p, decide_provider=eligible, review_provider=h.d.review_provider)
        h.d.production_settings = app.settings.model_copy(deep=True)
        return h.run()

    def test_funded_resume_finishes_the_same_group_without_an_intermediate_export(self):
        app = self.pause_between_independent_repairs()
        project = {"project_id":self.h.plan.project_id}
        quote = app.command("episode-budget", {})
        e = quote["estimate"]
        self.assertEqual((e["estimated_jobs"],e["shortfall"]),(26,1))
        self.assertEqual(e["additional_jobs"],26-e["registered"])
        self.assertEqual(e["repair_batch"]["pending"],["s2"])
        self.assertEqual(len(self.jobs("image_candidate")),1)
        self.assertFalse(app.snapshot()["output"])
        self.assertTrue(app.command("resume-preview",project)["blockers"])
        proposal = app.command("prepare-budget-increase", {"scope":quote["scope"],"targets":{"max_jobs":26}})
        app.command("confirm-budget-increase", {"confirmation_id":proposal["confirmation_id"],"confirmed":True})
        self.assertFalse(app.busy)
        self.assertEqual(len(self.jobs("export")),1)
        offer = app.command("resume-preview",project)
        self.assertFalse(offer["blockers"])
        self.assertEqual(offer["redo"],["s2"])
        self.assertTrue(offer["confirmation_id"])
        self.assertFalse(any(t["kind"]=="budget" for t in app.snapshot()["recovery_tasks"]))
        result = self.resume_budget(app)
        self.assertEqual(result["result_state"],"delivered",self.h.d.report.get("remaining_problems"))
        self.assertEqual(len(self.jobs("image_candidate")),2)
        self.assertEqual(len(self.jobs("export")),2)
        self.assertEqual(len(self.jobs("delivery_audit")),2)
        self.assertEqual(len([j for j in self.jobs("director_review") if j["logical_id"].endswith("_export")]),4)
        self.assertEqual(self.h.p.store.job_count(project["project_id"],self.h.d.report["snapshot_hash"][:20]),26)
        self.assertEqual(self.h.d.budget.snapshot()["reserved"]["repair"],2)
        self.assertNotIn("repair_batch",app.command("episode-budget",{})["estimate"])

    def test_unfunded_retry_does_not_recut_or_top_up_and_tampered_source_stops(self):
        from pathlib import Path
        app = self.pause_between_independent_repairs()
        old = self.h.d.budget.snapshot()["reserved"]
        self.assertEqual(self.resume_budget(app)["result_state"],"needs_review")
        self.assertEqual(len(self.jobs("export")),1)
        self.assertEqual(len(self.jobs("image_candidate")),1)
        self.assertEqual(old,self.h.d.budget.snapshot()["reserved"])
        self.assertFalse(self.h.d.budget.grants())
        quote = app.command("episode-budget", {})
        offer = app.command("prepare-budget-increase",{"scope":quote["scope"],"targets":{"max_jobs":26}})
        app.command("confirm-budget-increase", {"confirmation_id":offer["confirmation_id"],"confirmed":True})
        project = {"project_id":self.h.plan.project_id}
        ready = app.command("resume-preview",project)
        path = Path(self.jobs("export")[0]["result"]["path"])
        path.write_bytes(path.read_bytes()+b"changed")
        before = self.jobs("export")
        self.assertNotIn("repair_batch",app.command("episode-budget",{})["estimate"])
        self.assertEqual(self.jobs("export"),before)
        with self.assertRaises(AgentError):
            app.command("confirm-resume",{**project,"confirmation_id":ready["confirmation_id"],"confirmed":True})
        self.assertFalse(app.busy or app.snapshot()["output"])
        self.assertEqual(len(self.jobs("export")),1)
        self.assertEqual(len(self.jobs("image_candidate")),1)

    def test_all_denied_claims_share_final_checks_and_do_not_mask_other_limits(self):
        app = self.pause_between_independent_repairs(20)
        project = {"project_id":self.h.plan.project_id}
        e = app.command("episode-budget", {})["estimate"]
        self.assertEqual(e["repair_batch"]["pending"],["s1","s2"])
        self.assertEqual((e["registered"],e["additional_jobs"],e["estimated_jobs"],e["shortfall"]),(12,14,26,6))
        self.assertEqual(e["model_breakdown"]["writing"],2)
        self.assertGreaterEqual(e["model_breakdown"]["visual"],6)
        self.assertGreaterEqual(e["gpu_tasks"],2)
        self.assertEqual(self.h.d.budget.snapshot()["reserved"]["repair"],0)
        self.assertFalse(self.jobs("image_candidate") or self.jobs("review_preview"))
        state = app.snapshot()
        self.assertTrue(all(i.get("media") and i["status"]=="pending" for i in state["human_reviews"]))
        self.assertEqual([t["action"] for t in state["recovery_tasks"]],["episode-budget"])
        self.assertEqual(state["repair_batch"]["shortfall"],6)
        self.assertFalse(state["output"])
        q = app.command("episode-budget", {})
        proposal = app.command("prepare-budget-increase",{"scope":q["scope"],"targets":{"max_jobs":26}})
        app.command("confirm-budget-increase",{"confirmation_id":proposal["confirmation_id"],"confirmed":True})
        from unittest.mock import patch
        unknown = {"job_id":"unknown","attempt":1,"stage":"director_review"}
        with patch("manju_agent.reconciliation.outstanding", return_value=[unknown]):
            self.assertTrue(app.command("resume-preview",project)["blockers"])
            with self.assertRaises(AgentError):
                self.resume_budget(app)
        self.assertFalse(self.jobs("image_candidate"))
        self.assertEqual(len(self.jobs("export")),1)
        self.assertFalse(app.command("resume-preview",project)["blockers"])
        result = self.resume_budget(app)
        self.assertEqual(result["result_state"],"delivered")
        self.assertEqual(len(self.jobs("image_candidate")),2)
        self.assertEqual(len(self.jobs("delivery_audit")),2)
        self.assertEqual(self.h.p.store.job_count(project["project_id"],self.h.d.report["snapshot_hash"][:20]),26)
