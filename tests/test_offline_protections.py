"""Exercise the current dispatch and evidence boundaries without real providers."""
import asyncio
import contextlib
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from manju_agent import speech_audit
from manju_agent.desktop import DesktopWorker
from manju_agent.director import Director
from manju_agent.director_budget import Budget, check_episode_jobs
from manju_agent.engine import Production
from manju_agent.offline_guard import forbid_inference
from manju_agent.source_evidence import align
from manju_agent.text_contracts import validate_evidence
from manju_agent.util import AgentError, UnknownSubmission, read_json, write_json
from manju_agent.visual_audit import VisualVerdict, validate
from manju_agent.workbench import Workbench
from test_director import Harness, PASS
from test_pipeline import temporary_workspace
import test_episode_delivery
import test_project_budget


class CurrentBudgetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        self.root=Path(self.enterContext(temporary_workspace()))
        self.h=Harness(self.root)
        self.addCleanup(self.h.close)

    def test_one_review_slot_cannot_fund_two_candidates_or_two_children(self):
        policy=self.h.settings.autonomy
        policy.max_model_calls=1
        policy.max_runtime_seconds=1
        b=Budget(self.h.p.store,"fixture",policy)
        b.tick-=10  # wall clock is informational, monetary caps remain hard
        parent=b.bundle("first",shot="s1")
        b.reserve("review",{"model":1},parent=parent)
        with self.assertRaises(AgentError) as child:
            b.reserve("other review",{"model":1},parent=parent)
        self.assertEqual(child.exception.problem["code"],"budget_bundle_exhausted")
        restarted=Budget(self.h.p.store,"fixture",policy)
        with self.assertRaises(AgentError) as other:
            restarted.bundle("second",shot="s2")
        self.assertEqual(other.exception.problem["code"],"director_budget_exhausted")
        self.assertEqual(restarted.snapshot()["reserved"]["gpu"],1)
        self.assertEqual(restarted.snapshot()["reserved"]["model"],1)

    def test_thirty_stills_count_exact_current_stages_and_reject_one_slot_short(self):
        h=self.h
        plan=h.plan.model_copy(deep=True)
        plan.shots=[plan.shots[0].model_copy(update={"shot_id":f"s{i}"}) for i in range(30)]
        def estimate():
            return check_episode_jobs(h.p.store,h.settings,plan,static_only=True)
        self.assertEqual(estimate()["additional_by_kind"],
                         dict(image=30,director_review=30,clip=30,export=1,delivery_audit=1))
        h.settings.limits.max_jobs=91
        with self.assertRaises(AgentError) as hit:
            estimate()
        self.assertEqual(hit.exception.problem["evidence"]["shortfall"],1)
        self.assertFalse(h.p.store.db.execute("SELECT 1 FROM jobs").fetchone())

    def test_changed_seed_invalidates_possible_reuse_at_actual_limit(self):
        h=self.h
        p=h.plan
        s=p.shots[0]
        store=h.p.store
        h.settings.limits.max_jobs=7
        jid=store.ensure(p.project_id,"earlier","image",s.shot_id,
                         {"prompt":s.positive_prompt,"generation":s.generation,"seed":s.seed})
        store.update(jid,"succeeded")
        store.put_keyframe_edit(p.project_id,s.shot_id,{"review_id":"prev","source_job":jid,"status":"accepted_agent"})
        self.assertEqual(check_episode_jobs(store,h.settings,p,static_only=True)["estimated_jobs"],7)
        s.seed+=1
        with self.assertRaises(AgentError) as hit:
            check_episode_jobs(store,h.settings,p,static_only=True)
        self.assertEqual(hit.exception.problem["evidence"]["possible_review_reuse"],0)

    def test_jobs_model_and_gpu_shortfall_each_stop_before_first_dispatch(self):
        for field,limit,code in (("max_jobs",7,"director_job_budget"),
                                 ("max_model_calls",4,"director_budget_exhausted"),
                                 ("max_gpu_tasks",4,"director_budget_exhausted")):
            with self.subTest(field=field):
                h=Harness(self.root/field)
                self.addCleanup(h.close)
                s=h.d.production_settings
                setattr(s.limits if field=="max_jobs" else s.autonomy,field,limit)
                with self.assertRaises(AgentError) as hit:
                    h.run()
                self.assertEqual(hit.exception.problem["code"],code)
                self.assertFalse(h.generations or h.reviews or h.decisions or h.d.budget.rows())

    def test_grant_requires_confirmation_and_live_job_nine_is_still_refused(self):
        case=test_project_budget.ProjectBudgetTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.settings.limits.max_jobs=7
        app=case.desk()
        b=case.ledger()
        # A real preflight updates elapsed time. Take the approval quote after it.
        with self.assertRaises(AgentError):
            b.check_episode(case.settings,case.plan,static_only=True)
        quote=app.command("episode-budget",{})
        self.assertEqual(quote["estimate"]["shortfall"],1)
        offer=app.command("prepare-budget-increase",{"scope":quote["scope"],"targets":{"max_jobs":8}})
        self.assertEqual(b.job_limit(case.settings),7)
        self.assertFalse(b.grants())
        app.command("confirm-budget-increase",{"confirmation_id":offer["confirmation_id"],"confirmed":True})
        with contextlib.closing(Production(case.root,case.settings,simulated=True)) as p:
            p.director=Director(p)
            p.director.budget=case.ledger()
            self.assertEqual(p.director.budget.check_episode(case.settings,case.plan,static_only=True)["shortfall"],0)
            for n in range(8):
                p.ensure(case.pid,"rev","image",str(n),{"seed":n})
            with self.assertRaises(AgentError) as hit:
                p.ensure(case.pid,"rev","image","extra",{})
            self.assertEqual(hit.exception.problem["code"],"director_job_budget")
        self.assertEqual(case.store.job_count(case.pid,"rev"),8)
        self.assertEqual(case.settings.limits.max_jobs,7)

    def test_pause_during_final_review_preserves_receipt_and_resume_reuses_it(self):
        h=self.h
        marker=h.root/"projects"/h.plan.project_id/"cancel.request"
        def review(ctx,frames,refs):
            value=h.review(ctx,frames,refs)
            if ctx["stage"]=="image" and ctx["requirements"]["shot_id"]=="s2":
                marker.write_text("pause",encoding="utf8")
            return value
        h.d.review_provider=review
        with self.assertRaises(AgentError) as hit:
            h.run(keyframes_only=True)
        self.assertEqual(hit.exception.problem["code"],"director_stopped")
        self.assertEqual(h.d.report["result_state"],"paused")
        self.assertNotIn("delivery_job",h.d.report)
        before=(len(h.generations),len(h.reviews))
        marker.unlink()
        h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)
        self.assertTrue(h.run(keyframes_only=True)["keyframes_only"])
        self.assertEqual((len(h.generations),len(h.reviews)),before)

    def test_old_pending_proposal_cannot_start_clip_or_video_repair(self):
        h=self.h
        unused=Mock(side_effect=UnknownSubmission("legacy provider must not run"))
        h.d.decide_provider=unused
        h.run()
        state=h.d.directory/"state.json"
        saved=read_json(state)
        saved["video_repairs"]={"s1":{"state":"pending","proposal":{"recipe":"restore_identity"}}}
        write_json(state,saved)
        before=(len(h.generations),len(h.reviews))
        h.d=Director(h.p,decide_provider=unused,review_provider=h.review)
        h.run(retry_failed=True)
        unused.assert_not_called()
        self.assertFalse({c["stage"] for c,_,_ in h.reviews} & {"clip","export"})
        self.assertEqual((len(h.generations),len(h.reviews)),before)
        self.assertFalse(h.p.store.db.execute("SELECT 1 FROM jobs WHERE kind IN ('video_candidate','image_candidate')").fetchone())


