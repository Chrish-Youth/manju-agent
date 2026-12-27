"""One episode, one production queue, bounded resampling and local delivery."""
from __future__ import annotations
import asyncio
import contextvars
import httpx
import json
import re
import time
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from . import repair_focus
from .util import AgentError, safe_error, digest, read_json, write_json, file_hash, canonical
from .diagnostics import fail, from_exception, optional_repair_failed, submission_unknown
from .director_budget import Budget
from .episode_limits import VoiceUsage, check_duration, check_timeline
from .models import DEFAULT_PLANNING_MAX_TOKENS, Plan, Settings, AssetRef, ReferenceLock, Scene, Shot, ShotCharacter
from .character_lock import (enable, bind, cast_item, cast_target, reference_prompt, endpoint_shot, GenerationReferences,
                             single_outfit, same_lock, release_failed_cast)
from .contracts import requirements
from .references import import_asset, resolve, fingerprint
from .acceptance import record, current, adopt_checked, attach, output_sha
from .planning import provider_schema
from .story import require_valid, issues_for
from .workflows import Workflow
from .visual_audit import VisualVerdict, VisualIssue
from . import director_repair
from .judgment import fallback_severity

POLICY="director-v3"
CALL=contextvars.ContextVar("director_call",default=None)

_TECHNIQUE=re.compile(
    r"画风|画法|风格|风$|漫画|动漫|动画|国漫|日漫|美漫|条漫|插画|绘本|卡通|水墨|水彩|油画|工笔|版画|素描|"
    r"厚涂|平涂|赛璐|上色|着色|填色|涂色|色彩|配色|色调|饱和|对比度|线条|线稿|勾线|描边|轮廓|笔触|阴影|明暗|"
    r"写实|比例|头身|颗粒|胶片|留白|像素|扁平|二维|三维|Q版|[23]D|"
    r"\b(?:style|anime|manga|comics?|cartoon|illustration|watercolou?r|ink|oil|sketch|cel|flat|lines?|linework|"
    r"shading|shaded|colou?rs?|colou?ring|palette|tones?|realis(?:m|tic)|proportions?|grain|pixel)\b",re.I)
_SURROUNDINGS=re.compile(
    r"场景|布景|背景|环境|氛围|气氛|营造|室内|室外|户外|光线|灯光|光照|光影|逆光|阳光|暖光|冷光|夕阳|落日|日落|黄昏|"
    r"清晨|傍晚|夜|雨|雪|雾|霓虹|天空|海面|海边|海景|远山|竹林|森林|地平线|云层|街|茶水间|运镜|分镜|构图|"
    r"\b(?:background|backdrop|scene|setting|atmosphere|mood|lighting|lit|sunset|sunrise|dusk|dawn|night|neon|rain|rainy|"
    r"snow|fog|indoors?|outdoors?|interior|exterior|daylight|sunlight|golden hour|warm light|beach|sky|ocean|"
    r"forest|streets?|city|landscape|camera|composition)\b",re.I)


def portrait_style(plan):
    """Pass on only how the episode is drawn, never where, when or in what light.

    The writer puts surroundings in style.atmosphere, which portraits never read.
    Older plans mix both in one text. Places cannot be listed exhaustively, so a
    clause must name a drawing technique, rather than merely avoid known places.
    """
    clauses=[s.strip() for s in re.split(r"[，,。；;！\n]|(?<=\.)\s+",plan.style.get("description","")) if s.strip()]
    kept=[]
    for clause in clauses:
        # 赛博朋克风格的霓虹街头 still names a usable style before its location.
        named=re.match(r".*?(?:风格|画风)",clause)
        for part in (clause,named and named[0]):
            if part and _TECHNIQUE.search(part) and not _SURROUNDINGS.search(part):
                kept.append(part)
                break
    # An unfamiliar style name is better than no style at all.
    return "，".join(kept or [s for s in clauses if not _SURROUNDINGS.search(s)])


def portrait_plan(plan):
    """Use the episode's identity locks with an isolated studio composition."""
    taken={s.scene_id for s in plan.scenes}
    if plan.story_facts:
        taken.update(s.scene_id for s in plan.story_facts.scenes)
    key=next(f"portrait_{i}" for i in range(len(taken)+1) if f"portrait_{i}" not in taken)
    studio=Scene(scene_id=key,description="单人定妆，面部和服装清晰，背景不遮挡人物。")
    style = {"description": portrait_style(plan)} if "description" in plan.style else {}
    return plan.model_copy(update={"scenes":[studio,*plan.scenes],"aspect_ratio":"1:1","style":style})


def portrait_correction(verdict):
    # Only carry structured findings. Free text can invent clothing or repeat rejected scenery.
    if not verdict:
        return ""
    codes={i.get("code") for i in verdict.get("issues",[])}
    fixes=[]
    if "wrong_scene_prop" in codes:
        fixes.append("Use a flat solid light-gray studio sweep edge to edge, without scenery, horizon or objects.")
    if codes & {"extra_subject","missing_subject"} or verdict.get("person_count") not in (1,None):
        fixes.append("Frame one centered bust only, one visible head, no inset or second view.")
    if "wrong_state" in codes or verdict.get("state_passed") is False:
        fixes.append("Match the specified clothing type, color and state exactly. Keep the garment visible.")
    if "identity_mismatch" in codes or verdict.get("identity_passed") is False:
        fixes.append("Restore the requested age, hair and facial features. Preserve the supplied identity if present.")
    if codes & {"distortion","unclear"} or verdict.get("face_visible") is False:
        fixes.append("Keep facial anatomy natural, eyes aligned, face sharp, unobstructed and front-facing.")
    if verdict.get("style_passed") is False:
        fixes.append("Follow the specified art medium and linework exactly.")
    return " "+" ".join(fixes or ["Use a clear frontal waist-up studio portrait with even diffuse light."])


def casting_prompt(plan,character,outfit=None,verdict=None):
    clean=" Clean reference image, no typography, caption, watermark, title, labels or description text."
    single=("One uninterrupted portrait of exactly one person shown once, centered, facing the camera. "
            "One head and one torso, even light, plain neutral backdrop. No split screen, panels, "
            "duplicate faces, multiple views, reflections, furniture or props. ")
    style=(f"{portrait_style(plan)} Match only the drawing, proportions and shading. Keep the neutral "
           "studio backdrop and lighting. Show the requested garment clearly."+portrait_correction(verdict))
    if outfit:
        return (single+"Waist-up view with the outfit and face clearly visible. Preserve Picture 1's original face, "
                "hair and identity. Change only clothing/state: "+outfit.description+" "+outfit.state+". "+style+clean)
    combined=single_outfit(plan,character)
    clothing=(combined.description+" "+combined.state if combined else "simple, fully dressed neutral clothing")
    return (single+"Waist-up, clear face, neutral expression. "+character.appearance+
            " Wearing: "+clothing+". Both shoulders clothed. "+style+clean)


def _settings_values(settings):
    # Normalize typed defaults (e.g. 8 vs 8.0) across JSON save/load.
    normalized=Settings.model_validate(settings.model_dump())
    value=normalized.model_dump()
    if normalized.quality.asr_model and normalized.quality.asr_max_calls:
        from .speech_audit import VERSION as speech_policy
        value["speech_alignment_policy"]=speech_policy
    return value


def production_values(settings):
    # The writer's token budget cannot change an already frozen shot. The
    # shot count limit applies to the whole plan and is checked separately.
    value=_settings_values(settings)
    del value["aliyun"]["shot_plan_max_tokens"],value["limits"]["max_shots"]
    value["autonomy"].pop("max_runtime_seconds",None)
    value["upscale"]=Settings().upscale.model_dump()
    value.pop("speech_alignment_policy",None)
    value["quality"].update(asr_model="",asr_max_calls=0)
    return value


def settings_fingerprint(settings):
    return digest(production_values(settings))


