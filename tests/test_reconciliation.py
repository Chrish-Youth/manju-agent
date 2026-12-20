"""No provider reissues for unknown receipts, including after restart."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import test_episode_delivery as delivery
from test_director import Harness, Director, fake_visual, PASS
from test_pipeline import temporary_workspace
from manju_agent.comfy import ComfyClient
from manju_agent.director_budget import Budget
from manju_agent.models import Settings
from manju_agent.reconciliation import outstanding, reconcile
from manju_agent.store import Store
from manju_agent.util import AgentError, UnknownSubmission, digest, read_json, write_json
from manju_agent.workbench import Workbench


def request(project, task):
    return {"project_id":project, **{k:task[k] for k in ("job_id","attempt","scope")}}


class SubmissionLookupTests(unittest.TestCase):
    def setUp(self):
        tmp=temporary_workspace()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.settings=Settings()
        db=self.store=Store(self.root/"data/state.db")
        self.addCleanup(db.close)
        self.project="lookup"
        db.revision(self.project,"v1",self.root/"plan.json")
        self.budget=Budget(db,self.project,self.settings.autonomy)
        jid=self.jid=db.ensure(self.project,"v1","video","s1",{"seed":5})
        db.begin(jid)
        db.update(jid,"failed")
        db.reset(jid,clear_prompt=True)
        db.begin(jid)
        db.update(jid,"unknown")
        self.key=self.budget.reserve("job:"+jid+":2",{"gpu":1})
        self.folder=self.root/"projects"/self.project/"assets"/jid/"attempt-2"
        self.graph={"7":{"inputs":{"seed":5}}}
        ih=db.get(jid)["input_hash"]
        audit={"job_id":jid,"input_hash":ih,"client_id":"current","attempt":2,"graph_sha256":digest(self.graph),
               "service":self.settings.comfyui.base_url}
        write_json(self.folder/"submission.json",audit)
        self.tags={"agent_job_id":jid,"agent_attempt":2,"agent_input_hash":ih,"agent_submission_id":"current"}
        self.prompt=[3,"pid",self.graph,self.tags,["7"]]
        self.queue=[]
        self.history={}
        self.calls=[]
        def handler(req):
            self.calls.append((req.method,req.url.path))
            self.assertEqual(req.method,"GET")
            if req.url.path=="/queue":
                return httpx.Response(200,json={"queue_running":self.queue,"queue_pending":[]})
            self.assertEqual(req.url.path,"/history")
            return httpx.Response(200,json=self.history)
        def factory(settings,store):
            return ComfyClient(settings,store,httpx.MockTransport(handler))
        self.enterContext(patch("manju_agent.reconciliation.ComfyClient",factory))
        task,=outstanding(self.root,db,self.project)
        self.data=request(self.project,task)

    def lookup(self,**changes):
        return reconcile(self.root,self.store,self.settings,self.project,{**self.data,**changes})

    def test_attempt_graph_and_submission_must_all_match(self):
        wrong_tag=dict(self.tags,agent_submission_id="previous")
        old=[3,"older",self.graph,{"agent_job_id":self.jid},["7"]]
        self.queue=[old,[3,"other",self.graph,wrong_tag,["7"]],[3,"mismatch",{},self.tags,["7"]]]
        self.history={"older":{"prompt":old}}
        self.assertEqual(self.lookup()["status"],"unknown")
        self.assertEqual(self.store.get(self.jid)["state"],"unknown")
        self.assertFalse(self.store.get(self.jid)["prompt_id"])
        self.assertEqual(self.budget.snapshot()["submitted"]["gpu"],0)
        self.history["pid"]={"prompt":self.prompt}
        self.assertEqual(self.lookup()["prompt_id"],"pid")
        job=self.store.get(self.jid)
        self.assertEqual((job["attempts"],job["state"],job["prompt_id"]),(2,"queued","pid"))
        self.assertEqual(self.budget.snapshot()["submitted"]["gpu"],1)
        self.assertEqual(self.budget.snapshot()["reserved"]["gpu"],1)
        self.assertEqual(self.calls,[("GET","/queue"),("GET","/history")]*2)
        with self.assertRaises(AgentError):
            self.lookup()
        self.assertEqual(len(self.calls),4)

    def test_duplicate_evidence_and_newer_attempt_never_guess(self):
        self.queue=[self.prompt]
        self.history={"other":{"prompt":[4,"other",self.graph,self.tags,[]]}}
        self.assertEqual(self.lookup()["status"],"unknown")
        self.assertEqual(self.store.get(self.jid)["state"],"unknown")
        self.store.begin(self.jid)
        before=len(self.calls)
        with self.assertRaises(AgentError):
            self.lookup()
        self.assertEqual(len(self.calls),before)

    def test_untrusted_fields_or_other_service_cannot_trigger_lookup(self):
        for change in ({"project_id":"other"},{"job_id":"other"},{"attempt":1},{"scope":"stale"},
                       {"retry_unknown":True},{"state":"succeeded"}):
            with self.assertRaises(AgentError):
                self.lookup(**change)
        self.settings.comfyui.base_url="http://other"
        with self.assertRaises(AgentError):
            self.lookup()
        self.assertFalse(self.calls)

    def test_queue_match_records_original_attempt_without_synthetic_success(self):
        self.queue=[self.prompt]
        self.assertEqual(self.lookup()["status"],"located")
        located,=outstanding(self.root,self.store,self.project)
        self.assertTrue(located["recovered"])
        self.assertEqual(self.store.get(self.jid)["attempts"],2)
        self.assertFalse(self.store.reusable(self.jid))
        self.assertEqual(self.budget.snapshot()["submitted"]["gpu"],1)


class LocalReceiptTests(unittest.TestCase):
    def audition(self):
        tmp=temporary_workspace()
        self.addCleanup(tmp.cleanup)
        h=Harness(Path(tmp.name))
        self.addCleanup(h.close)
        contexts=[]
        def lose(ctx,*args):
            contexts.append(ctx)
            raise UnknownSubmission("interrupted")
        h.d.review_provider=lose
        with self.assertRaises(UnknownSubmission):
            h.run()
        app=Workbench(h.root)
        task,=[t for t in app.snapshot()["recovery_tasks"] if t["kind"]=="unknown"]
        self.assertEqual(task["stage"],"director_review")
        data=request(h.plan.project_id,task)
        self.assertEqual(app.command("reconcile-job",data)["status"],"unknown")
        folder=h.root/"projects"/h.plan.project_id/"assets"/data["job_id"]/"attempt-1"
        raw={"text":json.dumps(fake_visual(contexts[0],PASS)),"request_id":"fixture",
             "finish_reason":"stop","request":read_json(folder/"request.json"),
             "attempt":1,"job_id":data["job_id"]}
        return h,app,data,folder,raw

    def test_interrupted_complete_visual_receipt_revalidates_without_provider_reissue(self):
        h,app,data,folder,raw=self.audition()
        write_json(folder/"raw-response.json",raw)
        self.assertEqual(app.command("reconcile-job",data)["status"],"receipt")
        self.assertTrue(any(t["kind"]=="recovery" for t in app.snapshot()["recovery_tasks"]))
        db=h.p.store
        self.assertEqual(db.get(data["job_id"])["state"],"unknown")
        def review(ctx,frames,refs):
            self.assertNotEqual(ctx["stage"],"identity")
            return h.review(ctx,frames,refs)
        h.d=Director(h.p,decide_provider=h.decide,review_provider=review)
        h.run(keyframes_only=True)
        job=db.get(data["job_id"])
        self.assertEqual((job["attempts"],job["state"]),(1,"succeeded"))
        self.assertEqual(job["result"]["verdict"]["decision"],"pass")
        self.assertEqual(read_json(folder/"raw-response.json"),raw)

    def test_unbound_or_truncated_receipt_cannot_clear_unknown(self):
        h,app,data,folder,raw=self.audition()
        for change in ({"finish_reason":"length"},{"request":{}},{"attempt":2},{"job_id":"other"},{"text":"{"}):
            write_json(folder/"raw-response.json",{**raw,**change})
            self.assertEqual(app.command("reconcile-job",data)["status"],"unknown")
        self.assertEqual(h.p.store.get(data["job_id"])["state"],"unknown")
        self.assertEqual(len(h.generations),1)
        before=h.d.budget.snapshot()["reserved"]
        for _ in range(2):
            h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
            with self.assertRaises(UnknownSubmission):
                h.run(retry_failed=True)
            self.assertEqual(h.p.store.get(data["job_id"])["state"],"unknown")
            self.assertEqual(h.d.budget.snapshot()["reserved"],before)
            self.assertEqual(len(h.generations),1)

    def test_same_export_asr_recovery_rechecks_pcm_and_preserves_cap(self):
        case=delivery.EpisodeDeliveryTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.enable_recognition(matching=True)
        case.run_episode()
        h=case.h
        job=h.d.report["speech_audit"]["audit_job"]
        h.p.store.update(job,"unknown")
        before=h.d.budget.snapshot()["reserved"]
        def recovery():
            return next(item["action"] for item in Workbench(h.root).snapshot()["recovery_tasks"]
                        if item.get("job_id")==job)
        self.assertEqual(recovery(),"resume-original")
        self.assertEqual(h.p.store.get(job)["state"],"unknown")
        case.restart()
        self.assertEqual(case.run_episode()["result_state"],"delivered")
        self.assertEqual(h.p.store.get(job)["attempts"],1)
        self.assertEqual(h.d.budget.snapshot()["reserved"],before)
        self.assertEqual(len(case.recognitions),1)
        h.p.store.update(job,"unknown")
        raw=Path(h.p.store.get(job)["result"]["path"]).with_name("provider-result.json")
        write_json(raw,{"sentences":[]})
        self.assertEqual(recovery(),"reconcile-job")
        case.restart()
        with self.assertRaises(AgentError):
            case.run_episode()
        self.assertEqual(h.d.report["speech_audit"]["reason"],"submission_unknown")
        self.assertEqual(len(case.recognitions),1)

    def test_verified_receipt_does_not_offer_or_record_another_lookup(self):
        from manju_agent import reconciliation
        h,app,data,folder,raw=self.audition()
        write_json(folder/"raw-response.json",raw)
        db=h.p.store
        def lookups():
            return db.db.execute("SELECT count(*) FROM events WHERE job_id=? AND "
                                 "json_extract(detail,'$.type')='submission_lookup'",(data["job_id"],)).fetchone()[0]
        first=app.command("reconcile-job",data)
        self.assertEqual(first["status"],"receipt")
        before=lookups()
        app=Workbench(h.root)
        rows=app.snapshot()["recovery_tasks"]
        self.assertTrue(any(r["kind"]=="recovery" and r["job_id"]==data["job_id"] for r in rows))
        self.assertNotIn("reconcile-job",[r["action"] for r in rows])
        with patch.object(reconciliation,"local_receipt",wraps=reconciliation.local_receipt) as verify:
            self.assertEqual(app.command("reconcile-job",data),first)
            verify.assert_called_once()
        self.assertEqual(lookups(),before)
        write_json(folder/"raw-response.json",dict(raw,attempt=2))
        self.assertIn("reconcile-job",[r["action"] for r in app.snapshot()["recovery_tasks"]])
        self.assertEqual(app.command("reconcile-job",data)["status"],"unknown")
        self.assertEqual((db.get(data["job_id"])["state"],db.get(data["job_id"])["attempts"]),("unknown",1))
        self.assertFalse(app.busy or app.snapshot()["output"])

    def test_refresh_detects_bound_receipt_without_recording_dispatch_or_approval(self):
        h,app,data,folder,raw=self.audition()
        db=h.p.store
        before=db.db.total_changes
        count=lambda:db.db.execute("SELECT count(*) FROM events").fetchone()[0]
        events=count()
        task=lambda:next(t for t in app.snapshot()["recovery_tasks"] if t.get("job_id")==data["job_id"])
        for change in ({"attempt":2},{"request":{}},{"job_id":"other"},{"finish_reason":"length"}):
            write_json(folder/"raw-response.json",{**raw,**change})
            self.assertEqual(task()["action"],"reconcile-job")
        write_json(folder/"raw-response.json",raw)
        for _ in range(2):
            self.assertEqual(task()["action"],"resume-original")
        self.assertEqual(app.snapshot()["next_action"],"resume-original")
        result=folder/"provider-result.json"
        parsed=json.loads(raw["text"])
        for corrupt in (dict(raw,value=parsed,attempt=2),dict(raw,value={}),dict(raw,value=parsed,request={})):
            write_json(result,corrupt)
            self.assertEqual(task()["action"],"reconcile-job")
        write_json(result,dict(raw,value=parsed))
        self.assertEqual(task()["action"],"resume-original")
        self.assertEqual(count(),events)
        self.assertEqual(db.db.total_changes,before)
        job=db.get(data["job_id"])
        self.assertEqual((job["state"],job["attempts"]),("unknown",1))
        self.assertFalse(app.snapshot()["output"] or app.busy)
        source=Path(db.get(job["payload"]["source_job"])["result"]["path"])
        source.write_bytes(b"changed")
        self.assertEqual(task()["action"],"reconcile-job")
        self.assertEqual(count(),events)

    def test_resume_rechecks_the_live_attempts_under_the_workspace_lock(self):
        from manju_agent.desktop import DesktopWorker
        h,app,data,folder,raw=self.audition()
        write_json(folder/"raw-response.json",raw)
        first=app.snapshot()
        proof=dict(project_id=first["project_id"],scope=first["receipt_scope"],retry_failed=False)
        db=h.p.store
        with patch.object(DesktopWorker,"run",autospec=True) as run:
            for invalid in (dict(proof,scope="old"),dict(proof,retry_unknown=True),dict(proof,project_id="other")):
                with self.assertRaises(AgentError):
                    app.command("resume-original",invalid)
            write_json(folder/"raw-response.json",dict(raw,request={}))
            with self.assertRaises(AgentError):
                app.command("resume-original",proof)
            write_json(folder/"raw-response.json",raw)
            second=db.ensure(first["project_id"],"other","image","s2",{"seed":2})
            db.begin(second)
            db.update(second,"unknown")
            with self.assertRaises(AgentError):
                app.command("resume-original",proof)
            self.assertFalse(app.busy)
            run.assert_not_called()
            self.assertEqual(db.get(data["job_id"])["attempts"],1)

    def test_verified_recovery_starts_the_existing_worker_only_after_click(self):
        from manju_agent.desktop import DesktopWorker
        h,app,data,folder,raw=self.audition()
        write_json(folder/"raw-response.json",raw)
        with patch.object(DesktopWorker,"run",autospec=True) as run:
            page=app.snapshot()
            run.assert_not_called()
            app.command("resume-original",dict(project_id=page["project_id"],scope=page["receipt_scope"],retry_failed=False))
            app.thread.join()
            run.assert_called_once()
            self.assertEqual(app.worker.action,"make")
            self.assertFalse(app.worker.retry_failed or app.worker.retry_unknown)
            self.assertEqual(h.p.store.get(data["job_id"])["attempts"],1)
