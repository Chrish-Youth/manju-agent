"""Bounded temporal review of sampled frames; does not certify every frame or lip sync."""
from pathlib import Path
import json

from .quality import ACCEPTED, image_data, visual_request_options
from .media import artifact
from .h3 import correction_prompt
from .util import AgentError,UnknownSubmission,digest,read_json,safe_error,write_json,file_hash
from pydantic import BaseModel,ConfigDict,Field,model_validator
from typing import Literal
from .validation_budget import call_marked,pending_marker

class VideoIssue(BaseModel):
    model_config=ConfigDict(extra="forbid")
    type:Literal["identity_change","prop_change","anatomy","flicker","action_incomplete","uncertain"]
    severity:Literal["minor","major"]
    expected:str=Field(min_length=1,max_length=600)
    evidence:str=Field(min_length=1,max_length=600)
    at_seconds:float=Field(ge=0,le=30)

class VideoVerdict(BaseModel):
    model_config=ConfigDict(extra="forbid")
    decision:Literal["pass","repair","review"]
    summary:str=Field(min_length=1,max_length=600)
    issues:list[VideoIssue]=Field(default_factory=list,max_length=12)

    @model_validator(mode="after")
    def coherent(self):
        major=any(i.severity=="major" for i in self.issues)
        hard=any(i.type in {"identity_change","prop_change","action_incomplete","uncertain"} for i in self.issues)
        if (self.decision=="pass" and (major or hard)) or (self.decision=="repair" and not major):
            raise ValueError("视频检查结论与证据矛盾")
        return self

def context_for(plan,shot,payload):
    from .contracts import requirements
    return {"action":shot.action,"prompt":payload["prompt"],"camera":shot.camera,"duration":payload["duration"],"references":payload.get("references",[]),"subjects":[{"character_id":c.character_id,"appearance":c.appearance,"outfits":[o.model_dump() for o in c.outfits if o.outfit_id in {r.outfit_id for r in shot.characters if r.character_id==c.character_id}]} for c in plan.characters if c.character_id in {r.character_id for r in shot.characters}],"scene":next(s.description for s in plan.scenes if s.scene_id==shot.scene_id),"props":[p.model_dump() for p in plan.props if p.prop_id in shot.prop_ids],"requirements":requirements(plan,shot,"video"),"workflow_hash":payload.get("workflow_hash"),"native_audio":shot.native_audio,"scope":"six_sampled_frames_no_audio"}

def run_id_for(jid,context,policy,host,source_sha256=None):
    # UI builds the base context; policy and the locked requirements bind the
    # added sampling and basis data. Image bytes are verified before reuse.
    stable={k:v for k,v in context.items() if k not in {"sampling","basis","visual_contract","scope"}}
    return digest([jid,source_sha256,stable,policy.model_dump(),host,"video-samples-v4"])[:32]

