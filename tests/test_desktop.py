from __future__ import annotations

import contextlib
import io
import json
import unittest
import zipfile
from pathlib import Path

from manju_agent.cli import main
from manju_agent.demo import demo_plan
from manju_agent.desktop import DesktopWorker, DesktopWorkspace, final_json, frame_dimensions, read_script, run_cli
from manju_agent.models import Plan, Settings
from manju_agent.util import AgentError, read_json, write_json
from test_pipeline import temporary_workspace


class ScriptImportTests(unittest.TestCase):
    def test_chinese_text_encodings_and_docx_paragraphs(self):
        text = "林岚推开门。\n不要开门！"
        with temporary_workspace() as folder:
            root = Path(folder)
            for encoding in ("utf-8-sig", "gb18030", "utf-16"):
                file = root / (encoding + ".txt")
                file.write_bytes(text.encode(encoding))
                self.assertEqual(read_script(file), text)
            path = root / "剧本.docx"
            xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>林岚推开门。</w:t></w:r></w:p><w:p><w:r><w:t>不要开门！</w:t></w:r></w:p></w:body></w:document>'
            with zipfile.ZipFile(path, "w") as document:
                document.writestr("word/document.xml", xml.encode("utf-8"))
            self.assertEqual(read_script(path), text)

    def test_empty_and_oversize_documents_are_rejected(self):
        with temporary_workspace() as folder:
            path = Path(folder) / "story.txt"
            path.write_text("   ", encoding="utf-8")
            with self.assertRaises(AgentError):
                read_script(path)
            path.write_text("文" * 50001, encoding="utf-8")
            with self.assertRaises(AgentError):
                read_script(path)


