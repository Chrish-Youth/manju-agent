"""Stage unchanged installed GUI libraries on a local drive before CLR import.

Some Windows desktop/workspace folders are classified as remote by .NET.
Keep its default loading policy; use a verified app-local vendor cache instead.
"""
from __future__ import annotations
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
from .util import AgentError, digest, file_hash


PACKAGES = ("pythonnet", "webview")


def installed_packages():
    sources = {}
    for name in PACKAGES:
        spec = importlib.util.find_spec(name)
        if not spec or not spec.origin:
            raise AgentError("缺少窗口依赖：" + name)
        sources[name] = Path(spec.origin).parent
    return sources


def source_manifest():
    """Bind startup evidence to the application that actually opened the window."""
    root = Path(__file__).resolve().parents[1]
    files = [p for p in (root / "manju_agent").rglob("*")
             if p.is_file() and p.suffix in {".py", ".js", ".cjs", ".html", ".css"}]
    files += [root / name for name in ("启动漫剧.cmd", "launch_gui.pyw", "prepare_desktop_runtime.py",
                                       "tools/native_director_acceptance.py")]
    return {p.relative_to(root).as_posix(): file_hash(p) for p in sorted(files) if p.is_file()}


def _linked(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def describe_packages(sources):
    entries=[]
    for name,package in sources.items():
        if name not in PACKAGES:raise AgentError("未登记的窗口运行库")
        if _linked(Path(package)):raise AgentError("窗口库源目录不允许符号链接")
        package=Path(package).resolve()
        if not package.is_dir():raise AgentError("窗口库源目录不存在："+name)
        for source in sorted(package.rglob("*")):
            if _linked(source) or not source.resolve().is_relative_to(package):raise AgentError("窗口库源文件不允许符号链接")
            if not source.is_file() or "__pycache__" in source.parts or source.suffix in {".pyc",".pyo"}:continue
            relative=Path(name)/source.relative_to(package)
            entries.append((source,relative,file_hash(source)))
    if not entries:raise AgentError("窗口运行库为空")
    identity=digest([(r.as_posix(),sha) for _,r,sha in entries])
    return entries,identity


def stage_packages(sources, cache_base):
    if _linked(Path(cache_base)):raise AgentError("窗口缓存目录不允许符号链接")
    cache_base=Path(cache_base).resolve()
    entries,identity=describe_packages(sources)
    target=cache_base/identity
    if not target.resolve().is_relative_to(cache_base):raise AgentError("窗口缓存路径越界")
    for _,relative,_ in entries:
        destination=target/relative
        if any(_linked(p) for p in (destination,*destination.parents) if p.is_relative_to(cache_base)):
            raise AgentError("窗口缓存文件不允许符号链接")
    needs_copy=any(not (target/r).is_file() or file_hash(target/r)!=sha for _,r,sha in entries)
    if needs_copy and os.name=="nt":
        # Store-hosted Python can have a virtualized/read-only AppData view.
        # The Windows file copier stages only these two installed packages.
        for name,package in sources.items():
            result=subprocess.run([str(Path(os.environ["SystemRoot"])/"System32/robocopy.exe"),str(Path(package).resolve()),str(target/name),"/E","/COPY:D","/DCOPY:D","/R:0","/W:0","/XJ","/XD","__pycache__","/XF","*.pyc","*.pyo","/NFL","/NDL","/NJH","/NJS"],capture_output=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            if result.returncode>=8:raise AgentError("本机窗口运行库复制失败，robocopy退出码 "+str(result.returncode)+"；请通过启动漫剧.cmd准备正式环境运行库")
    manifest=[]
    for source,relative,sha in entries:
        destination=target/relative
        if not destination.resolve().is_relative_to(target.resolve()):raise AgentError("窗口缓存文件路径越界")
        if not destination.is_file() or file_hash(destination)!=sha:
            if os.name=="nt":raise AgentError("窗口运行库副本与正式环境不一致")
            destination.parent.mkdir(parents=True,exist_ok=True)
            temporary=destination.with_name(destination.name+".copying")
            if temporary.is_symlink():raise AgentError("窗口缓存临时文件不允许符号链接")
            shutil.copyfile(source,temporary)
            if file_hash(temporary)!=sha:raise AgentError("窗口库在复制期间发生变化")
            os.replace(temporary,destination)
        if file_hash(destination)!=sha:raise AgentError("窗口库缓存哈希不一致")
        manifest.append({"file":relative.as_posix(),"source":str(source),"sha256":sha})
    result={"policy":"desktop-local-vendor-v1","interpreter":sys.executable,"prefix":sys.prefix,"cache":str(target),"identity":identity,"files":manifest}
    return result


def bootstrap():
    if os.name!="nt":return {"policy":"platform_default","interpreter":sys.executable}
    if "webview" in sys.modules or "pythonnet" in sys.modules:
        raise AgentError("窗口运行库须在导入 pywebview/pythonnet 前初始化")
    sources=installed_packages()
    # The native launcher stages first, outside Store-hosted Python's virtual
    # AppData view. A direct CLI launch can stage when its host allows writing.
    try:
        result=stage_packages(sources,Path(sys.base_prefix)/"manju-desktop-runtime")
    except PermissionError as exc:
        raise AgentError("本机窗口缓存目录不可写；请先运行启动漫剧.cmd准备正式环境运行库") from exc
    sys.path.insert(0,result["cache"])
    importlib.invalidate_caches()
    return result