def review(client,model,media,source,context,directory):
    saved_path=directory/"provider-result.json"
    frames_path=directory/"frames.json"
    from .sampling import extract
    from .models import VideoSamplingSettings
    from .visual_audit import validate
    from .director import VisualVerdict
    strict=bool(context.get("visual_contract"));schema=VisualVerdict if strict else VideoVerdict
    if not saved_path.exists():
        marker=directory/"request.json"
        if pending_marker(marker):raise UnknownSubmission("视频审查已提交但响应未知，请先对账")
        frames,coverage=extract(media,source,directory/"frames",VideoSamplingSettings.model_validate(context.get("sampling",{})),action=context["action"])
        write_json(frames_path,{"frames":frames,"coverage":coverage})
        system=("按时间采样帧对照角色参考和关键帧。检查人数、身份、服装状态、动作、场景、道具和衔接。"
                "允许轻微画法、角度、眉眼、视线和表情变化，定妆照不规定表情。核对稳定面部特征，明显换人或影响剧情的问题才返工。只判断看得见的内容，不评价音频或口型。"
                "返回JSON，说明总判断、简短理由和实际问题。可用字段 "+json.dumps(schema.model_json_schema(),ensure_ascii=False))
        context={**context,"sample_coverage":coverage,"frame_catalog":[{k:f.get(k) for k in ("index","at","role")} for f in frames]}
        content=[{"text":json.dumps(context,ensure_ascii=False)}]
        for frame in frames:
            content.extend([{"text":f"结果帧 {frame['index']} 时间 {frame['at']:.3f} 秒"},{"image":image_data(Path(frame["path"]))}])
        for key,item in context.get("basis",{}).items():content.extend([{"text":"原锁定基准/已通过关键帧 "+key},{"image":image_data(Path(item["path"]))}])
        from .role_contracts import request_evidence
        request_evidence(directory,"video-review",context,system,schema.model_json_schema(),model,content=content,source_paths=[*[f["path"] for f in frames],*[i["path"] for i in context.get("basis",{}).values()]])
        write_json(marker,{"context_hash":digest(context),"source_sha256":file_hash(source),"state":"submitting"})
        response=call_marked(client,marker,model=model,messages=[{"role":"system","content":[{"text":system}]},{"role":"user","content":content}],temperature=0,max_tokens=6000,**visual_request_options(model))
        choices=response.get("output",{}).get("choices",[]); choice=choices[0] if choices else {}
        body=choice.get("message",{}).get("content",[])
        text=body if isinstance(body,str) else "".join(i.get("text","") for i in body)
        write_json(saved_path,{"text":text,"finish_reason":choice.get("finish_reason"),"request_id":response.get("request_id"),"usage":response.get("usage")})
    saved=read_json(saved_path)
    if saved.get("finish_reason")=="length":
        raise AgentError("视频检查输出被截断，原文保留，请人工确认")
    try:
        parsed=schema.model_validate_json(saved["text"])
    except ValueError:
        raise AgentError("视频检查返回格式无效，原文保留，请人工确认") from None
    data=read_json(frames_path);frames=data["frames"];coverage=data["coverage"]
    if any(not Path(f["path"]).is_file() or file_hash(Path(f["path"]))!=f["sha256"] for f in frames):raise AgentError("保存的视频审查帧已改变")
    object_evidence=None
    if strict:
        object_evidence=validate(parsed,context["visual_contract"],len(frames),duration=context["duration"])
        types={"identity_mismatch":"identity_change","wrong_state":"prop_change","wrong_scene_prop":"prop_change","motion_drift":"flicker","distortion":"anatomy"}
        summary=(parsed.summary or parsed.decision)[:600]
        issues=[] if parsed.decision=="pass" else [
            VideoIssue(type=types.get(i.code,"uncertain"),severity="major",expected=(i.expected or summary)[:600],
                       evidence=(i.evidence or summary)[:600],at_seconds=i.at_seconds or 0)
            for i in parsed.issues[:12]]
        verdict=VideoVerdict(decision="pass" if parsed.decision=="pass" else "review",summary=summary,issues=issues)
    else:verdict=parsed
    if any(i.at_seconds>context["duration"] for i in verdict.issues):
        raise AgentError("视频检查证据时间超出实际时长")
    out=directory/"review.json";write_json(out,verdict.model_dump())
    return {"path":str(out),"verdict":verdict.model_dump(),"frames":frames,"coverage":coverage,"objects":object_evidence,"files":[artifact(out),artifact(saved_path),artifact(frames_path)]+[artifact(Path(f['path'])) for f in frames]}

