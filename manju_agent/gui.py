"""Windows director workbench, rendered by the local WebView2 runtime."""
from __future__ import annotations
import argparse
import os
import threading
from pathlib import Path
from .util import AgentError, WorkspaceLock, safe_error
from .workbench import LocalServer, Workbench


class DesktopBridge:
    def __init__(self, app):
        self.app = app

    def open(self, target):
        if target in ("config", "keys"):
            file = self.app.root / ("config.json" if target == "config" else ".env")
            if not file.is_file():
                raise AgentError("配置文件不存在，请先运行初始化")
            import subprocess
            subprocess.Popen(["notepad.exe", str(file)])
        elif target == "review-preview":
            with self.app.lock:
                state=self.app.snapshot()
                if not state.get("review_preview",{}):raise AgentError("当前审片预览不存在或已过期，请继续制作重新汇总")
                file=self.app._owned(state["director"]["review_preview"]["path"])
                os.startfile(str(file))
        elif target in ("output", "folder"):
            with self.app.lock:
                current=self.app.snapshot().get("output")
                if not current:
                    raise AgentError("当前版本尚未完成交付校验")
                file = self.app._owned(self.app.media[current.removeprefix("/media/")])
                if not file.is_file():
                    raise AgentError("成片已移动或删除")
                os.startfile(str(file if target == "output" else file.parent))
        else:
            raise AgentError("不支持此打开操作")


def launch(root, *, workbench_factory=Workbench, title="漫剧 · 导演工作台", startup_path=None):
    from .desktop_runtime import bootstrap, source_manifest
    from .util import write_json
    import sys,time
    from datetime import datetime
    root=Path(root).resolve()
    startup_path=Path(startup_path) if startup_path else root/"data/gui/startup"/(datetime.now().strftime("%Y%m%d-%H%M%S-%f")+".json")
    evidence={"started":time.time(),"interpreter":sys.executable,"prefix":sys.prefix,"entry":str(Path(sys.argv[0]).resolve()),"root":str(root),"renderer":"edgechromium","status":"starting","source_sha256":source_manifest()}
    write_json(startup_path,evidence)
    try:
        evidence["runtime"]=bootstrap()
        return _launch_window(root, workbench_factory, title, startup_path, evidence)
    except Exception as exc:
        evidence.update(status="failed",error=safe_error(exc));write_json(startup_path,evidence);raise


def _launch_window(root, workbench_factory, title, startup_path, evidence):
    from .util import write_json
    import time
    import webview
    with WorkspaceLock(Path(root) / "data/gui.lock"):
        app = workbench_factory(root)
        server = LocalServer(app)
        server.bridge = DesktopBridge(app)
        server.start()
        try:
            evidence.update(url=server.url,title=title,status="server_ready");write_json(startup_path,evidence)
            window = webview.create_window(title, server.url, width=1440, height=940, min_size=(1024, 720), background_color="#14171c", text_select=True)
            def loaded():
                evidence.update(status="loaded",loaded_at=time.time());write_json(startup_path,evidence)
            window.events.loaded += loaded
            closing = threading.Event()
            def on_close():
                if not app.busy:
                    app.save_draft()
                    return True
                if closing.is_set():
                    return False
                if not window.create_confirmation_dialog("制作仍在进行", "停止后续任务并关闭窗口？正在执行的生成会保存结果后退出。"):
                    return False
                closing.set()
                app.command("stop", {})
                window.hide()
                def finish():
                    if app.thread:
                        app.thread.join()
                    window.destroy()
                threading.Thread(target=finish, daemon=True).start()
                return False
            window.events.closing += on_close
            webview.start(gui="edgechromium")
        finally:
            server.shutdown()
            server.server_close()
            evidence.update(closed_at=time.time());write_json(startup_path,evidence)
    return 0


def main():
    parser = argparse.ArgumentParser(description="漫剧导演工作台")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()
    try:
        return launch(args.root.resolve())
    except Exception as exc:
        print("窗口无法启动：" + safe_error(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
