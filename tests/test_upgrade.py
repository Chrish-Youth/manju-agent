from __future__ import annotations
import asyncio,contextlib,io,json,re,shutil,unittest,wave
from pathlib import Path
from unittest.mock import Mock, patch
import httpx
from PIL import Image
from manju_agent.models import Settings,Plan,AssetRef
from manju_agent.demo import demo_plan
from manju_agent.store import Store
from manju_agent.references import import_asset,resolve,fingerprint
from manju_agent.h3 import assemble,reference_labels,timing,BASE_FIELDS,REF_FIELDS,rewrite
from manju_agent.engine import Production
from manju_agent.comfy import ComfyClient
from manju_agent.workflows import Workflow
from manju_agent.media import Media,artifact
from manju_agent.util import AgentError,UnknownSubmission,digest,write_json,read_json
from manju_agent.workbench import LocalServer,Workbench
from manju_agent.aliyun import generation_schema
from manju_agent.video_quality import VideoQuality,VideoVerdict
from test_pipeline import temporary_workspace

ROOT=Path(__file__).resolve().parents[1]

def png(color="red"):
    b=io.BytesIO();Image.new("RGB",(90,160),color).save(b,format="PNG");return b.getvalue()

def imported(root,store,asset_id="hero",color="red",kind="character"):
    return import_asset(root,store,asset_id=asset_id,name="人物参考",kind=kind,description="Preserve the beige coat and short black hair",content=png(color),suffix=".png")

def fields(mode="first_frame"):
    if mode=="ref2va":return {"subject_definitions":"<Subject 1> is the person from <Picture 1>. <Subject 2> is the rain motion from <Video 1>.","summary":"[reference generation] Reuse <Subject 1> and <Subject 2> in one shot.","retention_analysis":"Preserve the person in <Picture 1> and transfer the movement in <Video 1>.","detailed_description":"[Shot 1] The person from <Picture 1> walks slowly, following <Video 1>. The camera holds still.","overall_soundscape":"Soft rain continues.","non_diegetic_music":"N/A"}
    return {"integrated_multimodal_description":"[Shot 1] Begin at Picture 1. A woman raises her gaze, preserving her clothes and the letter. Settle into Picture 2." if mode=="first_last" else "[Shot 1] A woman in <Picture 1> raises her gaze, preserving her clothes and the letter.","overall_soundscape":"Soft rain continues.","non_diegetic_music":"N/A"}

