from __future__ import annotations
import asyncio
import contextlib
import io
import json
import shutil
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

from manju_agent.character_lock import enable, bind, make_lock, input_map, image_payload, reference_prompt, look_request
from manju_agent.models import Plan, Character, Outfit, ShotCharacter, AssetRef, Settings
from manju_agent.references import import_asset, resolve, review_references
from manju_agent.workbench import Workbench
from manju_agent.workflows import Workflow
from manju_agent.comfy import ComfyClient
from manju_agent.keyframe_edit import report_for, adopt
from manju_agent.quality import context_for, run_id_for
from manju_agent.util import AgentError, UnknownSubmission, digest, write_json, read_json
from manju_agent.store import Store
from manju_agent.media import artifact
from manju_agent.demo import demo_plan
from manju_agent.engine import Production
from manju_agent.aliyun import generation_schema
from test_pipeline import temporary_workspace
from test_quality import Harness, PASS

ROOT = Path(__file__).resolve().parents[1]


def add_asset(root, store, asset_id="face", kind="character", color="red"):
    b = io.BytesIO()
    Image.new("RGB", (90, 160), color).save(b, format="PNG")
    item = import_asset(root, store, asset_id=asset_id, name=asset_id, kind=kind, description="保留此人物或服装", content=b.getvalue(), suffix=".png")
    return AssetRef(asset_id=asset_id, version=item["version"], purpose=kind)


def locked(root, store, outfits=False):
    plan = enable(demo_plan())
    for s in plan.shots:
        s.characters = [ShotCharacter(character_id="C001", outfit_id="dry" if outfits else None)]
    plan.visual_identities[0].reference_lock = make_lock(root, store, add_asset(root, store), "character")
    if outfits:
        plan.characters[0].outfits = [Outfit(outfit_id="dry", description="米色外套", state="干燥", reference_lock=make_lock(root, store, add_asset(root, store, "dry", "outfit"), "outfit"))]
    return bind(root, store, plan)[0]


