"""Optional DashScope Recognition content audit, with durable request markers."""
import asyncio
import tempfile
import time
import math
import os
import re
from pathlib import Path
from .util import AgentError,UnknownSubmission,read_json,write_json,digest,file_hash,safe_error
from .media import artifact

VERSION="speech-audit-v2"
PCM_POLICY="final-mono-s16le-16000-v1"

def normalize(text):return re.sub(r"[^\w\u4e00-\u9fff]","",text).lower()

def compare(expected,sentences):
    observed=[]
    for item in sentences:
        start=item.get("begin_time");end=item.get("end_time")
        if not isinstance(start,(int,float)) or not isinstance(end,(int,float)) or not math.isfinite(start) or not math.isfinite(end) or not 0<=start<end:raise AgentError("语音识别时间标注无效")
        observed.append({"start":start/1000,"end":end/1000,"text":item.get("text","")})
    for line in expected:
        start,end=line.get("start"),line.get("end")
        if not isinstance(start,(int,float)) or not isinstance(end,(int,float)) or not math.isfinite(start) or not math.isfinite(end) or not 0<=start<end:raise AgentError("预计对白时间标注无效")
    order=sorted(range(len(observed)),key=lambda i:(observed[i]["start"],observed[i]["end"],i))
    owners={};ambiguous={}
    for i in order:
        sentence=observed[i]
        candidates=[n for n,line in enumerate(expected) if sentence["start"]<line["end"]+.5 and sentence["end"]>line["start"]-.5]
        direct=[n for n in candidates if sentence["start"]<expected[n]["end"] and sentence["end"]>expected[n]["start"]]
        if direct:choices=direct
        elif candidates:
            distances={n:max(expected[n]["start"]-sentence["end"],sentence["start"]-expected[n]["end"],0) for n in candidates}
            nearest=min(distances.values())
            choices=[n for n in candidates if math.isclose(distances[n],nearest,abs_tol=1e-9)]
        else:choices=[]
        if len(choices)==1:owners[i]=choices[0]
        elif choices:ambiguous[i]=choices
    # Sentence order must agree with dialogue order. A single sentence crossing
    # several lines cannot be shared without verified word-level segmentation.
    owner_sequence=[owners[i] for i in order if i in owners]
    order_valid=owner_sequence==sorted(owner_sequence)
    results=[]
    for n,line in enumerate(expected):
        matches=[(i,observed[i]) for i in order if owners.get(i)==n]
        text="".join(s["text"] for _,s in matches);wanted=normalize(line["text"]);heard=normalize(text)
        status="matched" if wanted==heard else "missing" if not heard else "repeated" if wanted and heard.count(wanted)>1 else "different_or_alignment_uncertain"
        unresolved=[i for i in order if n in ambiguous.get(i,[])]
        if unresolved or not order_valid:status="alignment_uncertain"
        results.append({"line_id":line["line_id"],"expected":line["text"],"observed":text,"status":status,"sentence_indices":[i for i,_ in matches],
                        "ambiguous_sentence_indices":unresolved,"alignment_reason":"shared_sentence_without_verified_word_split" if unresolved else "sentence_order_conflict" if not order_valid else "unique_sentence_ownership"})
    extras=[{**observed[i],"sentence_index":i} for i in order if i not in owners]
    return {"status":"matched" if all(r["status"]=="matched" for r in results) and not extras else "needs_review","lines":results,"unassigned_sentences":extras,
            "policy":VERSION,"alignment_order_valid":order_valid,"word_level_split":"not_performed",
            "scope":"recognizer_transcript_and_time_alignment_not_independent_listening","speaker_identity":"not_checked","lip_sync":"not_checked"}

def recognize(client,model,audio):
    # Existing installed SDK, credentials/endpoints inherited from the Agent.
    from dashscope.audio.asr import Recognition
    client.ready("quality",model)
    recognition=Recognition(model=model,format="pcm",sample_rate=16000,callback=None,api_key=os.environ.get(client.settings.api_key_env),base_address=client.websocket_base(),request_timeout=client.settings.timeout_seconds)
    response=recognition.call(str(audio))
    if response.status_code!=200:raise AgentError("语音识别调用失败："+safe_error(RuntimeError(str(response.message))))
    sentences=response.get_sentence() or []
    return {"sentences":sentences if isinstance(sentences,list) else [sentences],"request_id":response.request_id,"usage":response.usage}

