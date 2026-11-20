"""Separate frozen acceptance-campaign limits, including failed and unknown requests."""
import math
import sqlite3
import threading
import time
import contextvars
from pathlib import Path
from pydantic import BaseModel,ConfigDict,Field
from .util import AgentError,UnknownSubmission,canonical

SCOPE=contextvars.ContextVar("validation_operation",default=None)
UNSUBMITTED_CODES={"validation_budget_exhausted","validation_bundle_exhausted","validation_gpu_time_exhausted","director_budget_exhausted","budget_bundle_exhausted","director_runtime_budget","budget_reservation_conflict","budget_parent_missing","director_repair_budget","director_stopped"}

def call_marked(client,marker,**kwargs):
    """Budget rejection before provider dispatch is known, not an unknown send."""
    from .util import read_json,write_json
    try:return client.call(**kwargs)
    except AgentError as exc:
        if exc.problem.get("code") in UNSUBMITTED_CODES:
            write_json(marker,{**(read_json(marker) if marker.is_file() else {}),"state":"not_submitted","reason":exc.problem['code']})
        elif exc.problem.get("code")=="aliyun_request_rejected":
            write_json(marker,{**(read_json(marker) if marker.is_file() else {}),"state":"rejected","provider_response":exc.problem['evidence']})
        raise

def pending_marker(marker):
    from .util import read_json
    return marker.is_file() and read_json(marker).get("state")!="not_submitted"


class ValidationLimits(BaseModel):
    model_config=ConfigDict(extra="forbid")
    cloud_calls: int = Field(default=0,ge=0)
    vision_calls: int = Field(default=0,ge=0)
    writer_calls: int = Field(default=0,ge=0)
    tts_requests: int = Field(default=0,ge=0)
    tts_characters: int = Field(default=0,ge=0)
    image_tasks: int = Field(default=0,ge=0)
    video_tasks: int = Field(default=0,ge=0)
    upscale_tasks: int = Field(default=0,ge=0)
    gpu_seconds: float = Field(default=0,ge=0,allow_inf_nan=False)


