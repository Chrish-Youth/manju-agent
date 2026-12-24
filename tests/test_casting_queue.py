"""The audition batch collects independent candidates without granting locks."""
import unittest
from unittest.mock import patch
from pathlib import Path

from test_pipeline import temporary_workspace
from test_director import Harness, Director, PASS, fake_visual
from test_correctness import approve_semantics
from manju_agent.util import AgentError, UnknownSubmission
from manju_agent.workbench import Workbench


class CastingQueueTests(unittest.TestCase):
    def setUp(self):
        tmp=temporary_workspace()
        self.addCleanup(tmp.cleanup)
        h=self.h=Harness(Path(tmp.name))
        self.addCleanup(h.close)
        h.plan.production_strategy="casting_confirm"

    def independent(self):
        self.h.plan.story_facts.identity_relations=[]
        approve_semantics(self.h.plan)

    def inspect(self):
        with self.assertRaises(AgentError) as raised:
            self.h.run()
        self.assertEqual(raised.exception.problem["code"],"director_casting_confirmation")
        app=Workbench(self.h.root)
        tasks=app.snapshot()["casting_tasks"]
        self.assertTrue(tasks and all(t["can_confirm"] and t["media"] for t in tasks))
        selections=[dict(confirmation_id=t["confirmation_id"],confirm=True,confirm_shared=t["shared"]) for t in tasks]
        return app,tasks,dict(project_id=self.h.plan.project_id,confirmations=selections)

    def resume(self,app):
        h=self.h
        h.plan=app._plan()
        h.d=Director(h.p,decide_provider=h.decide,review_provider=h.review)

    @patch("manju_agent.director.single_outfit",new=lambda plan,character:None)
    def test_independent_auditions_then_outfits_then_shots(self):
        # Exercise the separate wardrobe route even for the single-outfit fixture.
        self.independent()
        h=self.h
        app,faces,payload=self.inspect()
        self.assertEqual(len(faces),2)
        self.assertFalse(any(t["shared"] for t in faces))
        self.assertEqual(len(h.generations),2)
        self.assertFalse(any(i.reference_lock for i in app._plan().visual_identities))
        chosen=payload["confirmations"]
        for bad in ([],chosen[:1],chosen[:1]*2,[chosen[0],dict(chosen[1],confirm=False)]):
            with self.assertRaises(AgentError):
                app.command("confirm-casting-batch",dict(payload,confirmations=bad))
            self.assertFalse(any(i.reference_lock for i in app._plan().visual_identities))
        app.command("confirm-casting-batch",payload)
        with self.assertRaises(AgentError):
            app.command("confirm-casting-batch",payload)
        self.resume(app)
        self.assertTrue(all(i.reference_lock.actor=="user" for i in h.plan.visual_identities))
        app,looks,second=self.inspect()
        self.assertEqual({t["outfit_id"] for t in looks},{"dry","wet"})
        self.assertEqual(len(h.generations),4)
        self.assertTrue(all(s.startswith("look_") for s,_ in h.generations))
        app.command("confirm-casting-batch",second)
        self.resume(app)
        self.assertTrue(all(o.reference_lock.actor=="user" for c in h.plan.characters for o in c.outfits))
        self.assertEqual(h.run()["result_state"],"delivered")
        self.assertEqual(len(h.generations),6)

    def test_shared_identity_requires_distinct_consent_and_exact_file(self):
        app,faces,payload=self.inspect()
        self.assertEqual(len(faces),1)
        self.assertTrue(faces[0]["shared"])
        payload["confirmations"][0]["confirm_shared"]=False
        with self.assertRaisesRegex(AgentError,"共享"):
            app.command("confirm-casting-batch",payload)
        payload["confirmations"][0]["confirm_shared"]=True
        app.media[faces[0]["media"].split("/")[-1]].write_bytes(b"changed")
        with self.assertRaises(AgentError):
            app.command("confirm-casting-batch",payload)
        self.assertFalse(app._plan().visual_identities[0].reference_lock)

    def test_shared_lock_is_recorded_under_user_after_individual_checks(self):
        app,_,payload=self.inspect()
        app.command("confirm-casting-batch",payload)
        saved=app._plan()
        self.assertEqual(saved.visual_identities[0].reference_lock.actor,"user")
        self.assertTrue(all(c.shared_identity_confirmed and c.shared_identity_actor=="user" for c in saved.characters))
        self.assertFalse(any(o.reference_lock for c in saved.characters for o in c.outfits))

    def test_exhausted_uncertain_candidates_remain_visible_without_pass(self):
        h=self.h
        def unclear(ctx,frames,refs):
            return fake_visual(ctx,{**PASS,"decision":"uncertain","identity_passed":None,
                "issues":[{"code":"unclear","expected":"visible face","evidence":"occluded"}]})
        h.d.review_provider=unclear
        with self.assertRaises(AgentError):
            h.run()
        for _ in range(2):
            app=Workbench(h.root)
            tasks=app.snapshot()["casting_tasks"]
            # One unresolved target, with all candidate jobs retained.
            self.assertEqual(len(tasks),1)
            self.assertTrue(all(t["media"] and t["issues"] and not t["can_confirm"] for t in tasks))
            with self.assertRaises(AgentError):
                app.command("confirm-casting-batch",dict(project_id=h.plan.project_id,confirmations=[]))
            self.assertEqual(len(h.generations),h.d.budget.policy["max_cast_candidates"])
            self.assertEqual(len([r for r in h.p.store.listing(h.plan.project_id) if r["kind"]=="look_candidate"]),len(h.generations))
            self.assertFalse(app._plan().visual_identities[0].reference_lock)
            h.plan=app._plan()  # Reopen the saved snapshot, as the desktop does after a block.
            h.d=Director(h.p,decide_provider=h.decide,review_provider=unclear)
            with self.assertRaises(AgentError):
                h.run(retry_failed=True)

    def test_unknown_first_audition_halts_batch_no_blanket_retry(self):
        self.independent()
        h=self.h
        def lost(*args):
            raise UnknownSubmission("fixture")
        h.d.review_provider=lost
        with self.assertRaises(UnknownSubmission):
            h.run()
        self.assertEqual(len(h.generations),1)
        app=Workbench(h.root)
        self.assertFalse(any(t["can_confirm"] for t in app.snapshot()["casting_tasks"]))
        for action in ("make","plan","generate-look"):
            with self.assertRaisesRegex(AgentError,"整集重发"):
                app.command(action,{"retry_unknown":True})
        self.assertEqual(len(h.generations),1)

    def test_changed_pending_candidate_blocks_batch_until_reverified(self):
        self.independent()
        app,faces,payload=self.inspect()
        job=self.h.p.store.get(faces[1]["job_id"])
        image=Path(job["result"]["path"])
        raw=image.read_bytes()
        image.write_bytes(b"temporary damage")
        page=app.snapshot()
        self.assertEqual([t["can_confirm"] for t in page["casting_tasks"]],[True,False])
        self.assertEqual(page["next_action"],"casting")
        self.assertIn(faces[1]["name"],page["casting_blocker"])
        self.assertIn(faces[1]["name"],next(t["message"] for t in page["recovery_tasks"] if t["action"]=="casting"))
        for choices in (payload["confirmations"][:1],payload["confirmations"]):
            with self.assertRaises(AgentError):
                app.command("confirm-casting-batch",dict(payload,confirmations=choices))
        self.assertFalse(any(i.reference_lock for i in app._plan().visual_identities))
        self.assertEqual(self.h.p.store.get(job["job_id"])["state"],"succeeded")
        image.write_bytes(raw)
        self.assertFalse(app.snapshot()["casting_blocker"])
        app.command("confirm-casting-batch",payload)
        self.assertTrue(all(i.reference_lock.actor=="user" for i in app._plan().visual_identities))