class DesktopFlowTests(unittest.TestCase):
    def project(self, workspace):
        return workspace.prepare("我的漫剧", "一封神秘来信。", 15, "9:16", True, Settings())

    def test_unchanged_input_reuses_project_but_story_changes_create_one(self):
        with temporary_workspace() as folder:
            workspace = DesktopWorkspace(Path(folder))
            project = self.project(workspace)
            same = workspace.prepare(project.name, "一封神秘来信。", 15, "9:16", False, Settings(), project)
            self.assertEqual(same.project_id, project.project_id)
            self.assertFalse(same.static_only)
            changed = workspace.prepare(project.name, "另一封信。", 15, "9:16", True, Settings(), same)
            self.assertNotEqual(changed.project_id, project.project_id)
            self.assertEqual(len(workspace.history()), 2)
            with self.assertRaises(AgentError):
                workspace.prepare("项目", "剧本", float("nan"), "9:16", True, Settings())

    def fake_cli(self, root, calls):
        def invoke(workspace, args, on_line):
            calls.append(args)
            if args[0] == "doctor":
                return 0, {"ready": True}, "{}"
            if args[0] == "plan":
                plan = demo_plan()
                plan.project_id = args[args.index("--project") + 1]
                path = root / "projects" / plan.project_id / "drafts" / "plan.json"
                write_json(path, plan.model_dump())
                on_line("正在生成剧本和分镜……")
                return 0, {"plan": str(path)}, "{}"
            path = root / "video.mp4"
            path.write_bytes(b"test-only")
            on_line("[完成] export film")
            return 0, {"path": str(path), "duration": 6}, "{}"
        return invoke

    def test_one_click_runs_preflight_plan_and_render_and_saves_delivery(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            workspace = DesktopWorkspace(root)
            project = self.project(workspace)
            events, calls = [], []
            worker = DesktopWorker(workspace, project, "make", lambda k,v: events.append((k,v)), invoke=self.fake_cli(root,calls))
            worker.run()
            self.assertEqual([c[0] for c in calls], ["doctor", "plan", "render"])
            self.assertIn("--static-only", calls[2])
            self.assertIn("--width", calls[2])
            self.assertNotIn("--retry-unknown", calls[2])
            self.assertEqual(events[-1][0], "finished")
            self.assertEqual(workspace.history()[0].stage, "制作完成")
            self.assertTrue(Path(project.plan_path).is_file())

    def test_stop_after_plan_does_not_start_render(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            workspace = DesktopWorkspace(root)
            project = self.project(workspace)
            calls = []
            def emit(kind, value):
                if kind == "plan":
                    worker.cancel()
            worker = DesktopWorker(workspace, project, "make", emit, invoke=self.fake_cli(root,calls))
            worker.run()
            self.assertEqual([c[0] for c in calls], ["doctor", "plan"])
            self.assertEqual(project.stage, "已停止")
            self.assertTrue((root / "projects" / project.project_id / "cancel.request").is_file())

    def test_failed_preflight_does_not_call_paid_models(self):
        with temporary_workspace() as folder:
            workspace = DesktopWorkspace(Path(folder))
            calls, events = [], []
            def invoke(root, args, on_line):
                calls.append(args)
                return 2, {"comfyui": {"reachable": False}}, "{}"
            worker = DesktopWorker(workspace, self.project(workspace), "make", lambda k,v: events.append(k), invoke=invoke)
            worker.run()
            self.assertEqual([c[0] for c in calls], ["doctor"])
            self.assertIn("failed", events)

    def test_pause_after_plan_has_pause_marker_and_reuses_plan_on_resume(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            workspace = DesktopWorkspace(root)
            project = self.project(workspace)
            calls, events = [], []
            def emit(kind, value):
                events.append(kind)
                if kind == "plan": worker.cancel(pause=True)
            worker = DesktopWorker(workspace, project, "make", emit, invoke=self.fake_cli(root, calls))
            worker.run()
            self.assertEqual(project.stage, "已暂停")
            self.assertIn("paused", events)
            marker = root / "projects" / project.project_id / "cancel.request"
            self.assertEqual(marker.read_text(encoding="utf-8"), "pause")
            resumed = DesktopWorker(workspace, project, "make", lambda k,v: None, invoke=self.fake_cli(root, calls))
            resumed.run()
            self.assertEqual([c[0] for c in calls], ["doctor", "plan", "doctor", "render"])
            self.assertFalse(marker.exists())
            self.assertEqual(project.stage, "制作完成")

    def test_pause_during_generation_preserves_result_and_clears_error(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            workspace = DesktopWorkspace(root)
            project = self.project(workspace)
            calls, events = [], []
            original = self.fake_cli(root, calls)
            def invoke(workspace, args, on_line):
                if args[0] != "render":return original(workspace, args, on_line)
                worker.cancel(pause=True)
                (root / "saved-candidate.png").write_bytes(b"retained candidate")
                raise AgentError("停止后续派发")
            worker = DesktopWorker(workspace, project, "make", lambda k,v: events.append(k), invoke=invoke)
            worker.run()
            self.assertEqual(project.stage, "已暂停")
            self.assertEqual(project.last_error, "")
            self.assertIn("paused", events)
            self.assertNotIn("failed", events)
            self.assertTrue((root / "saved-candidate.png").is_file())

    def test_unknown_result_does_not_automatically_retry(self):
        with temporary_workspace() as folder:
            workspace = DesktopWorkspace(Path(folder))
            project = self.project(workspace)
            calls = []
            def invoke(root, args, on_line):
                calls.append(args)
                return 1, None, "错误：请求结果未知"
            worker = DesktopWorker(workspace, project, "plan", lambda k,v: None, invoke=invoke)
            worker.run()
            self.assertEqual(len(calls), 1)
            self.assertIn("未知", project.last_error)

    def test_all_gui_aspects_have_valid_render_dimensions(self):
        settings = Settings()
        for aspect in ("9:16", "16:9", "1:1"):
            plan = demo_plan()
            plan.aspect_ratio = aspect
            copy = settings.model_copy(deep=True)
            copy.media.width, copy.media.height = frame_dimensions(aspect, settings)
            copy.validate_plan(plan, check_dimensions=True)

    def test_cli_dimension_override_validates_before_any_generation(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            write_json(root / "config.json", Settings().model_dump())
            output = io.StringIO()
            with contextlib.redirect_stderr(output):
                code = main(["--root",str(root),"render","--plan","missing.json","--width","721","--height","1280"])
            self.assertEqual(code, 1)
            self.assertIn("multiple", output.getvalue())

    def test_subprocess_runs_offline_demo_with_custom_workspace(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            write_json(root / "config.json", Settings().model_dump())
            lines = []
            code, result, output = run_cli(root, ["demo"], lines.append)
            self.assertEqual(code, 0, output)
            self.assertEqual(result["duration"], 6)
            self.assertTrue(result["simulated"])
            self.assertTrue(Path(result["path"]).is_file())

    def test_cli_json_is_read_after_progress_without_picking_nested_objects(self):
        value = {"path":"C:\\用户\\测试.mp4", "files":[{"path":"nested"}]}
        output = '[完成] export film\n' + json.dumps(value, ensure_ascii=False, indent=2) + '\n'
        self.assertEqual(final_json(output), value)
        self.assertIsNone(final_json("错误：请求失败"))


if __name__ == "__main__":
    unittest.main()
