"""Desktop recovery actions are explicit, one-use and tied to the live project."""
import unittest
from unittest.mock import patch

import test_review_queue as queue
from manju_agent.desktop import DesktopWorker
from manju_agent.util import AgentError, read_json, write_json


class WorkbenchRecoveryTests(unittest.TestCase):
    def setUp(self):
        case=self.case=queue.ReviewQueueTests("test_queue_refuses_plan_setting_or_candidate_changes")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.app=case.app
        self.project={"project_id":case.h.plan.project_id}

    def preview(self):
        return self.app.command("resume-preview",self.project)

    def confirm(self,offer,**changes):
        return self.app.command("confirm-resume",{**self.project,"confirmed":True,
                                "confirmation_id":offer["confirmation_id"],**changes})

    def test_last_review_then_preview_then_explicit_continue_uses_original_authority(self):
        c=self.case
        before=c.h.d.budget.rows()
        first=self.app.snapshot()
        self.assertEqual([t["kind"] for t in first["recovery_tasks"]],["visual"])
        self.assertEqual(first["next_action"],"human-review")
        c.submit(c.first,"reject")
        with self.assertRaises(AgentError):
            self.preview()
        c.submit(c.second,"pass")
        offer=self.preview()
        self.assertEqual(self.app.snapshot()["next_action"],"resume-preview")
        self.assertEqual(offer["blockers"],[])
        self.assertEqual((offer["passed"],offer["redo"]),(["s2"],["s1"]))
        self.assertIn("possible_existing_tasks",offer["estimate"])
        self.assertIn("additional_jobs",offer["estimate"])
        self.assertEqual(before,c.h.d.budget.rows())
        with patch.object(DesktopWorker,"run",autospec=True) as run:
            self.confirm(offer)
            self.app.thread.join()
            run.assert_called_once()
            worker=self.app.worker
            self.assertEqual(worker.action,"make")
            self.assertFalse(worker.retry_unknown or worker.retry_failed)
            self.assertEqual(worker.project.project_id,self.project["project_id"])
            self.app.busy=False
            with self.assertRaises(AgentError):
                self.confirm(offer)
        self.assertEqual(before,c.h.d.budget.rows())

    def test_old_confirmation_and_injected_options_refused_without_losing_decisions(self):
        c=self.case
        c.submit(c.first,"pass")
        c.submit(c.second,"pass")
        for changes in ({"project_id":"other"},{"confirmed":False},{"form":{}},{"retry_unknown":True},{"retry_failed":True}):
            offer=self.preview()
            with self.assertRaises(AgentError):
                self.confirm(offer,**changes)
        offer=self.preview()
        config=c.h.root/"config.json"
        settings=read_json(config)
        settings["limits"]["max_jobs"]=1
        write_json(config,settings)
        with self.assertRaises(AgentError):
            self.confirm(offer)
        new=self.preview()
        self.assertNotIn("confirmation_id",new)
        self.assertTrue(new["blockers"])
        self.assertEqual([i["status"] for i in self.app.snapshot()["human_reviews"]],["passed","passed"])
        self.assertFalse(self.app.busy)

    def test_unknown_added_after_preview_invalidates_dispatch_across_revisions(self):
        c=self.case
        c.submit(c.first,"pass")
        c.submit(c.second,"pass")
        offer=self.preview()
        db=c.h.p.store
        jid=db.ensure(c.h.plan.project_id,"old","image","unresolved",{"seed":1})
        db.begin(jid)
        db.update(jid,"unknown")
        with self.assertRaises(AgentError):
            self.confirm(offer)
        self.assertNotIn("confirmation_id",self.preview())
        page=self.app.snapshot()
        self.assertEqual(page["next_action"],"reconcile-job")
        task,=page["recovery_tasks"]
        self.assertEqual((task["job_id"],task["attempt"],task["kind"]),(jid,1,"unknown"))

    def test_external_config_edit_cannot_confirm_stale_visual_model(self):
        c=self.case
        config=c.h.root/"config.json"
        settings=read_json(config)
        settings["quality"]["vision_model"]="changed"
        write_json(config,settings)
        with self.assertRaises(AgentError):
            c.submit(c.first,"pass")
        view=self.app.snapshot()
        self.assertFalse(view["human_reviews"])
        self.assertTrue(any("视觉" in t["message"] for t in view["recovery_tasks"]))

    def test_saved_script_draft_cannot_be_dispatched_using_prior_approval(self):
        c=self.case
        c.submit(c.first,"pass")
        c.submit(c.second,"pass")
        offer=self.preview()
        self.app.command("draft",{"story":"A different story"})
        self.assertFalse(self.app.snapshot()["current_form"])
        with self.assertRaises(AgentError):
            self.confirm(offer)
        self.assertFalse(self.app.busy)

    def test_project_actions_share_a_button_but_distinct_unknowns_do_not(self):
        from manju_agent.workbench_recovery import tasks,next_action
        c=self.case
        db=c.h.p.store
        pid=c.h.plan.project_id
        for sid in ("a","b"):
            jid=db.ensure(pid,"old","image",sid,{"seed":1})
            db.begin(jid)
            db.update(jid,"unknown")
        state={"busy":False, "project_id":pid, "listening_available":True, "human_reviews":[],
               "director":{"remaining_problems":[
                   {"code":"director_job_budget","message":"镜头数达到上限"},
                   {"code":"director_runtime_budget","message":"运行时长达到上限"},
                   {"code":"speech_content_uncertain","message":"核对听审"}]}}
        rows=state["recovery_tasks"]=tasks(c.h.root,db,self.app.project,c.h.plan,state)
        self.assertEqual(next_action(state),"reconcile-job")
        self.assertCountEqual([t["logical_id"] for t in rows if t["action"]=="reconcile-job"],["a","b"])
        budget,=[r for r in rows if r["action"]=="episode-budget"]
        self.assertIn("镜头数",budget["message"])
        self.assertIn("运行时长",budget["message"])
        self.assertEqual(sum(t["action"]=="listening-review" for t in rows),1)
        state["busy"]=True
        self.assertIsNone(next_action(state))