def recognition_jobs(p,project):
    with p.store.lock:
        return [dict(r) for r in p.store.db.execute("SELECT job_id,attempts FROM jobs WHERE project_id=? AND kind='speech_audit' ORDER BY updated DESC",(project,)).fetchall()]


def local_alignment(p, job_id, marker):
    """Only validated copies of an existing response are free of ASR charges."""
    if not marker.is_file():
        return False
    try:
        record=read_json(marker)
        if record.get("state")!="cached_response":
            return False
        source=record["cache_source"]
        job=p.store.get(job_id)
        files={Path(f["path"]):f["sha256"] for f in (job["result"] or {}).get("files",[])}
        raw=marker.with_name("provider-result.json")
        return (job["state"]=="succeeded" and files.get(marker)==file_hash(marker)
                and files.get(raw)==source["sha256"]==file_hash(raw)
                and source["path"]!=str(raw))
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return False


def recognition_attempts(p,project):
    with p.store.lock:
        count=p.store.db.execute("SELECT COALESCE(SUM(attempts),0) FROM jobs WHERE project_id=? AND kind='subtitle_align'", (project,)).fetchone()[0]
    for row in recognition_jobs(p,project):
        for attempt in range(1,row["attempts"]+1):
            marker=p.root/"projects"/project/"assets"/row["job_id"]/f"attempt-{attempt}"/"request.json"
            # Missing historical markers are conservatively counted. A local
            # re-alignment of an existing receipt is explicitly not a request.
            if local_alignment(p,row["job_id"],marker):continue
            count+=1
    return count

def dialogue_key(lines):
    # Paths to local stems can change when identical sound is remixed.
    return digest([{k:line.get(k) for k in ("line_id","speaker_id","text","start","end")} for line in lines])


def pending_report(reason, jid, sha, dialogue, *, previous=None):
    result = {"status":"needs_review", "reason":reason, "source_job":jid,
              "source_sha256":sha, "lip_sync":"not_checked",
              "lines":[{"line_id":line["line_id"],"expected":line["text"],"start":line["start"],
                        "end":line["end"],"status":"unverified"} for line in dialogue]}
    if previous:
        result["previous_job"]=previous["job_id"]
    return result


def receipt_for(p, jobs, payload, audio_sha=None):
    """Legacy receipts need the original export. Cross-export reuse needs exact PCM."""
    for previous in jobs:
        old=previous["payload"]
        if (old.get("model")!=payload["model"] or old.get("endpoint")!=payload["endpoint"]
                or dialogue_key(old["dialogue"])!=dialogue_key(payload["dialogue"])):
            continue
        same_export=all(old.get(k)==payload[k] for k in ("source_job","source_sha256","dialogue"))
        if not same_export and not audio_sha:
            continue
        if not p.store.reusable(previous["job_id"],invalidate=False):
            continue
        saved=previous["result"]
        raw=next((f for f in saved["files"] if Path(f["path"]).name=="provider-result.json"),None)
        marker=next((f for f in saved["files"] if Path(f["path"]).name=="request.json"),None)
        if not raw or not marker:
            continue
        recorded=read_json(Path(marker["path"]))
        bound=recorded.get("audio_sha256")
        if not same_export:
            report=saved.get("report",{})
            if (old.get("pcm_policy")!=PCM_POLICY or old.get("policy")!=VERSION
                    or bound!=audio_sha or report.get("audio_sha256")!=audio_sha
                    or recorded.get("source_sha256")!=old["source_sha256"]
                    or recorded.get("dialogue_hash")!=dialogue_key(payload["dialogue"])
                    or recorded.get("model")!=payload["model"]
                    or report.get("source_job")!=old["source_job"]):
                continue
        return {**raw,"audio_sha256":bound,"job_id":previous["job_id"]}
    return None


def verified_delivery(store, export, speech, *, configured):
    """Historical deliveries without required evidence must be reviewed again."""
    dialogue=export["payload"].get("dialogue")
    if not dialogue:
        return True
    if not configured:
        return speech.get("status")=="not_checked" and speech.get("reason")=="model_not_configured"
    return speech.get("status")=="matched" and verified_receipt(store, export, speech)