class DialogueGuideTests(unittest.TestCase):
    def setUp(self):
        self.context=dict(mode="first_frame",duration=5.17,native_audio="mute",dialogue_external=True,
            subjects=[dict(character_id="ent_a",name="A",speaker="S1"),dict(character_id="e_b",name="B",speaker="S2")],
            dialogue=[dict(speaker_id="ent_a",speaker="S1",slot="[[D1]]",delivery="on_screen",text="那……周六？",start=2,end=3),
                      dict(speaker_id="e_b",speaker="S2",slot="[[D2]]",delivery="on_screen",text="行！",start=3.15,end=4.81)])
        self.labels=[{"label":"<Picture 1>"}]

    def prompt(self, text):
        from unittest.mock import Mock
        client=Mock()
        body=fields()
        body[BASE_FIELDS[0]]='[Shot 1] A sign reads “请安静”. '+text
        client.call.return_value={"output":{"choices":[{"message":{"content":json.dumps(body)}}]}}
        with temporary_workspace() as folder:
            out=rewrite(client,"test",self.context,self.labels,Path(folder))
            client.call.assert_called_once()
            return out["prompt"]

    def test_measured_turns_survive_retry_and_keep_signage(self):
        from manju_agent.director_actions import video_correction
        original=self.prompt("ent_a pauses. [[D1]] e_b looks up. [[D2]]")
        corrected=video_correction(dict(self.context,prompt=original,references=self.labels),"perform")
        for text in (original,corrected):
            self.assertNotIn("ent_a",text)
            self.assertNotIn("e_b",text)
            self.assertIn("“请安静”",text)
            self.assertIn("0.00 to 2.00 seconds",text)
            self.assertIn("2.00 to 3.00 seconds, (S1) says: <d>[Chinese] 那……周六？</d>",text)
            self.assertIn("3.15 to 4.81 seconds, (S2) says: <d>[Chinese] 行！</d>",text)
            self.assertLess(text.index("那……周六？"),text.index("looks up"))
            self.assertIn("mouths closed from 4.81 to 5.17",text)
            self.assertEqual(text.count("<d>"),2)

    def test_placeholder_mistakes_append_once_in_order(self):
        for slots in ("","[[D1]]","[[D1]] [[D1]]","[[D2]] [[D1]]","[[D9]]","[[d 1]] [[D2]","[[D1]] [[D2]] [[D3]]"):
            with self.subTest(slots=slots):
                prompt=self.prompt("Nod. "+slots+" <d>[Chinese] 错词</d>")
                self.assertNotIn("错词",prompt)
                self.assertNotIn("[[D",prompt)
                self.assertIn("Nod.",prompt)
                self.assertEqual(prompt.count("<d>"),2)
                self.assertLess(prompt.index("那……周六？"),prompt.index("行！"))

    def test_quoted_sign_and_repeated_speaker_keep_their_own_text(self):
        self.context["dialogue"][1].update(speaker_id="ent_a",speaker="S1")
        text=self.prompt('A sign reads "[[D1]]". [[D1]] [[D2]]')
        self.assertIn('"[[D1]]"',text)
        self.assertEqual(text.count("(S1) says:"),2)
        self.assertNotIn("(S2)",text)

    def test_embedded_slots_become_separate_timed_sentences(self):
        # Shapes copied from recorded writer replies.
        for text,first in [
            ("In <Picture 1>. At 0.25 seconds, he leans in, eyes fixed on her: [[D1]]. As his line ends, she nods and replies: [[D2]]. Calm.",
             "he leans in, eyes fixed on her."),
            ("His lips move during [[D1]], delivering the line with quiet clarity. She answers [[D2]].",
             "His lips move during the line, delivering the line with quiet clarity."),
            ("He nods while delivering [[D1]]. She smiles, saying: [[D2]].","He nods while delivering the line."),
            ("During [[D1]] and then [[D2]] both stay seated.","both stay seated."),
        ]:
            with self.subTest(text=text):
                prompt=self.prompt(text)
                self.assertNotIn("[[D",prompt)
                self.assertIn(first+" Silent reaction from 0.00 to 2.00 seconds. From 2.00 to 3.00 seconds, (S1) says: <d>",prompt)
                body=prompt[prompt.index("[Shot 1] A sign"):]
                for start in re.finditer(r"(?:Silent reaction from|From) \d",body):
                    self.assertRegex(body[:start.start()].rstrip(),r"(?:[.!?]|</d>)$")
                self.assertLess(prompt.index("那……周六？"),prompt.index("行！"))
                if "<Picture 1>. At" in text:
                    self.assertIn("In <Picture 1>. At 0.25 seconds",prompt)

    def test_dialogue_is_data_not_a_shot_or_time_marker(self):
        words="Picture 9 [Shot 2] 100 seconds"
        self.context["dialogue"][0]["text"]=words
        self.assertIn("<d>[English] "+words+"</d>",self.prompt("[[D1]] [[D2]]"))
        with self.assertRaises(AgentError):
            self.prompt("Use Picture 9. [[D1]] [[D2]]")

    def test_no_guidance_for_native_mix_or_no_visible_speech(self):
        for policy in ("keep","duck"):
            self.context["native_audio"]=policy
            self.assertNotIn("<d>",self.prompt("[[D1]] [[D2]]"))
        self.context.update(native_audio="mute",dialogue=[{"delivery":"off_screen","text":"画外"}])
        self.assertNotIn("<d>",self.prompt("Listen. <d>[Chinese] 错词</d>"))

    def test_ref2va_keeps_reference_labels_and_six_fields(self):
        from manju_agent.h3 import external_performance
        body=fields("ref2va")
        self.context["mode"]="ref2va"
        external_performance(body,self.context)
        text=assemble("ref2va",5.17,body,self.labels+[{"label":"<Video 1>"}])
        self.assertEqual(text.count("<d>"),2)
        self.assertEqual(body["subject_definitions"],fields("ref2va")["subject_definitions"])
        self.assertIn("那……周六？",body["detailed_description"])


class TimedShotTests(unittest.TestCase):
    def test_pipeline_uses_adopted_frame_real_audio_and_original_action(self):
        from manju_agent.models import Dialogue
        from manju_agent.story import Claim, StoryLine
        from manju_agent.offline_guard import forbid_inference
        from test_correctness import approve_semantics
        from test_director import Harness
        with forbid_inference(), temporary_workspace() as folder, contextlib.closing(Harness(Path(folder))) as h:
            first,second=h.plan.shots
            first.positive_prompt="stale background"
            first.characters[0].pose="stale pose"
            first.video_prompt="exaggerated action"
            for n,(shot,delivery) in enumerate(((first,"on_screen"),(second,"off_screen")),1):
                line=Dialogue(line_id=f"line{n}",speaker_id="inside",delivery=delivery,
                              text=f"门口等我{n}。",pause_before_seconds=2)
                h.plan.dialogue.append(line)
                h.plan.story_facts.dialogue.append(StoryLine(line_id=line.line_id,speaker_id=line.speaker_id,
                    text=line.text,delivery=delivery,provenance=Claim(basis="creative",note="timing fixture")))
                shot.dialogue_ids=[line.line_id]
            approve_semantics(h.plan)
            self.assertEqual(h.dynamic(no_voice=False)["result_state"],"delivered")
            rows=h.p.store.db.execute("SELECT logical_id,payload FROM jobs WHERE kind='video'").fetchall()
            videos={sid:json.loads(payload) for sid,payload in rows}
            self.assertEqual(set(videos),{"s1","s2"})
            self.assertIn("2.00 to 3.25 seconds, (S1) says: <d>[Chinese] 门口等我1。</d>",videos["s1"]["prompt"])
            self.assertNotIn("<d>",videos["s2"]["prompt"])
            off=h.p.store.get(videos["s2"]["prompt_job"])["payload"]["context"]
            self.assertFalse(any("speaker" in subject for subject in off["subjects"]))
            self.assertNotIn("slot",off["dialogue"][0])
            self.assertEqual(videos["s1"]["native_audio"],"mute")
            writer=h.p.store.get(videos["s1"]["prompt_job"])["payload"]["context"]
            self.assertNotIn("stale",json.dumps(writer))
            self.assertNotIn("pose",writer["subjects"][0])
            self.assertEqual(writer["references"][0]["sha256"],videos["s1"]["keyframe_sha256"])
            reviews={c["stage"]:c for c,_,_ in h.reviews if c["requirements"]["shot_id"]=="s1"}
            self.assertNotIn("positive_prompt",reviews["image"]["requirements"])
            self.assertNotIn("action",reviews["image"]["requirements"]["cast"])
            self.assertEqual(Workbench(Path(folder)).snapshot()["image_count"],2)
            self.assertEqual(reviews["video"]["performance"]["intent"],first.action)
            self.assertEqual(reviews["video"]["performance"]["dialogue"],writer["dialogue"])


