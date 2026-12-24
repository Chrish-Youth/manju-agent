"""Loopback-only, authenticated access to the existing paid TTS job executor.

HTTP submission is fast; the single worker reports queued/running/unknown states.
No Comfy account, proxy, GPU model, or separate DashScope installation is used.
"""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import threading
import time

from .aliyun import AliyunClient
from .engine import Production
from .models import Settings
from .store import Store
from .tts import tts_payload, synthesize_job, reusable_voice
from .util import AgentError, UnknownSubmission, WorkspaceLock, digest, safe_error

DEFAULT_PORT = 8189
PROTOCOL = "manju-voice-v1"


def token_path(root):
    return root / "data/voice-bridge/token"


def load_token(root):
    path = token_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Start under bridge.lock so two launches cannot create different tokens.
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32), encoding="ascii")
    return path.read_text(encoding="ascii").strip()


class VoiceService:
    def __init__(self, root, *, production_factory=Production):
        self.root = Path(root).resolve()
        self.production_factory = production_factory
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="manju-voice")
        self.lock = threading.RLock()
        self.records = {}

    def configuration(self):
        s = Settings.load(self.root)
        error = None
        try:
            AliyunClient(s.aliyun).ready("tts")
        except AgentError as exc:
            error = safe_error(exc)
        return {"protocol": PROTOCOL, "root": str(self.root), "ready": error is None,
                "error": error, "model": s.aliyun.tts_model, "voices": s.aliyun.voices,
                "max_seconds": s.comfyui.max_video_seconds,
                "lead": s.media.dialogue_lead_seconds, "tail": s.media.dialogue_tail_seconds}

    def submit(self, request):
        if not isinstance(request, dict) or set(request) - {"text", "voice", "voice_id", "instructions", "generation", "retry_failed", "retry_unknown"}:
            raise AgentError("配音请求字段不合法")
        s = Settings.load(self.root)
        text = request.get("text", "")
        instructions = request.get("instructions", "")
        if not isinstance(text, str) or not text.strip() or len(text) > min(20000, s.aliyun.max_tts_characters_per_run):
            raise AgentError("台词为空或超过单次配音字符预算")
        if not isinstance(instructions, str) or len(instructions) > 2000:
            raise AgentError("配音说明不合法")
        key, override = request.get("voice", ""), request.get("voice_id", "")
        if not isinstance(key, str) or not isinstance(override, str) or len(override) > 200:
            raise AgentError("音色不合法")
        voice = override.strip() or s.aliyun.voices.get(key)
        if not voice:
            raise AgentError("找不到角色音色，请选择已配置的音色或填写音色 ID")
        generation = request.get("generation", 0)
        if type(generation) is not int or not 0 <= generation <= 1000000:
            raise AgentError("配音版本不合法")
        for field in ("retry_failed", "retry_unknown"):
            if type(request.get(field, False)) is not bool:
                raise AgentError("重试选项不合法")
        payload = tts_payload(s, text, voice, instructions, generation)
        ticket = digest(payload)[:32]
        with self.lock:
            existing = self.records.get(ticket)
            if existing and existing["state"] in ("queued", "waiting", "running"):
                return ticket
            if sum(r["state"] in ("queued", "waiting", "running") for r in self.records.values()) >= 16:
                raise AgentError("配音队列已满，请等待已有任务完成")
            self.records[ticket] = {"state": "queued", "ticket": ticket}
            self.executor.submit(self._run, ticket, payload, request)
        return ticket

    def _set(self, ticket, **fields):
        with self.lock:
            self.records[ticket].update(fields)

    def status(self, ticket):
        with self.lock:
            if ticket not in self.records:
                raise AgentError("找不到配音任务；服务重启后请再次提交相同台词以恢复")
            return {k: v for k, v in self.records[ticket].items() if k != "path"}

    def _run(self, ticket, payload, request):
        production = None
        worker_lock = None
        jid = None
        try:
            # The Agent also holds this lock; its running jobs cannot be duplicated
            # by a manual canvas execution or have their state reset by the bridge.
            deadline = time.monotonic() + 3600
            while worker_lock is None:
                try:
                    candidate = WorkspaceLock(self.root / "data/worker.lock")
                    candidate.__enter__()
                    worker_lock = candidate
                except AgentError:
                    if time.monotonic() >= deadline:
                        raise AgentError("制作进程仍在运行；请等待结束后再执行画布配音")
                    self._set(ticket, state="waiting", message="等待 Agent 完成当前制作，避免重复调用")
                    time.sleep(0.5)
            self._set(ticket, state="running", message="")
            settings = Settings.load(self.root)
            # Config may have changed while the request waited for the worker.
            current = tts_payload(settings, payload["text"], payload["voice"], payload["instructions"], payload["generation"])
            if current != payload:
                raise AgentError("等待期间配音配置已改变，请重新运行节点")
            production = self.production_factory(self.root, settings)
            production.retry_failed = request.get("retry_failed", False)
            production.retry_unknown = request.get("retry_unknown", False)
            rows = production.store.db.execute("SELECT job_id FROM jobs WHERE kind='tts' AND input_hash=? ORDER BY updated DESC", (digest(payload),)).fetchall()
            jid = None
            for row in rows:
                if production.store.reusable(row[0]):
                    jid = row[0]
                    break
            if jid is None and rows:
                # Reconcile the same unknown/failed request, never change identity
                # just because the caller is now ComfyUI instead of the Agent.
                jid = rows[0][0]
            if jid is None:
                cached = reusable_voice(production.store, payload)
                if cached:
                    jid = cached["job_id"]
            if jid is None:
                jid = production.store.ensure("canvas_voice", "canvas", "tts", ticket, payload)
            job = production.store.get(jid)
            if job["state"] not in ("succeeded", "submitting", "running", "queued", "validating", "unknown"):
                production.aliyun.ready("tts")
            reused = production.store.reusable(jid)
            async def execute():
                return await production.execute(jid, lambda directory: synthesize_job(production, jid, payload, directory), production.api_slots, external="tts")
            result = asyncio.run(execute())
            self._set(ticket, state="succeeded", job_id=jid, path=result["path"],
                      duration=result["duration"], reused=reused, sha256=result["files"][0]["sha256"])
        except Exception as exc:
            unknown = isinstance(exc, UnknownSubmission)
            if production is not None and jid is not None:
                unknown = unknown or production.store.get(jid)["state"] == "unknown"
            self._set(ticket, state="unknown" if unknown else "failed", error=safe_error(exc))
        finally:
            if production is not None:
                production.close()
            if worker_lock is not None:
                worker_lock.__exit__(None, None, None)

    def audio(self, ticket):
        with self.lock:
            record = dict(self.records.get(ticket, {}))
        if record.get("state") != "succeeded":
            raise AgentError("配音尚未完成")
        path = Path(record["path"]).resolve()
        if not path.is_relative_to(self.root / "projects") or not path.is_file():
            raise AgentError("配音文件丢失，请重新运行节点核对缓存")
        with _store(self.root) as store:
            if not store.reusable(record["job_id"]):
                raise AgentError("配音素材校验失败，请核对缓存")
        if path.stat().st_size > 64 * 1024**2:
            raise AgentError("画布配音音频超过 64MB，请拆分台词")
        return path.read_bytes()

    def close(self):
        self.executor.shutdown(wait=True)


