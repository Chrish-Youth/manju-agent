"""Desktop orchestration without GUI dependencies or a second production engine."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

from .models import Plan, Settings
from .util import AgentError, digest, read_json, safe_error, write_json

MAX_STORY_CHARACTERS = 50000
PROJECT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def read_script(path: Path) -> str:
    if not path.is_file() or path.stat().st_size > 10 * 1024**2:
        raise AgentError("请选择不超过 10MB 的剧本文件")
    if path.suffix.lower() == ".docx":
        try:
            with zipfile.ZipFile(path) as document:
                entry = document.getinfo("word/document.xml")
                if entry.file_size > 10 * 1024**2:
                    raise AgentError("Word 正文超过 10MB，请拆成较短的剧本")
                xml = document.read(entry)
            if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
                raise AgentError("Word 文件包含不支持的 XML 声明")
            root = ElementTree.fromstring(xml)
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            paragraphs = []
            for paragraph in root.iter(ns + "p"):
                pieces = []
                for node in paragraph.iter():
                    if node.tag == ns + "t":
                        pieces.append(node.text or "")
                    elif node.tag == ns + "tab":
                        pieces.append("\t")
                    elif node.tag in (ns + "br", ns + "cr"):
                        pieces.append("\n")
                paragraphs.append("".join(pieces))
            text = "\n".join(paragraphs)
        except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as exc:
            raise AgentError("无法读取此 Word 文件；请另存为 .docx 或 .txt") from exc
    elif path.suffix.lower() in (".txt", ".md"):
        data = path.read_bytes()
        try:
            text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = data.decode("gb18030")
            except UnicodeDecodeError as exc:
                raise AgentError("无法识别文本编码；请另存为 UTF-8 文本") from exc
    else:
        raise AgentError("支持 .txt、.md 和 .docx；旧版 .doc 请先另存为 .docx")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text or "\0" in text:
        raise AgentError("文件没有可用正文；图片型剧本请先转换为文字")
    if len(text) > MAX_STORY_CHARACTERS:
        raise AgentError("首版最多接受 5 万字，请分段导入")
    return text


def frame_dimensions(aspect: str, settings: Settings) -> tuple[int, int]:
    short = min(settings.media.width, settings.media.height)
    if aspect == "1:1":
        return short, short
    long = round(short * 16 / 9 / 2) * 2
    if long > 4096:
        short = 2304
        long = 4096
    return (short, long) if aspect == "9:16" else (long, short)


@dataclass
class DesktopProject:
    project_id: str
    name: str
    fingerprint: str
    story_file: str
    seconds: float
    aspect: str
    static_only: bool
    width: int
    height: int
    created_at: float
    updated_at: float
    plan_path: str = ""
    output_path: str = ""
    stage: str = "待制作"
    last_error: str = ""
    production_strategy: str = "manual"
    hd: bool = False

    def __post_init__(self):
        if not PROJECT_ID.fullmatch(self.project_id):
            raise AgentError("保存的项目编号不合法")


class DesktopWorkspace:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.directory = self.root / "data" / "gui"
        self.lock = threading.RLock()

    def save(self, project: DesktopProject):
        project.updated_at = time.time()
        write_json(self.directory / "projects" / (project.project_id + ".json"), asdict(project))

    def prepare(self, name, story, seconds, aspect, static_only, settings, previous=None):
        name, story = name.strip(), story.strip()
        if not name or len(name) > 80:
            raise AgentError("请填写 1–80 个字的项目名称")
        if not story or "\0" in story or len(story) > MAX_STORY_CHARACTERS:
            raise AgentError("请粘贴或导入剧本，正文不超过 5 万字")
        if not 0 < seconds <= settings.limits.max_project_seconds:
            raise AgentError(f"目标时长需大于 0，且不超过 {settings.limits.max_project_seconds:g} 秒")
        if aspect not in ("9:16", "16:9", "1:1"):
            raise AgentError("请选择竖屏、横屏或方形画幅")
        fingerprint = digest([name, story, seconds, aspect])
        width, height = frame_dimensions(aspect, settings)
        if previous and previous.fingerprint == fingerprint:
            previous.static_only, previous.width, previous.height = static_only, width, height
            self.save(previous)
            return previous
        now = time.time()
        date = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
        pid = "film-" + date + "-" + uuid.uuid4().hex[:6]
        path = self.directory / "inputs" / (pid + ".txt")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(story, encoding="utf-8")
        project = DesktopProject(pid, name, fingerprint, str(path), seconds, aspect, static_only, width, height, now, now)
        project.production_strategy=settings.autonomy.default_strategy
        self.save(project)
        return project

    def history(self):
        projects = []
        for path in (self.directory / "projects").glob("*.json"):
            try:
                project = DesktopProject(**read_json(path))
                source = Path(project.story_file).resolve()
                if source.is_relative_to(self.directory.resolve()) and source.is_file():
                    projects.append(project)
            except (OSError, ValueError, TypeError, AgentError):
                continue
        return sorted(projects, key=lambda p: p.updated_at, reverse=True)


def final_json(output: str):
    decoder = json.JSONDecoder()
    for match in reversed(list(re.finditer(r"(?m)^\s*\{", output))):
        try:
            result, end = decoder.raw_decode(output[match.end() - 1:])
            if isinstance(result, dict) and not output[match.end() - 1 + end:].strip():
                return result
        except ValueError:
            continue
    return None


def worker_python():
    executable = Path(sys.executable)
    console = executable.with_name("python.exe")
    return str(console if executable.name.lower() == "pythonw.exe" and console.is_file() else executable)


def run_cli(root, arguments, on_line):
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    if arguments and arguments[0] == "render":
        env["MANJU_DESKTOP_KEEP_CANCEL"] = "1"
    command = [worker_python(), "-u", "-m", "manju_agent", "--root", str(root), *arguments]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    source_root = Path(__file__).resolve().parent.parent
    with subprocess.Popen(command, cwd=source_root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", creationflags=flags) as process:
        lines = []
        for line in process.stdout:
            lines.append(line)
            on_line(line.rstrip())
        code = process.wait()
    output = "".join(lines)
    return code, final_json(output), output


def plan_summary(plan: Plan):
    lines = [plan.title, f"{len(plan.shots)} 个镜头 · {len(plan.dialogue)} 句台词 · 预计 {sum(s.estimated_duration_seconds for s in plan.shots):g} 秒", "", "人物"]
    for character in plan.characters:
        lines += [f"{character.name}：{character.appearance}"]
    dialogue = {line.line_id: line for line in plan.dialogue}
    names = {character.character_id: character.name for character in plan.characters}
    for index, shot in enumerate(plan.shots, 1):
        lines += ["", f"镜头 {index} / {shot.shot_id} · {shot.estimated_duration_seconds:g} 秒", f"构图：{shot.framing}", f"动作：{shot.action}", f"运镜：{shot.camera}"]
        for lid in shot.dialogue_ids:
            line = dialogue[lid]
            lines.append(f"{names[line.speaker_id]}：{line.text}")
    return "\n".join(lines)


class DesktopWorker:
    """Only this worker touches subprocesses; Tk receives queued events."""
    def __init__(self, workspace, project, action, emit, *, invoke=run_cli, retry_failed=False, retry_unknown=False):
        self.workspace, self.project, self.action, self.emit = workspace, project, action, emit
        self.live_project=project
        self.published_plan_path=project.plan_path if project else ""
        self.started_at=time.time()
        if project:self.project=DesktopProject(**asdict(project))
        self.invoke, self.retry_failed, self.retry_unknown = invoke, retry_failed, retry_unknown
        self.cancelled = threading.Event()
        self.pause_requested = False
        self.cancel_lock = threading.Lock()

    def cancel(self, *, pause=False):
        with self.cancel_lock:
            self.pause_requested=pause
            self.cancelled.set()
            if self.project:
                path = self.workspace.root / "projects" / self.project.project_id / "cancel.request"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("pause" if pause else "stop dispatching", encoding="utf-8")

    def phase(self, text):
        self.emit("phase", text)
        if self.project:
            self.project.stage = text
            self.publish()

    def publish(self):
        """Never overwrite a newer draft saved while this snapshot was running."""
        with self.workspace.lock:
            if not self.project:return False
            if self.live_project.plan_path!=self.published_plan_path:
                write_json(self.workspace.root/"projects"/self.project.project_id/"ui"/"previous-run.json",asdict(self.project))
                return False
            for key,value in asdict(self.project).items():setattr(self.live_project,key,value)
            self.published_plan_path=self.project.plan_path
            self.workspace.save(self.live_project)
            return True

    def command(self, args, *, check=False):
        lines = []
        def on_line(line):
            clean = safe_error(RuntimeError(line))
            lines.append(clean)
            if clean.startswith(("[", "错误：", "正在")):
                self.emit("log", clean)
        code, result, output = self.invoke(self.workspace.root, args, on_line)
        if self.project:
            directory = self.workspace.directory / "logs"
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / (self.project.project_id + ".txt")).open("a", encoding="utf-8") as log:
                log.write("\n".join(lines) + "\n")
        if check:
            return code, result
        if code:
            error = next((line for line in reversed(output.splitlines()) if line.startswith("错误：")), "制作进程未完成，请查看进度记录")
            raise AgentError(safe_error(RuntimeError(error)))
        if not isinstance(result, dict):
            raise AgentError("制作进程没有返回完整结果；请查看进度记录")
        return result

    def run(self):
        try:
            # Clear a previous run's stop marker before dispatch, never in the child
            # after a new stop request has already arrived from the window.
            with self.cancel_lock:
                if self.project and not self.cancelled.is_set():
                    (self.workspace.root / "projects" / self.project.project_id / "cancel.request").unlink(missing_ok=True)
            if self.action == "doctor":
                self.phase("正在检查环境")
                code, report = self.command(["doctor"], check=True)
                self.emit("checked", {"ok": code == 0, "report": report})
                return
            if self.action == "make":
                self.phase("正在检查制作环境")
                check = ["doctor", "--for-production", "--strategy", self.project.production_strategy]
                if self.project.plan_path:check.extend(["--plan",self.project.plan_path])
                if self.project.static_only:check.append("--static-only")
                code, report = self.command(check, check=True)
                self.emit("checked", {"ok": code == 0, "report": report})
                if code:
                    raise AgentError("制作环境尚未就绪，请按环境检查结果处理后再开始")
            if self.cancelled.is_set():
                if self.project:
                    self.project.stage = "已暂停" if self.pause_requested else "已停止"
                    self.publish()
                self.emit("paused" if self.pause_requested else "stopped", None)
                return
            project = self.project
            if self.action == "plan" or (self.action == "make" and not project.plan_path):
                self.phase("正在生成分镜")
                args = ["plan", "--story", project.story_file, "--project", project.project_id, "--seconds", str(project.seconds), "--aspect", project.aspect]
                args.extend(["--strategy",project.production_strategy])
                if self.retry_failed:
                    args.append("--retry-failed")
                if self.retry_unknown:
                    args.append("--retry-unknown")
                result = self.command(args)
                plan_path = Path(result.get("plan", ""))
                plan = Plan.model_validate(read_json(plan_path))
                if plan.project_id != project.project_id:
                    raise AgentError("返回的分镜不属于当前项目")
                project.plan_path = str(plan_path)
                project.production_strategy=plan.production_strategy
                project.last_error = ""
                self.publish()
                self.emit("plan", {"path": project.plan_path, "shots": len(plan.shots), "dialogue": len(plan.dialogue)})
            if self.cancelled.is_set():
                project.stage = "已暂停" if self.pause_requested else "已停止"
                self.publish()
                self.emit("paused" if self.pause_requested else "stopped", None)
                return
            if self.action == "plan":
                project.stage = "角色定妆待确认" if plan.character_lock_enabled else "分镜就绪"
                self.publish()
                self.emit("complete", {"plan_only": True, "character_confirmation": plan.character_lock_enabled})
                return
            if not project.plan_path:
                raise AgentError("请先生成分镜")
            plan = Plan.model_validate(read_json(Path(project.plan_path)))
            if plan.character_lock_enabled and project.production_strategy=="manual":
                from .character_lock import bind
                from .store import Store
                from contextlib import closing
                with closing(Store(self.workspace.root / "data/state.db")) as store:
                    _, errors = bind(self.workspace.root, store, plan, strict=False)
                if errors:
                    project.stage = "角色定妆待确认"
                    self.publish()
                    self.emit("complete", {"character_confirmation": True})
                    return
            if (self.workspace.root / "config.json").is_file():
                project.width, project.height = frame_dimensions(project.aspect, Settings.load(self.workspace.root))
                self.publish()
            self.phase("正在高清精修，直出版可播放" if self.action=="enhance" else "正在生成画面和配音")
            args = ["render", "--plan", project.plan_path, "--width", str(project.width), "--height", str(project.height)]
            args.extend(["--strategy",project.production_strategy])
            if self.action=="enhance":
                args.append("--hd-only")
            elif project.hd and not project.static_only and project.production_strategy!="manual" and self.action!="keyframes":
                args.append("--hd")
            if self.action == "keyframes":
                args.extend(["--keyframes-only","--no-voice","--static-only"])
            if project.static_only:
                args.append("--static-only")
            if self.retry_failed:
                args.append("--retry-failed")
            if self.retry_unknown:
                args.append("--retry-unknown")
            result = self.command(args)
            if result.get("plan"):
                project.plan_path=str(result["plan"])
            path = Path(result.get("path", ""))
            if not path.is_file():
                raise AgentError("制作返回的成片文件不存在")
            if result.get("result_state")=="needs_review":
                project.output_path, project.stage, project.last_error = "", "审片预览就绪 · 有镜头待处理" if result.get("review_preview") else "独立工作已保存 · 有镜头待处理", ""
            else:
                project.output_path, project.stage, project.last_error = ("", "整集关键帧待确认" if result.get("awaiting_keyframe_confirmation") else "整集关键帧就绪", "") if result.get("keyframes_only") else (str(path), "制作完成", "")
            published=self.publish()
            result["newer_draft_pending"]=not published
            self.emit("complete", result)
        except Exception as exc:
            error = safe_error(exc)
            if self.project:
                if self.project.production_strategy!="manual":
                    from contextlib import closing
                    from .store import Store
                    from .director import status
                    with closing(Store(self.workspace.root/"data/state.db")) as store:
                        report=status(store,self.project.project_id)
                    if report and report.get("updated",0)>=self.started_at and report.get("snapshot_path") and Path(report["snapshot_path"]).is_file():self.project.plan_path=report["snapshot_path"]
                    if report and report.get("updated",0)>=self.started_at and report.get("result_state")=="needs_confirmation":
                        self.project.last_error="";self.project.stage="角色定妆待确认";self.publish()
                        self.emit("complete",{"character_confirmation":True,"director":report})
                        return
                self.project.last_error = "" if self.cancelled.is_set() else error
                self.project.stage = ("已暂停" if self.pause_requested else "已停止") if self.cancelled.is_set() else "需要处理"
                self.publish()
            self.emit(("paused" if self.pause_requested else "stopped") if self.cancelled.is_set() else "failed", error)
        finally:
            self.emit("finished", None)