class PromptTests(unittest.TestCase):
    def test_base_fields_alignment_and_final_duration(self):
        _,seconds=timing(4)
        prompt=assemble("first_last",seconds,fields("first_last"),[{"label":"<Picture 1>"},{"label":"<Picture 2>"}])
        self.assertIn("4.46-second",prompt)
        self.assertEqual([p.split(": ")[0] for p in prompt.split("\n\n")[1:]],list(BASE_FIELDS))
        self.assertEqual(timing(seconds)[1],seconds)
        self.assertGreaterEqual(timing(1)[1],4)

    def test_ref_labels_order_six_sections_and_reject_unresolved(self):
        labels=reference_labels([{"media_type":"image"},{"media_type":"video"}])
        self.assertEqual([r["label"] for r in labels],["<Picture 1>","<Video 1>"])
        result=assemble("ref2va",5,fields("ref2va"),labels)
        self.assertEqual([p.split(": ")[0] for p in result.split("\n\n")],list(REF_FIELDS))
        bad=fields("ref2va");bad["summary"]+=" <Picture 9>"
        with self.assertRaisesRegex(AgentError,"未实际输入"):assemble("ref2va",5,bad,labels)
        with self.assertRaises(AgentError):reference_labels([{"media_type":"audio"}])

    def test_timing_and_cuts_rejected(self):
        for text in ("[Shot 1] Wait 20 seconds.","[Shot 1] Start. [Shot 2] At 00:02.000, cut."):
            bad=fields();bad["integrated_multimodal_description"]=text
            with self.assertRaises(AgentError):assemble("first_frame",5,bad,[{"label":"<Picture 1>"}])

    def test_untranslated_prose_guard_excludes_original_dialogue(self):
        from manju_agent.h3 import _english_fields
        with temporary_workspace() as folder:
            root=Path(folder)
            write_json(root/"translations.json",{})
            prose="女孩推开门。"
            _,warnings=_english_fields(None,None,{"visual":prose},root)
            self.assertTrue(warnings)
            with self.assertRaises(AgentError):
                _english_fields(None,None,{"visual":"女孩推开门然后提起桌子上已经装好东西的旅行包。"},root)
            quoted="<d>[Chinese] "+prose*5+"</d>"
            self.assertEqual(_english_fields(None,None,{"visual":quoted},root),({"visual":quoted},[]))

    def test_rewriter_recovery_and_rules_really_sent(self):
        with temporary_workspace() as folder:
            root=Path(folder);directory=root/"rewrite";directory.mkdir()
            class Client:
                calls=[]
                def call(self,**kw):
                    self.calls.append(kw)
                    return {"output":{"choices":[{"message":{"content":json.dumps(fields())}}]}}
            c=Client();context={"mode":"first_frame","duration":5}
            a=rewrite(c,"test",context,[{"label":"<Picture 1>"}],directory)
            b=rewrite(c,"test",context,[{"label":"<Picture 1>"}],directory)
            self.assertEqual(a["prompt"],b["prompt"]);self.assertEqual(len(c.calls),1)
            self.assertIn("first-frame anchor",c.calls[0]["messages"][0]["content"][0]["text"])

    def test_complete_mode_rules_match_request_and_saved_evidence(self):
        cases = (
            ("first_frame", "base-en.txt", ["<Picture 1>"]),
            ("first_last", "base-en.txt", ["<Picture 1>", "<Picture 2>"]),
            ("ref2va", "ref-en.txt", ["<Picture 1>", "<Video 1>"]),
        )
        for mode, filename, labels in cases:
            with self.subTest(mode=mode), temporary_workspace() as folder:
                directory = Path(folder)
                guide = (ROOT / "manju_agent" / "prompt_rules" / filename).read_text(encoding="utf-8")
                self.assertTrue(guide.strip())
                client = Mock()
                client.call.return_value = {"output": {"choices": [{"message": {"content": json.dumps(fields(mode))}}]}}
                result = rewrite(client, "test", {"mode": mode, "duration": 5},
                                 [{"label": label} for label in labels], directory)
                client.call.assert_called_once()
                message = client.call.call_args.kwargs["messages"][0]
                self.assertEqual(message["role"], "system")
                system = message["content"][0]["text"]
                self.assertEqual(system.count(guide), 1)
                contract = read_json(directory / "h3-contract.json")
                self.assertEqual(contract["system_prompt"], system)
                self.assertEqual(contract["prompt_version"], "sha256:" + digest(system))
                self.assertEqual(read_json(Path(result["path"]))["guide_hash"], digest(guide))

    def test_planning_schema_does_not_invent_library_or_end_refs(self):
        schema=generation_schema();shot=schema["properties"]["shots"]["items"]["properties"]
        self.assertIn("video_prompt",shot);self.assertNotIn("end_frame",shot);self.assertNotIn("image_references",shot)

