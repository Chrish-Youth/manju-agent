from __future__ import annotations
import base64
import asyncio
import os
import threading
import unittest
from unittest.mock import patch
from pathlib import Path
import httpx
from manju_agent.demo import demo_plan
from manju_agent.desktop import DesktopWorker
from manju_agent.models import Settings
from manju_agent.engine import Production
from manju_agent.store import Store
from manju_agent.util import AgentError, digest, read_json, write_json
from manju_agent.workbench import LocalServer, Workbench
from test_pipeline import temporary_workspace


def populated(root):
    write_json(root / "config.json", Settings().model_dump())
    plan = demo_plan()
    path = root / "projects" / plan.project_id / "revisions/legacy/plan.json"
    write_json(path, plan.model_dump())
    output = root / "projects" / plan.project_id / "assets/final.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"0123456789")
    write_json(path.parent / "delivery.json", {"result":{"path":str(output)}})
    store = Store(root / "data/state.db")
    # Simulate a legacy revision digest while content still matches the normalized plan.
    store.revision(plan.project_id, "legacy", path)
    for shot in plan.shots:
        image = output.parent / (shot.shot_id + ".png")
        image.write_bytes(b"fixture")
        jid = store.ensure(plan.project_id,"legacy","image",shot.shot_id,{"prompt":shot.positive_prompt,"seed":shot.seed,"generation":shot.generation,"aspect_ratio":plan.aspect_ratio})
        store.update(jid,"succeeded",result={"path":str(image)})
    store.close()
    return plan, path


