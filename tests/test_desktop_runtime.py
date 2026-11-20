"""Formal-runtime regressions. No real window, model or GPU is dispatched here."""
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from manju_agent import desktop_runtime as runtime
from manju_agent.util import AgentError, file_hash, read_json
from test_pipeline import temporary_workspace
from prepare_desktop_runtime import prepare, quoted


class RuntimeTests(unittest.TestCase):
    def packages(self, root):
        sources = {}
        for name in runtime.PACKAGES:
            folder = root / "installed" / name
            folder.mkdir(parents=True)
            (folder / "__init__.py").write_text("installed library", encoding="utf-8")
            sources[name] = folder
        dll = sources["pythonnet"] / "runtime" / "Python.Runtime.dll"
        dll.parent.mkdir()
        dll.write_bytes(b"installed test DLL bytes")
        return sources

    def test_cache_matches_installed_bytes_and_warm_start_does_not_copy(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            sources = self.packages(root)
            result = runtime.stage_packages(sources, root / "cache")
            for entry in result["files"]:
                self.assertEqual(file_hash(Path(result["cache"]) / entry["file"]), file_hash(Path(entry["source"])))
            with patch.object(runtime.subprocess, "run", side_effect=AssertionError("Warm start must not copy")):
                self.assertEqual(runtime.stage_packages(sources, root / "cache"), result)

    def test_changed_library_uses_new_cache_and_retains_previous(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            sources = self.packages(root)
            old = runtime.stage_packages(sources, root / "cache")
            (sources["webview"] / "__init__.py").write_text("upgraded installed bytes", encoding="utf-8")
            new = runtime.stage_packages(sources, root / "cache")
            self.assertNotEqual(old["cache"], new["cache"])
            self.assertEqual((Path(old["cache"]) / "webview/__init__.py").read_text(), "installed library")

    def test_tampered_cache_is_repaired_before_import(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            sources = self.packages(root)
            first = runtime.stage_packages(sources, root / "cache")
            destination = Path(first["cache"]) / "pythonnet/runtime/Python.Runtime.dll"
            destination.write_bytes(b"different bytes")
            self.assertEqual(runtime.stage_packages(sources, root / "cache")["identity"], first["identity"])
            self.assertEqual(destination.read_bytes(), b"installed test DLL bytes")

    def test_unregistered_package_and_empty_sources_are_rejected(self):
        with temporary_workspace() as folder:
            sources = self.packages(Path(folder))
            with self.assertRaises(AgentError):
                runtime.stage_packages({"../other": sources["webview"]}, Path(folder) / "cache")
            with self.assertRaises(AgentError):
                runtime.describe_packages({})

    def test_symlink_source_or_cache_is_rejected_without_copy(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            sources = self.packages(root)
            with patch.object(runtime, "_linked", side_effect=lambda p: p.name == "webview"):
                with patch.object(runtime.subprocess, "run", side_effect=AssertionError("No copy allowed")):
                    with self.assertRaises(AgentError):
                        runtime.stage_packages(sources, root / "cache")
            with patch.object(runtime, "_linked", side_effect=lambda p: p.name == "cache"):
                with self.assertRaises(AgentError):
                    runtime.stage_packages(sources, root / "cache")

    def test_bootstrap_requires_vendor_import_order_and_uses_base_python(self):
        with patch.dict(sys.modules, {"webview": ModuleType("webview")}):
            with self.assertRaises(AgentError):
                runtime.bootstrap()
        fake = {"cache": str(Path(sys.base_prefix) / "unused-test-cache")}
        with patch.object(runtime, "installed_packages", return_value={"pythonnet": "installed"}), \
             patch.object(runtime, "stage_packages", return_value=fake) as stage:
            runtime.bootstrap()
            stage.assert_called_once_with({"pythonnet": "installed"}, Path(sys.base_prefix) / "manju-desktop-runtime")
        sys.path.remove(fake["cache"])

    def test_missing_gui_package_is_explicit(self):
        with patch.object(runtime.importlib.util, "find_spec", return_value=None):
            with self.assertRaisesRegex(AgentError, "pythonnet"):
                runtime.installed_packages()

    def test_formal_launcher_prepares_the_same_interpreter_before_pythonw(self):
        root = Path(__file__).resolve().parents[1]
        cmd = (root / "启动漫剧.cmd").read_text(encoding="utf-8")
        self.assertLess(cmd.index("..\\.venv\\Scripts\\pythonw.exe"), cmd.index(".venv\\Scripts\\pythonw.exe", cmd.index("if not exist")))
        self.assertNotIn(".venv-desktop", cmd)
        self.assertIn("APP_PYTHONW:pythonw.exe=python.exe", cmd)
        self.assertLess(cmd.index("prepare_desktop_runtime.py"), cmd.index("stage-desktop-runtime.cmd"))
        self.assertLess(cmd.index("stage-desktop-runtime.cmd"), cmd.index('start "" /b'))

    def test_native_preparer_stages_only_installed_libraries_with_hash_manifest(self):
        with temporary_workspace() as folder:
            root = Path(folder)
            sources = self.packages(root)
            with patch("prepare_desktop_runtime.installed_packages", return_value=sources):
                prepare(root)
            script = (root / "data/gui/stage-desktop-runtime.cmd").read_text(encoding="mbcs")
            self.assertEqual(script.count("robocopy "), 2)
            self.assertIn("DisableDelayedExpansion", script)
            self.assertNotIn("Unblock", script)
            evidence = read_json(root / "data/gui/desktop-runtime-request.json")
            self.assertEqual(evidence["interpreter"], sys.executable)
            self.assertTrue(evidence["files"])
            self.assertEqual(quoted("C:\\space & %name%!\\installed"), '"C:\\space & %%name%%!\\installed"')
            for invalid in ('bad"path', "bad\npath", "bad\x00path"):
                with self.assertRaises(ValueError): quoted(invalid)

    def test_startup_failure_has_formal_interpreter_and_current_code_hashes(self):
        from manju_agent.gui import launch
        with temporary_workspace() as folder:
            root = Path(folder)
            target = root / "startup.json"
            with patch.object(runtime, "bootstrap", side_effect=AgentError("isolated CLR failure")):
                with self.assertRaises(AgentError):
                    launch(root, startup_path=target)
            evidence = read_json(target)
            self.assertEqual(evidence["status"], "failed")
            self.assertEqual(evidence["interpreter"], sys.executable)
            self.assertEqual(evidence["source_sha256"]["manju_agent/gui.py"], file_hash(Path(__file__).resolve().parents[1] / "manju_agent/gui.py"))

    def test_failure_after_runtime_preparation_is_also_recorded(self):
        from manju_agent.gui import launch
        with temporary_workspace() as folder:
            root = Path(folder)
            with patch.object(runtime, "bootstrap", return_value={"policy": "test-only"}), \
                 patch.dict(sys.modules, {"webview": ModuleType("webview")}):
                def fail(_): raise AgentError("isolated Workbench failure")
                with self.assertRaises(AgentError):
                    launch(root, startup_path=root / "startup.json", workbench_factory=fail)
            self.assertEqual(read_json(root / "startup.json")["status"], "failed")


if __name__ == "__main__":
    unittest.main()