class LibraryTests(unittest.TestCase):
    def test_library_media_is_served_and_tampered_or_external_files_are_hidden(self):
        with temporary_workspace() as folder:
            root=Path(folder);write_json(root/"config.json",Settings().model_dump())
            store=Store(root/"data/state.db")
            try:item=imported(root,store)
            finally:store.close()
            app=Workbench(root);asset=app.snapshot()["library"][0]
            self.assertTrue(asset["url"].startswith("/media/"))
            self.assertFalse(app._asset(item["path"]))
            self.assertFalse(app._asset(root/"config.json",library_hash=item["sha256"]))
            server=LocalServer(app);server.start()
            try:
                with httpx.Client(base_url=server.url,trust_env=False) as browser:
                    browser.get("/")
                    response=browser.get(asset["url"])
                    self.assertEqual(response.status_code,200)
                    self.assertEqual(response.content,png())
                    Path(item["path"]).write_bytes(b"changed")
                    self.assertFalse(app.snapshot()["library"][0]["url"])
                    self.assertEqual(browser.get(asset["url"]).status_code,404)
            finally:server.shutdown();server.server_close()

    def test_versions_pinned_across_projects_and_tamper_blocked(self):
        with temporary_workspace() as folder:
            root=Path(folder);store=Store(root/"data/state.db")
            try:
                first=imported(root,store);second=imported(root,store,color="blue")
                self.assertEqual((first["version"],second["version"]),(1,2))
                ref=AssetRef(asset_id="hero",version=1,purpose="character",target_id="C001")
                self.assertEqual(resolve(root,store,[ref])[0]["sha256"],first["sha256"])
                self.assertNotEqual(fingerprint(resolve(root,store,[ref])),fingerprint(resolve(root,store,[ref.model_copy(update={"version":2})])))
                Path(first["path"]).write_bytes(b"changed")
                with self.assertRaisesRegex(AgentError,"被修改"):resolve(root,store,[ref])
            finally:store.close()

    def test_legacy_project_defaults_and_editor_preserve_old_material(self):
        with temporary_workspace() as folder:
            root=Path(folder);write_json(root/"config.json",Settings().model_dump())
            old=demo_plan().model_dump()
            for shot in old["shots"]:
                for key in ("video_prompt","image_route","video_mode","image_references","video_references","end_frame","native_audio"):
                    shot.pop(key,None)
            plan=Plan.model_validate(old);self.assertEqual(plan.shots[0].video_mode,"first_frame")
            path=root/"projects"/plan.project_id/"revisions/old/plan.json";write_json(path,old)
            store=Store(root/"data/state.db");store.revision(plan.project_id,"old",path);store.close()
            app=Workbench(root);app.command("edit",{"shot_id":plan.shots[0].shot_id,"video_prompt":"She opens the door slowly.","video_mode":"first_last","workflow_kind":"image_to_video"})
            self.assertEqual(read_json(path),old);self.assertEqual(app._plan().shots[0].positive_prompt,plan.shots[0].positive_prompt)
            self.assertEqual(app._plan().shots[0].video_prompt,"She opens the door slowly.")

class MappingTests(unittest.TestCase):
    def test_autogrow_validation_keeps_unrelated_nested_combo_options(self):
        graph={"save":{"class_type":"SaveVideo","inputs":{"format":"mp4","format.codec":"h264"}}}
        schema={"SaveVideo":{"input":{"required":{"format":["COMFY_DYNAMICCOMBO_V3",{}]}}}}
        transport=httpx.MockTransport(lambda request:httpx.Response(200,json=schema))
        class Template:
            manifest={"bindings":{}};enums={}
        w=Template();w.graph=graph;c=ComfyClient(Settings().comfyui,None,transport)
        try:c.preflight(w)
        finally:c.close()

    def test_actual_first_last_nodes_and_optional_refs_pruned(self):
        w=Workflow(ROOT/"workflows/h3-first-last.json");w.require("first_last")
        g=w.build({"first_frame":"uploaded-first.png","last_frame":"uploaded-last.png","prompt":"test","duration":4.46})
        self.assertEqual(g["agent_first_frame"]["inputs"]["image"],"uploaded-first.png")
        self.assertEqual(g["agent_last_frame"]["inputs"]["image"],"uploaded-last.png")
        self.assertEqual(g["143:131"]["inputs"]["last_frame"],["agent_last_frame",0])
        w=Workflow(ROOT/"workflows/h3-ref2va.json");w.require("ref2va")
        g=w.build({"reference_1":"hero.png","motion_1":"motion.webp"})
        self.assertEqual(g["143:131"]["inputs"]["ref_images.ref_image_1"],["agent_ref_1",0])
        self.assertNotIn("agent_ref_2",g)
        self.assertNotIn("143:134",g);self.assertEqual(g["143:124"]["inputs"]["steps"],20)
        self.assertIn("ref2va",g["143:127"]["inputs"]["unet_name"])

    def test_plain_z_image_cannot_claim_reference_generation(self):
        with self.assertRaises(AgentError):Workflow(ROOT/"workflows/local-image.json").require("reference_image")
        w=Workflow(ROOT/"workflows/reference-image.json");w.require("reference_image")
        g=w.build({"reference_1":"hero.png"})
        self.assertEqual(g["positive"]["inputs"]["image1"],["ref1",0]);self.assertNotIn("ref2",g)
        w.graph["positive"]["inputs"].pop("image1")
        with self.assertRaises(AgentError):w.require("reference_image")
        w=Workflow(ROOT/"workflows/h3-first-last.json");w.graph["143:131"]["inputs"].pop("last_frame")
        with self.assertRaises(AgentError):w.require("first_last")

    def test_uploaded_filenames_not_rejected_by_stale_enum(self):
        w=Workflow(ROOT/"workflows/h3-first-last.json");w.enums[("agent_last_frame","image")]=["previous.png"]
        self.assertEqual(w.build({"last_frame":"newly-uploaded.png"})["agent_last_frame"]["inputs"]["image"],"newly-uploaded.png")