class WorkbenchTests(unittest.TestCase):
    def test_failed_planning_problem_is_visible_before_a_plan_exists(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root);app=Workbench(root)
            project=app.project;project.plan_path="";app.workspace.save(project)
            store=Store(root/"data/state.db")
            jid=store.ensure(project.project_id,"failed-draft","story","plan",{})
            store.put_problem({"code":"planning_semantic_blocked","message":"injected review details","evidence":{"source":"fixture"}},jid)
            store.close()
            snapshot=app.snapshot()
            self.assertEqual(snapshot["shots"],[])
            self.assertEqual(snapshot["problems"][0]["code"],"planning_semantic_blocked")

    def test_retry_control_sees_only_the_current_unpublished_planning_task(self):
        with temporary_workspace() as folder:
            root=Path(folder)
            write_json(root/"config.json", Settings().model_dump())
            app=Workbench(root)
            app.project=app.workspace.prepare("trial","short story",45,"16:9",False,app.settings)
            pid=app.project.project_id
            from contextlib import closing
            with closing(Store(root/"data/state.db")) as store:
                for rev in ("old","current"):
                    store.revision(pid,rev,root/"projects"/pid/rev/"plan.json")
                    jid=store.ensure(pid,rev,"story","plan",{"version":rev})
                    store.begin(jid)
                    store.update(jid,"failed",error=rev)
                store.ensure(pid,"current","image","other",{})
            snapshot=app.snapshot()
            self.assertEqual(snapshot["shots"],[])
            self.assertEqual(snapshot["jobs"],[{"kind":"plan","id":"plan","state":"failed",
                                                "attempts":1,"error":"current","previous":False}])
            self.assertEqual(snapshot["next_action"],"make")

    def test_timeline_duration_uses_current_completed_clip_only(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan,path=populated(root)
            clip=path.parent/"clip.mp4";clip.write_bytes(b"clip fixture")
            store=Store(root/"data/state.db")
            jid=store.ensure(plan.project_id,"legacy","clip",plan.shots[0].shot_id,{})
            store.update(jid,"succeeded",result={"path":str(clip),"duration":7.25})
            store.close()
            app=Workbench(root);first=app.snapshot()["shots"][0]
            self.assertTrue(first["clip"])
            self.assertEqual(first["clip_duration"],7.25)
            app.command("edit",{"shot_id":plan.shots[0].shot_id,"duration":4})
            stale=app.snapshot()["shots"][0]
            self.assertFalse(stale["clip"])
            self.assertIsNone(stale["clip_duration"])

    def test_inline_settings_preserve_workflows_and_do_not_return_saved_key(self):
        with temporary_workspace() as folder, patch.dict(os.environ, {}, clear=True):
            root=Path(folder);populated(root);app=Workbench(root)
            config=read_json(root/"config.json")
            config["comfyui"]["image_workflow"]="workflows/custom-image.json"
            write_json(root/"config.json",config)
            (root/".env").write_text("# local config\nOTHER_VALUE=keep\nDASHSCOPE_API_KEY=old-key-value\n",encoding="utf-8")
            with patch.object(app,"check_connection"):
                app.command("settings",{"llm_model":"fixture-writer","tts_model":"cosyvoice-v1","api_key":"sk-fixture-secret-123456","voices":{"lead":"longxiaochun"},"comfy_url":"http://127.0.0.1:8188"})
            saved=read_json(root/"config.json")
            self.assertEqual(saved["comfyui"]["image_workflow"],"workflows/custom-image.json")
            self.assertEqual(saved["media"],config["media"])
            self.assertEqual(os.environ["DASHSCOPE_API_KEY"],"sk-fixture-secret-123456")
            self.assertIn("OTHER_VALUE=keep",(root/".env").read_text())
            self.assertNotIn("old-key-value",(root/".env").read_text())
            self.assertNotIn("sk-fixture",str(app.snapshot()))
            self.assertTrue(app.snapshot()["settings"]["key_present"])
            with patch.object(app,"check_connection"):
                app.command("settings",{"llm_model":"fixture-writer-2","api_key":""})
            self.assertEqual(os.environ["DASHSCOPE_API_KEY"],"sk-fixture-secret-123456")

    def test_inline_settings_reject_invalid_values_without_writing(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root);app=Workbench(root)
            before=(root/"config.json").read_bytes()
            for values in ({"voices":{"lead":12}}, {"api_key":"secret\nINJECT=yes"}, {"comfy_url":"file:///tmp/workflow"}, {"base_url":"https://user:password@example.com"}, {"comfy_url":""}, {"media":{"width":128}}):
                with self.assertRaises(AgentError):app.command("settings",values)
                self.assertEqual((root/"config.json").read_bytes(),before)
            app.busy=True
            with self.assertRaises(AgentError):app.command("settings",{"llm_model":"different"})

    def test_existing_delivery_imports_without_disappearing_on_schema_defaults(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan,path=populated(root);app=Workbench(root);snapshot=app.snapshot()
            self.assertEqual(snapshot["project_id"],plan.project_id)
            self.assertEqual(snapshot["image_count"],len(plan.shots))
            self.assertTrue(snapshot["output"])
            self.assertNotIn("api_key",snapshot["settings"])
            self.assertEqual(app._owned(path),path.resolve())

    def test_edit_keeps_original_plan_and_only_invalidates_related_image(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan,path=populated(root);original=path.read_bytes();app=Workbench(root)
            first=plan.shots[0]
            app.command("edit",{"shot_id":first.shot_id,"framing":"特写（CU）","lighting":"低调光","mood":"紧张"})
            after=app.snapshot()
            self.assertEqual(path.read_bytes(),original)
            self.assertTrue(after["shots"][0]["stale"])
            self.assertFalse(after["shots"][1]["stale"])
            self.assertEqual(after["image_count"],len(plan.shots)-1)
            self.assertFalse(after["output"])
            self.assertIn("低调光",app._plan().shots[0].positive_prompt)
            app.command("edit",{"shot_id":first.shot_id,"lighting":"逆光"})
            self.assertEqual(app._plan().shots[0].positive_prompt.count("导演设定"),1)
            self.assertNotIn("低调光",app._plan().shots[0].positive_prompt)

    def test_invalid_edit_is_atomic_and_busy_edits_are_rejected(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan,path=populated(root);app=Workbench(root)
            with self.assertRaises(ValueError):app.command("edit",{"shot_id":plan.shots[0].shot_id,"duration":float("nan")})
            self.assertEqual(app.project.plan_path,str(path.resolve()))
            app.busy=True
            with self.assertRaises(AgentError):app.command("edit",{"shot_id":plan.shots[0].shot_id,"camera":"缓慢拉远"})

    def test_one_click_reuses_the_edited_plan_instead_of_planning_again(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan,path=populated(root);app=Workbench(root);calls=[]
            app.command("edit",{"shot_id":plan.shots[0].shot_id,"camera":"缓慢拉远"})
            saved=app.project.plan_path
            def invoke(workspace,args,on_line):
                calls.append(args)
                if args[0]=="doctor":return 0,{},"{}"
                return 0,{"path":str(root/"projects"/plan.project_id/"assets/final.mp4")},"{}"
            worker=DesktopWorker(app.workspace,app.project,"make",app._emit,invoke=invoke)
            worker.run()
            self.assertEqual([a[0] for a in calls],["doctor","render"])
            self.assertEqual(calls[1][calls[1].index("--plan")+1],saved)

    def test_async_worker_allows_status_and_stop_without_double_dispatch(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root);entered=threading.Event();release=threading.Event()
            class WaitingWorker:
                def __init__(self,workspace,project,action,emit,**kwargs):self.emit=emit
                def run(self):entered.set();release.wait(3);self.emit("finished",None)
                def cancel(self):release.set()
            app=Workbench(root,worker_factory=WaitingWorker)
            app.command("make",{})
            self.assertTrue(entered.wait(1));self.assertTrue(app.snapshot()["busy"])
            with self.assertRaises(AgentError):app.command("make",{})
            app.command("stop",{});app.thread.join(3)
            self.assertFalse(app.snapshot()["busy"])

    def test_pause_updates_worker_marker_persisted_stage_and_workbench(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root);app=Workbench(root)
            worker=DesktopWorker(app.workspace,app.project,"make",app._emit)
            app.worker=worker;app.busy=True
            app.command("pause",{})
            self.assertTrue(worker.pause_requested)
            self.assertEqual(app.phase,"正在暂停后续任务")
            marker=root/"projects"/app.project.project_id/"cancel.request"
            self.assertEqual(marker.read_text(encoding="utf-8"),"pause")
            worker.project.stage="已暂停";worker.publish()
            app._emit("paused","stopping dispatch")
            app._emit("finished",None)
            self.assertFalse(app.busy)
            self.assertEqual(app.snapshot()["phase"],"已暂停")
            self.assertEqual(app.project.stage,"已暂停")
            self.assertEqual(app.error,"")

    def test_pause_without_desktop_worker_uses_the_same_marker_and_message(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root);app=Workbench(root);app.busy=True
            app.command("pause",{})
            self.assertEqual(app.phase,"正在暂停后续任务")
            self.assertEqual((root/"projects"/app.project.project_id/"cancel.request").read_text(encoding="utf-8"),"pause")

    def test_upload_and_media_allow_only_work_area_assets(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root);app=Workbench(root)
            self.assertEqual(app.import_file({"name":"../测试.txt","content":base64.b64encode("故事正文".encode()).decode()}),"故事正文")
            self.assertFalse(list((app.workspace.directory/"imports").glob("*")))
            self.assertEqual(app._asset(root/"config.json"),"")
            self.assertEqual(app._asset(root/"projects"/"secret.json"),"")
            with self.assertRaises(AgentError):app._owned(root.parent/"outside.png")

    def test_doctor_does_not_replace_project_stage_with_checking(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root)
            def invoke(workspace,args,on_line):return 0,{"comfyui":{"reachable":True}},"{}"
            def factory(*args,**kwargs):return DesktopWorker(*args,invoke=invoke,**kwargs)
            app=Workbench(root,worker_factory=factory)
            stage=app.project.stage
            app.command("doctor",{});app.thread.join(3)
            self.assertFalse(app.busy)
            self.assertEqual(app.project.stage,stage)
            self.assertEqual(app.snapshot()["phase"],"环境检查通过")
            self.assertEqual(app.snapshot()["comfy"],"connected")

    def test_corrupt_saved_plan_keeps_script_and_recovery_ui_available(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan,path=populated(root);app=Workbench(root)
            path.write_text("broken JSON",encoding="utf-8")
            snapshot=app.snapshot()
            self.assertEqual(snapshot["shots"],[])
            self.assertTrue(snapshot["form"]["story"])
            self.assertIn("无法读取",snapshot["error"])

    def test_stop_during_child_startup_is_not_erased_by_render(self):
        with temporary_workspace() as folder:
            root=Path(folder);plan,path=populated(root)
            marker=root/"projects"/plan.project_id/"cancel.request"
            marker.write_text("stop",encoding="utf-8")
            production=Production(root,Settings(),simulated=True)
            try:
                with patch.dict(os.environ,{"MANJU_DESKTOP_KEEP_CANCEL":"1"}):
                    with self.assertRaisesRegex(AgentError,"停止"):
                        asyncio.run(production.render(plan,static_only=True))
                self.assertTrue(marker.is_file())
                self.assertEqual(production.store.current(plan.project_id)["revision"],"legacy")
            finally:production.close()

    def test_http_auth_origin_path_and_video_range(self):
        with temporary_workspace() as folder:
            root=Path(folder);populated(root);app=Workbench(root);server=LocalServer(app);server.start()
            try:
                with httpx.Client(base_url=server.url,trust_env=False,timeout=3) as client:
                    self.assertEqual(client.get("/api/state").status_code,403)
                    self.assertEqual(client.get("/").status_code,200)
                    headers={"X-Workbench-Token":server.token}
                    response=client.get("/api/state",headers=headers);self.assertEqual(response.status_code,200)
                    media=response.json()["output"]
                    self.assertTrue(media)
                    ranged=client.get(media,headers={"Range":"bytes=2-5"})
                    self.assertEqual(ranged.status_code,206);self.assertEqual(ranged.content,b"2345")
                    self.assertEqual(ranged.headers["content-range"],"bytes 2-5/10")
                    self.assertEqual(client.get(media,headers={"Range":"bytes=30-40"}).status_code,416)
                    self.assertEqual(client.get("/config.json").status_code,404)
                    self.assertEqual(client.post("/api/new",headers={**headers,"Origin":"https://outside.example"},json={}).status_code,403)
                    self.assertEqual(client.get("/",headers={"Host":"outside.example"}).status_code,403)
                    self.assertEqual(client.post("/api/draft",headers=headers,json={"story":"新的剧本"}).status_code,200)
            finally:server.shutdown();server.server_close()

if __name__=="__main__":unittest.main()