def legacy_settings_fingerprints(settings,store,project):
    """Reconstruct older full hashes using only recorded planning options."""
    value=_settings_values(settings)
    yield digest({**value, "aliyun":{k:v for k,v in value["aliyun"].items() if k!="shot_plan_max_tokens"},
                  "limits":{k:v for k,v in value["limits"].items() if k!="max_shots"}})
    yield digest(value)
    del value["aliyun"]["shot_plan_max_tokens"]
    yield digest(value)
    with store.lock:
        rows=store.db.execute("SELECT DISTINCT json_extract(payload,'$.max_shots'), "
                              "json_extract(payload,'$.shot_plan_max_tokens') FROM jobs "
                              "WHERE project_id=? AND kind='story'",(project,)).fetchall()
    for count,tokens in rows:
        if not isinstance(count,int):continue
        value["limits"]["max_shots"]=count
        if tokens is None:
            value["aliyun"].pop("shot_plan_max_tokens",None)
            yield digest(value)
        value["aliyun"]["shot_plan_max_tokens"]=DEFAULT_PLANNING_MAX_TOKENS if tokens is None else tokens
        yield digest(value)


def matches_snapshot(store,settings,plan,report,*,inputs=None):
    if not report or report.get("snapshot_hash")!=digest(plan.model_dump()):return False
    try:settings.validate_plan(plan,check_dimensions=True)
    except AgentError:return False
    from .review_scope import ReviewInputs
    inputs=inputs or ReviewInputs(store.path.parent.parent,settings)
    saved=report.get("settings_hash")
    if not (saved==inputs.scopes["full"] or saved in legacy_settings_fingerprints(settings,store,plan.project_id)):
        return False
    if report.get("settings_scopes"):
        recorded=report["settings_scopes"].get("workflows")
        try:
            if not recorded or recorded!=digest(inputs.manifest(plan,report)):
                return False
        except (AgentError, OSError, ValueError, TypeError, KeyError):
            return False
    return True


def status(store,project):
    with store.lock:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='director_runs'").fetchone():return None
        row=store.db.execute("SELECT report FROM director_runs WHERE project=?",(project,)).fetchone()
        return json.loads(row[0]) if row else None


class LineChunk(BaseModel):
    model_config=ConfigDict(extra="forbid")
    line_id: str
    text: str = Field(min_length=1,max_length=600)


class SplitSegment(BaseModel):
    model_config=ConfigDict(extra="forbid")
    character_ids: list[str] = Field(max_length=30)
    dialogue_ids: list[str] = Field(default_factory=list,max_length=30)
    event_ids: list[str] = Field(default_factory=list,max_length=30)
    duration: float = Field(gt=0,le=30,allow_inf_nan=False)
    action: str | None = Field(default=None,max_length=6000)
    positive_prompt: str | None = Field(default=None,min_length=1,max_length=6000)
    video_prompt: str | None = Field(default=None,max_length=6000)
    framing: str | None = Field(default=None,max_length=200)
    line_chunks: list[LineChunk] = Field(default_factory=list,max_length=30)


class Proposal(BaseModel):
    model_config=ConfigDict(extra="forbid")
    action: Literal["generate_look","adopt","repair_image","repair_tail","repair_video","repair_upscale","supplement_evidence","use_source_video","split_shot","stop"]
    target_id: str
    candidate_id: str | None = None
    reason: str = Field(min_length=1,max_length=1500)
    evidence_ids: list[str] = Field(min_length=1,max_length=20)
    recipe: Literal["original_basis","restore_subject","restore_identity","restore_state","restore_scene_prop","restore_geometry","match_reference","align_facts","reduce_motion","retry_upscale","crop_review","split_capacity","split_duration","valid_pass","original_video","stop"]
    replacement_prompt: str | None = Field(default=None,min_length=1,max_length=6000)
    segments: list[SplitSegment] = Field(default_factory=list,max_length=6)