class DynamicHarness:
    def __init__(self,root):
        self.root=root;self.plan=demo_plan();self.plan.shots=self.plan.shots[:1];self.plan.dialogue=[]
        self.plan.shots[0].dialogue_ids=[];self.plan.shots[0].workflow_kind="image_to_video";self.plan.shots[0].video_mode="first_last"
        self.settings=Settings();self.settings.aliyun.llm_model="fixture";self.settings.aliyun.base_url="https://example.com/api/v1"
        shutil.copytree(ROOT/"workflows",root/"workflows")
        write_json(root/"config.json",self.settings.model_dump());self.p=Production(root,self.settings)
        self.calls=[];self.prompts=[]
        item=imported(root,self.p.store,asset_id="tail",kind="end_frame")
        self.plan.shots[0].end_frame=AssetRef(asset_id="tail",version=item["version"],purpose="end_frame")
        self.p.comfy.preflight=lambda w:None
        self.p.comfy.run=self.generate
        self.p.media.doctor=lambda:{"subtitle_filter":True,"h264_encoder":True,"font_file_exists":True}
        self.p.media.probe_video=lambda path:{"duration":8}
        self.p.media.make_clip=self.clip
        self.p.media.export=self.export
        self.p.aliyun.ready=lambda *a:None
        self.p.aliyun._call=self.prompt
    def prompt(self,**kw):
        self.prompts.append(kw)
        return {"status_code":200,"output":{"choices":[{"message":{"content":json.dumps(fields("first_last"))}}]}}
    def generate(self,jid,w,values,directory,first_frame=None,**kw):
        self.calls.append((w.path.name,values,first_frame,kw))
        self.p.store.begin(jid)
        out=directory/("output.png" if w.manifest["output_kind"]=="image" else "output.mp4")
        out.write_bytes(png() if out.suffix==".png" else b"fake-video")
        return {"path":str(out),"files":[artifact(out)]}
    def clip(self,source,target,duration,*a):
        target.write_bytes(source.read_bytes());return {"path":str(target),"duration":duration,"files":[artifact(target)]}
    def export(self,clips,lines,directory,*a,**kw):
        out=directory/"final.mp4";out.write_bytes(b"fake-export");return {"path":str(out),"files":[artifact(out)]}
    def run(self):
        with contextlib.redirect_stdout(io.StringIO()):return asyncio.run(self.p.render(self.plan,no_voice=True))
    def close(self):self.p.close()