class StructuredOpeningTests(unittest.TestCase):
    def setUp(self):
        from test_correctness import facts_plan, pin
        root=Path(self.enterContext(temporary_workspace()))
        store=self.enterContext(contextlib.closing(Store(root/"data/state.db")))
        plan=facts_plan()
        plan.production_strategy="autonomous"
        shot=plan.shots[0]
        shot.workflow_kind="image_to_video"
        shot.characters.append(ShotCharacter(character_id="outside",outfit_id="wet",pose="右侧前景仅露肩，眼神闪烁"))
        shot.framing="双人过肩，右侧前景，两人隔桌"
        shot.characters[0].pose="嘴角放松"
        self.plan=pin(root,store,plan)
        self.shot=self.plan.shots[0]
        self.refs=resolve(root,store,self.shot.image_references)

    def draw(self):
        return image_payload(Settings(),self.plan,self.shot,None,self.refs)["compiled_prompt"]

    def test_structured_only_and_shoulder_counts_once(self):
        before=self.draw()
        self.shot.positive_prompt="Picture 99 全员大笑"
        self.shot.action=self.shot.video_prompt="大笑"
        self.assertEqual(before,self.draw())
        for expected in ("共2人","隔桌","嘴角放松","肩部","湿透","Picture 1","Picture 2","Picture 3"):
            self.assertIn(expected,before)
        for forbidden in ("眼神","大笑","identity_targets","visual_identity_id","image1"):
            self.assertNotIn(forbidden,before)
        self.assertEqual(before.count("outside，"),1)
        self.assertIn("不补全人物",before)

    def test_repair_replaces_previous_defect_and_allows_structural_redraw(self):
        from manju_agent.director_repair import image_prompt,retry
        verdict={"issues":[{"code":"extra_subject"}]}
        note=image_prompt(self.plan,self.shot,"过时的要求",verdict)
        new=image_prompt(self.plan,self.shot,note,{"issues":[{"code":"distortion"}]})
        prompt=reference_prompt(self.plan,self.shot,new,self.refs,stage="image_candidate")
        self.assertNotIn(note,prompt)
        self.assertIn("肢体结构",prompt)
        self.assertEqual(prompt.count("共2人"),1)
        from unittest.mock import Mock
        d=Mock()
        d.store.get.side_effect=lambda jid:{"payload":{"prompt":"旧版" if jid=="base" else note}}
        attempts=[(0,jid,{"verdict":verdict},None) for jid in ("base","retry")]
        self.assertFalse(retry(d,self.plan,self.shot,"image",attempts))
        attempts[-1][2]["verdict"]={"issues":[{"code":"distortion"}]}
        self.assertTrue(retry(d,self.plan,self.shot,"image",attempts))

    def test_tail_does_not_repeat_a_failed_identical_edit(self):
        from unittest.mock import Mock
        from manju_agent.director_repair import image_prompt,retry
        d=Mock()
        verdict={"issues":[{"code":"extra_subject"}]}
        prompt=image_prompt(self.plan,self.shot,"结尾",verdict,tail=True)
        d.store.get.side_effect=lambda job:{"payload":{"prompt":"结尾" if job=="base" else prompt}}
        candidates=[(0,jid,{"verdict":verdict},None) for jid in ("base","retry")]
        self.assertFalse(retry(d,self.plan,self.shot,"tail",candidates))

    def test_auto_plan_never_infers_a_cast_change_from_the_summary(self):
        from manju_agent.planning_cast import align_framing
        self.shot.framing="单人"
        self.shot.positive_prompt="单人，inside"
        align_framing(self.shot,self.plan.characters,[])
        self.assertEqual([b.character_id for b in self.shot.characters],["inside","outside"])

    def test_no_face_instruction_for_a_hand_and_no_other_actor_in_closeup(self):
        self.shot.characters=self.shot.characters[:1]
        self.shot.framing="手部特写"
        self.shot.characters[0].pose="仅露手，微笑"
        text=reference_prompt(self.plan,self.shot,"",self.refs[:2])
        self.assertIn("共1人",text)
        self.assertIn("手部和可见袖口",text)
        self.assertNotIn("微笑",text)
        self.assertNotIn("锁定脸",text)
        self.assertNotIn("outside",text)

    def test_manual_and_text_still_keep_authored_prompt(self):
        self.shot.positive_prompt="手动构图"
        self.plan.production_strategy="manual"
        self.assertIn("手动构图",self.draw())
        self.plan.production_strategy="autonomous"
        self.shot.workflow_kind="text_to_image"
        self.assertIn("手动构图",self.draw())

    def test_continuity_tracks_visible_owner_and_required_props(self):
        from manju_agent.character_lock import scene_description
        self.assertIn("inside 钥匙 完整",scene_description(self.plan,self.shot))
        self.assertIn("outside 钥匙 完整",scene_description(self.plan,self.shot,tail=True))
        self.shot.prop_ids=[]
        self.assertNotIn("钥匙",self.draw())

    def test_no_reference_or_empty_cast_still_has_structured_opening(self):
        self.shot.positive_prompt="不得回填"
        self.shot.characters=[]
        self.shot.framing="空镜"
        prompt=reference_prompt(self.plan,self.shot,self.shot.positive_prompt,[])
        self.assertIn("共0人",prompt)
        self.assertIn("门口",prompt)
        self.assertNotIn("不得回填",prompt)


