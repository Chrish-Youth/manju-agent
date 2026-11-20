"""Optional DashScope Recognition content audit, with durable request markers."""
import json
import math
import os
import re
from pathlib import Path
from .util import AgentError,UnknownSubmission,read_json,write_json,digest,file_hash,safe_error
from .media import artifact

VERSION="speech-audit-v2"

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

def recognition_attempts(p,project):
    count=0
    for row in recognition_jobs(p,project):
        for attempt in range(1,row["attempts"]+1):
            marker=p.root/"projects"/project/"assets"/row["job_id"]/f"attempt-{attempt}"/"request.json"
            # Missing historical markers are conservatively counted. A local
            # re-alignment of an existing receipt is explicitly not a request.
            if marker.is_file() and read_json(marker).get("state")=="cached_response":continue
            count+=1
    return count

async def run(d,jid,result,dialogue,*,provider=None):
    p=d.p;q=d.production_settings.quality
    reason="model_not_configured" if not q.asr_model else "no_recognition_budget" if q.asr_max_calls==0 else "no_external_dialogue" if not dialogue else "simulation_provider_not_configured" if p.simulated and provider is None else None
    if reason:return {"status":"not_checked","reason":reason,"lip_sync":"not_checked"}
    payload={"source_job":jid,"source_sha256":file_hash(Path(result["path"])),"dialogue":dialogue,"model":q.asr_model,"endpoint":p.aliyun.websocket_base() if provider is None else "injected","policy":VERSION}
    aid=p.ensure(d.plan.project_id,d.report["snapshot_hash"][:20],"speech_audit","film",payload,[jid])
    cached=None
    if not p.store.reusable(aid):
        # Alignment policy changes invalidate the verdict, not the authentic
        # recognizer receipt for the same audio/model/endpoint and dialogue.
        basis={k:v for k,v in payload.items() if k!="policy"}
        for row in recognition_jobs(p,d.plan.project_id):
            if row["job_id"]==aid:continue
            previous=p.store.get(row["job_id"])
            if {k:v for k,v in previous["payload"].items() if k!="policy"}!=basis or not p.store.reusable(previous["job_id"]):continue
            cached=next((f for f in previous["result"]["files"] if Path(f["path"]).name=="provider-result.json"),None)
            if cached:break
    if not cached and not p.store.reusable(aid) and recognition_attempts(p,d.plan.project_id)>=q.asr_max_calls:return {"status":"not_checked","reason":"project_recognition_cap_reached","lip_sync":"not_checked"}
    def handler(directory):
        saved=directory/"provider-result.json";marker=directory/"request.json"
        if saved.is_file():response=read_json(saved)
        elif cached:
            path=Path(cached["path"])
            if file_hash(path)!=cached["sha256"]:raise AgentError("既有识别回执发生变化，未重新调用服务")
            response=read_json(path)
            write_json(saved,response)
            write_json(marker,{"source_sha256":payload["source_sha256"],"model":q.asr_model,"state":"cached_response","cache_source":cached})
        else:
            if marker.is_file():raise UnknownSubmission("识别已发出而响应未落盘，先对账；不自动重发")
            pcm=directory/"final-audio.pcm"
            p.media.run(["-v","error","-i",result["path"],"-map","0:a:0","-vn","-ar","16000","-ac","1","-f","s16le",str(pcm)])
            key="asr:"+aid+":"+str(p.store.get(aid)["attempts"])
            # Reserve both budgets before creating the dispatch marker.
            d.budget.reserve(key,{"model":1})
            if p.validation_budget:p.validation_budget.claim(key,"asr")
            write_json(marker,{"source_sha256":payload["source_sha256"],"model":q.asr_model,"state":"submitting"})
            import time
            started=time.monotonic()
            try:
                response=provider(pcm) if provider else recognize(p.aliyun,q.asr_model,pcm)
                write_json(saved,response)
            except Exception as exc:
                if p.validation_budget:p.validation_budget.finish(key,state="unknown",elapsed=time.monotonic()-started,evidence={"error_type":type(exc).__name__})
                raise UnknownSubmission("语音识别响应未知，保留提交标记，先对账") from exc
            d.budget.submitted(key,{"request_id":response.get("request_id"),"usage":response.get("usage"),"simulated":provider is not None})
            if p.validation_budget:p.validation_budget.finish(key,state="succeeded",elapsed=time.monotonic()-started,evidence={"request_id":response.get("request_id")})
        report=compare(dialogue,response["sentences"]);report.update(model=q.asr_model,request_id=response.get("request_id"),provider="injected" if provider else "dashscope_recognition",source_sha256=payload["source_sha256"])
        path=directory/"speech-audit.json";write_json(path,report)
        return {"path":str(path),"report":report,"files":[artifact(path),artifact(saved),artifact(marker)]}
    audited=await p.execute(aid,handler,p.api_slots,external="asr")
    return audited["report"]