class EvidenceTests(unittest.TestCase):
    def evaluate(self,person,*,partial=False,**flags):
        row=dict(character_id="a",state="match",identity="match",visibility="face_visible")
        basis={"subjects":[{"character_id":"a","identity_required":not partial,"state_required":True,
                            "identity_if_face_visible":partial,"expected_visibility":"partial" if partial else "face"}]}
        v=VisualVerdict.model_validate({**PASS,"subjects":[{**row,**person}],**flags})
        return v,validate(v,basis,1)

    def test_hidden_face_is_neither_proof_of_match_nor_proof_of_mismatch(self):
        for visibility in ("back_view","occluded","partial"):
            for claim in ("match","mismatch"):
                with self.subTest(visibility=visibility,claim=claim):
                    v,e=self.evaluate(dict(visibility=visibility,identity=claim),partial=True,face_visible=False)
                    self.assertEqual(v.decision,"pass")
                    self.assertIsNone(v.identity_passed)
                    self.assertEqual(e["identity_blindspots"],["a"])
                    self.assertEqual(e["subjects"][0]["state"],"match")
                    bad,_=self.evaluate(dict(visibility=visibility,state="mismatch"),partial=True,face_visible=False)
                    self.assertEqual(bad.decision,"rework")

    def test_required_face_and_clothing_are_independent(self):
        for row in (dict(visibility="occluded"),dict(evidence="shirt",state_evidence="shirt matches")):
            v,_=self.evaluate(row)
            self.assertIsNone(v.identity_passed)
            self.assertEqual(v.decision,"uncertain")
        self.assertEqual(self.evaluate(dict(identity="mismatch"),partial=True)[0].decision,"rework")
        self.assertEqual(self.evaluate({},partial=True)[0].decision,"pass")
        self.assertEqual(self.evaluate({},identity_passed=False)[0].decision,"rework")

    def test_visible_partner_does_not_verify_the_other_persons_hand(self):
        basis={"subjects":[{"character_id":"a","identity_required":True},
                           {"character_id":"b","identity_required":False,"expected_visibility":"partial"}]}
        v=VisualVerdict.model_validate({**PASS,"person_count":2,"subjects":[
            {"character_id":"a","visibility":"face_visible","identity":"match"},
            {"character_id":"b","visibility":"partial","identity":"match"}]})
        observed=validate(v,basis,1)
        self.assertEqual(observed["identity_blindspots"],["b"])
        self.assertEqual(v.decision,"pass")
        self.assertTrue(v.identity_passed)

    def test_identical_words_use_unique_speaker_context_or_require_location(self):
        raw={"speaker_id":"乙方","evidence":[{"start":-1,"end":-1,"quote":"好吧"}]}
        result,log=align(raw,"甲方 好吧\n乙方 好吧")
        self.assertTrue(log["complete"])
        self.assertEqual(result["evidence"][0]["start"],9)
        _,log=align(raw,"乙方 好吧\n乙方 好吧")
        self.assertFalse(log["complete"])
        self.assertEqual(log["unresolved"][0]["candidate_spans"],[[3,5],[9,11]])

    def test_required_text_needs_observation_but_optional_text_does_not_block(self):
        req={"text_id":"sign","kind":"exact","target":"入口"}
        row={"text_id":"sign","status":"pass","observed":"入口","frame_indices":[0]}
        for items,required,want in [([],True,"uncertain"),([],False,"pass"),([row],True,"pass"),
                ([{**row,"frame_indices":[7]}],True,"uncertain"),([{**row,"observed":"出口"}],True,"rework")]:
            with self.subTest(items=items,required=required):
                v=VisualVerdict.model_validate({**PASS,"text_evidence":items})
                validate_evidence(v,[{**req,"required":required}],1)
                self.assertEqual(v.decision,want)


