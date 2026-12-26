"""Read-only provider lookups bound to a project, job, input and submission attempt."""
import json
import re
from pathlib import Path

from .comfy import ComfyClient
from .util import AgentError, digest, file_hash, read_json

GPU = {"image","image_candidate","look_candidate","end_frame","video","video_candidate","upscale"}
UNCERTAIN = {"unknown","submitting","queued","running","validating"}
# These receipts bind both the source job and the evidence for this attempt.
BOUND_RECEIPTS = {"director_review","speech_audit"}


def _folder(root, job):
    project=root/"projects"/job["project_id"]
    if job["kind"]=="story":
        path=project/"drafts"/("draft-"+job["input_hash"][:20])
    else:
        path=project/"assets"/job["job_id"]/("attempt-"+str(job["attempts"]))
    if not path.resolve().is_relative_to(project.resolve()):
        raise AgentError("任务回执目录不属于当前项目。")
    return path


def _decisions(root, store, project):
    from .director_memory import PROPOSAL_FILES
    with store.lock:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='director_decisions'").fetchone():
            return
        rows=store.db.execute("SELECT decision_id,observation FROM director_decisions WHERE project=? AND proposal IS NULL",
                              (project,)).fetchall()
    parent=root/"projects"/project/"director"
    for did,observation in rows:
        if not re.fullmatch("[0-9a-f]{32}",did):
            continue
        for path in parent.glob("*/decisions/"+did):
            if not path.resolve().is_relative_to(parent.resolve()):
                continue
            for marker,files in PROPOSAL_FILES:
                request=path/marker
                if not request.is_file() or any((path/f).is_file() for f in files):
                    continue
                record=read_json(request)
                if record.get("state")=="not_submitted":
                    continue
                attempt=record.get("attempt",1)
                yield {"job_id":did,"attempt":attempt,"logical_id":json.loads(observation)["target_id"],
                       "stage":"director_decision","request":marker,
                       "scope":digest([project,did,observation,marker,file_hash(request),attempt])}


def _scope(job):
    return digest([job[k] for k in ("project_id","job_id","attempts","input_hash","state","prompt_id","updated")])


def outstanding(root, store, project):
    # A changed revision must not hide a paid request left behind by the last run.
    with store.lock:
        rows=store.db.execute("SELECT job_id FROM jobs WHERE project_id=? AND state IN "
                              "('unknown','submitting','queued','running','validating') ORDER BY updated",
                              (project,)).fetchall()
    for row in rows:
        job=store.get(row["job_id"])
        if job["state"] not in UNCERTAIN or job["kind"] in {"clip","export","review_preview","delivery_audit","end_frame_asset"}:
            continue
        scope=_scope(job)
        with store.lock:
            record=store.db.execute("SELECT detail FROM events WHERE job_id=? AND "
                                    "json_extract(detail,'$.type')='submission_lookup' ORDER BY event_id DESC LIMIT 1",
                                    (job["job_id"],)).fetchone()
        lookup=json.loads(record[0]) if record else {}
        last=lookup.get("status") if lookup.get("scope")==scope else None
        if job["kind"] in GPU and job["payload"].get("provider") == "aliyun":
            from .cloud_jobs import image_receipt
            recovered = bool(image_receipt(store, job) or (last == "located" and job["prompt_id"]))
        elif job["kind"] in BOUND_RECEIPTS or last=="receipt":
            recovered=local_receipt(root,store,job)
        else:
            recovered=last=="located" and job["state"]=="queued" and bool(job["prompt_id"])
        yield {"scope":scope, "recovered":recovered, "last_lookup":last,
               "job_id":job["job_id"],"stage":job["kind"],"attempt":job["attempts"],
               "logical_id":job["logical_id"],"prompt_id":job["prompt_id"],"state":job["state"]}
    yield from _decisions(root,store,project)


