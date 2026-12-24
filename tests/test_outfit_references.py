"""Generation slots and independent review evidence for locked portraits."""
import asyncio
from contextlib import closing
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from manju_agent.character_lock import bind, endpoint_references, image_payload, input_map, make_lock, reference_prompt
from manju_agent.contracts import image_contract
from manju_agent.models import ShotCharacter
from manju_agent.offline_guard import forbid_inference
from manju_agent.references import resolve, review_references
from manju_agent.story import Claim
from manju_agent.util import AgentError, digest
from manju_agent.workflows import Workflow
from test_character_lock import add_asset
from test_correctness import approve_semantics
from test_director import Harness
from test_pipeline import temporary_workspace


class OutfitReferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(forbid_inference())
        cls.root = Path(cls.enterClassContext(temporary_workspace()))
        cls.h = h = Harness(cls.root)
        cls.addClassCleanup(h.close)
        cls.store = h.p.store
        h.plan.story_facts.identity_relations = []
        # The third independent actor tests the full input limit without extra service calls.
        actor = h.plan.characters[0].model_copy(deep=True)
        actor.character_id = "third"
        actor.name = "Third"
        actor.outfits[0].outfit_id = "coat"
        h.plan.characters.append(actor)
        facts = h.plan.story_facts
        creative = Claim(basis="creative", note="offline third actor")
        facts.entities.append(facts.entities[0].model_copy(update={"entity_id":"third", "name":"Third", "provenance":creative}))
        facts.outfits.append(facts.outfits[0].model_copy(update={"entity_id":"third", "outfit_id":"coat", "provenance":creative}))
        h.plan.shots[0].characters.append(ShotCharacter(character_id="outside", outfit_id="wet"))
        approve_semantics(h.plan)
        # Model an existing episode with separate identity and reviewed clothing portraits.
        with patch("manju_agent.director.single_outfit",return_value=None):
            h.run(keyframes_only=True)
        cls.frozen = h.d.plan.model_copy(deep=True)
        cls.workflow = Workflow(cls.root/"workflows/reference-image.json")

    def setUp(self):
        self.plan = self.frozen.model_copy(deep=True)
        self.h.d.plan = self.plan
        self.shot = self.plan.shots[0]

    def bound(self):
        before = digest(self.plan.model_dump())
        plan, _ = bind(self.root, self.store, self.plan)
        shot = plan.shots[0]
        self.assertEqual(digest(self.plan.model_dump()), before)
        self.assertEqual(self.h.d.reference_count(self.shot), len(shot.image_references))
        return plan, shot, resolve(self.root, self.store, shot.image_references)

    def test_two_portraits_generate_but_review_uses_both_original_faces_and_both_outfits(self):
        p,s,items = self.bound()
        self.assertEqual([(i["purpose"],i["target_id"]) for i in items], [("outfit","dry"),("outfit","wet")])
        self.assertEqual(len(p.shots[1].image_references),1)
        self.assertFalse(any(o["stage"]=="constraints" for o in self.h.decisions))
        payload = image_payload(self.h.settings,p,s,self.workflow,items)
        sent = image_contract(p,s,self.workflow,items,s.positive_prompt)
        self.assertEqual(payload["compiled_prompt"],sent["prompt"])
        self.assertEqual(payload["reference_input_map"],sent["reference_input_map"])
        self.assertEqual([r["identity_targets"] for r in sent["reference_input_map"]],[["inside"],["outside"]])
        self.assertRegex(sent["prompt"],r"inside，.*Picture 1锁定脸和服装.*干燥")
        self.assertRegex(sent["prompt"],r"outside，.*Picture 2锁定脸和服装.*湿透")
        self.assertNotIn(items[0]["sha256"],sent["prompt"])
        refs = review_references(self.root,self.store,p,s)
        self.assertEqual(set(refs),{"inside","outfit:inside/dry","outside","outfit:outside/wet"})
        self.assertEqual(len({r["sha256"] for r in refs.values()}),4)
        ctx,_,paths = next(row for row in self.h.reviews if row[0]["stage"]=="image"
                           and row[0]["requirements"]["shot_id"]==s.shot_id)
        self.assertEqual(set(paths),set(refs))
        for subject in ctx["visual_contract"]["subjects"]:
            cid = subject["character_id"]
            self.assertEqual(subject["identity_sha256"],refs[cid]["sha256"])
            self.assertEqual(subject["state_sha256"],refs["outfit:"+cid+"/"+subject["outfit_id"]]["sha256"])
            self.assertTrue(subject["identity_required"] and subject["state_required"])
        self.assertEqual(bind(self.root,self.store,p)[0],p)

    def test_three_people_or_two_with_scene_fit_and_a_fourth_slot_is_blocked(self):
        scene = add_asset(self.root,self.store,"background","scene","white")
        scene.target_id = self.shot.scene_id
        self.shot.image_references.append(scene)
        self.shot.video_mode = "ref2va"
        p,s,items = self.bound()
        self.assertEqual([r["purpose"] for r in items],["outfit","outfit","scene"])
        self.assertEqual(s.video_references,s.image_references)
        self.shot.characters.append(ShotCharacter(character_id="third",outfit_id="coat"))
        self.assertEqual(self.h.d.reference_count(self.shot),4)
        with self.assertRaisesRegex(AgentError,"需要 4 张参考"):
            self.bound()
        self.shot.image_references.remove(scene)
        p,s,items = self.bound()
        self.assertEqual([r["identity_targets"] for r in input_map(p,s,items)],[["inside"],["outside"],["third"]])

    def test_tail_reserves_picture_one_and_remaps_the_end_cast(self):
        self.shot.workflow_kind="image_to_video"
        self.shot.video_mode="first_last"
        self.shot.continuity.end.visible_characters=["outside","inside"]
        self.h.d.report["motion_mode"]="per_shot_generation"
        before=len(self.h.decisions)
        asyncio.run(self.h.d.prepare_constraints())
        self.assertEqual(before,len(self.h.decisions))
        end,items=endpoint_references(self.root,self.store,self.plan,self.shot)
        first={"asset_id":"first_frame","version":1,"sha256":"0"*64,"purpose":"composition",
               "target_id":"","description":"first","media_type":"image"}
        mapping=input_map(self.plan,end,[first,*items])
        self.assertEqual([(r["label"],r.get("identity_targets")) for r in mapping],
                         [("Picture 1",None),("Picture 2",["outside"]),("Picture 3",["inside"])])
        prompt=reference_prompt(self.plan,end,"end",[first,*items],stage="end_frame")
        self.assertTrue(prompt.startswith("end\n"))
        self.assertRegex(prompt,r"inside，.*Picture 3锁定脸和服装")
        self.assertIn("Picture 1 composition",prompt)

    def test_garment_only_or_missing_receipt_keeps_original_and_never_discards_extra_guides(self):
        c = self.plan.characters[0]
        c.outfits[0].reference_lock = make_lock(self.root,self.store,
            add_asset(self.root,self.store,"garment","outfit","gray"),"outfit")
        p,s,items=self.bound()
        self.assertEqual([r["purpose"] for r in items],["character","outfit","outfit"])
        roles=input_map(p,s,items)
        self.assertNotIn("identity_targets",roles[1])
        self.assertEqual(roles[2]["identity_targets"],["outside"])
        # A manual lock without supporting evidence must retain both original inputs.
        self.plan.characters[1].outfits[0].reference_lock.actor="user"
        self.plan.characters[1].outfits[0].reference_lock.evidence={}
        with self.assertRaisesRegex(AgentError,"需要 4 张参考"):
            self.bound()

    def test_untrusted_or_unavailable_proof_never_counts_as_a_full_portrait(self):
        lock = self.plan.characters[0].outfits[0].reference_lock
        lock.actor="user"
        token = lock.evidence["assessment"]
        original = self.store.assessment
        for case in ("missing","unknown","stale","wrong_actor","obscured","wrong_state","group","conflict"):
            with self.subTest(case=case):
                record=copy.deepcopy(original(token))
                if case=="missing":record=None
                elif case=="unknown":record["status"]="needs_review"
                elif case=="stale":record["binding"]["requirements_hash"]="0"*64
                elif case=="wrong_actor":record["evidence"]["verdict"]["subjects"][0]["character_id"]="outside"
                elif case=="obscured":record["evidence"]["verdict"]["face_visible"]=False
                elif case=="wrong_state":record["evidence"]["verdict"]["state_passed"]=False
                elif case=="group":record["evidence"]["verdict"]["person_count"]=2
                elif case=="conflict":record["evidence"]["review_conflict"]=True
                with patch.object(self.store,"assessment",lambda t:record if t==token else original(t)):
                    _,_,items=self.bound()
                    self.assertEqual([i["purpose"] for i in items],["character","outfit","outfit"])

    def test_missing_automatic_approval_releases_only_the_untrusted_actors_slots(self):
        self.plan.characters[0].outfits[0].reference_lock.evidence={}
        with self.assertRaises(AgentError) as blocked:
            bind(self.root,self.store,self.plan)
        self.assertEqual(blocked.exception.problem["code"],"casting_blocked")
        plan,errors=bind(self.root,self.store,self.plan,strict=False)
        self.assertTrue(errors)
        self.assertIsNone(plan.characters[0].outfits[0].reference_lock)
        self.assertIsNotNone(plan.characters[1].outfits[0].reference_lock)
        self.assertIsNotNone(self.plan.characters[0].outfits[0].reference_lock)

    def test_changed_lock_blocks_and_changed_costume_requirement_invalidates_compaction(self):
        self.plan.characters[0].outfits[0].state="changed"
        self.assertEqual(len(self.bound()[2]),3)
        self.plan.visual_identities[0].reference_lock=make_lock(self.root,self.store,
            add_asset(self.root,self.store,"replacement_face","character","green"),"character")
        with self.assertRaisesRegex(AgentError,"另一身份版本"):
            self.bound()

    def test_missing_review_file_falls_back_without_invalidating_the_job(self):
        lock = self.plan.characters[0].outfits[0].reference_lock
        review_id = self.store.assessment(lock.evidence["assessment"])["evidence"]["review_job"]
        job = self.store.get(review_id)
        path = Path(job["result"]["files"][0]["path"])
        original = Path.is_file
        with patch.object(Path, "is_file", lambda p: p != path and original(p)):
            self.assertEqual([i["purpose"] for i in self.bound()[2]], ["character","outfit","outfit"])
        self.assertEqual(self.store.get(review_id), job)
        self.assertEqual(len(self.bound()[2]), 2)

    def test_explicit_supplement_and_approved_confirmation_are_preserved(self):
        self.plan.characters[0].outfits[0].reference_lock.actor="user"
        identity=self.plan.visual_identities[0]
        identity.supplemental=[make_lock(self.root,self.store,
            add_asset(self.root,self.store,"side","character","orange"),"character")]
        p,s,items=self.bound()
        self.assertEqual(items[1]["asset_id"],"side")
        self.assertEqual([r.get("identity_targets") for r in input_map(p,s,items)],[["inside"],None,["outside"]])

    def test_ref2va_writer_and_targeted_video_repair_use_the_same_numbered_portraits(self):
        from manju_agent.repair_focus import instructions
        with temporary_workspace() as root, closing(Harness(Path(root))) as h:
            h.plan.story_facts.identity_relations = []
            shot = h.plan.shots[0]
            shot.characters.append(ShotCharacter(character_id="outside", outfit_id="wet"))
            shot.video_mode = "ref2va"
            approve_semantics(h.plan)
            original = h.d.original_call
            calls = []

            def writer(**kw):
                if "Rewrite a single continuous H3" in str(kw["messages"][0]["content"]):
                    parts = kw["messages"][1]["content"]
                    context = json.loads(parts[0]["text"])
                    if context["mode"] == "ref2va":
                        calls.append((context["references"], sum("image" in part for part in parts)))
                        fields = dict(subject_definitions="<Subject 1> from <Picture 1> and <Subject 2> from <Picture 2>.",
                                      summary="[reference generation] Keep both people in the room.",
                                      retention_analysis="Retain their respective identities and clothing.",
                                      detailed_description="[Shot 1] <Subject 1> hands a key to <Subject 2>.",
                                      overall_soundscape="N/A", non_diegetic_music="N/A")
                        return {"request_id":"offline", "output":{"choices":[{"message":{"content":json.dumps(fields)}}]}}
                return original(**kw)

            h.d.original_call = writer
            self.assertEqual(h.dynamic()["result_state"], "delivered")
            (refs, count), = calls
            self.assertEqual(count, 2)
            self.assertEqual([(r["label"], r["identity_targets"]) for r in refs],
                             [("<Picture 1>", ["inside"]), ("<Picture 2>", ["outside"])])
            self.assertFalse(any(ctx["stage"] in {"clip","export"} for ctx,_,_ in h.reviews))
            for stage in ("image", "video"):
                _, _, checks = next(r for r in h.reviews if r[0]["stage"] == stage
                                    and r[0]["requirements"]["shot_id"] == shot.shot_id)
                self.assertTrue({"inside","outfit:inside/dry","outside","outfit:outside/wet"} <= set(checks))
            focus = {"targets":[{"characters":["outside"], "code":"identity_mismatch"}]}
            # A similarly named garment on another person cannot hijack a face correction.
            refs = [{**refs[0], "target_id":"outside"}, refs[1]]
            guidance = instructions(shot, focus, refs)
            self.assertIn("<Picture 2>", guidance)
            self.assertNotIn("<Picture 1>", guidance)