class ValidationBudget:
    def __init__(self,path:Path,campaign:str,limits:ValidationLimits):
        path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path,timeout=30,check_same_thread=False)
        self.db.row_factory=sqlite3.Row;self.lock=threading.RLock();self.campaign=campaign
        try:
            self._initialize(limits)
        except BaseException:
            self.db.close()
            raise
        self.base_limits=limits.model_dump()
        self.limits=self.effective_limits()

    def _initialize(self,limits):
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS validation_limits(campaign TEXT PRIMARY KEY,limits TEXT)")
            self.db.execute("CREATE TABLE IF NOT EXISTS validation_attempts(campaign TEXT,key TEXT,kind TEXT,costs TEXT,state TEXT,evidence TEXT,elapsed REAL DEFAULT 0,at REAL,parent TEXT,PRIMARY KEY(campaign,key))")
            self.db.execute("CREATE TABLE IF NOT EXISTS validation_extensions(campaign TEXT,key TEXT,additional TEXT,authorization TEXT,at REAL,PRIMARY KEY(campaign,key))")
            self.db.execute("CREATE TABLE IF NOT EXISTS validation_followup_releases(campaign TEXT,key TEXT,costs TEXT,proof TEXT,at REAL,PRIMARY KEY(campaign,key))")
            if "parent" not in {r[1] for r in self.db.execute("PRAGMA table_info(validation_attempts)")}:self.db.execute("ALTER TABLE validation_attempts ADD COLUMN parent TEXT")
            old=self.db.execute("SELECT limits FROM validation_limits WHERE campaign=?",(self.campaign,)).fetchone()
            requested=canonical(limits.model_dump())
            if old and old[0]!=requested:raise AgentError("验收预算已冻结，修改版本或重启不能更改本轮上限",code="validation_budget_frozen")
            self.db.execute("INSERT OR IGNORE INTO validation_limits VALUES(?,?)",(self.campaign,requested))

    def close(self):self.db.close()

    def extensions(self):
        import json
        with self.lock:
            return [{"key":r["key"],"additional":json.loads(r["additional"]),"authorization":json.loads(r["authorization"]),"at":r["at"]}
                    for r in self.db.execute("SELECT * FROM validation_extensions WHERE campaign=? ORDER BY at",(self.campaign,))]

    def effective_limits(self):
        result=dict(self.base_limits)
        for item in self.extensions():
            for key,value in item["additional"].items():result[key]+=value
        return result

    def authorize_extension(self,key,additional:ValidationLimits,authorization):
        """Explicit human top-up; base caps and all request rows stay immutable.

        This API is never offered as a director/model action. The trusted CLI
        caller must have the human's explicit approval before invoking it.
        """
        import json
        if not key or not isinstance(authorization,dict) or authorization.get("actor")!="user" or not authorization.get("explicit_approval") or not authorization.get("message"):
            raise AgentError("追加验收预算需要明确用户授权",code="validation_extension_approval_required")
        values=additional.model_dump()
        with self.lock,self.db:
            self.db.execute("BEGIN IMMEDIATE")
            old=self.db.execute("SELECT additional,authorization FROM validation_extensions WHERE campaign=? AND key=?",(self.campaign,key)).fetchone()
            if old and (json.loads(old[0])!=values or json.loads(old[1])!=authorization):
                raise AgentError("同一次预算追加已冻结，不能修改或重复扩额",code="validation_extension_frozen")
            self.db.execute("INSERT OR IGNORE INTO validation_extensions VALUES(?,?,?,?,?)",(self.campaign,key,canonical(values),canonical(authorization),time.time()))
            self.limits=self.effective_limits()
        return self.snapshot()

    def contains(self,key):
        with self.lock:return bool(self.db.execute("SELECT 1 FROM validation_attempts WHERE campaign=? AND key=?",(self.campaign,key)).fetchone())

    def released_followups(self,key=None):
        import json
        rows=self.db.execute("SELECT * FROM validation_followup_releases WHERE campaign=?"+(" AND key=?" if key else ""),(self.campaign,key) if key else (self.campaign,)).fetchall()
        return [{"key":r["key"],"costs":json.loads(r["costs"]),"proof":json.loads(r["proof"])} for r in rows]

    def release_rejected_followups(self,key,error_path):
        """Release only never-used followups, not the failed GPU attempt/time."""
        import json
        from .util import read_json,file_hash
        file=Path(error_path);audit=read_json(file.parent/"submission.json");error=read_json(file)
        parts=key.split(":")
        if len(parts)!=4 or parts[0]!="dispatch" or audit.get("job_id")!=parts[1] or file.parent.name!="attempt-"+parts[2] or audit.get("prompt_id") or error.get("prompt_id") or error.get("error",{}).get("type")!="prompt_outputs_failed_validation":
            raise AgentError("没有明确的Comfy拒绝证据；未释放预算")
        proof={"rejection":{"path":str(file.resolve()),"sha256":file_hash(file)},"submission":{"path":str((file.parent/"submission.json").resolve()),"sha256":file_hash(file.parent/"submission.json")},"failed_attempt_and_time_preserved":True}
        with self.lock,self.db:
            owner=self.db.execute("SELECT * FROM validation_attempts WHERE campaign=? AND key=?",(self.campaign,key)).fetchone()
            if not owner or owner["parent"] is not None or owner["kind"] not in {"image","video","upscale"} or owner["state"]!="failed":
                raise AgentError("未确认失败或仍在执行的生成不能释放复查预留")
            if self.released_followups(key):return self.snapshot()
            allocated=json.loads(owner["costs"])
            children=self.db.execute("SELECT costs FROM validation_attempts WHERE campaign=? AND parent=?",(self.campaign,key)).fetchall()
            unused={k:max(0,allocated.get(k,0)-sum(json.loads(r[0]).get(k,0) for r in children)) for k in ("cloud_calls","vision_calls","writer_calls")}
            self.db.execute("INSERT INTO validation_followup_releases VALUES(?,?,?,?,?)",(self.campaign,key,canonical(unused),canonical(proof),time.time()))
        return self.snapshot()

    def snapshot(self):
        import json
        with self.lock:
            self.limits=self.effective_limits()
            rows=self.db.execute("SELECT * FROM validation_attempts WHERE campaign=?",(self.campaign,)).fetchall()
            roots=[r for r in rows if r["parent"] is None]
            used={k:sum(json.loads(r["costs"]).get(k,0) for r in roots) for k in self.limits}
            releases=self.released_followups()
            for item in releases:
                for key,value in item["costs"].items():used[key]-=value
            used["gpu_seconds"]=sum(self.gpu_elapsed(r) for r in rows if r["kind"] in {"image","video","upscale"})
            return {"campaign":self.campaign,"base_limits":self.base_limits,"extensions":self.extensions(),"limits":self.limits,"reserved":used,
                    "remaining":{k:max(0,v-used[k]) for k,v in self.limits.items()},"released_unused_followups":releases,"attempts":len(rows),
                    "states":{s:sum(r["state"]==s for r in rows) for s in {r["state"] for r in rows}},
                    "cloud_request_attempts":sum(r["kind"] in {"vision","writer","tts","asr"} for r in rows),
                    "gpu_time_basis":"conservative_dispatch_wall_time_including_queue_and_recovery","actual_cost":"not_inferred"}

    @staticmethod
    def gpu_elapsed(row):
        import json
        active=row["state"] in {"dispatching","submitted","unknown"}
        return max(row["elapsed"],max(0,time.time()-row["at"]) if active else 0,json.loads(row["costs"]).get("gpu_seconds",0) if active else 0)

    def parent_for(self,source,kind):
        import json
        if not source:return None
        with self.lock:
            rows=self.db.execute("SELECT * FROM validation_attempts WHERE campaign=? AND key LIKE ? AND parent IS NULL ORDER BY at DESC",(self.campaign,"dispatch:"+source+":%" )).fetchall()
            for row in rows:
                costs=json.loads(row["costs"])
                for release in self.released_followups(row["key"]):
                    for field,value in release["costs"].items():costs[field]-=value
                used=sum(json.loads(r[0]).get(kind+"_calls",0) for r in self.db.execute("SELECT costs FROM validation_attempts WHERE campaign=? AND parent=?",(self.campaign,row["key"])))
                if used<costs.get(kind+"_calls",0):return row["key"]
        return None

    def claim(self,key,kind,*,characters=0,estimated_seconds=0,parent=None,followup=False):
        costs={}
        if kind in {"vision","writer","asr"}:
            costs["cloud_calls"]=1
            if kind!="asr":costs[kind+"_calls"]=1
        elif kind=="tts":costs={"cloud_calls":1,"tts_requests":1,"tts_characters":characters}
        elif kind in {"image","video","upscale"}:costs[kind+"_tasks"]=1
        else:raise AgentError("未登记的验收请求类型")
        if characters<0 or not math.isfinite(estimated_seconds) or estimated_seconds<0:raise AgentError("验收请求预算参数无效")
        if followup and kind in {"image","video","upscale"}:costs.update(cloud_calls=2,vision_calls=1,writer_calls=1)
        if kind in {"image","video","upscale"}:costs["gpu_seconds"]=estimated_seconds
        with self.lock,self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM validation_attempts WHERE campaign=? AND key=?",(self.campaign,key)).fetchone():
                raise UnknownSubmission("验收请求已经登记；恢复或对账，不能用相同请求标记重新派发")
            state=self.snapshot()
            if parent:
                import json
                owner=self.db.execute("SELECT costs FROM validation_attempts WHERE campaign=? AND key=?",(self.campaign,parent)).fetchone()
                if not owner:raise AgentError("缺少隔离生成的复查预留预算")
                allocated=json.loads(owner[0]);children=self.db.execute("SELECT costs FROM validation_attempts WHERE campaign=? AND parent=?",(self.campaign,parent)).fetchall()
                for release in self.released_followups(parent):
                    for field,value in release["costs"].items():allocated[field]-=value
                consumed={k:sum(json.loads(c[0]).get(k,0) for c in children) for k in costs}
                if any(consumed[k]+v>allocated.get(k,0) for k,v in costs.items()):raise AgentError("隔离生成的复查预留额度已用尽",code="validation_bundle_exhausted")
            elif any(state["reserved"][k]+v>self.limits[k] for k,v in costs.items()):
                raise AgentError("真实验收预算不足，下一次请求未发出",code="validation_budget_exhausted",evidence=state)
            if kind in {"image","video","upscale"} and (state["reserved"]["gpu_seconds"]>=self.limits["gpu_seconds"] or estimated_seconds>state["remaining"]["gpu_seconds"]):
                raise AgentError("GPU验收累计时间预算不足，停止后续派发",code="validation_gpu_time_exhausted",evidence=state)
            self.db.execute("INSERT INTO validation_attempts(campaign,key,kind,costs,state,evidence,at,parent) VALUES(?,?,?,?,?,?,?,?)",(self.campaign,key,kind,canonical(costs),"dispatching","{}",time.time(),parent))
        return key

    def finish(self,key,*,state,evidence=None,elapsed=0):
        if state not in {"succeeded","failed","unknown","submitted"} or not math.isfinite(elapsed) or elapsed<0:raise AgentError("验收回执或耗时无效")
        with self.lock,self.db:
            row=self.db.execute("SELECT * FROM validation_attempts WHERE campaign=? AND key=?",(self.campaign,key)).fetchone()
            if not row:raise AgentError("验收请求尚未预留")
            final=state
            if row["kind"] in {"image","video","upscale"} and self.snapshot()["reserved"]["gpu_seconds"]-self.gpu_elapsed(row)+max(row["elapsed"],elapsed)>self.limits["gpu_seconds"]:
                final=state+"_over_time_budget"
            self.db.execute("UPDATE validation_attempts SET state=?,evidence=?,elapsed=? WHERE campaign=? AND key=?",(final,canonical(evidence or {}),max(row["elapsed"],elapsed),self.campaign,key))

    def reconcile(self,source,*,state,evidence=None):
        """Close known receipts without refunding attempts or changing limits."""
        with self.lock:
            rows=self.db.execute("SELECT * FROM validation_attempts WHERE campaign=? AND key LIKE ? AND parent IS NULL",(self.campaign,"dispatch:"+source+":%" )).fetchall()
            for row in rows:
                if row['state'].removesuffix('_over_time_budget') in {'dispatching','submitted','unknown'}:
                    self.finish(row['key'],state=state,evidence={"reconciled":True,**(evidence or {})},elapsed=max(row['elapsed'],time.time()-row['at']))

    def call(self,key,kind,provider,*,characters=0,estimated_seconds=0,parent=None,followup=False):
        self.claim(key,kind,characters=characters,estimated_seconds=estimated_seconds,parent=parent,followup=followup)
        started=time.monotonic()
        try:
            result=provider()
        except Exception as exc:
            import httpx
            self.finish(key,state="unknown" if isinstance(exc,(UnknownSubmission,httpx.TransportError)) else "failed",elapsed=time.monotonic()-started,evidence={"error_type":type(exc).__name__})
            raise
        self.finish(key,state="succeeded",elapsed=time.monotonic()-started,evidence={"receipt_type":type(result).__name__})
        return result