def verified_receipt(store, export, speech):
    """A bound transcript can document a failure. Only verified_delivery accepts a pass."""
    dialogue = export["payload"].get("dialogue")
    if (not dialogue or speech.get("source_job")!=export["job_id"]
            or not speech.get("audit_job") or speech.get("policy")!=VERSION):
        return False
    try:
        job=store.get(speech["audit_job"])
        return (job["project_id"]==export["project_id"] and job["kind"]=="speech_audit"
                and job["payload"].get("source_job")==export["job_id"]
                and job["payload"].get("source_sha256")==export["result"]["files"][0]["sha256"]
                and job["payload"].get("dialogue")==dialogue
                and job["payload"].get("pcm_policy")==PCM_POLICY
                and job["payload"].get("model")==speech.get("model")
                and job["payload"].get("policy")==VERSION
                and digest(job["payload"])==job["input_hash"]
                and store.reusable(job["job_id"],invalidate=False)
                and job["result"]["report"]==speech)
    except (AgentError,KeyError,TypeError,IndexError):
        return False


def listening_current(root, store, settings, plan, report, current):
    """Viewing a disputed mix never authorizes a dispatch or delivery."""
    from .review_scope import review_block
    speech = (report or {}).get("speech_audit", {})
    if speech.get("status") != "needs_review" or not speech.get("source_job"):
        return False
    # Direct-export fingerprints intentionally ignore ASR settings. A listening
    # decision still belongs to the recognizer that issued the receipt. Pending
    # diagnostics without a receipt are read-only and cannot authorize a retake.
    if not speech.get("reason") and speech.get("model") != settings.quality.asr_model:
        return False
    if current:
        return True
    # Retain all material and workflow guards. Verify the actual delivery
    # inputs separately so a changed request allowance cannot hide a dispute.
    if (speech.get("model") != settings.quality.asr_model
            or report.get("delivery_audit", {}).get("policy", {}).get("black_min_seconds") != settings.quality.black_min_seconds
            or review_block(root, store, settings, plan, report)):
        return False
    try:
        job = store.get(speech["source_job"])
        return (job["kind"] == "export" and job["project_id"] == plan.project_id
                and job["payload"]["snapshot_hash"] == report["snapshot_hash"]
                and job["payload"]["media"] == settings.media.model_dump())
    except (AgentError, KeyError, TypeError):
        return False