from contextlib import contextmanager

@contextmanager
def _store(root):
    store = Store(root / "data/state.db")
    try:
        yield store
    finally:
        store.close()


def make_server(root, port=DEFAULT_PORT, *, service=None, token=None):
    service = service or VoiceService(root)
    token = token or load_token(root)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # Neither dialogue nor credentials belong in HTTP access logs.

        def reply(self, status, data, mime="application/json"):
            content = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def allowed(self, health=False):
            if self.headers.get("Origin") or self.headers.get("Host") not in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"):
                self.reply(403, {"error": "仅接受本机节点访问"})
                return False
            if not health and not hmac.compare_digest(self.headers.get("X-Manju-Token", ""), token):
                self.reply(401, {"error": "本地配音服务身份校验失败"})
                return False
            return True

        def do_GET(self):
            if not self.allowed(self.path == "/health"):
                return
            try:
                if self.path == "/health":
                    self.reply(200, {"protocol": PROTOCOL, "root": str(service.root)})
                elif self.path == "/config":
                    self.reply(200, service.configuration())
                elif re.fullmatch(r"/jobs/[a-f0-9]{32}", self.path):
                    self.reply(200, service.status(self.path.rsplit("/", 1)[-1]))
                elif re.fullmatch(r"/audio/[a-f0-9]{32}", self.path):
                    self.reply(200, service.audio(self.path.rsplit("/", 1)[-1]), "audio/wav")
                else:
                    self.reply(404, {"error": "没有这个接口"})
            except AgentError as exc:
                self.reply(400, {"error": safe_error(exc)})

        def do_POST(self):
            if not self.allowed():
                return
            if self.path != "/jobs":
                self.reply(404, {"error": "没有这个接口"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 128 * 1024:
                    raise AgentError("配音请求大小不合法")
                request = json.loads(self.rfile.read(size))
                self.reply(202, {"ticket": service.submit(request)})
            except (AgentError, ValueError, UnicodeError) as exc:
                self.reply(400, {"error": safe_error(exc)})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.service = service
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    root = args.root.resolve()
    with WorkspaceLock(root / "data/voice-bridge/bridge.lock"):
        server = make_server(root, args.port)
        try:
            print(f"Manju voice bridge ready: 127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
        finally:
            server.server_close()
            server.service.close()


if __name__ == "__main__":
    main()