class Director:
    def __init__(self,production,*,decide_provider=None,review_provider=None):
        self.p=production;self.root=production.root;self.store=production.store
        self.decide_provider=decide_provider;self.review_provider=review_provider
        self.plan=None;self.budget=None;self.directory=None;self.report={}
        self.gpu=asyncio.Semaphore(1);self.edit=asyncio.Semaphore(1)
        self.original_call=getattr(production.aliyun,"_director_original_call",production.aliyun.call)
        self.production_settings=production.settings.model_copy(deep=True)
        self.video_acceptances={}
        self.redraw_after_video={}
        self.voice_usage=VoiceUsage()

    def stop_check(self):
        marker=self.root/"projects"/self.plan.project_id/"cancel.request"
        if self.report.get("result_state") not in {"paused","stopped"} and marker.exists():
            paused=marker.read_text(encoding="utf-8").strip()=="pause"
            self.persist(stage="paused" if paused else "stopped",result_state="paused" if paused else "stopped")
        if self.report.get("result_state") in {"paused","stopped"}:
            fail("director_stopped","已停止后续派发，保留已有结果",actions=["resume"])

    def persist(self,**changes):
        self.report.update(changes)
        if "remaining_problems" in changes:
            from .review_scope import basis
            self.report.pop("retained_reviews",None)
            self.report["review_basis"]=basis(self.report)
            self.report["review_delivery"]=self.report.get("settings_scopes",{}).get("delivery")
        self.report.update(policy=POLICY,budget=self.budget.snapshot(),updated=time.time())
        if self.report.get("repair_attempts") is None:
            self.report["repair_attempts"]={}
        self.report["repair_summary"]=director_repair.statistics(self.report)
        if self.p.validation_budget:self.report["validation_budget"]=self.p.validation_budget.snapshot()
        with self.store.lock,self.store.db:
            self.store.db.execute("INSERT INTO director_runs VALUES(?,?) ON CONFLICT(project) DO UPDATE SET report=excluded.report",(self.plan.project_id,canonical(self.report)))
            write_json(self.directory/"state.json",self.report)

    def install(self,p):
        p.dispatch_block=None
        p.aliyun._director_original_call=self.original_call
        p.director=self
        p.comfy.stop_check=self.stop_check
        p.comfy.on_submitted=lambda jid,pid:self.budget.submitted("job:"+jid+":"+str(max(1,p.store.get(jid)["attempts"])),{"prompt_id":pid,"stage":"accepted_by_comfy"})
        p.settings=p.settings.model_copy(deep=True)
        p.settings.quality.enabled=False;p.settings.quality.video_enabled=False
        p.settings.upscale.enabled=False
        p.aliyun.validation_mode = p.validation_budget is not None
        def retry_charge(request,number):
            self.stop_check()
            key=(CALL.get() or {}).get("key","request")+":retry:"+request+":"+str(number)
            self.budget.reserve(key,{"model":1})
            self.budget.submitted(key,{"network_retry":number})
        p.aliyun.retry_charge=retry_charge
        p.gpu_slot=self.gpu;p.edit_slot=self.edit
        def metered(**kw):
            self.stop_check()
            ctx=CALL.get() or {"key":"unscoped:"+digest(kw),"parent":None}
            key=ctx["key"]+":"+digest(kw)
            if ctx.get("external")!="tts":self.budget.reserve(key,{"model":1},parent=ctx.get("parent"))
            if ctx.get("external")!="tts":self.budget.submitted(key,{"stage":"dispatch"})
            response=self.original_call(**kw)
            if ctx.get("external")!="tts":self.budget.submitted(key,{"request_id":response.get("request_id"),"usage":response.get("usage",{})})
            return response
        p.aliyun.call=metered
        if self.decide_provider and self.review_provider:p.aliyun.ready=lambda *args:None

    def validate_scope(self,plan):
        if plan.project_id!=self.plan.project_id or digest(plan.model_dump())!=self.report["snapshot_hash"]:
            fail("director_snapshot_mixed","执行分镜不属于当前制作版本")
        require_valid(plan)

    def check_shot_timing(self, durations):
        # Called on the director's event loop, before expensive video work.
        self.shot_seconds.update(durations)
        try:
            check_timeline(self.production_settings.limits.max_project_seconds, self.shot_seconds)
        except AgentError as exc:
            self.duration_problem=exc
            raise

    async def repaired_image(self,p,plan,shot,original,wf,refs,index,verdict,*,previous=None,replace_video=False,
                             checked=None,stage="image"):
        base=p.store.get(original)["payload"]
        kind="end_frame" if p.store.get(original)["kind"]=="end_frame" else "image_candidate"
        prompt=(base["prompt"]+portrait_correction(verdict) if stage=="outfit" else
                director_repair.image_prompt(plan,shot,base["prompt"],verdict,tail=kind=="end_frame"))
        compiled=reference_prompt(plan,shot,prompt,refs,stage=kind)
        if checked and previous is None:
            previous=checked["binding"]["job_id"]
        prior=p.store.get(previous)["payload"] if previous else base
        if compiled==prior.get("compiled_prompt",prior["prompt"]):
            return None
        payload={**base,"prompt":prompt,"compiled_prompt":compiled,
                 "seed":(base["seed"]+index*104729)%(2**63-1),"redraw":index,"repair_basis_job":original}
        if replace_video:payload["replace_video"]=shot.video_generation
        cid=p.ensure(plan.project_id,self.report["snapshot_hash"][:20],kind,shot.shot_id,payload,[original])
        if stage=="outfit" and not p.store.reusable(cid):
            from .casting_queue import check_pending_look
            check_pending_look(self.store,plan.project_id,shot.shot_id,p.store.get(original)["payload"])
            if shot.characters:
                check_pending_look(self.store,plan.project_id,shot.characters[0].character_id)
        attach(p.store,cid,original)
        def generate(directory):
            if p.simulated and not p.cloud:
                from .text_contracts import composite_result
                return composite_result(p.image_provider(shot.model_copy(update={"positive_prompt":payload["compiled_prompt"]}),directory),shot.text_requirements,directory,p.settings.media.font_file)
            return p.render_image(plan,shot,cid,wf,prompt,payload["seed"],directory,refs=refs)
        await self.execute_candidate(p,shot,stage,checked,cid,generate,previous=previous,
                                     origin="video" if replace_video else stage,external=None if p.simulated else "comfy")
        return cid

    async def image_stage(self,p,plan,shot,jid,wf,refs):
        from .keyframe_edit import report_identity
        from .visual_audit import VERSION
        review_id,_=report_identity(self.root,p.store,p.settings,plan,shot,jid)
        saved=p.store.keyframe_edit(review_id)
        if saved and saved.get("policy")==POLICY and saved.get("status") in {"accepted_agent","accepted_defective"}:
            adopted=p.store.assessment(saved.get("assessment",{}).get("token",""))
            if (current(p.store,adopted) and saved["selected_job"]==adopted["binding"]["job_id"]
                    and adopted["status"]==saved["status"] and adopted["evidence"].get("verdict")):
                if adopted["status"]=="accepted_defective":
                    from .director_review import unresolved_review
                    unresolved_review(p,plan,{"source_job":saved["selected_job"],
                        "source_sha256":adopted["binding"]["output_sha256"],"context":{"stage":"image"}},None)
                    self.warn(shot,"image",adopted["evidence"].get("reason") or "沿用已采用的关键帧，待复看。",
                              saved["selected_job"],adopted["evidence"])
                    self.remember_stage(shot,"image",saved["selected_job"],adopted)
                    return saved["selected_job"],saved
                review_job=adopted["evidence"]["review_job"]
                reviewed=p.store.get(review_job)["payload"]
                policy=reviewed["policy"]
                from .director_review import review_inputs, unresolved_review
                basis=review_inputs(self,p,plan,shot,saved["selected_job"],"image")[3]
                if (reviewed["source_job"]==saved["selected_job"] and reviewed["source_sha256"]==adopted["binding"]["output_sha256"]
                        and policy["version"]==VERSION and reviewed["context"]["visual_contract"]==basis
                        and policy["model"]==self.production_settings.quality.vision_model and policy["host"]==p.settings.aliyun.base_url
                        and policy["sampling"]==self.production_settings.quality.video_sampling.model_dump()
                        and p.store.reusable(review_job)):
                    unresolved_review(p,plan,reviewed,review_job)
                    self.remember_stage(shot,"image",saved["selected_job"],adopted)
                    return saved["selected_job"],saved
        async def repair(index,checked):
            return await self.repaired_image(p,plan,shot,jid,wf,refs,index,checked["evidence"]["verdict"],checked=checked)
        selected,accepted=await self.check_stage(p,plan,shot,jid,"image",generate=repair)
        return self.save_image_adoption(p,plan,shot,jid,selected,accepted)

    def save_image_adoption(self,p,plan,shot,jid,selected,accepted):
        from .keyframe_edit import report_for
        report=report_for(self.root,p.store,p.settings,plan,shot,jid,selected)
        actor="user" if accepted["status"]=="accepted_manual" else "agent"
        report.update(status=accepted["status"],selected_job=selected,selected_sha256=output_sha(p.store,selected),automatic_check="unchanged" if actor=="user" else "failed" if accepted["status"]=="accepted_defective" else "passed",assessment=accepted,actor=actor,policy=POLICY)
        report["decisions"].append({"actor":actor,"job_id":selected,"evidence":accepted["evidence"]})
        p.store.put_keyframe_edit(plan.project_id,shot.shot_id,report)
        return selected,report

    async def tail_stage(self,p,plan,shot,jid,wf,end_shot,refs,prompt):
        async def repair(index,checked):
            return await self.repaired_image(p,plan,end_shot,jid,wf,refs,index,checked["evidence"]["verdict"],
                                             checked=checked,stage="tail")
        return await self.check_stage(p,plan,end_shot,jid,"tail",generate=repair if wf or (p.cloud and refs) else None)

    async def video_stage(self,p,plan,shot,jid,handler):
        async def repair(index,checked):
            base=p.store.get(jid)["payload"]
            legacy = base.get("provider") == "aliyun" and "video_prompt_version" not in base
            if legacy:
                from .cloud_generation import video_prompt
                old_prompt = base["prompt"]
                clean = video_prompt(plan, shot, base["performance"]["dialogue"], p.cloud.spec.audio_mode)
                base = {**base, "prompt": clean, "video_prompt_version": 2}
            prompt,targets=director_repair.video_prompt(shot,base,checked["evidence"]["verdict"])
            repair_focus.check_sampling(self.production_settings,shot,base["duration"],targets,24)
            cp={**base,"prompt":prompt,"repair_checks":targets,"seed":(base["seed"]+index*104729)%(2**63-1),
                "redraw":index,"repair_basis_job":jid}
            if legacy:
                # Compare the same repair instructions against the original base video.
                previous = old_prompt + prompt.removeprefix(clean)
                cp = p.cloud.video_binding(self.report["snapshot_hash"][:20], previous, cp, "video_candidate")
            deps=[jid]
            if base.get("last_frame_sha256"):
                deps.extend(row[0] for row in p.store.db.execute(
                    "SELECT dependency FROM dependencies WHERE job_id=?",(jid,)).fetchall()
                    if p.store.get(row[0])["kind"] in {"end_frame","end_frame_asset"})
            cid=p.ensure(plan.project_id,self.report["snapshot_hash"][:20],"video_candidate",shot.shot_id,cp,deps)
            for dep in deps:attach(p.store,cid,dep)
            await self.execute_candidate(p,shot,"video",checked,cid,lambda directory:handler(directory,cid,candidate_payload=cp))
            if p.cloud and p.cloud.spec.native:
                p.native_donors[shot.shot_id].append(cid)
            return cid
        return await self.check_stage(p,plan,shot,jid,"video",generate=repair)

    def warn(self,shot,stage,reason,job=None,evidence=None,route="stop"):
        item=director_repair.warning(stage,job,reason,evidence or {},route)
        self.report.setdefault("shot_warnings",{}).setdefault(shot.shot_id,{})[stage]=item

    async def execute_candidate(self,p,shot,stage,checked,job,handler,*,origin=None,previous=None,external="comfy"):
        """Persist the link at dispatch, including failed jobs. Replays share the job ID."""
        state=p.store.get(job)["state"]
        if (not checked or p.store.reusable(job,invalidate=False)
                or state in {"submitting","queued","running","validating","unknown"}
                or (state=="failed" and not p.retry_failed)):
            return await p.execute(job,handler,p.gpu_slot,external=external)
        previous=previous or checked["binding"]["job_id"]
        old,new=(self.store.get(j)["payload"] for j in (previous,job))
        recipe="rebuild_opening" if stage=="image" else "correct_motion" if stage=="video" else "repair_"+stage
        entry=director_repair.candidate(self.report,shot,stage,origin or stage,job,recipe,checked,job,
                                        previous=previous,inputs=(old,new))
        entry["outcome"]="generating"
        try:
            await p.execute(job,handler,p.gpu_slot,external=external)
        except Exception as exc:
            state=self.store.get(job)["state"]
            if p.cloud and isinstance(exc,AgentError) and exc.problem["code"]=="director_stopped":
                # Stopping the local poll does not cancel the accepted cloud job.
                entry["outcome"]="generating" if state in {"queued","running"} else "not_submitted"
            elif submission_unknown(exc) and exc.problem["evidence"].get("job_id",job)!=job:
                entry["outcome"]="not_submitted"
            else:
                entry["outcome"]="submission_unknown" if submission_unknown(exc) or state=="unknown" else "generation_failed"
            self.persist()
            raise
        entry["outcome"]="awaiting_review"
        self.persist()

    def before_execute(self,p,job,external,attempt,*,recovering=False):
        self.stop_check()
        key="job:"+job["job_id"]+":"+str(attempt)
        gpu=job["kind"] in {"image","image_candidate","look_candidate","end_frame","video","video_candidate","upscale"}
        if gpu and not p.cloud and not p.simulated and p.validation_budget is None and attempt>job["attempts"] and not job["prompt_id"]:
            from .capabilities import require_job
            require_job(self,p,job)
        parent=None
        if gpu:
            existing=next((r for r in self.budget.rows() if r["key"]==key),None)
            if existing:
                parent=existing["parent"]
            else:
                costs={"gpu":1}
                if job["payload"].get("redraw") and not (p.cloud and "casting_decision" in job["payload"]):
                    costs["repair"]=1
                self.budget.reserve(key,costs,shot=job["logical_id"],
                                    problem=job["logical_id"]+":"+job["kind"])
        elif external=="asr":
            # Claim funding before begin() increments billed-attempt counters.
            key="asr:"+job["job_id"]+":"+str(attempt)
            self.budget.reserve(key,{"model":1})
        elif external=="tts" or job["kind"]=="tts":
            self.voice_usage.admit(self.budget,key,job["logical_id"],len(job["payload"]["text"]),
                                   self.production_settings.aliyun.max_tts_characters_per_run,
                                   recovering=recovering)
        self.persist(stage=job["kind"],current_target=job["logical_id"])
        p.store.event(job["job_id"],{"type":"director_attempt","attempt":attempt,"snapshot_hash":self.report["snapshot_hash"],"stage":job["kind"],"budget_key":key,"parent":parent})
        return CALL.set({"key":key,"parent":parent,"external":external})

    def after_execute(self,job,external,attempt,result):
        key="job:"+job["job_id"]+":"+str(attempt)
        if external=="tts" or job["kind"] in {"tts","image","image_candidate","look_candidate","end_frame","video","video_candidate","upscale"}:
            self.budget.submitted(key,{"prompt_id":self.store.get(job["job_id"])["prompt_id"],"simulated":self.p.simulated,"files":result["files"]})

    def remember_stage(self,shot,stage,jid,assessment):
        self.report.setdefault("stage_results",{}).setdefault(shot.shot_id,{})[stage]={"job_id":jid,"assessment":assessment["token"],"sha256":output_sha(self.store,jid)}
        director_repair.clear_resolved(self.report,shot.shot_id,stage,assessment)
        for entry in self.report.get("repair_attempts",{}).values():
            if entry["shot_id"]==shot.shot_id and entry["stage"]==stage and entry["origin_stage"]==stage:
                entry["adopted"]=entry["candidate_job"]==jid
        if assessment.get('evidence',{}).get('human_review'):
            self.report.setdefault('human_resolutions',{}).setdefault(shot.shot_id,{})[stage]={'status':'accepted_manual','assessment':assessment['token'],'job_id':jid,'sha256':output_sha(self.store,jid)}
        else:self.report.get('human_resolutions',{}).get(shot.shot_id,{}).pop(stage,None)
        self.persist()

    async def review(self,p,plan,shot,jid,stage,*,supplement=0,parent=None,refs_override=None,context_extra=None,prior_issues=()):
        from .director_review import review
        return await review(self,p,plan,shot,jid,stage,supplement=supplement,parent=parent,refs_override=refs_override,context_extra=context_extra,prior_issues=prior_issues)

    async def check_stage(self,p,plan,shot,jid,stage,*,generate=None,refs_override=None,context_extra=None):
        from .human_review import approved
        self.stop_check()
        casting=stage in {"identity","outfit"}
        human=None if casting else approved(self,p,plan,shot,jid,stage,context_extra)
        if human:
            self.remember_stage(shot,stage,jid,human)
            return jid,human
        candidates=[]
        best=None
        best_coverage=None
        interrupted=""
        limit=min(2,self.budget.policy["max_repairs_per_shot"]) if generate else 0
        if casting and p.cloud and generate:
            limit = min(2, self.budget.policy["max_cast_candidates"] - 1)
        elif stage=="identity":
            limit=min(limit,self.budget.policy["max_cast_candidates"]-1)
        for index in range(limit+1):
            try:
                verdict,checked=await self.review(p,plan,shot,jid,stage,refs_override=refs_override,context_extra=context_extra)
            except (AgentError,httpx.TransportError,OSError,ValueError) as exc:
                self.stop_check()
                entry=self.report["repair_attempts"].get(jid)
                if entry:
                    entry["outcome"]="submission_unknown" if submission_unknown(exc) else "review_incomplete"
                # Only known, inconclusive replies can become an unverified warning.
                if submission_unknown(exc) or not isinstance(exc,AgentError):
                    raise
                if candidates and exc.problem["code"]=="invalid_visual_output":
                    if casting:
                        candidates.append((director_repair.priority({}),jid,{},"候选审片无有效结论"))
                    break
                if exc.problem["code"] not in {"director_review_invalid","director_review_truncated","evidence_review_limit"}:
                    raise
                reason="审片未完成，保留当前素材。"+safe_error(exc)[:240]
                if candidates:
                    interrupted="。后续候选审片未完成。"+safe_error(exc)[:160]
                    if casting:
                        candidates.append((director_repair.priority({}),jid,{},reason))
                else:
                    candidates.append((director_repair.priority({}),jid,{},reason))
                break
            # The last review can finish after a pause, with no later job to
            # observe the marker. Keep its receipt, but do not adopt or advance.
            self.stop_check()
            director_repair.compare(self.report,shot,stage,jid,checked)
            if verdict["decision"]=="pass":
                accepted=adopt_checked(p.store,checked,evidence={"stage":stage,"policy":POLICY})
                self.remember_stage(shot,stage,jid,accepted)
                return jid,accepted
            reason=verdict["summary"] or "当前候选未通过视觉审查"
            candidates.append((director_repair.priority(verdict),jid,checked["evidence"],reason))
            if best is None or director_repair.improved(best[2]["verdict"],verdict):
                best=candidates[-1]
                best_coverage=self.report.get("review_coverage",{}).get(shot.shot_id,{}).get(stage)
            if index==limit or (verdict["decision"]=="uncertain" and not casting):
                break
            if not casting and not director_repair.retry(self,plan,shot,stage,candidates):
                break
            try:
                next_job=await generate(index+1,checked)
                if not next_job:
                    interrupted="（重绘提示未改变，已停止重试。）"
                    break
                jid=next_job
            except AgentError as exc:
                self.stop_check()
                if not optional_repair_failed(exc):
                    raise
                interrupted="（返工未完成，"+safe_error(exc)[:160]+"）"
                break
        _,jid,evidence,reason=best or candidates[0]
        if best_coverage:
            self.report["review_coverage"][shot.shot_id][stage]=best_coverage
        reason+=interrupted
        if casting:
            fail("director_visual_blocked",reason,category="generation_content",
                 evidence={**evidence,"candidate_job":jid,"portrait_jobs":[entry[1] for entry in candidates]})
        verdict = evidence.get("verdict", {})
        if stage=="video" and verdict.get("unexpected_overlay"):
            image=self.report["stage_results"][shot.shot_id]["image"]
            frame=p.store.assessment(image["assessment"])
            if (not current(p.store,frame) or frame["binding"]["job_id"] != image["job_id"]
                    or image["job_id"] != p.store.get(jid)["payload"]["keyframe_job"]):
                fail("review_keyframe_stale","本镜关键帧缺失或采用记录已失效。",category="review_inconclusive")
            self.warn(shot,stage,reason+" 已改用本镜关键帧运镜，请复看。",jid,evidence,"fallback_image")
            return None,None
        route="repair_image" if stage=="video" and shot.shot_id in self.redraw_after_video else "stop"
        self.warn(shot,stage,reason,jid,evidence,route)
        if stage=="video" and director_repair.defects(verdict) & {"identity_mismatch","missing_subject","extra_subject"}:
            image=self.report["stage_results"][shot.shot_id]["image"]
            if p.store.assessment(image["assessment"])["status"] in {"accepted_agent","accepted_manual"}:
                return None,None
        accepted=record(p.store,jid,requirements(plan,shot,stage),POLICY,scope=stage+"_fallback",
                        status="accepted_defective",actor="agent",
                        evidence={**evidence,"automatic_fallback":True,"requires_review":True,
                                  "fallback_severity":fallback_severity(evidence.get("verdict",{})),"reason":reason})
        self.remember_stage(shot,stage,jid,accepted)
        return jid,accepted


    async def casting(self):
        from .character_lock import validate_identity_groups
        validate_identity_groups(self.plan)
        from .casting_queue import audition, wait_for_user
        from .director_review import PRIMARY_AUDITION
        p=self.p;plan=self.plan
        self.report.pop("pending_casting",None)
        self.report["pending_castings"]=[]
        self.report.pop("casting_problems",None)
        unresolved=[]
        for identity in plan.visual_identities:
            members=[c for c in plan.characters if c.visual_identity_id==identity.visual_identity_id]
            if not members:
                continue
            if plan.production_strategy=="autonomous":
                for c in members:
                    if len(members)>1 and not c.shared_identity_confirmed:
                        explicit=any(set(i.entity_ids)>={m.character_id for m in members} and i.relation=="same_face" and i.provenance.basis=="explicit" for i in plan.story_facts.identity_relations)
                        from .story import identity_proposals
                        explicit=explicit or any(set(g["entity_ids"])>={m.character_id for m in members} for g in identity_proposals(plan.story_facts))
                        if not explicit:fail("director_identity_ambiguous","没有明确同脸证据，不能自主确认共享")
                        c.shared_identity_confirmed=True
                        c.shared_identity_actor="agent"
                        c.shared_identity_evidence={"policy":POLICY,"source_sha256":plan.story_facts.source_sha256,"relation":"explicit_same_face"}
                        self.report.setdefault("shared_identity_decisions",[]).append({"character_id":c.character_id,"actor":"agent","identity":identity.visual_identity_id,"source_sha256":plan.story_facts.source_sha256})
            if identity.reference_lock:
                cast_item(self.root,self.store,plan,members[0],identity.reference_lock)
            else:
                c=members[0]
                target=identity.visual_identity_id
                combined=single_outfit(plan,c)
                context={"appearance":c.appearance,"casting_audition":PRIMARY_AUDITION}
                if combined:
                    context.update(outfit=combined.description,state=combined.state)
                did=digest([target,context,plan.style])
                jid,shot,portrait=await self.generate_look(c,None,did,0)
                async def retry_identity(index,checked):
                    candidate,_,_=await self.generate_look(c,None,did,index,checked=checked)
                    return candidate
                try:
                    selected,assessment=await self.check_stage(p,portrait,shot,jid,"identity",
                        refs_override={},context_extra=context,
                        generate=retry_identity)
                except AgentError as exc:
                    if exc.problem["code"]!="director_visual_blocked":raise
                    jid=exc.problem["evidence"]["candidate_job"]
                    audition(self,c,None,jid,problem=exc.problem)
                    unresolved.append({"job_id":jid,"problem":exc.problem})
                    continue
                if not selected:
                    continue
                description=c.appearance+(" · "+combined.description+" "+combined.state if combined else "")
                ref=await self.import_checked(selected,"character",target,c.name,description,assessment,character=c)
                if plan.production_strategy=="casting_confirm":
                    audition(self,c,None,selected,reference=ref,assessment=assessment)
                    continue
                identity.reference_lock=ReferenceLock(reference=ref,sha256=output_sha(self.store,selected),
                    confirmed_at=time.time(),actor="agent",policy=POLICY,evidence={"assessment":assessment["token"],
                    "source_job":selected,"cast_target":cast_target(plan,c)})
                if combined and not combined.reference_lock:
                    combined.reference_lock=identity.reference_lock.model_copy(deep=True)
                self.save_snapshot()
            if (plan.production_strategy=="casting_confirm" and len(members)>1
                    and not all(c.shared_identity_confirmed for c in members)):
                fail("director_casting_confirmation","共享关系仍需用户确认",actions=["confirm_casting"])
            self.save_snapshot()
        wait_for_user(self)
        if unresolved:
            fail("director_casting_unresolved","人物定妆候选未达到要求",category="generation_content",
                 actions=["supplement_casting"],evidence={"candidates":unresolved})
        for c in plan.characters:
            identity=next(i for i in plan.visual_identities if i.visual_identity_id==c.visual_identity_id)
            if not identity.reference_lock:
                continue
            for outfit in c.outfits:
                if same_lock(identity.reference_lock,outfit.reference_lock):
                    continue
                if outfit.reference_lock:cast_item(self.root,self.store,plan,c,outfit.reference_lock,outfit);continue
                target=c.character_id+"_"+outfit.outfit_id
                did=digest([target,identity.reference_lock.sha256,outfit.description,outfit.state])
                jid,shot,portrait=await self.generate_look(c,outfit,did,0)
                refs={c.character_id:cast_item(self.root,self.store,plan,c,identity.reference_lock)}
                actual_refs=resolve(self.root,self.store,[identity.reference_lock.reference.model_copy(update={"target_id":c.character_id})],media_type="image")
                wf=p.image_workflows[shot.shot_id]
                async def repair_outfit(index,checked):
                    return await self.repaired_image(p,portrait,shot,jid,wf,actual_refs,index,checked["evidence"]["verdict"],
                                                     checked=checked,stage="outfit")
                try:
                    selected,assessment=await self.check_stage(p,portrait,shot,jid,"outfit",refs_override=refs,context_extra={"outfit":outfit.description,"state":outfit.state},generate=repair_outfit)
                except AgentError as exc:
                    if exc.problem["code"]!="director_visual_blocked":raise
                    jid=exc.problem["evidence"]["candidate_job"]
                    audition(self,c,outfit,jid,problem=exc.problem)
                    unresolved.append({"job_id":jid,"problem":exc.problem})
                    continue
                if not selected:
                    continue
                origin={"asset_id":identity.reference_lock.reference.asset_id,"version":identity.reference_lock.reference.version,"sha256":identity.reference_lock.sha256}
                ref=await self.import_checked(selected,"outfit",target,c.name+" · "+outfit.outfit_id,outfit.description+" "+outfit.state,assessment,origin,character=c,outfit=outfit)
                if plan.production_strategy=="casting_confirm":
                    audition(self,c,outfit,selected,reference=ref,assessment=assessment)
                    continue
                outfit.reference_lock=ReferenceLock(reference=ref,sha256=output_sha(self.store,selected),confirmed_at=time.time(),actor="agent",policy=POLICY,evidence={"assessment":assessment["token"],
                    "source_job":selected,"cast_target":cast_target(plan,c,outfit)})
                self.save_snapshot()
        wait_for_user(self)
        if unresolved:
            fail("director_casting_unresolved","服装定妆候选未达到要求",category="generation_content",
                 actions=["supplement_casting"],evidence={"candidates":unresolved})
        await self.prepare_constraints()
        self.plan,_=bind(self.root,self.store,self.plan);self.save_snapshot()

    def reference_count(self,shot,selector=None):
        selector=selector or GenerationReferences(self.root,self.store,self.plan)
        return len(selector.for_shot(shot))

    async def prepare_constraints(self,only=None,actual_seconds=None):
        selector=GenerationReferences(self.root,self.store,self.plan)
        for shot in list(self.plan.shots):
            if only and shot.shot_id!=only:continue
            count=self.reference_count(shot,selector)
            uses_video=self.report.get("motion_mode")!="static_comic_camera" and shot.workflow_kind!="text_to_image"
            tail_count=1+self.reference_count(endpoint_shot(self.plan,shot,end=True),selector) if uses_video and shot.video_mode=="first_last" and not shot.end_frame else 0
            seconds=(actual_seconds or {}).get(shot.shot_id,shot.estimated_duration_seconds)
            max_seconds=(self.production_settings.comfyui.max_video_seconds if uses_video
                         else self.production_settings.limits.max_project_seconds)
            if self.p.cloud and uses_video:
                max_seconds = self.p.cloud.client.max_seconds
            duration_over=uses_video and seconds>max_seconds
            if count<=3 and tail_count<=3 and not duration_over:continue
            if self.store.has_pending_cloud_shot(self.plan.project_id,shot.shot_id):
                from .util import UnknownSubmission
                raise UnknownSubmission("原镜头仍有待核对的云端任务，请先对账后再拆镜。")
            cause="duration" if duration_over else "reference_capacity"
            observation={"stage":"constraints","target_id":shot.shot_id,"candidate_id":None,"evidence_ids":[digest(shot.model_dump()),self.report["snapshot_hash"]],"constraint":{"cause":cause,"image_inputs":count,"tail_inputs":tail_count,"duration":seconds,"max_seconds":max_seconds,"shot":shot.model_dump()},"dialogue":[d.model_dump() for d in self.plan.dialogue if d.line_id in shot.dialogue_ids],"story_facts":self.plan.story_facts.model_dump(),"immutable_constraints":["original_cast_coverage","dialogue_content_order","key_events","identity_locks","story_facts"]}
            did=digest(observation)
            self.budget.reserve("split:"+did,{"repair":1},shot=shot.shot_id,problem=self.budget.origin(shot.shot_id)+":"+cause)
            from .director_split import split
            schema=provider_schema(Proposal,exclude=set(Proposal.model_fields)-{"segments"})
            ctx=CALL.set({"key":"split:"+did})
            try:
                value,_=await asyncio.to_thread(self.p.aliyun.structured_stage,self.directory/"splits"/did,
                    "split","仅拆分指定镜头以满足时长或参考上限。保持事件、人物和原句顺序。长句逐字分段使用 line_chunks，整句使用 dialogue_ids，两者互斥。"+json.dumps(schema,ensure_ascii=False),
                    json.dumps(observation,ensure_ascii=False),schema)
            finally:CALL.reset(ctx)
            parts=[SplitSegment.model_validate(part).model_dump(exclude_none=True) for part in value["segments"]]
            for part in parts:
                if not part["line_chunks"]:part.pop("line_chunks")
            candidate=split(self.plan,shot.shot_id,parts,max_seconds)
            self.production_settings.validate_plan(candidate)
            hard=issues_for(candidate,semantic=False)
            if hard:fail("director_split_constraints","拆镜违反连续性或剧情约束",evidence={"issues":hard})
            if any(self.reference_count(s)>3 or (uses_video and s.video_mode=="first_last" and not s.end_frame and 1+self.reference_count(endpoint_shot(candidate,s,end=True))>3) for s in candidate.shots if s.shot_id.startswith(shot.shot_id+"_p")):fail("director_split_capacity","拆镜仍超过关键帧或尾帧参考能力，未丢参考")
            # Independent whole-plan semantics, not the director's own assertion.
            from .story import SemanticReview, requirements as semantic_requirements
            folder=self.directory/"decisions"/did/"split-review"
            schema=provider_schema(SemanticReview,exclude={"requirements_hash","actor","model","policy"})
            ctx=CALL.set({"key":"split-review:"+did,"parent":None})
            try:
                value,_=await asyncio.to_thread(self.p.aliyun.structured_stage,folder,"split-semantic-review","独立审查拆镜是否保持原故事事实、人物身份、所有出场对象、对白逐字顺序、关键事件及相互作用。分段不能省略剧情、错误换装/归属或把同时交互改成不同事件。未能判断 uncertain，矛盾 blocked；仅无发现问题 pass。JSON schema："+json.dumps(schema,ensure_ascii=False),json.dumps({"before":self.plan.model_dump(),"after":candidate.model_dump()},ensure_ascii=False),schema)
            finally:CALL.reset(ctx)
            review=SemanticReview.model_validate(value|{"requirements_hash":semantic_requirements(candidate),"actor":"cloud_reviewer","model":self.production_settings.aliyun.llm_model})
            candidate.semantic_review=review
            require_valid(candidate)
            if any(self.reference_count(s)>3 for s in candidate.shots if s.shot_id.startswith(shot.shot_id+"_p")):fail("director_split_capacity","拆镜仍不满足真实输入容量")
            self.plan=candidate;self.save_snapshot()

    async def generate_look(self,c,outfit,did,index,*,checked=None):
        self.p.bind_project(self.plan.project_id)
        p=self.p;plan=portrait_plan(self.plan)
        identity=next(i for i in plan.visual_identities if i.visual_identity_id==c.visual_identity_id)
        refs=[]
        if outfit:
            refs=resolve(self.root,self.store,[identity.reference_lock.reference.model_copy(update={"target_id":c.character_id})],media_type="image")
        prompt=casting_prompt(plan,c,outfit,checked["evidence"]["verdict"] if checked else None)
        clothing=outfit or single_outfit(plan,c)
        shot=Shot(shot_id=("look_"+digest([c.character_id,outfit.outfit_id if outfit else None])[:16]),
                  scene_id=plan.scenes[0].scene_id,
                  characters=[ShotCharacter(character_id=c.character_id,outfit_id=clothing.outfit_id if clothing else None)],
                  positive_prompt=prompt,seed=int(digest([c.character_id,did,index])[:12],16),
                  framing="单人正面半身定妆照，人物只出现一次，面部和衣着清晰")
        wf=None if p.simulated or p.cloud else Workflow(p.settings.local_path(self.root,p.settings.comfyui.reference_image_workflow if refs else p.settings.comfyui.image_workflow))
        if wf:await p.preflight(wf)
        if outfit:p.image_workflows[shot.shot_id]=wf
        payload={"prompt":prompt,"compiled_prompt":reference_prompt(plan,shot,prompt,refs) if refs else prompt,"refs":fingerprint(refs),"seed":shot.seed,"aspect_ratio":plan.aspect_ratio,"megapixels":p.settings.comfyui.megapixels,"workflow_hash":wf.hash if wf else "simulated","casting_decision":did,"redraw":index}
        jid=p.ensure(plan.project_id,self.report["snapshot_hash"][:20],"look_candidate",shot.shot_id,payload)
        if not p.store.reusable(jid):
            from .casting_queue import check_pending_look
            check_pending_look(self.store,plan.project_id,shot.shot_id,p.store.get(jid)["payload"])
            check_pending_look(self.store,plan.project_id,c.character_id)
        def generate(directory):
            if p.cloud:
                return p.render_image(plan,shot,jid,wf,prompt,shot.seed,directory,refs=refs)
            if p.simulated:
                if not p.image_provider:fail("simulation_provider_missing","隔离定妆需要注入图片提供方")
                return p.image_provider(shot,directory)
            if refs:return p.render_image(plan,shot,jid,wf,prompt,shot.seed,directory,refs=refs)
            return p.comfy.run(jid,wf,{"prompt":prompt,"seed":shot.seed,"aspect_ratio":plan.aspect_ratio,"megapixels":p.settings.comfyui.megapixels,"prefix":"manju/casting"},directory)
        await self.execute_candidate(p,shot,"identity",checked,jid,generate,external=None if p.simulated else "comfy")
        return jid,shot,plan

    async def import_checked(self,jid,kind,target,name,description,assessment,origin=None,*,character,outfit=None):
        if (not current(self.store,assessment) or assessment["binding"]["job_id"]!=jid
                or assessment["status"]!="accepted_agent"):
            fail("casting_adoption_stale","定妆采用失效")
        asset_id=("agent_"+digest([self.plan.project_id,target,kind,jid])[:30])
        with self.store.lock:
            row=self.store.db.execute("SELECT metadata FROM library_assets WHERE asset_id=?",(asset_id,)).fetchone()
            if row:
                item=json.loads(row[0])
                if item["sha256"]!=output_sha(self.store,jid):fail("casting_library_changed","已入库定妆被修改")
            else:
                path=Path(self.store.get(jid)["result"]["path"])
                item=import_asset(self.root,self.store,asset_id=asset_id,name=name,kind=kind,description=description,content=path.read_bytes(),suffix=path.suffix,source_job=jid,identity_origin=origin,
                    casting_origin={**cast_target(self.plan,character,outfit),"character_id":character.character_id})
        ref=AssetRef(asset_id=item["asset_id"],version=item["version"],purpose=kind)
        cast_item(self.root,self.store,self.plan,character,ReferenceLock(reference=ref,sha256=item["sha256"],
                  confirmed_at=time.time(),actor="agent",evidence={"source_job":jid,"assessment":assessment["token"]}),outfit)
        return ref

    def save_snapshot(self):
        from .review_scope import capture
        self.report["settings_scopes"]=capture(self.root,self.production_settings,self.plan,self.report)
        write_json(self.directory/"plan.json",self.plan.model_dump())
        self.persist(snapshot_hash=digest(self.plan.model_dump()),snapshot_path=str(self.directory/"plan.json"))
        self.store.revision(self.plan.project_id,self.report["snapshot_hash"][:20],self.directory/"plan.json")

    async def run(self,plan,*,no_voice=False,static_only=False,keyframes_only=False,retry_failed=False,retry_unknown=False):
        self.p.bind_project(plan.project_id)
        if self.p.cloud:
            from .generation import project_settings
            self.production_settings = project_settings(self.root, plan.project_id, self.production_settings)
            if self.p.simulated and not (self.decide_provider and self.review_provider):
                raise AgentError("云端离线验收需要注入导演和审核回执。")
            if self.p.simulated and not (no_voice or keyframes_only) and plan.dialogue and not self.p.tts_provider and not self.p.cloud.spec.native:
                raise AgentError("云端离线验收需要注入配音回执。")
        self.voice_usage=VoiceUsage()
        return await self._run(plan,no_voice=no_voice,static_only=static_only,
                               keyframes_only=keyframes_only,retry_failed=retry_failed)

    async def _run(self,plan,*,no_voice,static_only,keyframes_only,retry_failed):
        self.redraw_after_video.clear()
        self.video_acceptances.clear()
        # Incoming plan is copied; UI edits cannot mutate the execution snapshot.
        require_valid(plan)
        if not plan.story_facts:fail("autonomy_facts_missing","自主制作需要故事事实；旧项目请先复制迁移",actions=["migrate_facts"])
        if not self.production_settings.quality.vision_model:fail("autonomy_vision_missing","自主制作缺少视觉模型；请在设置中填写支持图片输入的模型",actions=["configure_vision"])
        if not (self.decide_provider and self.review_provider):
            self.p.aliyun.ready("story");self.p.aliyun.ready("quality",self.production_settings.quality.vision_model)
        self.plan=enable(plan.model_copy(deep=True))
        self.budget=Budget(self.store,plan.project_id,self.production_settings.autonomy)
        self.budget.release_orphaned_unsubmitted()
        if self.p.cloud and self.budget.policy["max_repairs_per_shot"] != self.production_settings.autonomy.max_repairs_per_shot:
            raise AgentError("项目保存的返工策略与首次制作不符，未派发。")
        source_hash=digest(plan.model_dump());self.directory=self.root/"projects"/plan.project_id/"director"/source_hash[:20]
        self.directory.mkdir(parents=True,exist_ok=True)
        state=self.directory/"state.json"
        self.report=read_json(state) if state.exists() else {"source_hash":source_hash,"exceptions":[],"result_state":"running"}
        director_repair.begin_run(self.directory,self.report)
        if self.p.cloud:
            self.report.update(generation_spec=self.p.cloud.spec.model_dump(), cloud_repair_blocks=[],
                               cloud_simulated=self.p.cloud.client.simulated,
                               cloud_run_id=self.p.cloud.jobs.run_id)
        for field in ("delivery","delivery_job","job_estimate","delivery_audit","speech_audit","native_speech","hd","hd_job","edit_timing",
                      "review_coverage","shot_progress","enhanced_shots","prompt_warnings","hd_warnings","shot_warnings","shot_results","stage_results","repair_batch","remaining_problems"):
            self.report.pop(field, None)
        self.report["result_state"]="running"
        from .capabilities import PRODUCTION_POLICY,LEGACY_CERTIFICATION_BLOCKS
        self.report["execution_policy"]=PRODUCTION_POLICY
        if self.report.get("last_problem",{}).get("code") in LEGACY_CERTIFICATION_BLOCKS:
            self.report.setdefault("historical_blocks",[]).append(self.report.pop("last_problem"))
            self.report["result_state"]="running"
        self.report["settings_hash"]=settings_fingerprint(self.production_settings)
        self.report["motion_mode"]="static_comic_camera" if static_only or keyframes_only else "per_shot_generation"
        if (self.directory/"plan.json").exists():self.plan=Plan.model_validate(read_json(self.directory/"plan.json"))
        release_failed_cast(self.store,self.plan)
        from .human_review import retain_batch
        previous = status(self.store,self.plan.project_id)
        retain_batch(self,previous)
        self.p.retry_failed=retry_failed
        self.p.retry_unknown=False  # No blanket resend of unaccounted requests.
        self.install(self.p);self.save_snapshot();self.stop_check()
        native = bool(self.p.cloud and self.p.cloud.spec.native)
        def check_capacity():
            try:
                self.report["job_estimate"]=self.budget.check_episode(
                    self.production_settings,self.plan,static_only=static_only,
                    voice_used=self.voice_usage.used,
                    keyframes_only=keyframes_only,no_voice=no_voice,simulated=self.p.simulated,
                    cloud=bool(self.p.cloud), native=native)
                self.shot_seconds=dict(self.report["job_estimate"]["shot_seconds"])
                for shot in self.plan.shots:
                    checks = repair_focus.manual_checks(self.store,self.plan.project_id,shot)
                    if not keyframes_only and any("at_seconds" in t for t in checks):
                        repair_focus.check_sampling(self.production_settings,shot,self.shot_seconds[shot.shot_id],
                                                    checks,self.production_settings.media.fps)
                self.duration_problem=None
            except AgentError as exc:
                evidence=exc.problem["evidence"]
                if "estimated_jobs" in evidence:self.report["job_estimate"]=evidence
                raise
        try:
            from .capabilities import precheck
            self.production_settings.validate_plan(self.plan,check_dimensions=True)
            if self.p.cloud:
                self.p.cloud.precheck(self.plan, static_only=static_only or keyframes_only, no_voice=no_voice)
            check_capacity()
            if not self.p.simulated:
                if not native and not no_voice and not keyframes_only and self.plan.dialogue:
                    self.p.aliyun.ready("tts")
                    for line in self.plan.dialogue:
                        if not self.p.voice(self.plan,line):
                            fail("episode_voice_missing","有对白角色没有可用音色，未派发定妆任务",
                                 objects=[line.speaker_id,line.line_id],actions=["configure_voice"])
                media=self.p.media.doctor()
                if not all(media[k] for k in ("subtitle_filter","h264_encoder","font_file_exists")):
                    fail("episode_media_unavailable","请检查 FFmpeg 编码、字幕和字体设置",actions=["doctor"])
            if not self.p.cloud:
                precheck(self,static_only=static_only,keyframes_only=keyframes_only)
            def workload():
                return ([(s.shot_id,s.workflow_kind,s.video_mode,s.estimated_duration_seconds,tuple(s.dialogue_ids))
                         for s in self.plan.shots],digest([l.model_dump() for l in self.plan.dialogue]))
            admitted=workload()
            if not native and not no_voice and not keyframes_only and self.plan.dialogue and self.plan.production_strategy!="casting_confirm":
                await self.p.batch([self.casting(),self.p.voice_batch(self.plan,self.report["snapshot_hash"][:20])])
            else:
                await self.casting()
            if workload()!=admitted:
                check_capacity()
            else:
                self.report["job_estimate"].update(self.budget.bind_revision(self.plan))
            self.report.pop("review_preview",None)
            self.report.pop("last_problem",None)
            while True:
                try:
                    result=await self.p.render(self.plan,no_voice=no_voice,static_only=static_only,
                        keyframes_only=keyframes_only,retry_failed=retry_failed,_episode_approved=True,_clips_only=True)
                    break
                except AgentError as exc:
                    if exc.problem["code"]!="director_duration_split":raise
                    sid=exc.problem["objects"][0]
                    await self.prepare_constraints(only=sid,actual_seconds={sid:exc.problem["evidence"]["duration"]})
                    self.plan,_=bind(self.root,self.store,self.plan,strict=True)
                    self.save_snapshot()
                    check_capacity()
            self.stop_check()
            if keyframes_only:
                self.persist(stage="keyframes_complete",result_state="keyframes_complete",
                             remaining_problems=director_repair.unresolved(self.report))
                return {"path":str(self.directory/"state.json"),"keyframes_only":True,"plan":str(self.directory/"plan.json"),"director":self.report}
            videos=result["video_jobs"]
            self.report["shot_results"]={sid:{"clip_job":job,"clip_sha256":output_sha(self.store,job),
                                                      "video_job":videos.get(sid)} for sid,job in result["clip_jobs"].items()}
            self.report["dynamic_shots"]=len(videos)
            self.report["fallback_shots"]=[s.shot_id for s in self.plan.shots if not static_only
                                           and s.workflow_kind!="text_to_image" and s.shot_id not in videos]
            jid,result=await self.export(result,no_voice=no_voice)
            self.stop_check()
            remaining=director_repair.unresolved(self.report)
            if no_voice and self.plan.dialogue:
                self.persist(stage="voice_preview",result_state="preview",remaining_problems=remaining)
                return {**result,"result_state":"preview","review_only":True,"adopted":False,
                        "plan":str(self.directory/"plan.json"),"director":self.report}
            final_state="delivered_with_defects" if remaining else "delivered"
            result["result_state"]=final_state
            self.persist(stage="delivered",result_state=final_state,remaining_problems=remaining,delivery_job=jid,delivery=result)
            self.store.revision(plan.project_id,self.report["snapshot_hash"][:20],self.directory/"plan.json")
            write_json(self.directory/"delivery.json",{"result":result,"director":self.report})
            if self.p.cloud:
                self.p.cloud.jobs.finish_round()
            return {**result,"plan":str(self.directory/"plan.json"),"director":self.report}
        except Exception as exc:
            if self.report.get("result_state") not in {"stopped","paused","needs_confirmation"}:
                self.persist(stage="blocked",result_state="blocked",last_problem=from_exception(exc,stage="director"))
            raise

    async def export(self,assembly,*,no_voice=False,edition="direct"):
        plan=self.plan
        clips,dialogue,deps=assembly["clips"],assembly["dialogue"],assembly["dependencies"]
        check_duration(self.production_settings.limits.max_project_seconds,clips)
        tracks=resolve(self.root,self.store,self.plan.audio_tracks,media_type="audio")
        payload={"snapshot_hash":self.report["snapshot_hash"],"clips":[{"sha256":file_hash(Path(c["path"])),"duration":c["duration"]} for c in clips],"dialogue":dialogue,"media":self.p.settings.media.model_dump(),"tracks":fingerprint(tracks),"policy":POLICY}
        if self.p.cloud and self.p.cloud.spec.native:
            payload["native_hashes"] = [file_hash(Path(c["native_audio"])) if c.get("native_audio") else None for c in clips]
        payload.update(edition=edition,preview=no_voice,dependencies=deps)
        jid=self.p.ensure(plan.project_id,self.report["snapshot_hash"][:20],"export","film",payload,deps)
        for dep in deps:attach(self.store,jid,dep)
        result=await self.p.execute(jid,lambda directory:self.p.media.export(clips,dialogue,directory,self.plan.title,preview=no_voice,simulated=self.p.simulated,quality={"policy":POLICY,"audio_content":"not_checked","lip_sync":"not_checked"},tracks=tracks,max_seconds=self.production_settings.limits.max_project_seconds),self.p.edit_slot)
        from .delivery_audit import audit,VERSION as DELIVERY_POLICY
        disclosure=director_repair.disclosure(self.report)
        audit_payload={"source_job":jid,"source_sha256":output_sha(self.store,jid),"snapshot":self.report["snapshot_hash"],"policy":DELIVERY_POLICY,"black_min_seconds":self.production_settings.quality.black_min_seconds,"no_voice":no_voice,
                       "disclosure_hash":digest(disclosure)}
        aid=self.p.ensure(plan.project_id,self.report["snapshot_hash"][:20],"delivery_audit","film",audit_payload,[jid]);attach(self.store,aid,jid)
        audited=await self.p.execute(aid,lambda directory:audit(self.p.media,self.plan,Path(result["path"]),Path(result["path"]).parent,
            no_voice=no_voice,black_min_seconds=self.production_settings.quality.black_min_seconds,
            disclosure=disclosure,audit_dir=directory),self.p.edit_slot)
        if edition=="direct":self.persist(delivery_audit=audited["report"])
        check_duration(self.production_settings.limits.max_project_seconds,clips,
                       measured=audited["report"]["metrics"]["duration"])
        if audited["report"]["status"]=="failed":fail("delivery_technical_failed","成片顺序、字幕、对白时间线或音轨技术检查失败",category="execution_mapping",evidence=audited["report"])
        return jid,{**result,"delivery_audit":audited,"audio_content_check":"not_checked","lip_sync_check":"not_checked"}
