"""Prepare a fixed native-copy script for the formal launcher; no GUI or AI."""
from pathlib import Path
import sys
from manju_agent.desktop_runtime import describe_packages, installed_packages
from manju_agent.util import write_json

def quoted(path):
    value=str(path)
    if any(c in value for c in '\r\n\x00"'):raise ValueError("Invalid runtime path")
    return '"'+value.replace('%','%%')+'"'

def prepare(root):
    sources=installed_packages()
    entries,identity=describe_packages(sources)
    target=Path(sys.base_prefix)/"manju-desktop-runtime"/identity
    lines=['@echo off','setlocal DisableDelayedExpansion']
    for name,source in sources.items():
        lines.append('robocopy '+quoted(source)+' '+quoted(target/name)+' /E /COPY:D /DCOPY:D /R:0 /W:0 /XJ /XD __pycache__ /XF *.pyc *.pyo /NFL /NDL /NJH /NJS >nul')
        lines.append('if errorlevel 8 exit /b 1')
    lines.append('exit /b 0')
    script=Path(root)/"data/gui/stage-desktop-runtime.cmd"
    script.parent.mkdir(parents=True,exist_ok=True)
    script.write_text('\r\n'.join(lines)+'\r\n',encoding="mbcs")
    write_json(Path(root)/"data/gui/desktop-runtime-request.json",{"interpreter":sys.executable,"prefix":sys.prefix,"cache":str(target),"identity":identity,"sources":{k:str(v) for k,v in sources.items()},"files":[{"file":r.as_posix(),"sha256":sha} for _,r,sha in entries]})


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parent)