class SpeechBoundaries(unittest.TestCase):
    def setUp(self):
        case=self.case=test_episode_delivery.EpisodeDeliveryTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.h=case.h
        self.q=self.h.d.production_settings.quality
        self.q.asr_model="offline"
        self.q.asr_max_calls=1

    def test_no_automatic_asr_or_false_verification_and_silent_preview_never_publishes(self):
        with patch.object(speech_audit,"run",side_effect=AssertionError("unexpected automatic ASR")) as run:
            result=self.case.run_episode()
            self.assertEqual(result["audio_content_check"],"not_checked")
            self.assertEqual(result["lip_sync_check"],"not_checked")
            self.case.restart()
            result=self.h.run()
            self.assertEqual(result["result_state"],"preview")
            self.assertFalse(result["adopted"])
            self.assertNotIn("delivery_job",self.h.d.report)
            run.assert_not_called()

    def explicit(self,provider):
        h=self.h
        jid=h.d.report["delivery_job"]
        job=h.p.store.get(jid)
        return asyncio.run(speech_audit.run(h.d,jid,job["result"],job["payload"]["dialogue"],provider=provider))

    def test_explicit_unknown_speech_receipt_survives_quota_change(self):
        self.case.run_episode()
        lost=Mock(side_effect=TimeoutError("injected"))
        with self.assertRaises(UnknownSubmission):
            self.explicit(lost)
        self.q.asr_max_calls=2
        self.assertEqual(self.explicit(lost)["reason"],"submission_unknown")
        lost.assert_called_once()
        self.assertEqual(speech_audit.recognition_attempts(self.h.p,self.h.plan.project_id),1)

    def test_explicit_zero_allowance_then_dispute_is_never_a_pass(self):
        self.case.run_episode()
        provider=Mock(return_value={"request_id":"local","sentences":[]})
        self.q.asr_max_calls=0
        self.assertEqual(self.explicit(provider)["reason"],"no_recognition_budget")
        provider.assert_not_called()
        self.q.asr_max_calls=1
        report=self.explicit(provider)
        self.assertEqual(report["status"],"needs_review")
        export=self.h.p.store.get(self.h.d.report["delivery_job"])
        self.assertTrue(speech_audit.verified_receipt(self.h.p.store,export,report))
        self.assertFalse(speech_audit.verified_delivery(self.h.p.store,export,report,configured=True))
        self.q.asr_model=""
        self.assertEqual(self.explicit(provider)["reason"],"unresolved_prior_review")
        provider.assert_called_once()

    def disputed_mix(self):
        self.case.run_episode()
        h=self.h
        report=self.explicit(Mock(return_value={"request_id":"local","sentences":[]}))
        h.d.persist(speech_audit=report,result_state="needs_review")
        write_json(h.root/"config.json",h.d.production_settings.model_dump())
        return report

    def test_quota_only_preserves_dispute_but_model_or_receipt_change_blocks(self):
        speech=self.disputed_mix()
        h=self.h
        self.q.asr_max_calls=2
        config=h.root/"config.json"
        write_json(config,h.d.production_settings.model_dump())
        panel=Workbench(h.root).command("listening-review",{})
        self.assertEqual(panel["speech"],speech)
        self.assertEqual(panel["remaining"],1)
        other=h.d.production_settings.model_copy(deep=True)
        other.quality.asr_model="a-different-model"
        write_json(config,other.model_dump())
        with self.assertRaises(AgentError):
            Workbench(h.root).command("listening-review",{})
        with patch.object(DesktopWorker,"run",autospec=True) as worker:
            with self.assertRaises(AgentError):
                Workbench(h.root).command("regenerate-voice",{"line_id":"line1","listening_source":speech["source_job"]})
            worker.assert_not_called()
        write_json(config,h.d.production_settings.model_dump())
        marker=Path(h.p.store.get(speech["audit_job"])["result"]["path"]).with_name("request.json")
        write_json(marker,{"state":"cached_response"})
        with self.assertRaises(AgentError):
            Workbench(h.root).command("listening-review",{})

    def test_only_current_disputed_line_can_be_scheduled_after_quota_grant(self):
        speech=self.disputed_mix()
        h=self.h
        app=Workbench(h.root)
        before=app._plan()
        current={"line_id":"line1","listening_source":speech["source_job"]}
        with patch.object(DesktopWorker,"run",autospec=True) as worker:
            with self.assertRaises(AgentError):
                app.command("regenerate-voice",current)
            self.q.asr_max_calls=2
            write_json(h.root/"config.json",h.d.production_settings.model_dump())
            app=Workbench(h.root)
            for change in ({"line_id":"other"},{"listening_source":"stale"}):
                with self.assertRaises(AgentError):
                    app.command("regenerate-voice",{**current,**change})
            worker.assert_not_called()
            app.command("regenerate-voice",current)
            app.thread.join(timeout=5)
            worker.assert_called_once()
            self.assertFalse(app.worker.retry_unknown)
        after=app._plan()
        self.assertEqual(after.shots,before.shots)
        self.assertEqual([b.generation-a.generation for a,b in zip(before.dialogue,after.dialogue)],[1,0])