class CacheTests(unittest.TestCase):
    def test_rule_change_refreshes_video_prompt_without_regenerating_keyframe(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            rules = root / "prompt_rules"
            shutil.copytree(ROOT / "manju_agent" / "prompt_rules", rules)
            h = DynamicHarness(root)
            try:
                with patch("manju_agent.h3.RULE_DIR", rules):
                    h.run()
                    base = rules / "base-en.txt"
                    updated = base.read_text(encoding="utf-8") + "\nKeep the horizon level.\n"
                    base.write_text(updated, encoding="utf-8")
                    h.run()
                    h.run()
                self.assertEqual(len(h.prompts), 2)
                self.assertNotIn(updated, h.prompts[0]["messages"][0]["content"][0]["text"])
                self.assertIn(updated, h.prompts[1]["messages"][0]["content"][0]["text"])
                self.assertEqual([call[0] for call in h.calls],
                                 ["local-image.json", "h3-first-last.json", "h3-first-last.json"])
            finally:
                h.close()

    def test_tail_edit_uses_actual_first_frame_and_bound_reference_even_with_z_image(self):
        with temporary_workspace() as folder:
            h=DynamicHarness(Path(folder))
            try:
                shot=h.plan.shots[0];shot.end_frame=None;shot.end_frame_prompt="Preserve the character and coat; raise the same letter to chest height."
                imported(h.root,h.p.store);shot.image_references=[AssetRef(asset_id="hero",version=1,purpose="character",target_id="C001")]
                h.run();self.assertEqual([c[0] for c in h.calls],["local-image.json","reference-image.json","h3-first-last.json"])
                self.assertEqual(len(h.calls[1][3]["references"]),2)
                self.assertEqual(h.calls[1][3]["references"][1],Path(h.p.store.library_asset("hero",1)["path"]))
                h.settings.comfyui.megapixels=0.4;h.run();self.assertEqual(len(h.calls),6)
            finally:h.close()

    def test_video_prompt_tail_and_video_redo_reuse_keyframe(self):
        with temporary_workspace() as folder:
            h=DynamicHarness(Path(folder))
            try:
                h.run();self.assertEqual([c[0] for c in h.calls],["local-image.json","h3-first-last.json"])
                self.assertTrue(h.calls[-1][3]["last_frame"].is_file())
                self.assertIn("4.46-second",h.calls[-1][1]["prompt"])
                h.run();self.assertEqual(len(h.calls),2);self.assertEqual(len(h.prompts),1)
                h.plan.shots[0].video_prompt="A different continuous action";h.run()
                self.assertEqual(len(h.calls),3);self.assertEqual(len(h.prompts),2)
                h.plan.shots[0].video_generation+=1;h.run()
                self.assertEqual(len(h.calls),4);self.assertEqual(len(h.prompts),2)
                tail=imported(h.root,h.p.store,asset_id="tail",kind="end_frame",color="blue")
                h.plan.shots[0].end_frame.version=tail["version"];h.run()
                self.assertEqual(len(h.calls),5);self.assertEqual(len(h.prompts),3)
            finally:h.close()

    def test_reference_generation_hash_changes_when_version_changes(self):
        with temporary_workspace() as folder:
            h=DynamicHarness(Path(folder))
            try:
                s=h.plan.shots[0];s.image_route="reference"
                first=imported(h.root,h.p.store);s.image_references=[AssetRef(asset_id="hero",version=1,purpose="character",target_id="C001")]
                h.run();self.assertEqual(h.calls[0][0],"reference-image.json");self.assertEqual(len(h.calls[0][3]["references"]),1)
                imported(h.root,h.p.store,color="blue");s.image_references[0].version=2;h.run()
                self.assertEqual(len(h.calls),4)
            finally:h.close()

class AudioTests(unittest.TestCase):
    def test_motion_reference_is_a_decodable_image_batch_without_sound(self):
        with temporary_workspace() as folder:
            root=Path(folder);m=Media(Settings().media)
            source=root/"motion.mp4";target=root/"motion.webp"
            m.run(["-v","error","-f","lavfi","-i","testsrc2=s=256x144:r=24:d=2","-f","lavfi","-i","sine=frequency=440:duration=2","-c:v","libx264","-c:a","aac","-shortest",str(source)])
            m.motion_reference(source,target)
            with Image.open(target) as frames:
                self.assertEqual(frames.n_frames,48)
                for index in (0,23,47):
                    frames.seek(index);frames.convert("RGB").load()
                    self.assertEqual(frames.size,(512,288))

    def test_ducking_uses_real_dialogue_intervals_and_music_is_separate(self):
        import array,math
        with temporary_workspace() as folder:
            root=Path(folder);s=Settings();s.media.width=s.media.height=128;m=Media(s.media)
            source=root/"native.mp4";voice=root/"voice.wav";music=root/"music.wav"
            m.run(["-v","error","-f","lavfi","-i","color=c=black:s=128x128:r=24:d=1","-f","lavfi","-i","sine=frequency=440:sample_rate=48000:duration=1","-c:v","libx264","-c:a","aac","-shortest",str(source)])
            for path,hz in ((voice,880),(music,220)):m.run(["-v","error","-f","lavfi","-i",f"sine=frequency={hz}:sample_rate=48000:duration=0.5",str(path)])
            clip=m.make_clip(source,root/"clip/clip.mp4",1,True,"固定机位","duck")
            result=m.export([{**clip,"shot_id":"s","start":0}],[{"text":"检查音轨","audio_path":str(voice),"start":0.25,"end":0.75,"line_id":"line","speaker_id":"speaker"}],root/"export","Audio intervals",tracks=[{"path":str(music),"purpose":"music"}])
            def rms(path,start,end):
                with wave.open(str(path),"rb") as w:
                    w.setpos(int(start*w.getframerate()));samples=array.array("h",w.readframes(int((end-start)*w.getframerate())))
                return math.sqrt(sum(v*v for v in samples)/len(samples))
            ratio=rms(root/"export/ambience.wav",0.4,0.6)/rms(root/"export/ambience.wav",0.05,0.15)
            self.assertAlmostEqual(ratio,0.25,delta=0.03)
            self.assertGreater(rms(root/"export/music.wav",0.05,0.15),0)
            self.assertTrue(m.has_audio(Path(result["path"])))
            with wave.open(str(root/"export/mix.wav"),"rb") as mixed:
                self.assertEqual(mixed.getnchannels(),2)
                self.assertEqual(mixed.getnframes()/mixed.getframerate(),1)

    def test_native_audio_keep_mute_and_export_buses(self):
        with temporary_workspace() as folder:
            root=Path(folder);s=Settings();s.media.width=128;s.media.height=128;s.media.fps=24;m=Media(s.media)
            source=root/"native.mp4"
            m.run(["-v","error","-f","lavfi","-i","color=c=black:s=128x128:r=24:d=1","-f","lavfi","-i","sine=frequency=440:sample_rate=48000:duration=1","-c:v","libx264","-c:a","aac","-shortest",str(source)])
            muted=m.make_clip(source,root/"muted/clip.mp4",1,True,"固定机位","mute")
            kept=m.make_clip(source,root/"kept/clip.mp4",1,True,"固定机位","keep")
            self.assertNotIn("native_audio",muted);self.assertTrue(Path(kept["native_audio"]).is_file())
            result=m.export([{**kept,"shot_id":"s","start":0}],[],root/"export","Audio fixture")
            self.assertTrue(m.has_audio(Path(result["path"])))
            with wave.open(str(root/"export/ambience.wav"),"rb") as w:self.assertNotEqual(w.readframes(w.getnframes()),b"\0"*(w.getnframes()*w.getnchannels()*2))
            self.assertTrue((root/"export/music.wav").is_file());self.assertTrue((root/"export/mix.wav").is_file())

    def test_native_dialogue_requires_explicit_mixing_ack(self):
        with temporary_workspace() as folder:
            s=Settings();p=Production(Path(folder),s,simulated=True)
            plan=demo_plan();shot=next(s for s in plan.shots if s.dialogue_ids);shot.native_audio="duck";shot.workflow_kind="image_to_video"
            try:
                with self.assertRaisesRegex(AgentError,"重复对白"):
                    asyncio.run(p.render(plan))
            finally:p.close()


VIDEO_PASS={"decision":"pass","summary":"采样帧内未发现明确问题","issues":[]}
VIDEO_REPAIR={"decision":"repair","summary":"信封没有抬起","issues":[{"type":"action_incomplete","severity":"major","expected":"Raise the same letter slowly to chest height and hold it at the end.","evidence":"末帧仍在腰部位置","at_seconds":4.2}]}
VIDEO_REVIEW={"decision":"review","summary":"人物面部被遮挡","issues":[{"type":"identity_change","severity":"major","expected":"Preserve the opening character appearance.","evidence":"无法比较面部","at_seconds":1.5}]}

class VideoHarness(DynamicHarness):
    def __init__(self,root,verdicts):
        super().__init__(root)
        self.settings.quality.video_enabled=True;self.settings.quality.video_auto_repair=True;self.settings.quality.vision_model="fixture-vl"
        write_json(root/"config.json",self.settings.model_dump())
        self.verdicts=iter(verdicts);self.reviews=[];self.p.aliyun._call=self.call
        from unittest.mock import patch
        self.sampler=patch("manju_agent.sampling.extract",side_effect=self.samples);self.sampler.start()
    def close(self):
        self.sampler.stop();super().close()
    def samples(self,media,source,directory,policy,**kwargs):
        from manju_agent.sampling import choose
        coverage=choose(media.probe_video(source)["duration"],24,policy,action=kwargs.get("action",""))
        frames=self.frames(source,directory,len(coverage['points']))
        for index,(frame,point) in enumerate(zip(frames,coverage['points'])):frame.update(index=index,role="result",at=point['at'],relative_at=point['relative_at'])
        return frames,coverage
    def call(self,**kw):
        if kw["messages"][0]["content"][0]["text"].startswith("Rewrite"):return self.prompt(**kw)
        self.reviews.append(kw);value=next(self.verdicts)
        if isinstance(value,Exception):raise value
        return {"status_code":200,"output":{"choices":[{"message":{"content":json.dumps(value,ensure_ascii=False)}}]}}
    def frames(self,source,directory,count):
        directory.mkdir(parents=True,exist_ok=True);out=[]
        for i in range(count):
            path=directory/f"frame-{i}.png";path.write_bytes(png());out.append({"at":i*0.8,**artifact(path)})
        return out
    def report(self):return self.p.store.video_quality(self.plan.project_id,digest(self.plan.model_dump())[:20])[self.plan.shots[0].shot_id]

class VideoQualityTests(unittest.TestCase):
    def test_one_repair_preserves_candidates_and_resumes_without_new_calls(self):
        with temporary_workspace() as folder:
            h=VideoHarness(Path(folder),[VIDEO_REPAIR,VIDEO_PASS])
            try:
                h.run();r=h.report()
                self.assertEqual(r["status"],"passed");self.assertEqual(len(r["candidates"]),2)
                self.assertNotEqual(r["selected_job"],r["source_job"])
                original=h.p.store.get(r["source_job"]);candidate=h.p.store.get(r["selected_job"])
                self.assertTrue(Path(original["result"]["path"]).is_file())
                self.assertIn("Raise the same letter",candidate["payload"]["prompt"])
                self.assertTrue(candidate["payload"]["prompt"].endswith("non_diegetic_music: N/A"))
                h.run();self.assertEqual(len(h.reviews),2);self.assertEqual(len(h.calls),3)
            finally:h.close()

    def test_unknown_review_and_lifetime_budget_do_not_repeat_requests(self):
        for value in (UnknownSubmission("request result uncertain"),VIDEO_REPAIR):
            with self.subTest(value=value),temporary_workspace() as folder:
                h=VideoHarness(Path(folder),[value]);h.settings.quality.max_video_review_calls=1
                try:
                    with self.assertRaises(AgentError):h.run()
                    with self.assertRaises(AgentError):h.run()
                    self.assertEqual(len(h.reviews),1);self.assertEqual(len(h.calls),2)
                    self.assertEqual(h.report()["status"],"needs_review")
                    if value==VIDEO_REPAIR:self.assertIn("预算",h.report()["note"])
                finally:h.close()

    def test_manual_adoption_rejects_stale_policy_unlisted_and_corrupt_candidate(self):
        with temporary_workspace() as folder:
            h=VideoHarness(Path(folder),[VIDEO_REVIEW])
            try:
                with self.assertRaises(AgentError):h.run()
                r=h.report();app=Workbench(h.root);app.settings=h.settings;app.project.static_only=False
                body={"shot_id":h.plan.shots[0].shot_id,"run_id":r["run_id"],"job_id":r["source_job"]}
                with self.assertRaises(AgentError):app.command("approve-video",{**body,"job_id":"unlisted"})
                h.settings.quality.max_video_review_calls+=1
                self.assertIsNone(app.snapshot()["shots"][0]["video_quality"])
                with self.assertRaisesRegex(AgentError,"策略已改变"):app.command("approve-video",body)
                h.settings.quality.max_video_review_calls-=1
                with patch.object(Media,"probe_video",return_value={"duration":4.46}):app.command("approve-video",body)
                self.assertEqual(h.report()["status"],"accepted_manual")
                h.run();self.assertEqual(len(h.reviews),1)
                Path(h.p.store.get(r["source_job"])["result"]["path"]).write_bytes(b"tampered")
                with self.assertRaises(AgentError):app.command("approve-video",body)
            finally:h.close()

    def test_saved_response_recovery_at_review_limit_uses_no_network(self):
        with temporary_workspace() as folder:
            h=VideoHarness(Path(folder),[VIDEO_PASS]);h.settings.quality.max_video_review_calls=1
            try:
                h.run();job=next(h.p.store.get(r["job_id"]) for r in h.p.store.listing(h.plan.project_id) if r["kind"]=="video_review")
                h.p.store.update(job["job_id"],"unknown",result=None,error="interrupted after saving response")
                report=h.report();report["status"]="checking";h.p.store.put_video_quality(h.plan.project_id,digest(h.plan.model_dump())[:20],h.plan.shots[0].shot_id,report)
                h.run();self.assertEqual(len(h.reviews),1);self.assertEqual(h.report()["status"],"passed")
            finally:h.close()

    def test_uncertain_or_untranslated_repair_does_not_generate(self):
        bad=json.loads(json.dumps(VIDEO_REPAIR));bad["issues"][0]["expected"]="把信封抬到胸口"
        for value in (VIDEO_REVIEW,bad):
            with self.subTest(value=value),temporary_workspace() as folder:
                h=VideoHarness(Path(folder),[value])
                try:
                    with self.assertRaises(AgentError):h.run()
                    self.assertEqual(len(h.calls),2);self.assertEqual(len(h.reviews),1)
                    self.assertEqual(len(h.report()["candidates"]),1)
                finally:h.close()

    def test_sample_timestamps_and_conflicting_conclusions_rejected(self):
        with self.assertRaises(ValueError):VideoVerdict.model_validate({**VIDEO_REPAIR,"decision":"pass"})
        bad=json.loads(json.dumps(VIDEO_REPAIR));bad["issues"][0]["at_seconds"]=12
        with temporary_workspace() as folder:
            h=VideoHarness(Path(folder),[bad])
            try:
                with self.assertRaises(AgentError):h.run()
                self.assertEqual(len(h.calls),2);self.assertIn("实际时长",h.report()["note"])
            finally:h.close()

class CapabilityTests(unittest.TestCase):
    def test_explicit_dynamic_edit_leaves_global_static_preview(self):
        with temporary_workspace() as folder:
            h=DynamicHarness(Path(folder))
            try:
                h.run();app=Workbench(h.root);app.project.static_only=app.form["static_only"]=True
                app.command("edit",{"shot_id":h.plan.shots[0].shot_id,"video_mode":"first_frame"})
                self.assertFalse(app.project.static_only);self.assertFalse(app.snapshot()["form"]["static_only"])
            finally:h.close()

    def test_missing_new_routes_do_not_block_existing_static_production(self):
        with temporary_workspace() as folder:
            h=DynamicHarness(Path(folder))
            try:
                h.plan.shots[0].video_mode="ref2va";h.settings.comfyui.ref2va_workflow="missing-ref.json";h.settings.comfyui.reference_image_workflow="missing-edit.json"
                with contextlib.redirect_stdout(io.StringIO()):asyncio.run(h.p.render(h.plan,no_voice=True,static_only=True))
                self.assertEqual([c[0] for c in h.calls],["local-image.json"])
            finally:h.close()

    def test_missing_optional_models_are_registered_but_unavailable(self):
        from manju_agent.routes import status
        class Missing:
            def preflight(self,w):raise AgentError("missing external model")
        result=status(ROOT,Settings(),Missing())
        self.assertTrue(result["reference"]["registered"]);self.assertFalse(result["reference"]["available"])
        self.assertIn("missing external",result["reference"]["note"])

    def test_reference_purpose_and_target_id_cannot_claim_wrong_input(self):
        with temporary_workspace() as folder:
            root=Path(folder);store=Store(root/"data/state.db")
            try:
                imported(root,store)
                with self.assertRaisesRegex(AgentError,"用途"):resolve(root,store,[AssetRef(asset_id="hero",version=1,purpose="motion")])
                plan=demo_plan();plan.shots[0].image_references=[AssetRef(asset_id="hero",version=1,purpose="character",target_id="unknown-character")]
                with self.assertRaisesRegex(ValueError,"ID 不存在"):Plan.model_validate(plan.model_dump())
            finally:store.close()