def _local_receipt(store,job,path):
    if not job["attempts"] or digest(job["payload"])!=job["input_hash"]:
        return False
    if job["kind"]=="story":
        markers=list(path.glob("*-request.json"))
        if not markers:
            return False
        answered=0
        for marker in markers:
            request=read_json(marker)
            if request.get("state")=="not_submitted":
                continue
            receipt=marker.with_name(marker.name[:-len("-request.json")]+"-response.json")
            if (not receipt.is_file() or not request.get("request_hash")
                    or read_json(receipt).get("request_hash")!=request["request_hash"]):
                return False
            answered+=1
        # A lost request marker is not proof of an unsubmitted call.
        with store.lock:
            if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='director_reservations'").fetchone():
                owner="planning:"+job["input_hash"]+":"+str(job["attempts"])
                sends=store.db.execute("SELECT count(*) FROM director_reservations WHERE project=? AND parent=?",
                                       (job["project_id"],owner)).fetchone()[0]
                if sends>answered:
                    return False
        return bool(answered)
    reply=path/"provider-result.json"
    payload=job["payload"]
    if job["kind"]=="prompt_semantic_review":
        request=read_json(path/"compiled-prompt-review-request.json")
        response=read_json(path/"compiled-prompt-review-response.json")
        return (bool(request.get("request_hash")) and request["request_hash"]==response.get("request_hash")
                and request.get("model")==payload["model"] and response.get("finish_reason")!="length")
    if job["kind"] in {"image_review","video_review","video_prompt"} and reply.is_file():
        response=read_json(reply)
        if job["kind"]=="video_prompt":
            # The main reply cannot settle a later, interrupted format/translation call.
            for name in ("format-response.json","translations.json"):
                extra=path/name
                if extra.is_file() and read_json(extra).get("state")=="pending":
                    return False
        if job["kind"]=="video_review":
            request=read_json(path/"request.json")
            if request.get("context_hash")!=digest(payload["context"]) or request.get("source_sha256")!=payload["source"]:
                return False
        return response.get("finish_reason")!="length" and isinstance(json.loads(response["text"]),dict)
    if job["kind"]=="tts" and reply.is_file():
        data=read_json(reply)
        return (data.get("model")==payload["model"] and data.get("voice")==payload["voice"]
                and bool(data.get("audio_url") or data.get("audio_data") or (path/"raw-audio.bin").is_file()))
    if job["kind"] not in BOUND_RECEIPTS or not (path/"request.json").is_file():
        return False
    request=read_json(path/"request.json")
    source=store.verified_job(payload["source_job"],invalidate=False)
    if (not source or source["project_id"]!=job["project_id"]
            or source["result"]["files"][0]["sha256"]!=payload["source_sha256"]
            or request.get("source_sha256")!=payload["source_sha256"]):
        return False
    if job["kind"]=="speech_audit":
        from .speech_audit import dialogue_key
        return (reply.is_file() and request.get("state")=="answered" and request.get("reply_sha256")==file_hash(reply)
                and request.get("model")==payload["model"] and request.get("audio_sha256")
                and request.get("dialogue_hash")==dialogue_key(payload["dialogue"])
                and isinstance(read_json(reply).get("sentences"),list))
    if not request.get("context_hash") or not (path/"frames.json").is_file():
        return False
    data=read_json(path/"frames.json")
    frames=data["frames"]
    from .review_regions import catalog
    context={**payload["context"],"sample_coverage":data["coverage"],"frame_catalog":catalog(frames)}
    bound=(request["basis_hash"]==digest([payload["context"],data["coverage"],frames,request["context_hash"]])
           if "basis_hash" in request else digest(context)==request["context_hash"])
    if (not bound or not frames
            or any(file_hash(Path(f["path"]))!=f["sha256"] for f in frames)):
        return False
    raw=path/"raw-response.json"
    saved=None
    if reply.is_file():
        saved=read_json(reply)
        if not isinstance(saved,dict) or type(saved.get("attempt")) is not int:
            return False
    value=read_json(raw) if raw.is_file() else saved
    if (not value or type(value.get("attempt")) is not int or value["attempt"]!=job["attempts"]
            or value.get("job_id")!=job["job_id"] or value.get("request")!=request
            or value.get("finish_reason")!="stop"):
        return False
    parsed=json.loads(value["text"])
    if not isinstance(parsed,dict):
        return False
    if saved is None:
        return True
    return (saved.get("value")==parsed and
            all(saved.get(k)==value[k] for k in ("attempt","job_id","request","finish_reason","text")))


def local_receipt(root,store,job):
    try:
        return bool(_local_receipt(store,job,_folder(root,job)))
    except (AgentError,KeyError,TypeError,OSError,ValueError,AttributeError):
        return False


