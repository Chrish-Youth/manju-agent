from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
import threading
import weakref
from pathlib import Path
from typing import Any


class AgentError(RuntimeError):
    def __init__(self, message, *, code="agent_error", category="undetermined", objects=(), actions=(), constraints=(), evidence=None, attribution="undetermined"):
        super().__init__(message)
        self.problem = {"code": code, "category": category, "message": str(message),
                        "objects": list(objects), "actions": list(actions), "immutable_constraints": list(constraints),
                        "evidence": evidence or {}, "attribution": attribution}


class UnknownSubmission(AgentError):
    """An external operation may have been accepted; do not blindly retry."""

    def __init__(self, message):
        super().__init__(message, code="submission_unknown", category="submission_unknown",
                         actions=["reconcile", "explicit_retry_after_reconciliation"])


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


_json_locks = weakref.WeakValueDictionary()
_json_locks_guard = threading.Lock()


def _json_lock(path):
    key = os.path.normcase(os.path.abspath(path))
    with _json_locks_guard:
        lock = _json_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _json_locks[key] = lock
        return lock


def read_json(path: Path) -> Any:
    with _json_lock(path):
        for attempt in range(7):
            try:
                return json.loads(path.read_text(encoding="utf-8-sig"))
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc,"winerror",None) not in {None,5,32,33} or attempt == 6:
                    raise
                time.sleep(.01 * 2**attempt)


def write_json(path: Path, value: Any) -> None:
    with _json_lock(path):
        _write_json(path, value)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Each concurrent writer owns its temporary file. Windows readers can hold
    # a brief non-delete-sharing handle; retry the replace without exposing a
    # partially written document or re-running the operation being recorded.
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(7):
            try:
                os.replace(tmp, path)
                break
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc,"winerror",None) not in {5,32,33} or attempt == 6:
                    raise
                time.sleep(.01 * 2**attempt)
    finally:
        tmp.unlink(missing_ok=True)


def safe_error(exc: Exception) -> str:
    # SDK/network exception strings can include headers, URLs or credentials.
    text = str(exc)
    text = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1[REDACTED]", text)
    text = re.sub(r"sk-[A-Za-z0-9_-]+", "[REDACTED]", text)
    text = re.sub(r"https?://[^\s]+", "[URL]", text)
    for name, value in os.environ.items():
        if any(word in name.upper() for word in ("API_KEY", "TOKEN", "SECRET")) and len(value) >= 8:
            text = text.replace(value, "[REDACTED]")
    return text[:1500]


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise AgentError(".env 包含不合法的变量名")
        if value[:1] in ("'", '"') and value[-1:] == value[:1]:
            value = value[1:-1]
        if value:
            os.environ.setdefault(name, value)


class WorkspaceLock:
    """One writer per workspace, released by the OS if a process dies."""

    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            self.handle.write(b"0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            raise AgentError("已有制作进程在运行；可用 status 查看进度") from exc
        return self

    def __exit__(self, *args):
        self.handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()