async def run(d,jid,result,dialogue,*,provider=None):
    p=d.p;q=d.production_settings.quality
    project=d.plan.project_id
    if not dialogue:
        return {"status":"not_checked","reason":"no_external_dialogue","lip_sync":"not_checked"}
    sha=file_hash(Path(result["path"]))
    jobs=[p.store.get(row["job_id"]) for row in recognition_jobs(p,project)]
    pending=[j for j in jobs if j["attempts"] and j["state"] in
             {"unknown","submitting","running","queued","validating"}]
    recovering=pending[0] if pending else None
    if recovering:
        from .reconciliation import local_receipt
        if len(pending)!=1 or not q.asr_model or not local_receipt(p.root,p.store,recovering):
            return pending_report("submission_unknown",jid,sha,dialogue,previous=recovering)
    latest=jobs[0] if jobs else None
    if not q.asr_model:
        if latest and (not p.store.reusable(latest["job_id"],invalidate=False) or
                       latest["result"].get("report",{}).get("status")!="matched"):
            return pending_report("unresolved_prior_review",jid,sha,dialogue,previous=latest)
        return {"status":"not_checked","reason":"model_not_configured","lip_sync":"not_checked"}
    if p.simulated and provider is None:
        return pending_report("simulation_provider_not_configured",jid,sha,dialogue)
    payload={"source_job":jid,"source_sha256":sha,"dialogue":dialogue,"model":q.asr_model,
             "endpoint":p.aliyun.websocket_base() if provider is None else "injected",
             "policy":VERSION,"pcm_policy":PCM_POLICY}
    if recovering and recovering["payload"]!=payload:
        return pending_report("submission_unknown",jid,sha,dialogue,previous=recovering)
    aid=p.ensure(project,d.report["snapshot_hash"][:20],"speech_audit","film",payload,[jid])
    if p.store.reusable(aid):
        return p.store.get(aid)["result"]["report"]
    # An exact same-export receipt also works for older versions with no PCM hash.
    cached=None if recovering else receipt_for(p,jobs,payload)
    with tempfile.TemporaryDirectory(dir=p.root/"data") as folder:
        pcm=Path(folder)/"final-audio.pcm"
        audio_sha=cached["audio_sha256"] if cached else None
        if not cached:
            await asyncio.to_thread(p.media.run,["-v","error","-i",result["path"],"-map","0:a:0",
                                                            "-vn","-ar","16000","-ac","1","-f","s16le",str(pcm)])
            if not pcm.stat().st_size or file_hash(Path(result["path"]))!=sha:
                raise AgentError("语音核对输入为空或成片发生变化，未发出识别请求")
            audio_sha=file_hash(pcm)
            if not recovering:
                cached=receipt_for(p,jobs,payload,audio_sha)
        if not recovering and not cached and recognition_attempts(p,project)>=q.asr_max_calls:
            return pending_report("project_recognition_cap_reached" if q.asr_max_calls else "no_recognition_budget",
                                  jid,sha,dialogue,previous=latest)

        def handler(directory):
            saved=directory/"provider-result.json";marker=directory/"request.json"
            binding={"source_sha256":sha,"audio_sha256":audio_sha,"model":q.asr_model,
                     "dialogue_hash":dialogue_key(dialogue)}
            if recovering:
                record=read_json(marker)
                if (any(record.get(k)!=v for k,v in binding.items()) or record.get("reply_sha256")!=file_hash(saved)):
                    raise UnknownSubmission("听审原音、对白或回执发生变化，未重复识别。")
                response=read_json(saved)
                d.budget.submitted("asr:"+aid+":"+str(recovering["attempts"]),{"request_id":response.get("request_id"),"recovered":True})
            elif cached:
                path=Path(cached["path"])
                if file_hash(path)!=cached["sha256"]:raise AgentError("既有识别回执发生变化，未重新调用服务")
                response=read_json(path)
                write_json(saved,response)
                write_json(marker,{**binding,"state":"cached_response","cache_source":cached})
            else:
                if marker.is_file() or saved.is_file():
                    raise UnknownSubmission("识别已发出，先核对已有回执，不自动重发")
                key="asr:"+aid+":"+str(p.store.get(aid)["attempts"])
                if not p.director:
                    d.budget.reserve(key,{"model":1})
                if p.validation_budget:p.validation_budget.claim(key,"asr")
                write_json(marker,{**binding,"state":"submitting"})
                started=time.monotonic()
                try:
                    response=provider(pcm) if provider else recognize(p.aliyun,q.asr_model,pcm)
                    write_json(saved,response)
                    write_json(marker,{**binding,"state":"answered","reply_sha256":file_hash(saved)})
                except Exception as exc:
                    if p.validation_budget:p.validation_budget.finish(key,state="unknown",elapsed=time.monotonic()-started,evidence={"error_type":type(exc).__name__})
                    raise UnknownSubmission("语音识别响应未知，保留提交标记，先对账") from exc
                d.budget.submitted(key,{"request_id":response.get("request_id"),"usage":response.get("usage"),"simulated":provider is not None})
                if p.validation_budget:p.validation_budget.finish(key,state="succeeded",elapsed=time.monotonic()-started,evidence={"request_id":response.get("request_id")})
            report=compare(dialogue,response["sentences"])
            for item,line in zip(report["lines"],dialogue):
                item.update(start=line["start"],end=line["end"])
            report.update(**binding,source_job=jid,audit_job=aid,request_id=response.get("request_id"),
                          provider="injected" if provider else "dashscope_recognition",
                          reused_from=cached["job_id"] if cached else None)
            path=directory/"speech-audit.json";write_json(path,report)
            return {"path":str(path),"report":report,"files":[artifact(path),artifact(saved),artifact(marker)]}
        audited=await p.execute(aid,handler,p.api_slots,external=None if cached else "asr")
        return audited["report"]