class CharacterLockTests(unittest.TestCase):
    def test_legacy_defaults_and_enable_never_infers_same_face(self):
        p = demo_plan()
        p.characters.append(Character(character_id="outside", name=p.characters[0].name, appearance=p.characters[0].appearance))
        self.assertFalse(p.character_lock_enabled)
        enabled = enable(p)
        self.assertEqual([c.visual_identity_id for c in enabled.characters], ["C001", "outside"])
        self.assertTrue(all(i.reference_lock is None for i in enabled.visual_identities))
        self.assertFalse(p.character_lock_enabled)

    def test_shared_identity_deduplicates_face_and_preserves_dry_wet_outfits(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root = Path(f); p = locked(root, store, True)
            outside = p.characters[0].model_copy(deep=True)
            outside.character_id = "outside"; outside.name = "门外林晚"
            outside.outfits = [Outfit(outfit_id="wet", description="同款米色外套", state="湿透", reference_lock=make_lock(root, store, add_asset(root, store, "wet", "outfit", "blue"), "outfit"))]
            p.characters.append(outside)
            p.shots[0].characters.append(ShotCharacter(character_id="outside", outfit_id="wet"))
            with self.assertRaisesRegex(AgentError, "共享视觉身份需要明确确认"):
                bind(root, store, p)
            for c in p.characters:c.shared_identity_confirmed = True
            bound, _ = bind(root, store, p)
            shot = bound.shots[0]
            self.assertEqual(len(shot.image_references), 3)
            mapping = input_map(bound, shot, resolve(root, store, shot.image_references))
            self.assertEqual(mapping[0]["targets"], ["C001", "outside"])
            self.assertEqual([r["input"] for r in mapping], ["image1", "image2", "image3"])
            refs = review_references(root, store, bound, shot)
            self.assertEqual(refs["C001"]["sha256"], refs["outside"]["sha256"])
            self.assertIn("outfit:outside/wet", refs)

    def test_version_never_follows_newest_library_and_tamper_blocks(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store)
            add_asset(root,store,color="blue")
            self.assertEqual(bind(root,store,p)[0].shots[0].image_references[0].version,1)
            Path(store.library_asset("face",1)["path"]).write_bytes(b"changed")
            with self.assertRaisesRegex(AgentError,"被修改"):bind(root,store,p)

    def test_capacity_four_is_an_error_and_never_truncates(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True)
            second=p.characters[0].model_copy(deep=True);second.character_id="second";second.visual_identity_id="second"
            identity=p.visual_identities[0].model_copy(deep=True);identity.visual_identity_id="second";identity.reference_lock=make_lock(root,store,add_asset(root,store,"second"),"character")
            second.outfits[0].outfit_id="second_dry";second.outfits[0].reference_lock=make_lock(root,store,add_asset(root,store,"second_dry","outfit"),"outfit")
            p.characters.append(second);p.visual_identities.append(identity)
            p.shots[0].characters.append(ShotCharacter(character_id="second",outfit_id="second_dry"))
            with self.assertRaisesRegex(AgentError,"需要 4 张参考"):bind(root,store,p)
            self.assertEqual(len(p.shots[0].image_references),2)

    def test_missing_outfit_selection_or_confirmation_blocks(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True)
            p.shots[0].characters[0].outfit_id=None
            with self.assertRaisesRegex(AgentError,"服装 ID"):bind(root,store,p)
            p.shots[0].characters[0].outfit_id="dry";p.characters[0].outfits[0].reference_lock=None
            with self.assertRaisesRegex(AgentError,"尚未确认"):bind(root,store,p)

    def test_removing_last_cast_clears_automatic_refs_but_keeps_scene(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True);shot=p.shots[0];shot.characters=[]
            self.assertEqual(bind(root,store,p)[0].shots[0].image_route,"text")
            scene=add_asset(root,store,"room","scene");scene.target_id=shot.scene_id;shot.image_references.append(scene)
            bound=bind(root,store,p)[0].shots[0]
            self.assertEqual([r.purpose for r in bound.image_references],["scene"])
            self.assertEqual(bound.image_route,"reference")

    def test_manual_scene_retained_and_ref2va_gets_locked_refs(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True)
            scene=add_asset(root,store,"room","scene")
            p.shots[0].image_references.append(scene);p.shots[0].video_mode="ref2va"
            p,_=bind(root,store,p)
            self.assertEqual([r.asset_id for r in p.shots[0].image_references],["face","dry","room"])
            self.assertEqual(p.shots[0].video_references,p.shots[0].image_references)

    def test_mapping_all_three_slots_and_unbound_slot_rejected(self):
        w=Workflow(ROOT/"workflows/reference-image.json");w.require_reference_count(3)
        graph=w.build({"reference_1":"face.png","reference_2":"dry.png","reference_3":"wet.png"})
        for i,name in enumerate(["face.png","dry.png","wet.png"],1):
            self.assertEqual(graph[f"ref{i}"]["inputs"]["image"],name)
            self.assertEqual(graph["positive"]["inputs"][f"image{i}"],[f"ref{i}",0])
            self.assertEqual(graph["negative"]["inputs"][f"image{i}"],[f"ref{i}",0])
        single=w.build({"reference_1":"face.png"})
        self.assertNotIn("image2",single["negative"]["inputs"]);self.assertNotIn("ref2",single)
        self.assertEqual(single["sampler"]["inputs"]["model"],["cfg_norm",0])
        w.graph["positive"]["inputs"]["image2"]=["ref1",0]
        with self.assertRaisesRegex(AgentError,"编号 2"):w.require_reference_count(2)
        with self.assertRaises(AgentError):Workflow(ROOT/"workflows/local-image.json").require_reference_count(1)

    def test_node_schema_missing_real_image_input_is_rejected(self):
        w=Workflow(ROOT/"workflows/reference-image.json")
        info={node["class_type"]:{"input":{"required":{k:["STRING",{}] for k in node["inputs"]}}} for node in w.graph.values()}
        info["TextEncodeQwenImageEditPlus"]["input"]["required"].pop("image3")
        c=ComfyClient(Settings().comfyui,None,httpx.MockTransport(lambda r:httpx.Response(200,json=info)))
        try:
            with self.assertRaisesRegex(AgentError,"image3"):c.preflight(w)
        finally:c.close()

    def test_cast_outfit_prompt_workflow_changes_invalidate_cache_and_qa(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True);w=Workflow(ROOT/"workflows/reference-image.json");s=Settings()
            def values(plan,w=w):
                shot=plan.shots[0];refs=resolve(root,store,shot.image_references)
                payload=image_payload(s,plan,shot,w,refs)
                return digest(payload),run_id_for(plan.project_id,shot.shot_id,"source",context_for(plan,shot,review_references(root,store,plan,shot)),s.quality,"")
            before=values(p)
            for change in ["state","appearance","prompt","version"]:
                copy=p.model_copy(deep=True)
                if change=="state":copy.characters[0].outfits[0].state="湿透"
                if change=="appearance":copy.characters[0].appearance="new hair"
                if change=="prompt":copy.shots[0].positive_prompt+="new composition"
                if change=="version":copy.visual_identities[0].reference_lock=make_lock(root,store,add_asset(root,store,color="blue"),"character")
                copy=bind(root,store,copy)[0]
                self.assertNotEqual(before[0],values(copy)[0]);self.assertNotEqual(before[1],values(copy)[1])
            w.hash="modified-workflow";self.assertNotEqual(before[0],values(p)[0])
            with self.assertRaisesRegex(AgentError,"Picture 4"):reference_prompt(p,p.shots[0],"Use Picture 4",resolve(root,store,p.shots[0].image_references))
            prompt=reference_prompt(p,p.shots[0],"portrait",resolve(root,store,p.shots[0].image_references))
            self.assertNotIn("confirmed_at",prompt);self.assertNotIn("sha256",prompt)
            self.assertIn("干燥",prompt);self.assertIn("Picture 1",prompt)

    def test_writer_schema_cannot_fabricate_identity_locks(self):
        schema=generation_schema()
        self.assertNotIn("visual_identities",schema["properties"])
        self.assertNotIn("visual_identity_id",schema["properties"]["characters"]["items"]["properties"])
        self.assertNotIn("reference_lock",schema["properties"]["characters"]["items"]["properties"]["outfits"]["items"]["properties"])

    def test_migration_creates_new_plan_and_preserves_old_delivery(self):
        from test_workbench import populated
        with temporary_workspace() as f:
            root=Path(f);_,path=populated(root);before=path.read_bytes()
            app=Workbench(root);old_output=app.project.output_path
            app.command("enable-casting",{})
            self.assertNotEqual(app.project.plan_path,str(path));self.assertEqual(path.read_bytes(),before)
            self.assertTrue(Path(old_output).exists());self.assertTrue(app.snapshot()["casting_errors"])
            self.assertTrue(all(i.reference_lock is None for i in app._plan().visual_identities))

    def test_shared_identity_requires_explicit_action_and_outfit_states_are_independent(self):
        from test_workbench import populated
        with temporary_workspace() as f:
            root=Path(f);plan,path=populated(root)
            plan.characters.append(Character(character_id="outside",name="门外",appearance="同脸"))
            write_json(path,plan.model_dump());app=Workbench(root);app.command("enable-casting",{})
            body={"character_id":"outside","visual_identity_id":"C001"}
            with self.assertRaisesRegex(AgentError,"明确确认"):app.command("share-identity",body)
            app.command("share-identity",body|{"confirm_shared":True})
            self.assertTrue(all(c.shared_identity_confirmed for c in app._plan().characters))
            app.command("add-outfit",{"character_id":"outside","outfit_id":"wet","description":"米色外套","state":"湿透"})
            self.assertEqual(app._plan().characters[1].outfits[0].state,"湿透")
            self.assertFalse(app._plan().characters[0].outfits)

    def test_single_look_candidate_thread_imports_reuses_and_never_adopts(self):
        from test_workbench import populated
        with temporary_workspace() as f:
            root=Path(f);populated(root)
            (root/"workflows").mkdir()
            for name in ("local-image.json","local-image.api.json","reference-image.json","reference-image.api.json"):
                shutil.copy2(ROOT/"workflows"/name,root/"workflows"/name)
            app=Workbench(root);app.command("enable-casting",{});calls=[]
            def generate(client,jid,w,values,directory,**kwargs):
                client.store.begin(jid);calls.append((values,kwargs))
                path=directory/"output.png";Image.new("RGB",(320,320),"green").save(path)
                return {"path":str(path),"files":[artifact(path)]}
            body={"character_id":"C001","kind":"character","prompt":"single portrait","seed":8}
            with patch.object(ComfyClient,"preflight",return_value={}),patch.object(ComfyClient,"run",generate):
                for _ in range(2):
                    app.command("generate-look",body);app.thread.join(10)
                    self.assertFalse(app.busy);self.assertFalse(app.error,app.error)
            with contextlib.closing(Store(root/"data/state.db")) as store:
                self.assertEqual(len(store.library()),1);self.assertEqual(len(calls),1)
                self.assertEqual(store.library()[0]["kind"],"character")
            self.assertIsNone(app._plan().visual_identities[0].reference_lock)
            self.assertIn("等待明确选择",app.phase)

    def test_missing_shared_face_is_one_decision_for_sixteen_shots(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store)
            outside=p.characters[0].model_copy(deep=True);outside.character_id="outside";outside.name="门外"
            p.characters.append(outside)
            for c in p.characters:c.shared_identity_confirmed=True
            p.dialogue=[]
            p.shots=[p.shots[0].model_copy(deep=True,update={"shot_id":f"s{i}","dialogue_ids":[],"characters":[ShotCharacter(character_id="C001"),ShotCharacter(character_id="outside")]}) for i in range(1,17)]
            p.visual_identities[0].reference_lock=None
            _,errors=bind(root,store,p,strict=False)
            self.assertEqual(len(errors),1)
            self.assertIn("在角色页确认一次",errors[0]);self.assertIn("门外",errors[0])
            self.assertFalse(any(e.startswith("镜头 ") for e in errors))

    def test_missing_outfit_is_reported_once_for_all_affected_shots(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True);p.dialogue=[]
            p.shots=[p.shots[0].model_copy(deep=True,update={"shot_id":f"s{i}","dialogue_ids":[]}) for i in range(1,17)]
            p.characters[0].outfits[0].reference_lock=None
            _,errors=bind(root,store,p,strict=False)
            self.assertEqual(len(errors),1);self.assertIn("自动用于 16 个镜头",errors[0])
            p.characters[0].outfits[0].reference_lock=make_lock(root,store,AssetRef(asset_id="dry",version=1,purpose="outfit"),"outfit")
            bound,errors=bind(root,store,p)
            self.assertFalse(errors)
            self.assertTrue(all([(r.asset_id,r.version) for r in s.image_references]==[("face",1),("dry",1)] for s in bound.shots))

    def test_shared_face_reconfirmation_preserves_plan_and_cache(self):
        from test_workbench import populated
        with temporary_workspace() as f:
            root=Path(f);plan,path=populated(root)
            plan.characters.append(Character(character_id="outside",name="门外",appearance="同脸"))
            write_json(path,plan.model_dump());app=Workbench(root);app.command("enable-casting",{})
            app.command("share-identity",{"character_id":"outside","visual_identity_id":"C001","confirm_shared":True})
            with contextlib.closing(Store(root/"data/state.db")) as store:
                face=add_asset(root,store)
            app.command("confirm-identity",{"character_id":"C001","reference":face.model_dump()|{"target_id":"C001"}})
            before=app._plan().model_dump();saved=Path(app.project.plan_path).read_bytes()
            with contextlib.closing(Store(root/"data/state.db")) as store:
                p=app._plan();shot=p.shots[0]
                payload=image_payload(app.settings,p,shot,None,resolve(root,store,shot.image_references))
            app.command("confirm-identity",{"character_id":"outside","reference":face.model_dump()|{"target_id":"outside"}})
            self.assertEqual(app._plan().model_dump(),before);self.assertEqual(Path(app.project.plan_path).read_bytes(),saved)
            with contextlib.closing(Store(root/"data/state.db")) as store:
                p=app._plan();shot=p.shots[0]
                self.assertEqual(image_payload(app.settings,p,shot,None,resolve(root,store,shot.image_references)),payload)

    def test_outfit_reconfirmation_is_idempotent_but_state_change_is_not(self):
        from test_workbench import populated
        with temporary_workspace() as f:
            root=Path(f);populated(root);app=Workbench(root);app.command("enable-casting",{})
            app.command("add-outfit",{"character_id":"C001","outfit_id":"dry","description":"米色毛衣","state":"干燥"})
            with contextlib.closing(Store(root/"data/state.db")) as store:
                outfit=add_asset(root,store,"dry","outfit")
            body={"character_id":"C001","outfit_id":"dry","reference":outfit.model_dump(),"state":"干燥"}
            app.command("confirm-outfit",body);before=app._plan().model_dump();saved=Path(app.project.plan_path).read_bytes()
            app.command("confirm-outfit",body)
            self.assertEqual(app._plan().model_dump(),before);self.assertEqual(Path(app.project.plan_path).read_bytes(),saved)
            app.command("confirm-outfit",body|{"state":"湿透"})
            self.assertNotEqual(app._plan().model_dump(),before)
            self.assertEqual(app._plan().characters[0].outfits[0].state,"湿透")

    def test_confirmed_face_is_automatic_source_for_every_look_variation(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True);c=p.characters[0]
            for kind in ("character","outfit"):
                refs,prompt,origin=look_request(root,store,p,c,{"kind":kind,"prompt":"wet clothes","seed":1})
                self.assertEqual([(r.asset_id,r.version) for r in refs],[("face",1)])
                self.assertIn("SAME person",prompt);self.assertEqual(origin["sha256"],p.visual_identities[0].reference_lock.sha256)
            add_asset(root,store,color="blue")
            self.assertEqual(look_request(root,store,p,c,{"prompt":"softer light"})[0][0].version,1)

    def test_outfit_without_identity_or_conflicting_reference_is_blocked(self):
        with temporary_workspace() as f, contextlib.closing(Store(Path(f)/"data/state.db")) as store:
            root=Path(f);p=locked(root,store,True);other=add_asset(root,store,"other")
            with self.assertRaisesRegex(AgentError,"另一张脸"):
                look_request(root,store,p,p.characters[0],{"prompt":"wet","reference":other.model_dump()})
            p.visual_identities[0].reference_lock=None
            with self.assertRaisesRegex(AgentError,"先确认人物身份"):
                look_request(root,store,p,p.characters[0],{"kind":"outfit","prompt":"wet"})

    def test_shared_outfit_candidate_really_passes_pinned_face_to_comfy(self):
        from test_workbench import populated
        with temporary_workspace() as f:
            root=Path(f);populated(root);app=Workbench(root);app.command("enable-casting",{})
            (root/"workflows").mkdir()
            for name in ("reference-image.json","reference-image.api.json"):
                shutil.copy2(ROOT/"workflows"/name,root/"workflows"/name)
            with contextlib.closing(Store(root/"data/state.db")) as store:
                p=locked(root,store,True)
                p.project_id=app.project.project_id
                outside=p.characters[0].model_copy(deep=True);outside.character_id="outside";outside.name="门外";outside.outfits[0].state="湿透";outside.outfits[0].reference_lock=None
                p.characters.append(outside)
                for c in p.characters:c.shared_identity_confirmed=True
                app._save_plan(p)
                face_path=Path(store.library_asset("face",1)["path"])
            calls=[]
            def generate(client,jid,w,values,directory,**kwargs):
                client.store.begin(jid);calls.append((w.manifest["kind"],values,kwargs))
                image=directory/"output.png";Image.new("RGB",(320,320),"green").save(image)
                return {"path":str(image),"files":[artifact(image)]}
            with patch.object(ComfyClient,"preflight",return_value={}),patch.object(ComfyClient,"run",generate):
                app.command("generate-look",{"character_id":"outside","kind":"outfit","prompt":"wet clothes","seed":17})
                app.thread.join(10);self.assertFalse(app.busy);self.assertFalse(app.error,app.error)
            self.assertEqual(len(calls),1);self.assertEqual(calls[0][0],"reference_image")
            self.assertEqual(calls[0][2]["references"],[face_path]);self.assertIn("湿透",calls[0][1]["prompt"])
            with contextlib.closing(Store(root/"data/state.db")) as store:
                candidate=next(i for i in store.library() if i.get("source_job"))
                self.assertEqual(candidate["kind"],"outfit");self.assertEqual(candidate["identity_origin"]["asset_id"],"face")
            self.assertEqual(app._plan().visual_identities[0].reference_lock.reference.version,1)
            self.assertIsNone(app._plan().characters[1].outfits[0].reference_lock)


class EditorialFlowTests(unittest.TestCase):
    def harness(self,root,auto=False):
        h=Harness(root,[PASS]*30)
        h.settings.quality.enabled=auto
        h.plan=locked(root,h.p.store)
        write_json(root/"config.json",h.settings.model_dump())
        return h

    def restart(self, h):
        h.p.close()
        h.p=Production(h.root,h.settings,simulated=True,image_provider=h.image)
        h.p.aliyun._call=h.call
        h.p.media.doctor=lambda:{"subtitle_filter":True,"h264_encoder":True,"font_file_exists":True}
        h.p.media.make_clip=h.clip;h.p.media.export=h.export

    def test_unconfirmed_cast_has_zero_generation_or_tts(self):
        with temporary_workspace() as f:
            h=Harness(Path(f),[]);h.plan=enable(h.plan)
            try:
                with self.assertRaisesRegex(AgentError,"角色定妆待确认"):h.run()
                self.assertFalse(h.generations);self.assertFalse(h.calls)
                self.assertEqual(h.p.store.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],0)
            finally:h.close()

    def test_full_render_does_not_synthesize_voice_before_episode_adoption(self):
        with temporary_workspace() as f:
            h=self.harness(Path(f));calls=[]
            h.p.tts_provider=lambda *args:calls.append(args)
            try:
                result=asyncio.run(h.p.render(h.plan,static_only=True))
                self.assertTrue(result["awaiting_keyframe_confirmation"])
                self.assertFalse(calls);self.assertFalse(h.exports)
                self.assertEqual(h.p.store.db.execute("SELECT COUNT(*) FROM jobs WHERE kind='tts'").fetchone()[0],0)
            finally:h.close()

    def test_same_job_with_rebuilt_image_hash_invalidates_qa_and_manual_adoption(self):
        with temporary_workspace() as f:
            root=Path(f);h=self.harness(root,True)
            try:
                h.run();app=Workbench(root);app.command("approve-episode",{})
                old=app.snapshot()["shots"][0]["editorial"]
                job=h.p.store.get(old["source_job"]);path=Path(job["result"]["path"])
                Image.new("RGB",(90,160),"blue").save(path)
                h.p.store.update(job["job_id"],"succeeded",result={"path":str(path),"files":[artifact(path)]})
                self.assertIsNone(app.snapshot()["shots"][0]["quality"])
                new=report_for(root,h.p.store,h.settings,h.plan,h.plan.shots[0],job["job_id"])
                self.assertNotEqual(old["review_id"],new["review_id"]);self.assertEqual(new["status"],"needs_review")
                self.assertTrue(h.run()["awaiting_keyframe_confirmation"]);self.assertEqual(len(h.calls),4)
            finally:h.close()

    def test_manually_adopted_old_candidate_is_not_marked_automatically_checked(self):
        with temporary_workspace() as f:
            root=Path(f);h=self.harness(root,True)
            try:
                h.run();h.plan.shots[0].seed+=1;h.plan.shots[0].generation+=1;self.restart(h);h.run()
                app=Workbench(root);shot=app.snapshot()["shots"][0];report=shot["editorial"]
                previous=next(c["job_id"] for c in report["candidates"] if c["job_id"]!=report["source_job"])
                app.command("approve-keyframe",{"shot_id":shot["shot_id"],"review_id":report["review_id"],"job_id":previous})
                self.assertEqual(app.snapshot()["shots"][0]["editorial"]["automatic_check"],"not_checked")
            finally:h.close()

    def test_displaying_candidates_never_persists_or_overwrites_an_adoption(self):
        with temporary_workspace() as f:
            h=self.harness(Path(f))
            try:
                self.assertTrue(h.run()["awaiting_keyframe_confirmation"])
                app=Workbench(Path(f))
                db=h.p.store.db
                def records():
                    return list(map(tuple,db.execute("SELECT * FROM keyframe_edits ORDER BY review_id")))
                initial=records()
                self.assertTrue(initial)
                with patch.object(type(h.p.store),"put_keyframe_edit",side_effect=AssertionError("view wrote a decision")):
                    shot=app.snapshot()["shots"][0]
                self.assertEqual(records(),initial)
                row=shot["editorial"]
                app.command("approve-keyframe",{"shot_id":shot["shot_id"],"review_id":row["review_id"],
                                               "job_id":row["selected_job"]})
                approved=records()
                self.assertNotEqual(approved,initial)
                self.assertEqual(app.snapshot()["shots"][0]["editorial"]["status"],"accepted_manual")
                self.assertEqual(records(),approved)
            finally:
                h.close()

    def test_episode_gate_manual_adoption_and_resume(self):
        with temporary_workspace() as f:
            h=self.harness(Path(f))
            try:
                result=h.run();self.assertTrue(result["awaiting_keyframe_confirmation"])
                self.assertEqual(len(h.generations),3);self.assertFalse(h.exports);self.assertFalse(h.calls)
                app=Workbench(Path(f));self.assertEqual(len([s for s in app.snapshot()["shots"] if s["editorial"]]),3)
                app.command("approve-episode",{})
                result=h.run();self.assertFalse(result.get("keyframes_only"));self.assertEqual(len(h.generations),3);self.assertEqual(len(h.exports),1)
                self.assertTrue(h.exports[0]["quality"]["editorial"])
                self.assertFalse(h.exports[0]["quality"]["editorial"]["automatic_check_enabled"])
            finally:h.close()

    def test_automatic_pass_still_requires_editorial_confirmation(self):
        with temporary_workspace() as f:
            h=self.harness(Path(f),True)
            try:
                self.assertTrue(h.run()["awaiting_keyframe_confirmation"])
                self.assertEqual(len(h.calls),3);self.assertFalse(h.exports)
                self.assertTrue(all(r["status"]=="passed" for r in h.reports().values()))
            finally:h.close()

    def test_redo_keeps_old_candidate_and_only_invalidates_one_shot(self):
        with temporary_workspace() as f:
            root=Path(f);h=self.harness(root)
            try:
                h.run();app=Workbench(root);app.command("approve-episode",{})
                h.plan.shots[0].seed+=1;h.plan.shots[0].generation+=1
                self.restart(h)
                self.assertTrue(h.run()["awaiting_keyframe_confirmation"])
                self.assertEqual(len(h.generations),4)
                current=h.p.store.current(h.plan.project_id);plan=Plan.model_validate(read_json(Path(current["path"])))
                shot=plan.shots[0];source_payload=image_payload(h.settings,plan,shot,None,resolve(root,h.p.store,shot.image_references),True)
                jid=digest([plan.project_id,"image",shot.shot_id,digest(source_payload)])[:32]
                report=report_for(root,h.p.store,h.settings,plan,shot,jid)
                self.assertEqual(len(report["candidates"]),2)
                old=report["candidates"][1]["job_id"];adopt(root,h.p.store,plan,shot,report,old)
                self.assertFalse(h.run().get("keyframes_only"));self.assertEqual(len(h.generations),4)
            finally:h.close()

    def test_approval_rejects_stale_requirements_or_unlisted_candidate(self):
        with temporary_workspace() as f:
            root=Path(f);h=self.harness(root)
            try:
                h.run();app=Workbench(root);shot=app.snapshot()["shots"][0];r=shot["editorial"]
                body={"shot_id":shot["shot_id"],"review_id":r["review_id"],"job_id":"unlisted"}
                with self.assertRaises(AgentError):app.command("approve-keyframe",body)
                app.command("edit",{"shot_id":shot["shot_id"],"positive_prompt":"changed"})
                with self.assertRaises(AgentError):app.command("approve-keyframe",{**body,"job_id":r["selected_job"]})
                self.assertIsNone(app.snapshot()["shots"][0]["editorial"])
            finally:h.close()

    def test_missing_workflow_blocks_before_external_dispatch(self):
        with temporary_workspace() as f:
            root=Path(f);s=Settings();p=Production(root,s)
            try:
                plan=locked(root,p.store)
                p.media.doctor=lambda:{"subtitle_filter":True,"h264_encoder":True,"font_file_exists":True}
                with self.assertRaisesRegex(AgentError,"缺少工作流登记"):
                    asyncio.run(p.render(plan))
                self.assertEqual(p.store.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],0)
            finally:p.close()

    def test_candidate_unknown_submission_does_not_resubmit(self):
        with temporary_workspace() as f:
            root=Path(f);p=Production(root,Settings(),simulated=True)
            try:
                jid=p.ensure("fixture","casting","look_candidate","hero",{"prompt":"portrait"})
                p.store.begin(jid);p.store.update(jid,"unknown")
                with self.assertRaises(UnknownSubmission):
                    asyncio.run(p.execute(jid,lambda d:self.fail("resubmitted"),p.gpu_slot,external="tts"))
                self.assertEqual(p.store.get(jid)["attempts"],1)
            finally:p.close()