class VideoQuality:
    def __init__(self,production,plan,revision):
        self.p,self.plan,self.revision=production,plan,revision
        self.policy=production.settings.quality

    def persist(self,shot,report):
        self.p.store.put_video_quality(self.plan.project_id,self.revision,shot.shot_id,report)
        write_json(self.p.root/"projects"/self.plan.project_id/"video-quality"/(report["run_id"]+".json"),report)

    async def inspect(self,shot,jid,context):
        source=self.p.store.get(jid)["result"]
        from .acceptance import output_sha
        payload={"source_job":jid,"source":output_sha(self.p.store,jid),"context":context,"model":self.policy.vision_model,"host":self.p.settings.aliyun.base_url,"rubric":"video-samples-v4"}
        rid=self.p.ensure(self.plan.project_id,self.revision,"video_review",shot.shot_id,payload,[jid])
        job=self.p.store.get(rid)
        saved=self.p.root/"projects"/self.plan.project_id/"assets"/rid/f"attempt-{max(1,job['attempts'])}"/"provider-result.json"
        recover=job["state"] in {"submitting","unknown","running","queued","validating"} and saved.is_file() and not self.p.retry_unknown
        if not self.p.store.reusable(rid) and not recover and self.p.store.quality_attempts(self.plan.project_id,"video_review")>=self.policy.max_video_review_calls:
            raise AgentError("已到本项目累计视频检查次数上限，请人工确认")
        result=await self.p.execute(rid,lambda directory:review(self.p.aliyun,self.policy.vision_model,self.p.media,Path(source["path"]),context,directory),self.p.api_slots,external="vision")
        self.last_inspection={**result,"review_job":rid}
        return VideoVerdict.model_validate(result["verdict"]),result.get("frames",[])

    async def run_shot(self,shot,jid,generate):
        payload=self.p.store.get(jid)["payload"]
        context=context_for(self.plan,shot,payload)
        context.update(sampling=self.policy.video_sampling.model_dump(),scope="configured_sampled_frames_no_audio")
        if self.plan.character_lock_enabled:
            from .references import review_references
            from .visual_audit import contract
            from .acceptance import current
            basis=review_references(self.p.root,self.p.store,self.plan,shot)
            if shot.continuity:
                from .character_lock import endpoint_shot
                end_basis=review_references(self.p.root,self.p.store,self.plan,endpoint_shot(self.plan,shot,end=True))
                basis.update({k:v for k,v in end_basis.items() if k.startswith('outfit:')})
            keyframe=payload.get("keyframe_job")
            accepted=self.p.store.keyframe_edits(self.plan.project_id).get(shot.shot_id,{}).get("assessment")
            if not accepted:accepted=self.p.store.quality_reports(self.plan.project_id,self.revision).get(shot.shot_id,{}).get("assessment")
            if not keyframe or not current(self.p.store,accepted) or accepted["binding"]["job_id"]!=keyframe:raise AgentError("锁定人物的视频检查缺少当前已通过关键帧")
            source=self.p.store.get(keyframe)["result"]
            context["visual_contract"]=contract(self.plan,shot,"video",basis)
            basis["accepted_keyframe"]={"path":source["path"],"sha256":output_sha(self.p.store,keyframe),"assessment":accepted["token"]}
            context["basis"]=basis
        from .acceptance import output_sha, record
        run_id=run_id_for(jid,context,self.policy,self.p.settings.aliyun.base_url,output_sha(self.p.store,jid))
        cached=self.p.store.db.execute("SELECT report FROM video_quality_runs WHERE run_id=?",(run_id,)).fetchone()
        report=json.loads(cached[0]) if cached else None
        from .judgment import cached_visual_valid
        if report and cached_visual_valid(report,VideoVerdict) and report["status"] in ACCEPTED and self.p.store.reusable(report["selected_job"]) and report.get("selected_sha256")==output_sha(self.p.store,report["selected_job"]) and all(self.p.store.reusable(c["review_job"]) for c in report["candidates"] if c.get("review_job")):
            self.persist(shot,report);return report["selected_job"]
        report={"run_id":run_id,"source_job":jid,"selected_job":jid,"status":"checking","context":context,"candidates":[],"note":"按配置采样首尾和高风险区域；仅覆盖输入帧，声音与口型未检查"}
        current=jid
        try:
            for index in range(2):
                candidate={"job_id":current,"label":"原视频" if index==0 else "重做候选","verdict":None,"frames":[],"sha256":output_sha(self.p.store,current)}
                report["candidates"].append(candidate);self.persist(shot,report)
                candidate_context={**context,"prompt":self.p.store.get(current)["payload"]["prompt"]}
                verdict,frames=await self.inspect(shot,current,candidate_context)
                candidate.update(verdict=verdict.model_dump(),frames=frames,review_job=self.last_inspection["review_job"],coverage=self.last_inspection["coverage"],objects=self.last_inspection.get("objects"))
                if verdict.decision=="pass":
                    report.update(status="passed",selected_job=current,selected_sha256=output_sha(self.p.store,current));break
                repair=verdict.decision=="repair" and all(i.type in {"action_incomplete","prop_change"} for i in verdict.issues)
                if index or not self.policy.video_auto_repair or not repair:
                    report["status"]="needs_review";break
                if self.p.store.quality_attempts(self.plan.project_id,"video_review")>=self.policy.max_video_review_calls:
                    raise AgentError("视频检查预算不足以复查候选，请人工确认")
                cp={**payload,"seed":(payload["seed"]+104729)%(2**63-1),"prompt":correction_prompt(payload,verdict.issues),"quality_source":jid}
                if self.plan.story_facts:
                    from .planning import review_compiled_prompt
                    rid=self.p.ensure(self.plan.project_id,self.revision,"prompt_semantic_review",shot.shot_id,{"prompt":cp["prompt"],"requirements":context,"policy":"compiled-semantics-v1","model":self.p.settings.aliyun.llm_model},[jid])
                    await self.p.execute(rid,lambda directory:review_compiled_prompt(self.p.aliyun,cp["prompt"],context,directory),self.p.api_slots,external="vision")
                cid=self.p.ensure(self.plan.project_id,self.revision,"video_candidate",shot.shot_id,cp,[jid])
                if not self.p.store.reusable(cid) and self.p.store.quality_attempts(self.plan.project_id,"video_candidate")>=self.policy.max_video_repairs:
                    raise AgentError("已到本项目累计视频重做上限，请人工确认")
                await self.p.execute(cid,lambda directory:generate(directory,cid,candidate_payload=cp),self.p.gpu_slot,external="comfy")
                current=cid
        except Exception as exc:
            report.update(status="needs_review",note=safe_error(exc))
            from .diagnostics import from_exception
            report["problem"]=from_exception(exc,stage="video_review",jid=current)
        if report["status"] in ACCEPTED:
            selected=next(c for c in report["candidates"] if c["job_id"]==report["selected_job"])
            report["assessment"]=record(self.p.store,report["selected_job"],context,self.policy.model_dump(),scope="video_visual",status=report["status"],actor="vision_reviewer",evidence={"run_id":run_id,"verdict":selected["verdict"]})
        elif "problem" not in report:
            from .diagnostics import problem
            report["problem"]=problem("generated_video_not_accepted","视频内容不合格或无法判断",category="generation_content" if verdict.decision=="repair" else "review_inconclusive",objects=[shot.shot_id],actions=["compare_candidates","manual_adopt","local_redo"],constraints=["locked_identity","duration","story_facts"],evidence={"verdict":verdict.model_dump(),"local_model_limitation_confirmed":False})
        self.persist(shot,report)
        if report["status"] not in ACCEPTED:
            raise AgentError(f"镜头 {shot.shot_id} 视频检查待确认；请比较候选后采用或局部重做")
        return report["selected_job"]