def reconcile(root, store, settings, project, data, *, cloud_provider=None):
    if (set(data)!={"project_id","job_id","attempt","scope"} or data["project_id"]!=project
            or type(data["attempt"]) is not int):
        raise AgentError("请指定当前项目、任务和准确的尝试次数。")
    task=next((r for r in outstanding(root,store,project) if all(r[k]==data[k] for k in ("job_id","attempt","scope"))),None)
    if not task:
        raise AgentError("对账对象已改变，请刷新后核对本次尝试。")
    result={"job_id":task["job_id"],"attempt":task["attempt"],"status":"unknown",
            "message":"没有可核实的本次回执，仍需对账。未重新提交。"}
    if task["stage"]=="director_decision":
        return result
    jid=task["job_id"]
    job=store.get(jid)
    folder=_folder(root,job)
    if job["kind"] in GPU and job["payload"].get("provider") == "aliyun":
        from .bailian import failure_detail
        from .cloud_jobs import check_binding, image_receipt, query_original, record_receipt
        from .generation import project_generation
        from .util import UnknownSubmission
        if cloud_provider is None:
            raise AgentError("百炼任务需按原服务核对，未向 ComfyUI 查询或重发。")
        check_binding(job, project, cloud_provider)
        if (root / "data" / "gui" / "projects" / (project + ".json")).is_file():
            spec = project_generation(root, project)
            if spec.production_mode != "cloud" or job["payload"].get("generation_spec") != spec.model_dump():
                raise AgentError("百炼任务与原项目制作规格不一致，未查询或重发。")
        if image_receipt(store, job):
            result.update(status="receipt", message="已找到本次百炼图片回执，继续制作将补取原图。")
        elif job["prompt_id"]:
            try:
                receipt = query_original(cloud_provider, job)
            except UnknownSubmission as exc:
                result.update(message=str(exc))
            else:
                if receipt["state"] == "failed":
                    result.update(status="failed", message=f"百炼原任务确认失败{failure_detail(receipt)}，未重新提交。")
                    store.update(jid, "failed", error=result["message"])
                elif receipt.get("disputed"):
                    if record_receipt(store, job, receipt)["pending_review"]:
                        result.update(message="百炼回片已单独保存，规格不符，请核对原任务和费用。")
                    else:
                        result.update(status="located", prompt_id=job["prompt_id"],
                                      message="百炼已生成视频，规格不符。继续制作仅取回原片待核。")
                else:
                    if receipt["state"] == "succeeded":
                        record_receipt(store, job, receipt)
                    else:
                        store.update(jid, receipt["state"])
                    result.update(status="located", prompt_id=job["prompt_id"],
                                  message="已核实原百炼任务，继续制作将按原编号查询并校验输出。")
    elif job["kind"] in GPU:
        from .generation import require_local_project
        require_local_project(root, project)
        audit=read_json(folder/"submission.json") if (folder/"submission.json").is_file() else None
        if job["payload"].get("service",settings.comfyui.base_url)!=settings.comfyui.base_url:
            raise AgentError("原任务使用的 ComfyUI 服务已改变，请恢复原地址后核对。")
        client=ComfyClient(settings.comfyui,store)
        try:
            pid=client.reconcile(jid,audit=audit,verify=True,directory=folder)
            if not pid and store.get(jid)["state"]=="failed":
                result.update(status="failed",message=store.get(jid)["error"])
        finally:
            client.close()
        if pid:
            from .director_budget import Budget
            ledger=Budget(store,project,settings.autonomy,preview=True)
            key="job:"+jid+":"+str(job["attempts"])
            if any(r["key"]==key and r["state"]=="reserved" for r in ledger.rows()):
                ledger.submitted(key,{"prompt_id":pid,"stage":"reconciled"})
            result.update(status="located",prompt_id=pid,message="已匹配原提交。继续制作将查询原任务并校验输出。")
    elif task["recovered"] or (job["kind"] not in BOUND_RECEIPTS and local_receipt(root,store,job)):
        # outstanding() just verified the current local receipt for this scope.
        result.update(status="receipt",message="已找到本次本地回执。继续制作时将按原流程复核，尚未通过审核。")
        if task["last_lookup"]=="receipt":
            return result
    store.event(jid,{"type":"submission_lookup","attempt":task["attempt"],"status":result["status"],
                     "scope":_scope(store.get(jid))})
    return result
