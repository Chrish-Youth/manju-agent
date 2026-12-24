"""Offline desk actions with synthetic portraits, jobs and receipts."""
import base64
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from manju_agent.character_lock import bind, cast_item, look_request, make_lock
from manju_agent.comfy import ComfyClient
from manju_agent.director import Director, portrait_plan, status
from manju_agent.director_review import PORTRAIT_RULE
from manju_agent.media import artifact
from manju_agent.models import AssetRef
from manju_agent.offline_guard import forbid_inference
from manju_agent.references import import_asset
from manju_agent.util import AgentError, UnknownSubmission
from manju_agent.workbench import LocalServer, Workbench
from test_correctness import approve_semantics
from test_director import Harness, fake_visual
from test_p0_repairs import finding
from test_pipeline import temporary_workspace


def image_bytes(color):
    stream=io.BytesIO()
    Image.new("RGB",(128,128),color).save(stream,"PNG")
    return stream.getvalue()


class PortraitChoices(unittest.TestCase):
    def setUp(self):
        blocked=self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse,blocked)
        self.h=h=Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(h.close)
        self.store=h.p.store
        h.plan.story_facts.identity_relations[0].relation="different_people"
        h.plan.style={"description":"二维漫画风格，线条清晰，整体配色以夕阳的橙黄和室内暖光为主，背景简洁虚化。"}
        approve_semantics(h.plan)

    def fail_cast(self,outfit=False):
        h=self.h
        if outfit:
            h.plan.story_facts.identity_relations[0].relation="same_face"
            approve_semantics(h.plan)
        def review(ctx,*args):
            if ctx["stage"]==("outfit" if outfit else "identity") and ctx["visual_contract"]["subjects"][0]["character_id"]=="inside":
                return fake_visual(ctx,finding("wrong_state" if outfit else "wrong_scene_prop",evidence="合成反馈"))
            return h.review(ctx,*args)
        h.d.review_provider=review
        with self.assertRaises(AgentError) as stopped:
            h.run()
        self.assertEqual(stopped.exception.problem["code"],"director_casting_unresolved")
        self.app=Workbench(h.root)
        self.before=self.app._plan()
        self.view=self.app.snapshot()
        self.task,=self.view["casting_tasks"]
        self.options=self.task["alternatives"]
        self.scope=dict(project_id=h.plan.project_id,character_id="inside",casting_scope=self.view["casting_scope"],
                        kind="outfit" if outfit else "character",outfit_id=self.task["outfit_id"])

    def test_select_retry_survives_restart_without_another_portrait(self):
        self.fail_cast()
        self.assertEqual([o["redraw"] for o in self.options],[0,1])
        original,retry=self.options
        self.assertTrue(all(o["media"] and o["review_job"] and o["issues"] for o in self.options))
        first,second=[self.store.get(o["job_id"])["payload"]["compiled_prompt"] for o in self.options]
        self.assertIn("二维漫画风格",first)
        for bad in ("夕阳","室内暖光","背景简洁虚化","合成反馈"):
            self.assertNotIn(bad,first+second)
        self.assertNotEqual(first,second)
        self.assertIn("edge to edge",second)
        self.assertIn("夕阳",self.h.plan.style["description"])
        self.assertNotIn("夕阳",str(portrait_plan(self.h.plan).style))
        self.assertIn("未指定的领口",PORTRAIT_RULE)
        self.assertIn("不参与服装判断",PORTRAIT_RULE)
        before=len(self.h.generations)
        body=dict(**self.scope,token=retry["token"],include_outfit=True)
        self.app.command("adopt-portrait",body)
        with self.assertRaises(AgentError):
            self.app.command("adopt-portrait",body)
        desk=Workbench(self.h.root)
        self.assertFalse(desk.snapshot()["casting_tasks"])
        plan=desk._plan()
        face=plan.visual_identities[0].reference_lock
        self.assertEqual(face.actor,"user")
        self.assertEqual(face.sha256,retry["sha256"])
        self.assertEqual(face.evidence["automatic_check"],"not_passed")
        self.assertEqual(face.evidence["source_job"],retry["job_id"])
        self.assertEqual(face.evidence["review_job"],retry["review_job"])
        self.assertEqual(face,plan.characters[0].outfits[0].reference_lock)
        self.assertEqual(plan.visual_identities[1],self.before.visual_identities[1])
        self.assertEqual(len(self.h.generations),before)
        self.h.plan=plan
        self.h.d=Director(self.h.p,decide_provider=self.h.decide,review_provider=self.h.review)
        self.assertEqual(self.h.run()["result_state"],"delivered")
        self.assertEqual(len([s for s,_ in self.h.generations if s.startswith("look_")]),before)

    def test_minor_background_note_does_not_veto_positive_portrait_or_override_negative(self):
        from manju_agent.visual_audit import VisualVerdict,validate
        basis={"portrait_layout":PORTRAIT_RULE,"subjects":[{"character_id":"inside","identity_required":False,
                                                            "state_required":True}]}
        for code,minor,decision,expected in (
                ("wrong_scene_prop",True,"pass","pass"),("wrong_scene_prop",True,"rework","rework"),
                ("wrong_scene_prop",False,"pass","rework"),("wrong_state",True,"pass","rework"),
                ("extra_subject",True,"pass","rework"),("distortion",True,"pass","rework")):
            with self.subTest(code=code,minor=minor,decision=decision):
                verdict=VisualVerdict.model_validate({**finding(code,noncritical=minor),"decision":decision,
                    "person_count":1,"face_visible":True,"style_passed":True,"state_passed":True})
                validate(verdict,basis,1)
                self.assertEqual(verdict.decision,expected)

    def test_legacy_report_rebuilds_options_without_modifying_history(self):
        self.fail_cast()
        report=status(self.store,self.h.plan.project_id)
        for row in report["casting_problems"].values():
            row.pop("portrait_jobs")
        with self.store.db:
            self.store.db.execute("UPDATE director_runs SET report=? WHERE project=?",(json.dumps(report),self.h.plan.project_id))
        view=self.app.snapshot()
        self.assertEqual(len(view["casting_tasks"][0]["alternatives"]),2)
        self.assertEqual(status(self.store,self.h.plan.project_id),report)

    def test_wrong_project_role_token_file_and_pending_request_cannot_be_selected(self):
        self.fail_cast()
        body=dict(**self.scope,token=self.options[0]["token"])
        for change in (dict(project_id="other"),dict(character_id="outside"),dict(token="forged"),dict(casting_scope="old")):
            with self.subTest(change=change), self.assertRaises(AgentError):
                self.app.command("adopt-portrait",body|change)
        job=self.store.get(self.options[0]["job_id"])
        Path(job["result"]["path"]).write_bytes(image_bytes("black"))
        with self.assertRaises(AgentError):
            self.app.command("adopt-portrait",body)
        pending=self.store.ensure(self.h.plan.project_id,"next","look_candidate",job["logical_id"],{"seed":42})
        self.store.update(pending,"unknown")
        with self.assertRaises(UnknownSubmission):
            self.app.command("generate-look",dict(**self.scope,regenerate=True))
        with self.assertRaises(UnknownSubmission):
            self.app.command("adopt-portrait",body|dict(token=self.options[1]["token"]))
        self.assertEqual(self.app._plan(),self.before)

    def test_distinct_roles_never_merge_or_pin_identical_uploaded_bytes(self):
        self.fail_cast()
        other=self.before.visual_identities[1]
        self.assertIn(other.visual_identity_id,self.view["characters"][0]["forbidden_identities"])
        with self.assertRaises(AgentError):
            self.app.command("share-identity",dict(character_id="inside",visual_identity_id=other.visual_identity_id,confirm_shared=True))
        forged=self.before.model_copy(deep=True)
        for c in forged.characters:
            c.visual_identity_id=other.visual_identity_id
            c.shared_identity_confirmed=True
        with self.assertRaises(AgentError):
            bind(self.h.root,self.store,forged)
        path=Path(self.store.get(other.reference_lock.evidence["source_job"])["result"]["path"])
        with self.assertRaises(AgentError):
            self.app.command("upload-portrait",dict(**self.scope,filename="reused.png",content=base64.b64encode(path.read_bytes()).decode()))
        self.assertEqual(self.app._plan(),self.before)
        self.app.command("upload-portrait",dict(**self.scope,filename="new.png",content=base64.b64encode(image_bytes("green")).decode()))
        saved=self.app._plan()
        self.assertEqual(saved.visual_identities[0].reference_lock.actor,"user")
        self.assertIsNone(saved.characters[0].outfits[0].reference_lock)
        self.assertEqual(saved.visual_identities[1],other)

    def test_outfit_repair_can_be_chosen_without_replacing_face(self):
        self.fail_cast(outfit=True)
        self.assertEqual(len(self.options),2)
        retry=self.options[-1]
        self.assertIn("clothing type",self.store.get(retry["job_id"])["payload"]["prompt"])
        self.app.command("adopt-portrait",self.scope|dict(token=retry["token"]))
        plan=self.app._plan()
        self.assertEqual(plan.visual_identities,self.before.visual_identities)
        self.assertEqual(plan.characters[0].outfits[0].reference_lock.sha256,retry["sha256"])
        self.assertEqual(plan.characters[1],self.before.characters[1])
        self.assertFalse(self.app.snapshot()["casting_tasks"])
        bind(self.h.root,self.store,plan)

    def test_conflicting_upload_leaves_no_library_version(self):
        self.fail_cast()
        other=self.before.visual_identities[1].reference_lock
        raw=Path(self.store.library_asset(other.reference.asset_id,other.reference.version)["path"]).read_bytes()
        before=self.store.library()
        with self.assertRaisesRegex(AgentError,"不同人物"):
            self.app.command("upload-portrait",self.scope|dict(filename="duplicate.png",content=base64.b64encode(raw).decode()))
        self.assertEqual(self.store.library(),before)
        self.assertEqual(self.app._plan(),self.before)

    def test_supplement_cannot_reuse_another_distinct_roles_face(self):
        self.fail_cast()
        other=self.before.visual_identities[1].reference_lock
        raw=Path(self.store.library_asset(other.reference.asset_id,other.reference.version)["path"]).read_bytes()
        import_asset(self.h.root,self.store,asset_id="duplicate",name="same bytes",kind="character",
                     description="",content=raw,suffix=".png")
        ref=AssetRef(asset_id="duplicate",version=1,purpose="character")
        with self.assertRaisesRegex(AgentError,"不同人物"):
            self.app.command("supplement-identity",dict(character_id="inside",reference=ref.model_dump()))
        self.assertEqual(self.app._plan(),self.before)
        plan=self.before.model_copy(deep=True)
        plan.visual_identities[0].supplemental.append(make_lock(self.h.root,self.store,ref,"character"))
        with self.assertRaisesRegex(AgentError,"不同人物"):
            bind(self.h.root,self.store,plan)

    def test_unlocked_look_cannot_import_an_implicit_reference(self):
        self.fail_cast()
        other=self.before.visual_identities[1].reference_lock
        with self.assertRaisesRegex(AgentError,"先确认人物身份"):
            look_request(self.h.root,self.store,self.before,self.before.characters[0],
                         {"prompt":"portrait","reference":other.reference.model_dump()})

    def test_unscoped_reference_requires_explicit_library_selection_in_casting_ui(self):
        self.fail_cast()
        import_asset(self.h.root,self.store,asset_id="global_face",name="other",kind="character",
                     description="",content=image_bytes("green"),suffix=".png")
        ref=AssetRef(asset_id="global_face",version=1,purpose="character")
        body=self.scope|dict(reference=ref.model_dump())
        for action in ("confirm-identity","supplement-identity"):
            with self.subTest(action=action),self.assertRaises(AgentError):
                self.app.command(action,body)
        self.assertEqual(self.app._plan(),self.before)
        self.app.command("use-library-portrait",body)
        lock=self.app._plan().visual_identities[0].reference_lock
        self.assertEqual(lock.evidence["library_choice"]["asset_id"],"global_face")

    def test_explicit_library_reuse_pins_source_but_cannot_fake_auto_pass(self):
        self.fail_cast()
        store=self.store
        jid=store.ensure("older","v1","look_candidate","inside",{"kind":"character","seed":10})
        path=self.h.root/"projects"/"older"/"assets"/jid/"output.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(image_bytes("navy"))
        store.update(jid,"succeeded",result={"path":str(path),"files":[artifact(path)]})
        item=import_asset(self.h.root,store,asset_id="other_face",name="other",kind="character",description="",
                          content=path.read_bytes(),suffix=".png",source_job=jid)
        ref=AssetRef(asset_id=item["asset_id"],version=1,purpose="character")
        self.assertNotIn("other_face",[i["asset_id"] for i in self.app.snapshot()["library"]])
        self.assertIn("other_face",[i["asset_id"] for i in self.app.snapshot(include_library=True)["library"]])
        with self.assertRaises(AgentError):
            self.app.command("confirm-identity",self.scope|dict(reference=ref.model_dump()))
        self.app.command("use-library-portrait",self.scope|dict(reference=ref.model_dump()))
        plan=self.app._plan()
        lock=plan.visual_identities[0].reference_lock
        self.assertEqual(lock.actor,"user")
        self.assertEqual(lock.evidence["source_job"],jid)
        self.assertNotIn("assessment",lock.evidence)
        cast_item(self.h.root,store,plan,plan.characters[0],lock)
        path.write_bytes(image_bytes("red"))
        with self.assertRaises(AgentError):
            cast_item(self.h.root,store,plan,plan.characters[0],lock)

    def test_local_desk_http_library_is_opt_in_and_upload_is_pinned(self):
        self.fail_cast()
        import_asset(self.h.root,self.store,asset_id="unscoped",name="未分配",kind="character",
                     description="",content=image_bytes("blue"),suffix=".png")
        with patch.object(self.app,"check_connection",return_value=None):
            server=LocalServer(self.app)
            server.start()
            try:
                with httpx.Client(base_url=server.url,trust_env=False,headers={"X-Workbench-Token":server.token}) as desk:
                    desk.get("/")
                    current=desk.get("/api/state").raise_for_status().json()
                    self.assertNotIn("unscoped",{i["asset_id"] for i in current["library"]})
                    option=current["casting_tasks"][0]["alternatives"][1]
                    self.assertEqual(desk.get(option["media"]).status_code,200)
                    all_assets=desk.get("/api/state?library=1").raise_for_status().json()
                    self.assertIn("unscoped",{i["asset_id"] for i in all_assets["library"]})
                    body=self.scope|dict(filename="face.png",content=base64.b64encode(image_bytes("pink")).decode())
                    desk.post("/api/upload-portrait",json=body).raise_for_status()
                    updated=desk.get("/api/state").raise_for_status().json()
                    self.assertFalse(updated["casting_tasks"])
                    self.assertNotIn("unscoped",{i["asset_id"] for i in updated["library"]})
                    lock=updated["visual_identities"][0]["reference_lock"]
                    self.assertEqual(lock["actor"],"user")
                    self.assertIn(lock["reference"]["asset_id"],{i["asset_id"] for i in updated["library"]})
                    self.assertEqual(desk.post("/api/upload-portrait",json=body).status_code,400)
            finally:
                server.shutdown()
                server.server_close()

    def test_regenerate_one_local_candidate_no_review_no_lock(self):
        self.fail_cast()
        calls=[]
        def generate(client,jid,w,values,directory,**kwargs):
            client.store.begin(jid)
            calls.append(values)
            path=directory/"output.png"
            path.write_bytes(image_bytes("purple"))
            return {"path":str(path),"files":[artifact(path)]}
        def jobs():
            return {tuple(r) for r in self.store.db.execute("SELECT job_id,kind FROM jobs WHERE project_id=?",(self.h.plan.project_id,))}
        before=jobs()
        with patch.object(ComfyClient,"preflight",return_value={}),patch.object(ComfyClient,"run",generate):
            self.app.command("generate-look",self.scope|dict(regenerate=True))
            self.app.thread.join(10)
        self.assertFalse(self.app.error,self.app.error)
        self.assertEqual(len(calls),1)
        self.assertIn("edge to edge",calls[0]["prompt"])
        added,=jobs()-before
        self.assertEqual(added[1],"look_candidate")
        self.assertEqual(self.app._plan(),self.before)
        created,=[i for i in self.app.snapshot()["library"] if i.get("casting_origin",{}).get("character_id")=="inside"]
        self.assertEqual(created["casting_origin"]["project_id"],self.h.plan.project_id)
        self.app.command("confirm-identity",self.scope|dict(reference={"asset_id":created["asset_id"],"version":created["version"],"purpose":"character"}))
        self.assertEqual(self.app._plan().visual_identities[0].reference_lock.sha256,created["sha256"])
