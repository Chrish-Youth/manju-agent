from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

from .models import ComfySettings
from .util import AgentError, UnknownSubmission, file_hash, write_json, digest, read_json
from .workflows import Workflow


def record_job_id(record):
    # Comfy queue/history prompt: (number, prompt_id, prompt, extra_data, outputs).
    prompt = record.get("prompt") if isinstance(record, dict) else record
    if isinstance(prompt, (list, tuple)) and len(prompt) > 3 and isinstance(prompt[3], dict):
        return prompt[3].get("agent_job_id")
    return None


class ComfyClient:
    def __init__(self, settings: ComfySettings, store, transport=None):
        self.settings, self.store = settings, store
        self.http = httpx.Client(base_url=settings.base_url.rstrip("/"), timeout=30, transport=transport)
        self.transport = transport

    def close(self):
        self.http.close()

    def json(self, route):
        r = self.http.get(route)
        r.raise_for_status()
        return r.json()

    def preflight(self, workflow: Workflow):
        info = self.json("/object_info")
        missing=[]
        bound = {(binding["node_id"], binding["input_name"]) for bindings in workflow.manifest["bindings"].values() for binding in bindings}
        for node_id, node in workflow.graph.items():
            kind = node["class_type"]
            if kind not in info:
                missing.append(f"缺少节点类型 {kind}")
                continue
            inputs = info[kind].get("input", {})
            specs = inputs.get("required", {}) | inputs.get("optional", {})
            for name, value in node["inputs"].items():
                spec = specs.get(name)
                if kind in {"TextEncodeQwenImageEdit", "TextEncodeQwenImageEditPlus"} and name in {"image", "image1", "image2", "image3", "clip", "vae"} and not spec:
                    missing.append(f"实际节点不支持参考映射 {kind}.{name}")
                if name.startswith(("ref_images.","ref_videos.","ref_video_audios.","ref_audios.")) and not spec:
                    group,leaf=name.split(".",1)
                    dynamic=specs.get(group)
                    if dynamic and dynamic[0]=="COMFY_AUTOGROW_V3":
                        template=dynamic[1]["template"]
                        names=template.get("names",[template.get("prefix","")+str(i) for i in range(template.get("max",0))])
                        if leaf not in names:
                            missing.append(f"动态参考映射无效 {kind}.{name}")
                    else:
                        missing.append(f"节点不支持参考输入 {kind}.{name}")
                options = None
                if spec and isinstance(spec[0], list):
                    options = spec[0]
                elif spec and spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
                    # New ComfyUI node schemas expose choices in COMBO.options.
                    options = spec[1].get("options")
                if isinstance(options, list):
                    if (node_id, name) in bound:
                        workflow.enums[(node_id, name)] = options
                    elif not isinstance(value, list) and value not in options:
                        missing.append(f"缺少模型/枚举选项：{kind}.{name}={value}")
        if missing:
            raise AgentError("ComfyUI："+"；".join(dict.fromkeys(missing)),code="workflow_unavailable",category="input_constraint",actions=["fix_workflow_or_install_required_model"],evidence={"missing":list(dict.fromkeys(missing))})

    def reconcile(self, jid, *, audit=None, verify=False):
        """Read only remote state. Never adopt an earlier attempt of this job."""
        job = self.store.get(jid)
        known = job["prompt_id"]
        if job["state"]=="planned" or not job["attempts"]:
            # Before begin(), reconcile once more while transport errors are
            # still provably pre-dispatch. A prior attempt is never a new result.
            queue=self.json("/queue")
            running=queue.get("queue_running",[])+queue.get("queue_pending",[])
            if any(record_job_id(row)==jid for row in running):
                raise UnknownSubmission("服务端仍有同一任务在排队，请先核对。")
            history=self.json("/history")
            for record in history.values():
                if record_job_id(record)!=jid:
                    continue
                attempt=record["prompt"][3].get("agent_attempt")
                if not job["attempts"] or (type(attempt) is int and attempt>job["attempts"]):
                    raise UnknownSubmission("服务端已有未记入本机的提交，未再派发。")
            return None
        if audit and (audit.get("job_id")!=jid or audit.get("input_hash")!=job["input_hash"]
                      or audit.get("attempt",job["attempts"])!=job["attempts"]
                      or ("submitted_graph" in audit and digest(audit["submitted_graph"])!=audit.get("graph_sha256"))
                      or ("workflow_hash" in job["payload"] and audit.get("workflow_hash")!=job["payload"]["workflow_hash"])
                      or audit.get("service",self.settings.base_url)!=self.settings.base_url
                      or (audit.get("prompt_id") and known and audit["prompt_id"]!=known)):
            raise UnknownSubmission("提交记录与当前任务、服务或尝试不一致，未重发。")

        if known and not verify:
            return known

        def match(record, pid=None):
            prompt = record.get("prompt") if isinstance(record,dict) else record
            if record_job_id(record)!=jid:
                return None
            tag=prompt[3]
            if not isinstance(prompt[1],str) or not prompt[1] or (pid and pid!=prompt[1]):
                return None
            if known and prompt[1]!=known:
                return None
            attempt=tag.get("agent_attempt",job["attempts"] if known else 1)
            if type(attempt) is not int or attempt!=job["attempts"] or tag.get("agent_input_hash",job["input_hash"])!=job["input_hash"]:
                return None
            if audit:
                if audit.get("graph_sha256") and digest(prompt[2])!=audit["graph_sha256"]:
                    return None
                if audit.get("attempt") and (not audit.get("client_id")
                        or tag.get("agent_submission_id")!=audit["client_id"]
                        or tag.get("agent_input_hash")!=job["input_hash"] or tag.get("agent_attempt")!=attempt):
                    return None
                if audit.get("prompt_id") and prompt[1]!=audit["prompt_id"]:
                    return None
            return prompt[1]

        queue = self.json("/queue")
        matches={match(row) for row in queue.get("queue_running", []) + queue.get("queue_pending", [])}
        matches.discard(None)
        if not matches or verify or audit:
            history = self.json("/history/"+known if known else "/history")
            matches.update(match(record,pid) for pid,record in history.items())
            matches.discard(None)
        if len(matches)!=1:
            return None
        pid=matches.pop()
        with self.store.lock:
            latest=self.store.get(jid)
            if any(latest[k]!=job[k] for k in ("attempts","state","prompt_id","input_hash")):
                raise UnknownSubmission("对账期间任务已改变，请刷新。")
            self.store.update(jid,"queued",prompt_id=pid)
            if getattr(self,"on_submitted",None):
                self.on_submitted(jid,pid)
        return pid

    def upload(self, path: Path, jid: str):
        with path.open("rb") as f:
            r = self.http.post("/upload/image", files={"image": (f"{jid}{path.suffix}", f, "application/octet-stream")}, data={"type": "input", "overwrite": "false"})
        r.raise_for_status()
        data = r.json()
        if not data.get("name"):
            raise AgentError("ComfyUI 上传素材未返回文件名")
        return (data.get("subfolder", "").strip("/") + "/" + data["name"]).lstrip("/")

    def connect_ws(self, client_id):
        if self.transport is not None:
            return None
        try:
            import websocket
            url = urlsplit(self.settings.base_url)
            ws_url = urlunsplit(("wss" if url.scheme == "https" else "ws", url.netloc, url.path.rstrip("/") + "/ws", "clientId=" + client_id, ""))
            return websocket.create_connection(ws_url, timeout=0.3)
        except Exception:
            # WebSocket is for progress; history remains the authoritative result.
            return None

    def run(self, jid: str, workflow: Workflow, values: dict, output_dir: Path, first_frame: Path | None = None, *, last_frame: Path | None = None, references=(), videos=(), source_video: Path | None = None):
        from .contracts import actual_files, verify_files, verify_uploaded_graph
        if workflow.manifest.get("kind") == "reference_image":
            workflow.require_reference_count(len(references))
        for name, count in (("reference", len(references)), ("motion", len(videos))):
            if count: workflow.require_media_slots(name, count)
        for name, path in (("first_frame", first_frame), ("last_frame", last_frame), ("source_video", source_video)):
            if path: workflow.require_media_slots(name, 1, numbered=False)
        media = [(name, path) for name, path in (("first_frame",first_frame),("last_frame",last_frame),("source_video",source_video)) if path]
        media += [(f"reference_{i}", p) for i,p in enumerate(references,1)] + [(f"motion_{i}", p) for i,p in enumerate(videos,1)]
        job = self.store.get(jid)
        previous_audit = read_json(output_dir / "submission.json") if (output_dir / "submission.json").exists() else None
        pid = self.reconcile(jid,audit=previous_audit)
        files = previous_audit.get("resolved_files",[]) if pid and previous_audit else actual_files(media) if not pid else []
        from .diagnostics import fail
        payload=job["payload"]
        if payload.get("workflow_hash") and payload["workflow_hash"] != workflow.hash:
            fail("workflow_changed", "实际执行工作流与任务要求不符", category="execution_mapping", objects=[jid])
        for name in ("seed","duration","aspect_ratio","megapixels","multiplier","split_latent"):
            if name in payload and values.get(name) != payload[name]:
                fail("submitted_parameter_mismatch", "实际工作流参数与任务要求不符", category="execution_mapping", objects=[name,jid])
        if "prompt" in payload and "prompt" in values and values["prompt"] != payload.get("compiled_prompt",payload["prompt"]):
            fail("submitted_prompt_mismatch", "实际提交提示词与编译要求不符", category="execution_mapping", objects=[jid])
        expected={}
        refs=(payload.get("reference_input_map") or payload.get("refs") or payload.get("references") or []) if workflow.manifest.get("kind")=="reference_image" or payload.get("mode")=="ref2va" else []
        required_media=set()
        for index,item in enumerate(refs,1):
            label=item.get("label","")
            if label.startswith("<Video"):
                required_media.add("motion_"+label.split()[-1].rstrip(">"));continue
            number=item.get("number",index)
            expected[f"reference_{number}"]=item.get("sha256")
        for name,key in (("first_frame","first_frame_sha256"),("last_frame","last_frame_sha256"),("source_video","source_sha256")):
            if payload.get(key):expected[name]=payload[key]
        if not pid and (set(expected)|required_media)-{i["semantic"] for i in files}:
            fail("submitted_media_missing", "实际提交遗漏了任务要求的参考输入", category="execution_mapping", objects=[jid], evidence={"missing":sorted((set(expected)|required_media)-{i["semantic"] for i in files})})
        for item in files:
            if expected.get(item["semantic"]) and expected[item["semantic"]] != item["sha256"]:
                fail("submitted_reference_mismatch", "实际输入文件或顺序与固定参考不符", category="execution_mapping", objects=[jid,item["semantic"]], evidence={"expected_sha256":expected[item["semantic"]],"actual_sha256":item["sha256"]})
        if job["state"] in ("submitting", "unknown", "running", "queued", "validating") and not pid:
            raise UnknownSubmission("提交结果无法判定；请检查 ComfyUI 后使用 --retry-unknown 显式重试")
        client_id = uuid.uuid4().hex
        ws = self.connect_ws(client_id)
        output_dir.mkdir(parents=True, exist_ok=True)
        audit_path = output_dir / "submission.json"
        audit = previous_audit or {"version":"submission-v1", "job_id":jid, "input_hash":job["input_hash"], "requirements":job["payload"], "resolved_files":files, "workflow_hash":workflow.hash, "uploads":[], "input_evidence":"legacy_missing" if pid else "local_uploads_hashed"}
        try:
            if not pid:
                verify_files(files)
                audit["uploads"] = []
                for item in files:
                    semantic = item["semantic"]
                    suffix = {"first_frame":"", "last_frame":"_last", "source_video":"_source"}.get(semantic, "_"+semantic.replace("reference_","ref").replace("motion_","motion"))
                    filename = self.upload(Path(item["path"]), jid + suffix)
                    values = {**values, semantic:filename}
                    audit["uploads"].append({**item, "uploaded_name":filename})
                verify_files(files)
                graph = workflow.build(values)
                verify_uploaded_graph(workflow, graph, audit["uploads"])
                write_json(output_dir / "workflow.json", graph)
                audit.update(graph_sha256=digest(graph), values=values, submitted_graph=graph, client_id=client_id,
                             attempt=job["attempts"]+1,service=self.settings.base_url)
                write_json(audit_path, audit)
                self.store.begin(jid)
                try:
                    r = self.http.post("/prompt", json={"prompt": graph, "client_id": client_id, "extra_data": {"agent_job_id": jid,
                        "agent_attempt":audit["attempt"],"agent_input_hash":job["input_hash"],"agent_submission_id":client_id}, "partial_execution_targets": [workflow.target]})
                    if r.status_code >= 500:
                        raise UnknownSubmission("ComfyUI 服务错误，是否接受任务未知")
                    if r.status_code >= 400:
                        write_json(output_dir / "submission-error.json",r.json())
                        raise AgentError(f"ComfyUI 工作流校验失败，HTTP {r.status_code}；检查节点与模型配置")
                    body = r.json()
                    if not body.get("prompt_id"):
                        raise UnknownSubmission("ComfyUI 响应没有 prompt_id")
                    pid = body["prompt_id"]
                except httpx.TransportError as exc:
                    pid = self.reconcile(jid,audit=audit)
                    if not pid:
                        raise UnknownSubmission("ComfyUI 提交超时或断线；可能已入队") from exc
                self.store.update(jid, "queued", prompt_id=pid)
            audit["prompt_id"] = pid
            write_json(audit_path, audit)
            deadline = time.monotonic() + self.settings.job_timeout_seconds
            last_node = None
            reconnects = 0
            next_reconnect = time.monotonic() + 1
            while time.monotonic() < deadline:
                stop = getattr(self, "stop_check", None)
                if stop: stop()
                if ws is None and reconnects < 2 and time.monotonic() >= next_reconnect:
                    reconnects += 1
                    ws = self.connect_ws(client_id)
                    next_reconnect = time.monotonic() + reconnects * 2
                if ws:
                    try:
                        message = ws.recv()
                        if isinstance(message, str):
                            event = json.loads(message)
                            if not isinstance(event, dict) or not isinstance(event.get("data",{}),dict):
                                raise ValueError("invalid websocket progress protocol")
                            data = event.get("data", {})
                            if data.get("prompt_id") == pid and event.get("type") in ("executing", "progress"):
                                if data.get("node") != last_node or event["type"] == "progress":
                                    self.store.event(jid, {"type": event["type"], "node": data.get("node"), "value": data.get("value"), "max": data.get("max")})
                                    last_node = data.get("node")
                    except Exception as exc:
                        # Idle is normal during model loading/sampling. It must
                        # not disable future progress. History owns completion.
                        import websocket
                        if isinstance(exc, (TimeoutError, websocket.WebSocketTimeoutException)):
                            pass
                        else:
                            self.store.event(jid, {"type":"progress_channel_error", "kind":"protocol" if isinstance(exc,(ValueError,TypeError)) else "disconnect", "exception_type":type(exc).__name__, "reconnect_limit":2})
                            try: ws.close()
                            except Exception: pass
                            ws = None
                record = self.json(f"/history/{pid}").get(pid)
                if record:
                    status = record.get("status", {})
                    if status.get("status_str") == "error":
                        raise AgentError("ComfyUI 生成失败；请查看服务端日志，任务 prompt_id 已保存",code="external_execution_failed",category="external_service",objects=[jid],evidence={"prompt_id":pid})
                    if status.get("completed") is True:
                        self.store.update(jid, "validating", prompt_id=pid)
                        write_json(output_dir / "history.json", record)
                        received=record.get("prompt")
                        if isinstance(received,(list,tuple)) and len(received)>3:
                            if record_job_id(record) and record_job_id(record)!=jid:
                                fail("history_wrong_job","ComfyUI 返回的历史不属于当前任务",category="execution_mapping",objects=[jid,pid])
                            if isinstance(received[2],dict):
                                audit["history_graph_sha256"]=digest(received[2])
                                if audit.get("graph_sha256") and audit["graph_sha256"]!=audit["history_graph_sha256"]:
                                    write_json(audit_path,audit)
                                    fail("history_graph_mismatch","服务端实际执行图与保存的提交图不符",category="execution_mapping",objects=[jid,pid])
                        result = self.download(workflow, record, output_dir, pid)
                        audit.update(prompt_id=pid, outputs=result["files"])
                        write_json(audit_path, audit)
                        self.store.event(jid, {"type":"submission_evidence", "path":str(audit_path), "sha256":file_hash(audit_path), "prompt_id":pid})
                        return result
                self.store.update(jid, "running", prompt_id=pid)
                remaining = self.settings.poll_seconds
                while remaining > 0:
                    if stop: stop()
                    interval = min(.1, remaining)
                    time.sleep(interval)
                    remaining -= interval
            raise UnknownSubmission("等待 ComfyUI 超时；任务可能仍在运行，可用 resume 继续补查")
        finally:
            if ws:
                ws.close()

    def download(self, workflow, record, output_dir, pid):
        node_output = record.get("outputs", {}).get(workflow.target, {})
        image_extensions = {".png", ".jpg", ".jpeg", ".webp"}
        video_extensions = {".mp4", ".webm", ".mov", ".mkv"}
        extensions = image_extensions if workflow.manifest["output_kind"] == "image" else video_extensions
        entries = []
        for collection in ("images", "videos", "gifs"):
            entries.extend(node_output.get(collection, []))
        for entry in entries:
            suffix = Path(entry.get("filename", "")).suffix.lower()
            if suffix not in extensions:
                continue
            path = output_dir / ("output" + suffix)
            tmp = path.with_suffix(suffix + ".part")
            total = 0
            with self.http.stream("GET", "/view", params={k: entry.get(k, "output" if k == "type" else "") for k in ("filename", "subfolder", "type")}, timeout=120) as response:
                response.raise_for_status()
                with tmp.open("wb") as f:
                    for block in response.iter_bytes():
                        total += len(block)
                        if total > 2 * 1024**3:
                            raise AgentError("生成素材超过 2GB 限制")
                        f.write(block)
            if total == 0:
                raise AgentError("ComfyUI 返回空文件")
            tmp.replace(path)
            if workflow.manifest["output_kind"] == "image":
                from PIL import Image
                with Image.open(path) as image:
                    image.verify()
            write_json(output_dir / "result-metadata.json", {"prompt_id": pid, "output_node": workflow.target, "file": entry, "workflow_hash": workflow.hash})
            return {"path": str(path), "prompt_id": pid, "files": [{"path": str(path), "sha256": file_hash(path)}]}
        raise AgentError("指定输出节点没有预期格式的素材；检查历史结果和工作流登记")
