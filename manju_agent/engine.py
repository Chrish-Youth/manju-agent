from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx

from .aliyun import AliyunClient
from .comfy import ComfyClient
from .media import Media, artifact
from .models import Plan, Settings
from . import opening
from .quality import KeyframeQuality
from .references import resolve, fingerprint
from .character_lock import (bind as bind_cast, image_payload, reference_prompt, input_map, endpoint_references,
                             endpoint_shot, scene_description, structured_opening, partial_view)
from .keyframe_edit import report_for
from .h3 import timing, rules, reference_labels, rewrite,REWRITER_VERSION,PROMPT_REJECTED
from .video_quality import VideoQuality
from .upscale import VideoUpscale, prepare as prepare_upscale, policy as upscale_policy
from .store import Store
from .production_cost import IMAGE, VIDEO
from .tts import tts_payload, synthesize_job, voice_for, reusable_voice
from .episode_limits import check_duration, check_timeline, timed_duration, dialogue_times, voice_recovery
from .util import AgentError, UnknownSubmission, digest, safe_error, write_json, read_json
from .workflows import Workflow
from .contracts import image_contract, validate_video, validate_targets, requirements as task_requirements
from .acceptance import attach, record, require_manual, output_sha
from .diagnostics import from_exception, fail, submission_unknown, optional_repair_failed, VIDEO_SOURCE_ERRORS


class Production:
    def __init__(self, root: Path, settings: Settings, *, simulated=False, image_provider=None, tts_provider=None, comfy_transport=None, validation_budget=None, cloud_transport=None, audio_source=None, cloud_scope=None, accept_unverified=False):
        if cloud_scope and (simulated or validation_budget is not None or cloud_transport is not None):
            raise AgentError("全云端制作确认不能用于模拟或隔离验收。")
        self.cloud_scope = cloud_scope
        self.accept_unverified = accept_unverified
        if cloud_transport is not None and (not simulated or type(cloud_transport) is not httpx.MockTransport):
            raise AgentError("全云端制作目前仅接受离线模拟回执。")
        self.cloud_transport, self.audio_source = cloud_transport, audio_source
        self.cloud = None
        self.root = root.resolve()
        self.settings = settings
        self.environments = {}
        self.store = Store(root / "data/state.db")
        self.media = Media(settings.media)
        self.aliyun = AliyunClient(settings.aliyun)
        self.aliyun.before_tts_send = self._check_voice_stop
        if cloud_scope:
            self.aliyun.cloud_mode = True
        self.comfy = ComfyClient(settings.comfyui, self.store, transport=comfy_transport)
        self.simulated = simulated
        self.image_provider = image_provider
        self.tts_provider = tts_provider
        self.gpu_slot = asyncio.Semaphore(1)
        self.api_slots = asyncio.Semaphore(settings.aliyun.api_concurrency)
        self.edit_slot = asyncio.Semaphore(1)
        self.cancel_path = None
        self.retry_failed = False
        self.retry_unknown = False
        self.image_workflows = {}
        self.image_reference_inputs = {}
        self._loop = None
        self.director = None
        self.dispatch_block = None
        self.validation_budget=validation_budget
        if validation_budget is not None and not simulated:
            from .validation_budget import SCOPE
            original=self.aliyun.call
            def bounded_call(**kwargs):
                operation=SCOPE.get()
                if not operation:raise AgentError("隔离验收云端请求缺少实际任务标记")
                if operation["kind"]=="tts":return original(**kwargs)
                category="vision" if operation["kind"] in {"director_review","image_review","video_review"} else "writer"
                parent=validation_budget.parent_for(operation.get("source_job"),category)
                return validation_budget.call("cloud:"+operation["key"]+":"+digest(kwargs),category,lambda:original(**kwargs),parent=parent)
            self.aliyun.call=bounded_call

    def _check_voice_stop(self):
        if self.director:
            self.director.stop_check()
        elif self.cancel_path and self.cancel_path.exists():
            raise AgentError("已停止后续配音。", code="director_stopped")

    def bind_project(self, project_id):
        from .generation import project_generation
        spec = project_generation(self.root, project_id)
        if self.cloud:
            if project_id != self.cloud.project or spec != self.cloud.spec:
                raise AgentError("制作中项目或云端规格已改变，未继续派发。")
            self.cloud.jobs.resume_round()
            return
        if self.cloud_transport is None and not self.cloud_scope:
            spec.require_local()
        elif spec.production_mode == "cloud":
            from .cloud_generation import CloudGeneration
            from .generation import project_settings
            self.settings = project_settings(self.root, project_id, self.settings)
            self.media.settings = self.settings.media
            self.cloud = CloudGeneration(self, project_id, spec, self.cloud_transport, self.audio_source)
        else:
            raise AgentError("找不到匹配的全云端项目，未回退本地。")

    async def preflight(self,w):
        await asyncio.to_thread(self.comfy.preflight,w)

    def close(self):
        if self.cloud:
            self.cloud.client.close()
        self.comfy.close()
        self.store.close()

    def progress(self, job, status):
        print(f"[{status}] {job['kind']} {job['logical_id']}", flush=True)

    def voice(self, plan, line):
        return voice_for(self.settings, plan, line)

    def ensure(self,project,revision,kind,logical,payload,deps=()):
        if self.cloud and kind in IMAGE | VIDEO:
            from .cloud_generation import cloud_payload
            payload = cloud_payload(payload, self.cloud.route, self.cloud.client.service, self.cloud.client.simulated)
        if self.director:
            if payload.get("redraw") and not (self.cloud and "casting_decision" in payload):
                jid=digest([project,kind,logical,digest(payload)])[:32]
                known=self.store.db.execute("SELECT 1 FROM jobs WHERE job_id=? AND attempts>0",(jid,)).fetchone()
                if not known:
                    reason=self.director.budget.redraw_blocker(
                        self.director.voice_usage.used,logical,replace_video="replace_video" in payload)
                    if reason:
                        if self.cloud:
                            stage = "tail" if kind == "end_frame" else "video" if kind in VIDEO or "replace_video" in payload else "image"
                            self.director.report.setdefault("cloud_repair_blocks", []).append(
                                {"shot_id": logical, "stage": stage, "reason": reason})
                        fail("director_repair_budget",reason)
            return self.store.ensure(project,revision,kind,logical,payload,deps,max_jobs=self.director.budget.job_limit(self.director.production_settings))
        jid=digest([project,kind,logical,digest(payload)])[:32]
        exists=self.store.db.execute("SELECT 1 FROM jobs WHERE job_id=?",(jid,)).fetchone()
        if not exists and self.store.job_count(project,revision)>=self.settings.limits.max_jobs:
            raise AgentError("项目任务数量达到预算，请减少镜头或增加 limits.max_jobs")
        return self.store.ensure(project,revision,kind,logical,payload,deps)

    async def execute(self, jid, handler, slot, *, external=None):
        try:
            return await self._execute(jid,handler,slot,external=external)
        except AgentError as exc:
            if self.director:
                exc.problem["evidence"].setdefault("job_id",jid)
                if submission_unknown(exc):
                    self.dispatch_block = exc
                elif exc.problem["code"] in {"director_budget_exhausted","director_job_budget",
                        "budget_bundle_exhausted","validation_budget_exhausted","validation_bundle_exhausted",
                        "validation_gpu_time_exhausted"} and self.dispatch_block is None:
                    self.dispatch_block = exc
            raise

    def rejected_prompt(self, exc):
        """A saved but unusable H3 instruction, now or in an earlier run."""
        jid=exc.problem["evidence"].get("job_id")
        job=jid and self.store.get(jid)
        if not job or job["kind"]!="video_prompt" or job["state"]!="failed" or submission_unknown(exc):
            return False
        if exc.problem["code"]==PROMPT_REJECTED:
            return True
        # Without retry_failed, execute() reports the earlier failure in general terms.
        with self.store.lock:
            row=self.store.db.execute("SELECT detail FROM problems WHERE job_id=? ORDER BY rowid DESC LIMIT 1",(jid,)).fetchone()
        return exc.problem["code"]=="agent_error" and bool(row) and json.loads(row[0]).get("code")==PROMPT_REJECTED

    async def _execute_cloud(self, job, handler):
        jid, payload = job["job_id"], job["payload"]
        if not self.cloud or any(payload.get(k) != v for k, v in self.cloud.route.items()):
            raise AgentError("百炼任务与当前项目规格不符，未派发。")
        from .cloud_jobs import check_binding
        check_binding(job, self.cloud.project, self.cloud.client)
        if self.store.reusable(jid, invalidate=False):
            self.progress(job, "复用")
            return job["result"]
        attempt = max(1, job["attempts"])
        directory = self.root / "projects" / job["project_id"] / "assets" / jid / f"attempt-{attempt}"
        directory.mkdir(parents=True, exist_ok=True)
        recovering = bool(job["attempts"] or job["prompt_id"])
        context = None
        if self.director:
            context = self.director.before_execute(self, job, "aliyun", attempt, recovering=recovering)
        self.progress(job, "恢复" if recovering else "开始")
        try:
            result = await asyncio.to_thread(self.cloud.jobs.execute, jid, directory, lambda: handler(directory),
                                             repair=bool(payload.get("redraw") and "casting_decision" not in payload))
            if self.director:
                self.director.after_execute(job, "aliyun", attempt, result)
            write_json(directory / "execution-evidence.json", {"version":"execution-v1", "job_id":jid,
                       "input_hash":job["input_hash"], "requirements":payload, "simulated":self.cloud.client.simulated,
                       "prompt_id":self.store.get(jid)["prompt_id"], "output_files":result["files"],
                       "generation_status":"succeeded", "quality_status":"not_implied"})
            self.progress(job, "完成")
            return result
        except Exception as exc:
            # If the failure occurred before Store.begin() committed (attempts still 0,
            # state still 'planned', no prompt_id), release the unsubmitted reservation
            # so a pre-submission error cannot permanently exhaust the shot's repair cap.
            if self.director and not recovering:
                latest = self.store.get(jid)
                if (latest["state"] == "planned" and latest["attempts"] == 0
                        and not latest["prompt_id"] and latest["result"] is None):
                    self.director.budget.release_unsubmitted(f"job:{jid}:{attempt}")
            if isinstance(exc, AgentError) and exc.problem["code"] != "director_stopped":
                self.store.put_problem(from_exception(exc, stage=job["kind"], jid=jid), jid)
            raise
        finally:
            if context is not None:
                from .director import CALL
                CALL.reset(context)

    async def _execute(self, jid, handler, slot, *, external=None):
        async with slot:
            if self.director and self.dispatch_block is not None:
                raise self.dispatch_block
            if self.cloud:
                self.cloud.check_stop()
            elif self.cancel_path and self.cancel_path.exists():
                raise AgentError("项目已请求取消；已完成素材保留")
            job = self.store.get(jid)
            if job["payload"].get("provider") == "aliyun" and job["kind"] in IMAGE | VIDEO:
                return await self._execute_cloud(job, handler)
            if self.cloud and external == "comfy":
                raise AgentError("全云端制作不允许调用本地工作流。")
            if self.store.reusable(jid):
                self.progress(job, "复用")
                return job["result"]
            job = self.store.get(jid)
            state = job["state"]
            uncertain = state in ("submitting", "running", "queued", "validating", "unknown")
            attempt_dir = self.root / "projects" / job["project_id"] / "assets" / jid / f"attempt-{max(1, job['attempts'])}"
            recover_tts = external == "tts" and uncertain and (attempt_dir / "provider-result.json").exists() and not self.retry_unknown
            recover_vision = (external == "vision" and not self.retry_unknown
                              and (uncertain or (state == "failed" and job["kind"] == "director_review"))
                              and ((attempt_dir/"provider-result.json").is_file()
                                   or job["kind"]=="director_review" and (attempt_dir/"raw-response.json").is_file()))
            if external=="vision" and uncertain and job["kind"]=="prompt_semantic_review":
                from .reconciliation import local_receipt
                recover_vision=local_receipt(self.root,self.store,job)
            if recover_vision and job["kind"] in {"director_review","video_prompt"}:
                from .reconciliation import local_receipt
                if not local_receipt(self.root,self.store,job):
                    raise UnknownSubmission("无法核实当前视觉回执与采样的对应关系，保留原请求。")
            recover_asr = external=="asr" and uncertain and (attempt_dir/"provider-result.json").is_file()
            recover_comfy = external == "comfy" and uncertain and not (self.retry_unknown and not job["prompt_id"])
            retry_failed = self.retry_failed
            if external=="comfy" and job["prompt_id"] and (state=="failed" or uncertain):
                audit_path=attempt_dir/"submission.json"
                audit=read_json(audit_path) if audit_path.is_file() else {}
                service=audit.get("service") or job["payload"].get("service")
                if service and service!=self.settings.comfyui.base_url:
                    raise UnknownSubmission("原任务使用的 ComfyUI 服务已改变，请恢复原地址后核对。")
                status,_=await asyncio.to_thread(self.comfy.prompt_status,job["prompt_id"],attempt_dir)
                if status=="missing" and self.director and uncertain:
                    raise UnknownSubmission("原 ComfyUI 提交暂时查不到结果，保留任务编号，先对账。")
                if status in {"missing","error"}:
                    if status=="missing":
                        # Only this expired submission may retry without the global retry flag.
                        saved = (attempt_dir/"result-metadata.json").is_file() or any(
                            f.is_file() and f.suffix != ".part" for f in attempt_dir.glob("output.*")
                        )
                        retry_failed = retry_failed or not (job["result"] or audit.get("outputs") or saved)
                    reason="原任务已不在队列且没有历史结果" if status=="missing" else "原任务生成失败"
                    self.store.update(jid,"failed",error=reason)
                    state,recover_comfy="failed",False
                    job=self.store.get(jid)
                else:
                    self.store.update(jid,"running" if status=="running" else "queued")
                    recover_comfy=True
            if state=="failed" and not (recover_comfy or recover_vision):
                if not retry_failed:
                    raise AgentError(f"{job['logical_id']} 失败：{job['error']}；修复后 resume --retry-failed")
                self.store.reset(jid,clear_prompt=True)
            elif uncertain and not (recover_tts or recover_comfy or recover_vision or recover_asr):
                if external and not self.retry_unknown:
                    raise UnknownSubmission(f"{job['logical_id']} 结果未知；核对后使用 --retry-unknown")
                self.store.reset(jid, clear_prompt=True)
            job = self.store.get(jid)
            prev_state, prev_attempts = job["state"], job["attempts"]
            continuing = recover_tts or recover_comfy or recover_vision or recover_asr
            if not continuing and job["attempts"] >= 1 + self.settings.limits.max_retries:
                raise AgentError(f"{job['logical_id']} 已到重试上限；请修改台词或镜头后重做")
            budget_context = None
            if self.director:
                # Reserve before begin/dispatch, including a candidate's recheck.
                projected=max(1,job["attempts"]+(0 if continuing else 1))
                budget_context=self.director.before_execute(self,job,external,projected,recovering=continuing)
            if external != "comfy" and not continuing:
                self.store.begin(jid)
            job = self.store.get(jid)
            # ComfyClient increments attempts during submission, after saving its graph.
            attempt = max(1, job["attempts"] + (1 if external == "comfy" and not continuing else 0))
            directory = self.root / "projects" / job["project_id"] / "assets" / jid / f"attempt-{attempt}"
            directory.mkdir(parents=True, exist_ok=True)
            from .validation_budget import SCOPE
            validation_scope=SCOPE.set({"key":jid+":"+str(attempt),"kind":job["kind"],"source_job":job["payload"].get("source_job") or job["payload"].get("observation",{}).get("candidate_id")})
            started=time.monotonic()
            self.progress(job, "恢复" if continuing else "开始")
            try:
                transient=0
                while True:
                    try:
                        def invoke():
                            if self.validation_budget is None or self.simulated or continuing or external not in {"comfy","tts"}:return handler(directory)
                            category="tts" if external=="tts" else "upscale" if job["kind"]=="upscale" else "video" if job["kind"] in {"video","video_candidate"} else "image"
                            key="dispatch:"+jid+":"+str(attempt)+":"+str(transient)
                            def dispatch():
                                if external=="comfy":
                                    from .capabilities import environment,workflow_for
                                    _,workflow=workflow_for(self.settings,self.root,job["payload"].get("workflow_hash"))
                                    write_json(directory/"environment.json",environment(workflow,self.settings,self.comfy))
                                return handler(directory)
                            result=self.validation_budget.call(key,category,dispatch,characters=len(job["payload"].get("text","")),followup=bool(external=="comfy" and self.director))
                            return result
                        result = await asyncio.to_thread(invoke)
                        break
                    except httpx.TransportError as exc:
                        latest=self.store.get(jid)
                        # Comfy increments attempts immediately before POST /prompt.
                        # A transport failure before that marker is provably unsubmitted.
                        safe=self.director and external=="comfy" and not continuing and latest["attempts"]==job["attempts"] and not latest["prompt_id"]
                        if not safe or transient>=self.settings.limits.max_retries:raise
                        if self.validation_budget:self.validation_budget.reconcile(jid,state="failed",evidence={"known_not_submitted":True,"reason":"dispatch_marker_unchanged_before_retry"})
                        transient+=1
                        self.director.budget.reserve("transport-retry:"+jid+":"+str(transient),{"repair":1},shot=job["logical_id"],problem=self.director.budget.origin(job["logical_id"])+":pre_submission_transport")
                        self.store.event(jid,{"type":"known_not_submitted_retry","number":transient,"reason":safe_error(exc)})
                        await asyncio.sleep(min(2,.2*2**(transient-1)))
                        self.director.stop_check()
                if not result.get("files"):
                    fail("output_evidence_missing","任务没有保存可核验的输出文件",category="execution_mapping",objects=[jid])
                if job["kind"] in {"image","image_candidate","end_frame","look_candidate"}:
                    from PIL import Image
                    try:
                        with Image.open(result["path"]) as image:image.verify()
                    except (OSError,ValueError):
                        fail("invalid_visual_media","生成回执没有有效可解码图片，文件名或URL文本不能作为素材",category="execution_mapping",objects=[jid])
                if external == "comfy" and job["kind"] in ("video", "video_candidate", "upscale"):
                    video=await asyncio.to_thread(self.media.probe_video, Path(result["path"]))
                    if job["kind"]!="upscale" and video["duration"]+2/self.settings.media.fps < job["payload"]["duration"]:
                        fail("video_too_short","原视频时长不足，不能完整覆盖本镜对白和动作")
                for file in result.get("files", []):
                    if not Path(file["path"]).is_file():
                        raise AgentError("任务没有保存完整素材")
                    file.update(artifact(Path(file["path"])))
                self.store.update(jid, "succeeded", result=result)
                if self.validation_budget and continuing and external=="comfy":
                    self.validation_budget.reconcile(jid,state="succeeded",evidence={"prompt_id":self.store.get(jid)["prompt_id"],"output_files":result["files"]})
                if self.director:self.director.after_execute(job,external,attempt,result)
                write_json(directory / "execution-evidence.json", {"version":"execution-v1", "job_id":jid,
                           "input_hash":job["input_hash"], "requirements":job["payload"],
                           "prompt_id":self.store.get(jid)["prompt_id"], "output_files":result.get("files",[]),
                           "generation_status":"succeeded", "quality_status":"not_implied","simulated":self.simulated,"comfy_transport":"injected" if self.comfy.transport is not None else "live"})
                if self.validation_budget and not self.simulated and external=="comfy":
                    from .capabilities import Catalog,case_for
                    envfile=directory/"environment.json"
                    cases=[]
                    if self.director:
                        shot=next((s for s in self.director.plan.shots if s.shot_id==job["logical_id"]),None)
                        cases=[case_for(self.director.plan,shot,job["kind"])] if shot else ["casting_candidate"]
                    Catalog(self.root).record_job(self.store,self.store.get(jid),self.media,environment_snapshot=read_json(envfile) if envfile.is_file() else None,cases=cases,elapsed=time.monotonic()-started)
                self.progress(job, "完成")
                return result
            except Exception as exc:
                if isinstance(exc, AgentError) and exc.problem["code"] == "director_stopped":
                    # Pause/stop before any external call must not poison the job as failed
                    # or leave a spurious problem blocking normal resume.
                    from .validation_budget import pending_marker
                    latest = self.store.get(jid)
                    has_receipt = (
                        (directory / "provider-result.json").is_file()
                        or (directory / "raw-response.json").is_file()
                        or pending_marker(directory / "request-submission.json")
                    )
                    if (not continuing and latest["state"] == "submitting" and not latest["prompt_id"]
                            and latest["result"] is None and not has_receipt):
                        self.store.revert_unsubmitted(jid, prev_state, prev_attempts)
                        if self.director:
                            from .director import CALL
                            ctx_key = (CALL.get() or {}).get("key")
                            self.director.budget.release_unsubmitted(ctx_key)
                    elif self.director and not continuing and latest["state"] == "planned" and latest["attempts"] == 0 and not latest["prompt_id"]:
                        from .director import CALL
                        self.director.budget.release_unsubmitted((CALL.get() or {}).get("key"))
                    raise
                if self.validation_budget and external=="comfy" and (directory/"submission-error.json").is_file() and not self.store.get(jid)["prompt_id"]:
                    try:self.validation_budget.release_rejected_followups("dispatch:"+jid+":"+str(attempt)+":"+str(transient),directory/"submission-error.json")
                    except (AgentError,OSError,ValueError):pass  # Keep the original failure, conservatively retain unproven reservations.
                is_unknown = submission_unknown(exc) or (isinstance(exc,httpx.TransportError) and external is not None)
                known_unsubmitted=isinstance(exc,httpx.TransportError) and external=="comfy" and not continuing and self.store.get(jid)["attempts"]==job["attempts"] and not self.store.get(jid)["prompt_id"]
                if known_unsubmitted:is_unknown=False
                if is_unknown and (not isinstance(exc,UnknownSubmission) or exc.problem["code"]!="submission_unknown"):
                    pending=UnknownSubmission(safe_error(exc))
                    if isinstance(exc,AgentError):
                        pending.problem["evidence"].update(exc.problem["evidence"])
                        pending.problem["evidence"]["original_code"]=exc.problem["code"]
                    pending.problem["evidence"]["job_id"]=jid
                    exc=pending
                if self.validation_budget and known_unsubmitted:
                    self.validation_budget.reconcile(jid,state="failed",evidence={"known_not_submitted":True,"reason":"dispatch_marker_unchanged"})
                self.store.update(jid, "unknown" if is_unknown else "failed", error=safe_error(exc))
                problem = from_exception(exc, stage=job["kind"], jid=jid)
                if is_unknown: problem.update(code="submission_unknown", category="submission_unknown", attribution="undetermined")
                if known_unsubmitted:problem.update(code="external_not_submitted",category="external_service",evidence={"dispatch_marker_unchanged":True,"attempts":job["attempts"]})
                self.store.put_problem(problem,jid)
                write_json(directory / "problem.json", problem)
                self.progress(job, "待核对" if is_unknown else "失败")
                if is_unknown:
                    raise exc
                if known_unsubmitted:
                    raise AgentError(safe_error(exc),code=problem["code"],category=problem["category"],
                                     evidence=problem["evidence"]) from exc
                raise
            finally:
                SCOPE.reset(validation_scope)
                if budget_context is not None:
                    from .director import CALL
                    CALL.reset(budget_context)

    async def batch(self, requests):
        results = await asyncio.gather(*requests, return_exceptions=True)
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            if self.director:
                unknown=next((e for e in errors if submission_unknown(e)),None)
                if unknown is not None:
                    raise unknown
                if self.dispatch_block is not None:
                    raise self.dispatch_block
            if self.director or isinstance(errors[0],AgentError):
                raise errors[0]
            raise AgentError(f"本阶段 {len(errors)} 个任务未完成：{safe_error(errors[0])}")
        return results

    def image_input(self, plan, shot):
        refs = resolve(self.root,self.store,shot.image_references,media_type="image")
        if shot.image_route == "reference" and not refs:
            raise AgentError(f"镜头 {shot.shot_id} 参考生成需要至少一张已绑定的图片")
        return refs if shot.image_route == "reference" else []

    def render_image(self, plan, shot, jid, workflow, prompt, seed, directory, refs=None):
        refs = self.image_reference_inputs.get(shot.shot_id,[]) if refs is None else refs
        if self.cloud:
            return self.cloud.image(plan, shot, self.store.get(jid), refs, directory)
        stage = self.store.get(jid)["kind"]
        contract = image_contract(plan,shot,workflow,refs,prompt,stage=stage)
        write_json(directory / "contract.json",contract)
        if refs:
            write_json(directory / "reference-inputs.json", input_map(plan, shot, refs))
        prompt = contract["prompt"]
        result=self.comfy.run(jid,workflow,{"prompt":prompt,"seed":seed,"aspect_ratio":plan.aspect_ratio,"megapixels":self.settings.comfyui.megapixels,"prefix":f"manju/{plan.project_id}/{jid}"},directory,references=[Path(i["path"]) for i in refs])
        from .text_contracts import composite_result
        return composite_result(result,shot.text_requirements,directory,self.settings.media.font_file)

    def voice_requests(self,plan,revision):
        s=self.settings
        register=self.ensure if self.director else self.store.ensure
        audio_jobs,pending={},[]
        remaining_chars = 0
        for line in plan.dialogue:
            voice = "offline-tone" if self.simulated else self.voice(plan, line)
            payload = tts_payload(s, line.text, voice, line.emotion, line.generation, self.simulated)
            jid = register(plan.project_id, revision, "tts", line.line_id, payload)
            audio_jobs[line.line_id] = jid
            recovery = None if self.simulated else voice_recovery(self.store, plan.project_id, jid, self.store.get(jid))
            if not self.simulated and not recovery and not self.store.reusable(jid):
                cached = reusable_voice(self.store, payload, exclude=jid)
                if cached:
                    self.store.update(jid, "succeeded", result=cached["result"] | {"reused_from": cached["job_id"]})
            if not self.store.reusable(jid) and (not recovery or self.retry_unknown):
                remaining_chars += len(line.text)
            def tts_handler(directory, line=line, voice=voice, jid=jid, payload=payload):
                if self.simulated:
                    return self.tts_provider(line, directory)
                return synthesize_job(self, jid, payload, directory)
            pending.append((jid, tts_handler, self.api_slots, None if self.simulated else "tts"))
        if remaining_chars > s.aliyun.max_tts_characters_per_run:
            raise AgentError("待生成配音字符数超过单次运行预算；请调整预算或缩短台词")
        return audio_jobs,pending

    async def voice_batch(self,plan,revision):
        _,pending=self.voice_requests(plan,revision)
        await self.batch(self.execute(jid,handler,slot,external=external) for jid,handler,slot,external in pending)


    async def render(self, plan: Plan, *, no_voice=False, static_only=False, retry_failed=False, retry_unknown=False, keyframes_only=False, _episode_approved=False, _clips_only=False):
        self.bind_project(plan.project_id)
        if self.cloud:
            self.cloud.precheck(plan, static_only=static_only or keyframes_only, no_voice=no_voice)
            if not self.director and (self.settings.quality.enabled or self.settings.quality.video_enabled):
                raise AgentError("全云端自动审片请使用原导演制作入口。")
        options=dict(no_voice=no_voice,static_only=static_only,retry_failed=retry_failed,
                     retry_unknown=retry_unknown,keyframes_only=keyframes_only,_clips_only=_clips_only)
        result=await self._render_pass(plan,**options,_episode_approved=_episode_approved)
        if (not _episode_approved and not keyframes_only and result.get("keyframes_only")
                and not result.get("awaiting_keyframe_confirmation")):
            result = await self._render_pass(plan,**options,_episode_approved=True)
        if self.cloud and not self.director and not result.get("keyframes_only") and not _clips_only and not no_voice:
            self.cloud.jobs.finish_round()
        return result

    async def _render_pass(self, plan: Plan, *, no_voice=False, static_only=False, retry_failed=False, retry_unknown=False, keyframes_only=False, _episode_approved=False, _clips_only=False):
        # Exact products of this invocation, for review-only assembly on failure.
        self.review_partial = None
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self.gpu_slot = asyncio.Semaphore(1)
            self.api_slots = asyncio.Semaphore(self.settings.aliyun.api_concurrency)
            self.edit_slot = asyncio.Semaphore(1)
            self._loop = loop
        if self.director:
            self.gpu_slot=self.director.gpu
            self.edit_slot=self.director.edit
        s = self.settings
        try:
            from .story import require_valid
            if not self.director:require_valid(plan)
            else:self.director.validate_scope(plan)
            plan, _ = bind_cast(self.root, self.store, plan)
        except Exception as exc:
            p = from_exception(exc, stage="planning_preflight")
            p["objects"] = list(dict.fromkeys([*p["objects"],plan.project_id]))
            self.store.put_problem(p)
            raise
        requested = dict(no_voice=no_voice, static_only=static_only, retry_failed=retry_failed,
                         retry_unknown=retry_unknown, keyframes_only=keyframes_only)
        cast_preview = plan.character_lock_enabled and not _episode_approved
        if cast_preview or keyframes_only:
            no_voice, static_only, keyframes_only = True, True, True
        s.validate_plan(plan, check_dimensions=True)
        self.retry_failed, self.retry_unknown = retry_failed, retry_unknown
        revision = self.director.report["snapshot_hash"][:20] if self.director else digest(plan.model_dump())[:20]
        project_dir = self.root / "projects" / plan.project_id
        self.cancel_path = project_dir / "cancel.request"
        if not self.director and os.environ.get("MANJU_DESKTOP_KEEP_CANCEL") != "1":
            self.cancel_path.unlink(missing_ok=True)
        if self.cloud:
            self.cloud.check_stop()
        elif self.cancel_path.exists():
            raise AgentError("已请求停止，后续任务未派发")
        if (s.quality.enabled or s.quality.video_enabled) and not self.simulated:
            self.aliyun.ready("quality", s.quality.vision_model)
        revision_dir = project_dir / "revisions" / revision
        plan_path = revision_dir / "plan.json"
        if self.director:plan_path=self.director.directory/"plan.json"
        else:write_json(plan_path, plan.model_dump())
        self.store.revision(plan.project_id, revision, plan_path)
        tech = self.media.doctor()
        if not (tech["subtitle_filter"] and tech["h264_encoder"] and tech["font_file_exists"]):
            raise AgentError("FFmpeg 缺少字幕/H.264 支持，或中文字体路径无效；运行 doctor 检查")
        native = bool(self.cloud and self.cloud.spec.native and not keyframes_only)
        if not native and not no_voice and plan.dialogue and not self.simulated:
            self.aliyun.ready("tts")
            for line in plan.dialogue:
                if not self.voice(plan, line):
                    raise AgentError(f"角色 {line.speaker_id} 未配置音色；请填写 aliyun.voices")
        tracks=resolve(self.root,self.store,plan.audio_tracks,media_type="audio") if not keyframes_only else []
        for shot in plan.shots:
            if shot.image_route=="reference" or s.quality.enabled: resolve(self.root,self.store,shot.image_references,media_type="image")
            if s.quality.enabled or (not static_only and not keyframes_only and shot.workflow_kind!="text_to_image" and shot.video_mode=="ref2va"): resolve(self.root,self.store,shot.video_references)
            if not static_only and not keyframes_only and shot.workflow_kind!="text_to_image" and shot.video_mode=="first_last" and shot.end_frame:
                from .human_review import check_tail_source
                item = resolve(self.root,self.store,[shot.end_frame],media_type="image")[0]
                check_tail_source(self.store, plan.project_id, shot.shot_id, item["sha256"])
            if not native and not no_voice and shot.dialogue_ids and shot.native_audio!="mute" and not shot.allow_native_dialogue and not static_only and not keyframes_only and shot.workflow_kind!="text_to_image":
                raise AgentError(f"镜头 {shot.shot_id} 有 CosyVoice 对白。H3 原声为不可分离混合音轨，请静音或明确允许混用；淡化也不能去除重复对白")
            if not requested["static_only"] and not requested["keyframes_only"] and shot.workflow_kind != "text_to_image" and shot.video_mode == "first_last" and not shot.end_frame:
                if not shot.end_frame_prompt.strip():
                    fail("tail_missing", "首尾帧模式缺少尾帧或尾帧编辑要求", objects=[shot.shot_id])
                _, end_items=endpoint_references(self.root,self.store,plan,shot)
                if len(end_items) + 1 > 3:
                    fail("tail_reference_capacity", "尾帧参考需额外首帧槽位，合计超过3张；未丢弃身份或服装参考", objects=[shot.shot_id])
        image_workflow = video_workflow = None
        video_workflows = {}
        upscale_workflow = None
        preflight=self.preflight
        def workflow(value, capability=None):
            path=s.local_path(self.root,value)
            if not path.is_file():
                raise AgentError(f"缺少工作流登记 {path.name}；请在设置中配置这条路线")
            w=Workflow(path)
            if capability:
                w.require(capability)
            return w
        if self.cloud:
            for shot in plan.shots:
                refs = self.image_input(plan, shot)
                validate_targets(plan, shot, refs)
                self.image_workflows[shot.shot_id] = None
                if not static_only and not keyframes_only and shot.workflow_kind != "text_to_image":
                    video_workflows[shot.shot_id] = self.cloud.client
            video_workflow = next(iter(video_workflows.values()), None)
        elif not self.simulated or self.director:
            if any(shot.image_route == "text" for shot in plan.shots):
                image_workflow = workflow(s.comfyui.image_workflow)
                await preflight(image_workflow)
            for shot in plan.shots:
                w=image_workflow
                if shot.image_route=="reference":
                    w=workflow(s.comfyui.reference_image_workflow,"reference_image")
                    w.require_reference_count(len(shot.image_references))
                    await preflight(w)
                refs = self.image_input(plan,shot)
                validate_targets(plan,shot,refs)
                image_contract(plan,shot,w,refs,shot.positive_prompt)
                self.image_workflows[shot.shot_id]=w
                if not static_only and not keyframes_only and shot.workflow_kind!="text_to_image":
                    mode=shot.video_mode
                    fine=s.media.export_profile=="fine"
                    value=(s.comfyui.fine_first_last_workflow if fine else s.comfyui.first_last_workflow) if mode=="first_last" else (s.comfyui.fine_ref2va_workflow if fine else s.comfyui.ref2va_workflow) if mode=="ref2va" else (s.comfyui.fine_video_workflow if fine else s.comfyui.video_workflow)
                    w=workflow(value,mode if mode!="first_frame" else None)
                    await preflight(w)
                    video_workflows[shot.shot_id]=w
                    video_items = resolve(self.root,self.store,shot.video_references) if mode=="ref2va" else []
                    validate_video(plan,shot,w,video_items,timing(shot.estimated_duration_seconds)[1],s,voice_active=bool(shot.dialogue_ids and not no_voice))
                    if mode=="first_last" and not shot.end_frame:
                        if not shot.end_frame_prompt.strip():
                            raise AgentError(f"镜头 {shot.shot_id} 首尾帧模式缺少尾帧，请上传、选择素材或填写参考编辑指令")
                        # Capacity was checked against the end cast plus the actual opening frame above.
                        ew=workflow(s.comfyui.reference_image_workflow,"reference_image")
                        await preflight(ew)
                    if mode=="ref2va" and (not shot.video_references or not any(r.purpose!="motion" for r in shot.video_references)):
                        raise AgentError("Ref2VA 首版需要至少一张图片参考；可另加最多2段动作视频")
            video_workflow = next(iter(video_workflows.values()),None)
            if video_workflow and s.comfyui.megapixels>0.98:
                raise AgentError("H3 生成像素预算不能超过0.98百万像素；请降低生成分辨率，在镜头确认后再安排放大")
            if video_workflow and s.upscale.enabled and not self.director:
                upscale_workflow = await asyncio.to_thread(prepare_upscale, self)
        images, audio_jobs, pending = {}, {}, []
        register = self.ensure if self.director or self.cloud else self.store.ensure
        for shot in plan.shots:
            refs=self.image_input(plan,shot)
            self.image_reference_inputs[shot.shot_id]=refs
            shot_workflow=self.image_workflows.get(shot.shot_id,image_workflow)
            payload = image_payload(s, plan, shot, shot_workflow, refs, self.simulated)
            validate_targets(plan,shot,refs)
            jid = register(plan.project_id, revision, "image", shot.shot_id, payload)
            images[shot.shot_id] = jid
            def image_handler(directory, shot=shot, jid=jid, shot_workflow=shot_workflow, payload=payload):
                if self.simulated and not self.cloud:
                    from .text_contracts import composite_result
                    draw=shot.model_copy(update={"positive_prompt":payload["compiled_prompt"]}) if structured_opening(plan,shot) else shot
                    return composite_result(self.image_provider(draw, directory),shot.text_requirements,directory,self.settings.media.font_file)
                return self.render_image(plan,shot,jid,shot_workflow,shot.positive_prompt,shot.seed,directory)
            pending.append((jid, image_handler, self.gpu_slot, None if self.simulated else "comfy"))
        if not no_voice and not native:
            audio_jobs,voices=self.voice_requests(plan,revision)
            pending.extend(voices)
        if not self.director and len(images) + len(audio_jobs) + 2 * len(plan.shots) + len(video_workflows) * int(s.upscale.enabled) + 1 > s.limits.max_jobs:
            raise AgentError("任务数量超过预算")
        awaiting = []
        editorial = {}
        if self.director:
            # Queue base images first. Cloud review can overlap the next image.
            # The single GPU semaphore also serializes any same-model redraws.
            async def draw(shot,request):
                jid,handler,slot,external=request
                await self.execute(jid,handler,slot,external=external)
                sid=shot.shot_id
                images[sid],editorial[sid]=await self.director.image_stage(
                    self,plan,shot,jid,self.image_workflows[sid],self.image_reference_inputs[sid])
            groups={}
            for shot,request in zip(plan.shots,pending):
                groups.setdefault(shot.image_route,[]).append((shot,request))
            for route in ("text","reference"):
                await self.batch(draw(*pair) for pair in groups.get(route,()))
            await self.batch(self.execute(jid,handler,slot,external=external)
                             for jid,handler,slot,external in pending[len(plan.shots):])
        else:
            await self.batch(self.execute(jid,handler,slot,external=external) for jid,handler,slot,external in pending)
            if s.quality.enabled:
                images=await KeyframeQuality(self,plan,revision,image_workflow).run(images)
        if not self.director and plan.character_lock_enabled:
            reviews = self.store.quality_reports(plan.project_id, revision)
            for shot in plan.shots:
                refs = self.image_reference_inputs[shot.shot_id]
                w = self.image_workflows.get(shot.shot_id, image_workflow)
                source_payload = image_payload(s, plan, shot, w, refs, self.simulated)
                if self.cloud:
                    from .cloud_generation import cloud_payload
                    source_payload = cloud_payload(source_payload, self.cloud.route, self.cloud.client.service, self.cloud.client.simulated)
                source_jid = digest([plan.project_id, "image", shot.shot_id, digest(source_payload)])[:32]
                report = report_for(self.root, self.store, s, plan, shot, source_jid, images[shot.shot_id], reviews.get(shot.shot_id))
                editorial[shot.shot_id] = report
                if report["status"] != "accepted_manual":
                    awaiting.append(shot.shot_id)
                else:
                    images[shot.shot_id] = report["selected_job"]
            if awaiting and _episode_approved:
                raise AgentError("整集关键帧确认已失效，请重新检查并采用版本")
        if keyframes_only:
            gallery=revision_dir / "keyframes.json"
            write_json(gallery,{"shots":{sid:self.store.get(jid)["result"] for sid,jid in images.items()},"scope":"keyframes_only", "editorial": editorial})
            return {"path":str(gallery),"keyframes_only":True,"awaiting_keyframe_confirmation":bool(awaiting),"files":[artifact(gallery)]}
        line_lookup = {line.line_id: line for line in plan.dialogue}
        speakers = {cid:f"S{i}" for i,cid in enumerate(dict.fromkeys(
            line.speaker_id for line in plan.dialogue if line.delivery=="on_screen"), 1)}
        durations, local_dialogues = {}, {}
        for shot in plan.shots:
            if native:
                from .native_voice import timing as native_timing
                durations[shot.shot_id], local_dialogues[shot.shot_id] = native_timing(shot, line_lookup)
                continue
            audio = {lid:self.store.get(audio_jobs[lid])["result"] for lid in shot.dialogue_ids} if not no_voice else {}
            line_times = list(dialogue_times((line_lookup[lid] for lid in audio), s.media,
                                             {lid:r["duration"] for lid,r in audio.items()}))
            sid = shot.shot_id
            durations[sid] = timed_duration(shot, s.media, line_times, not self.cloud and sid in video_workflows)
            local_dialogues[sid] = [dict(line_id=line.line_id, speaker_id=line.speaker_id, text=line.text,
                                         audio_path=audio[line.line_id]["path"], start=start, end=end)
                                    for line,start,end in line_times]
        if self.director:
            self.director.check_shot_timing(durations)
        check_timeline(s.limits.max_project_seconds, durations)
        max_seconds = self.cloud.client.max_seconds if self.cloud else s.comfyui.max_video_seconds
        if video_workflow and any(durations[sid] > max_seconds for sid in video_workflows):
            if self.director:
                sid=next(sid for sid in video_workflows if durations[sid]>max_seconds)
                fail("director_duration_split","实际配音及帧网格需要拆镜，完整对白尚未裁剪",objects=[sid],evidence={"duration":durations[sid],"dialogue_ids":next(x.dialogue_ids for x in plan.shots if x.shot_id==sid)})
            raise AgentError(f"配音及帧网格对齐后动态镜头超过 {max_seconds} 秒预算；请拆镜头或改为静态运镜")
        video_jobs = {}
        if native:
            from .native_voice import fallback_audio
            from .native_subtitles import check as check_speech
            self.native_donors = {}
        if video_workflow:
            async def prepare_video(shot):
                duration = durations[shot.shot_id]
                source = self.store.get(images[shot.shot_id])["result"]
                w=video_workflows[shot.shot_id]
                deps = [images[shot.shot_id]] + [audio_jobs[lid] for lid in shot.dialogue_ids if lid in audio_jobs]
                last=None
                items=[]
                if shot.video_mode=="first_last":
                    if shot.end_frame:
                        last=resolve(self.root,self.store,[shot.end_frame],media_type="image")[0]
                        if plan.character_lock_enabled:
                            ejid=self.ensure(plan.project_id,revision,"end_frame_asset",shot.shot_id,{"reference":fingerprint([last]),"requirements":task_requirements(plan,shot,"end_frame")})
                            self.store.update(ejid,"succeeded",result={"path":last["path"],"files":[artifact(Path(last["path"]))]})
                            deps.append(ejid)
                    elif shot.end_frame_prompt.strip():
                        ew=None
                        if not self.cloud:
                            ew=workflow(s.comfyui.reference_image_workflow,"reference_image")
                            await preflight(ew)
                        end_shot,end_items=endpoint_references(self.root,self.store,plan,shot)
                        end_prompt=shot.end_frame_prompt
                        if shot.continuity:
                            import json
                            end_prompt+="\nRequired END state and permitted changes (the opening frame is a starting reference):\n"+json.dumps({"end":shot.continuity.end.model_dump(),"allowed_changes":[c.model_dump() for c in shot.continuity.changes]},ensure_ascii=False)
                        end_refs=[{"asset_id":"first_frame","version":1,"purpose":"composition","target_id":"","description":"Actual opening keyframe; apply only the permitted changes to the requested end state","media_type":"image",**artifact(Path(source["path"]))}]+end_items
                        if len(end_refs)>3:
                            raise AgentError("尾帧编辑最多3张参考，包括实际首帧；请减少绑定参考")
                        tail_seed = (shot.seed+shot.tail_generation) % (2**63-1) if shot.tail_generation else shot.seed
                        ejid=self.ensure(plan.project_id,revision,"end_frame",shot.shot_id,{"prompt":end_prompt,"compiled_prompt":reference_prompt(plan,end_shot,end_prompt,end_refs,stage="end_frame"),"refs":fingerprint(end_refs),"requirements":task_requirements(plan,shot,"end_frame"),"first_frame_job":images[shot.shot_id],"aspect_ratio":plan.aspect_ratio,"megapixels":s.comfyui.megapixels,"seed":tail_seed,**({"generation":shot.tail_generation} if shot.tail_generation else {}),"workflow_hash":ew.hash if ew else None,"service":s.comfyui.base_url},[images[shot.shot_id]])
                        attach(self.store,ejid,images[shot.shot_id],editorial.get(shot.shot_id,{}).get("assessment"))
                        last=await self.execute(ejid,lambda directory,shot=end_shot,ejid=ejid,ew=ew,end_refs=end_refs,end_prompt=end_prompt,seed=tail_seed:self.render_image(plan,shot,ejid,ew,end_prompt,seed,directory,refs=end_refs),self.gpu_slot,external="comfy")
                        deps.append(ejid)
                        last={"media_type":"image","description":shot.end_frame_prompt,**last}
                    else:
                        raise AgentError(f"镜头 {shot.shot_id} 选择了首尾帧，请绑定尾帧或填写参考编辑指令")
                    from .quality import technical_review
                    if technical_review(Path(last["path"]),plan.aspect_ratio):
                        raise AgentError("尾帧损坏或画幅不一致，请使用与分镜画幅相同的有效图片")
                    if self.director:
                        selected_tail,tail_report=await self.director.tail_stage(self,plan,shot,ejid,ew if not shot.end_frame else None,end_shot if not shot.end_frame else endpoint_shot(plan,shot,end=True),end_refs if not shot.end_frame else None,end_prompt if not shot.end_frame else None)
                        deps=[selected_tail if d==ejid else d for d in deps];ejid=selected_tail
                        last={**self.store.get(tail_report["binding"]["job_id"])["result"],"media_type":"image","description":shot.end_frame_prompt}
                    elif plan.character_lock_enabled:
                        tail_report=require_manual(self.store,ejid,task_requirements(plan,shot,"end_frame"),s.quality.model_dump(),scope="end_frame_visual")
                if shot.video_mode=="ref2va":
                    items=resolve(self.root,self.store,shot.video_references)
                    if not items or any(i["media_type"]=="audio" for i in items) or sum(i["media_type"]=="video" for i in items)>2:
                        raise AgentError("Ref2VA 需要已绑定图片参考，最多2段动作视频；音频参考尚未接入")
                    items.sort(key=lambda i: i["media_type"]!="image")
                else:
                    items=[{"media_type":"image","description":"Actual first frame","purpose":"composition","sha256":source["files"][0]["sha256"],**source}]+([{**last,"sha256":last.get("sha256",last.get("files",[{}])[0].get("sha256"))}] if last else [])
                if self.cloud:
                    approvals = {deps[0]: editorial.get(shot.shot_id, {}).get("assessment")}
                    if last and (self.director or plan.character_lock_enabled):
                        approvals[ejid] = tail_report
                    return self.cloud.video(plan, shot, revision, duration, items,
                                            local_dialogues[shot.shot_id], deps, approvals)
                labels=reference_labels(items)
                validate_video(plan,shot,w,items,duration,s,voice_active=bool(shot.dialogue_ids and not no_voice))
                _,rule_hash=rules(shot.video_mode)
                model=s.quality.vision_model or s.aliyun.llm_model
                self.aliyun.ready("H3提示词",model)
                anchored = s.quality.vision_model and shot.video_mode!="ref2va"
                view = opening.shot_view(plan,shot) if structured_opening(plan,shot) else shot
                visible={r.character_id:r for r in view.characters}
                # Do not strip a real entrance after the opening frame.
                entering = shot.continuity and set(shot.continuity.end.visible_characters or ()) - visible.keys()
                names = opening.offscreen_names(plan,shot) if structured_opening(plan,shot) and not entering else ()
                context={"mode":shot.video_mode,"duration":duration,"action":opening.offscreen(shot.action,names),"camera":shot.camera,
                         "framing":view.framing,"intent":opening.offscreen(shot.video_prompt or shot.action,names),"style":plan.style,
                         "keyframe_description":"" if anchored or structured_opening(plan,shot) else shot.positive_prompt,
                         "scene":"Keep the actual opening layout." if anchored else scene_description(plan,shot),
                         "subjects":[{"character_id":c.character_id,"name":c.name,
                                      **({"visible_part":part} if (part:=partial_view(view,visible[c.character_id],c.name))
                                         else {"appearance":c.appearance} if anchored else
                                         {"appearance":c.appearance,"pose":visible[c.character_id].pose}),
                                      "outfits":[] if anchored else [o.model_dump(exclude={"reference_lock"}) for o in c.outfits
                                                 if o.outfit_id==visible[c.character_id].outfit_id]}
                                     for c in plan.characters if c.character_id in visible],
                         "writer_input":"actual_images_and_descriptions" if s.quality.vision_model else "descriptions_only",
                         "soundscape":shot.soundscape,"music":shot.music_prompt,"native_audio":shot.native_audio,
                         "dialogue_external":not shot.allow_native_dialogue,"references":[{k:i.get(k) for k in ("label","purpose","target_id","description","sha256","asset_id","version")} for i in labels]}
                if context["dialogue_external"]:
                    context["dialogue"] = [dict(line_id=line["line_id"], speaker_id=line["speaker_id"],
                                                delivery=line_lookup[line["line_id"]].delivery,
                                                text=line["text"], start=line["start"], end=line["end"])
                                           for line in local_dialogues[shot.shot_id]]
                    if shot.native_audio=="mute" and plan.production_strategy!="manual":
                        subjects={s["character_id"]:s for s in context["subjects"]}
                        turns = [line for line in context["dialogue"] if line["delivery"]=="on_screen"
                                 and line["speaker_id"] in visible and line["text"].strip() and line["end"]>line["start"]]
                        for i,line in enumerate(turns,1):
                            cid=line["speaker_id"]
                            subjects[cid]["speaker"]=speakers[cid]
                            line.update(slot=f"[[D{i}]]",speaker=speakers[cid])
                if shot.continuity:
                    if plan.story_facts:
                        context["events"]=[opening.offscreen(e.description,names) for e in plan.story_facts.events
                                           if e.event_id in shot.continuity.event_ids]
                    context["changes"]=[c.model_dump(exclude={"provenance"}) for c in shot.continuity.changes]
                if shot.video_mode=="ref2va" and plan.character_lock_enabled:
                    for ref,slot in zip(context["references"],input_map(plan,shot,items)):
                        if slot.get("identity_targets"):
                            ref.update(identity_targets=slot["identity_targets"],targets=slot["targets"],
                                       instruction="Use this portrait for both the named character's face and assigned outfit.")
                writing={"context":context,"rules_hash":rule_hash,"rewriter_version":REWRITER_VERSION,
                         "model":model,"host":s.aliyun.base_url}
                pjid=self.ensure(plan.project_id,revision,"video_prompt",shot.shot_id,writing,deps)
                if shot.video_generation and self.store.get(pjid)["state"]=="failed":
                    pjid=self.ensure(plan.project_id,revision,"video_prompt",shot.shot_id,
                                     {**writing,"generation":shot.video_generation},deps)
                for dep in deps:
                    attach(self.store,pjid,dep,editorial.get(shot.shot_id,{}).get("assessment") if dep==images[shot.shot_id] else tail_report if shot.video_mode=="first_last" and plan.character_lock_enabled and dep==ejid else None)
                written=await self.execute(pjid,lambda directory,context=context,labels=labels,model=model:rewrite(self.aliyun,model,context,labels,directory,images=bool(s.quality.vision_model)),self.api_slots,external="vision")
                if self.director and written.get("warnings"):
                    self.director.report.setdefault("prompt_warnings",{})[shot.shot_id]=written["warnings"]
                deps.append(pjid)
                payload = {"prompt":written["prompt"],"prompt_job":pjid,"keyframe_job":images[shot.shot_id],"seed":(shot.seed+shot.video_generation)%(2**63-1),"duration":duration,"first_frame_sha256":source["files"][0]["sha256"],"last_frame_sha256":last.get("sha256",last.get("files",[{}])[0].get("sha256")) if last else None,"references":context["references"],"requirements":task_requirements(plan,shot,"video"),"native_audio":shot.native_audio,"allow_native_dialogue":shot.allow_native_dialogue,"aspect_ratio":plan.aspect_ratio,"megapixels":s.comfyui.megapixels,"workflow_hash":w.hash,"service":s.comfyui.base_url,"generation":shot.video_generation,"mode":shot.video_mode,"profile":s.media.export_profile}
                payload["keyframe_sha256"]=source["files"][0]["sha256"]
                if self.store.get(images[shot.shot_id])["payload"].get("replace_video")==shot.video_generation:
                    payload["redraw"]=1
                if shot.video_mode=="ref2va":payload["first_frame_sha256"]=None
                jid = self.ensure(plan.project_id, revision, "video", shot.shot_id, payload, deps)
                for dep in deps:
                    attach(self.store,jid,dep,editorial.get(shot.shot_id,{}).get("assessment") if dep==images[shot.shot_id] else tail_report if shot.video_mode=="first_last" and plan.character_lock_enabled and dep==ejid else None)
                def video_handler(directory, jid=jid, payload=payload, source=source, last=last,items=items,w=w,shot=shot,candidate_payload=None):
                    payload=candidate_payload or payload
                    motions=[]
                    if shot.video_mode=="ref2va":
                        for index,i in enumerate(items):
                            if i["media_type"]=="video":
                                from .util import file_hash
                                if file_hash(Path(i["path"])) != i["sha256"]:
                                    fail("motion_source_changed","动作参考源视频在转换前改变",objects=[i.get("asset_id","")])
                                motions.append(self.media.motion_reference(Path(i["path"]),directory/f"motion-{index}.webp"))
                    return self.comfy.run(jid,w,{k:payload[k] for k in ("prompt","seed","duration","aspect_ratio","megapixels")}|{"prefix":f"manju/{plan.project_id}/{jid}"},directory,Path(source["path"]) if shot.video_mode!="ref2va" else None,last_frame=Path(last["path"]) if last else None,references=[Path(i["path"]) for i in items if i["media_type"]=="image"] if shot.video_mode=="ref2va" else [],videos=motions)
                return jid,video_handler

            def fallback(shot,exc):
                if (not self.director or submission_unknown(exc) or
                        exc.problem["code"] not in VIDEO_SOURCE_ERRORS):
                    raise exc
                self.director.stop_check()
                self.director.warn(shot,"video","使用关键帧运镜。"+safe_error(exc),
                                   prepared.get(shot.shot_id,(None,))[0])
                video_jobs.pop(shot.shot_id,None)

            # Finish all tails and rewrites before the first H3 dispatch.
            prepared={}
            originals={}
            async def prepare_shots(shots):
                """Isolate unusable replies. Only an explicit retry may pay for a new one."""
                rejected={}
                async def prepare_shot(shot):
                    try:
                        prepared[shot.shot_id]=await prepare_video(shot)
                    except AgentError as exc:
                        if self.director and self.rejected_prompt(exc):
                            rejected[shot.shot_id]=exc
                        # Only an optional reshoot can return to a previous pair.
                        elif shot.shot_id not in originals or not optional_repair_failed(exc):
                            raise
                await self.batch(prepare_shot(shot) for shot in shots)
                return rejected
            rejected=await prepare_shots(shot for shot in plan.shots if shot.shot_id in video_workflows)
            async def animate(shot):
                sid=shot.shot_id
                jid,handler=prepared[sid]
                try:
                    if sid in originals:
                        await self.director.execute_candidate(self,shot,"video",originals[sid][1],jid,handler)
                    else:
                        await self.execute(jid,handler,self.gpu_slot,external="comfy")
                    if native:
                        self.native_donors.setdefault(sid, []).append(jid)
                    if self.director:
                        selected,accepted=await self.director.video_stage(self,plan,shot,jid,handler)
                        if selected:
                            video_jobs[sid]=selected
                            self.director.video_acceptances[sid]=accepted
                    else:
                        video_jobs[sid]=jid
                        video_jobs[sid+"_handler"]=handler
                except AgentError as exc:
                    if sid in originals and optional_repair_failed(exc):
                        return
                    fallback(shot,exc)
            await self.batch(animate(shot) for shot in plan.shots if shot.shot_id in prepared)
            if rejected:
                numbers="、".join(str(i) for i,shot in enumerate(plan.shots,1) if shot.shot_id in rejected)
                fail("video_prompt_incomplete",f"第 {numbers} 镜的视频提示词不合格，未生成视频。已完成的镜头已保存。"
                     "如需重新生成提示词，请在继续制作时勾选“重试已知失败的任务”，可能产生费用。",
                     category="generation_content",objects=[shot.shot_id for shot in plan.shots if shot.shot_id in rejected],
                     actions=["retry_failed"],evidence={"problems":{sid:exc.problem for sid,exc in rejected.items()}})
            # Only confirmed opening defects can use the existing paired redraw path.
            if self.director and self.director.redraw_after_video:
                from .acceptance import adopt_checked
                from .director_repair import compare, improved
                d=self.director
                for shot in plan.shots:
                    sid=shot.shot_id
                    if sid not in d.redraw_after_video or sid not in video_jobs:continue
                    verdict=d.redraw_after_video.pop(sid)
                    warnings=d.report["shot_warnings"][sid]
                    edit=editorial[sid]
                    coverage=d.report["review_coverage"][sid].copy()
                    attempt=None
                    try:
                        candidate=await d.repaired_image(self,plan,shot,edit["source_job"],self.image_workflows[sid],
                                                         self.image_reference_inputs[sid],1,verdict,
                                                         previous=images[sid],replace_video=True,checked=d.video_acceptances[sid])
                        if candidate is None:
                            warnings["video"]["summary"]+="（重绘提示未改变，保留原候选。）"
                            warnings["video"]["route"]="stop"
                            continue
                        attempt=d.report["repair_attempts"].get(candidate)
                        decision,checked=await d.review(self,plan,shot,candidate,"image")
                        compare(d.report,shot,"image",candidate,checked)
                        if decision["decision"]!="pass":
                            d.report["review_coverage"][sid]=coverage
                            warnings["video"]["summary"]+="（补画未通过，保留原候选。）"
                            continue
                        accepted=adopt_checked(self.store,checked,evidence={"stage":"image"})
                    except (AgentError,httpx.TransportError,OSError,ValueError) as exc:
                        d.stop_check()
                        if attempt:
                            attempt["outcome"]="submission_unknown" if submission_unknown(exc) else "review_incomplete"
                        if not optional_repair_failed(exc):
                            raise
                        d.report["review_coverage"][sid]=coverage
                        warnings["video"]["summary"]+="（补画未完成："+safe_error(exc)[:120]+"）"
                        if not attempt:
                            warnings["video"]["route"]="stop"
                        continue
                    # Keep only the adopted pair until the new video improves on it.
                    originals[sid]=(edit,d.video_acceptances.pop(sid),d.report["stage_results"][sid].copy(),
                                    coverage,warnings.copy())
                    video_jobs.pop(sid)
                    images[sid],editorial[sid]=candidate,{**edit,"assessment":accepted}
                    d.report["stage_results"][sid].pop("video",None)
                    d.remember_stage(shot,"image",candidate,accepted)
                prepared.clear()
                # A rejected reshoot simply keeps its previous pair below.
                await prepare_shots(shot for shot in plan.shots if shot.shot_id in originals)
                await self.batch(animate(shot) for shot in plan.shots if shot.shot_id in prepared)
                for shot in plan.shots:
                    sid=shot.shot_id
                    if sid not in originals:continue
                    edit,old_video,stages,coverage,warnings=originals[sid]
                    replacement=d.video_acceptances.get(sid,{}).get("evidence",{}).get("verdict")
                    # Replaying an existing pair does not create a repair this run.
                    attempt=d.report["repair_attempts"].get(images[sid],{"outcome":"reused"})
                    if replacement and improved(old_video["evidence"]["verdict"],replacement):
                        images[sid],editorial[sid]=d.save_image_adoption(
                            self,plan,shot,edit["source_job"],images[sid],editorial[sid]["assessment"])
                        attempt["adopted"]=True
                    else:
                        if attempt["outcome"]=="awaiting_review":
                            attempt["outcome"]="review_incomplete"
                        attempt["adopted"]=False
                        for entry in d.report["repair_attempts"].values():
                            if entry["shot_id"]==sid and entry["stage"] in stages:
                                entry["adopted"]=entry["candidate_job"]==stages[entry["stage"]]["job_id"]
                        images[sid],editorial[sid]=edit["selected_job"],edit
                        d.report["stage_results"][sid]=stages
                        d.report["review_coverage"][sid]=coverage
                        warnings["video"]["summary"]+="（补拍未改善，保留原候选。）"
                        d.report.setdefault("shot_warnings",{})[sid]=warnings
                        video_jobs[sid],d.video_acceptances[sid]=old_video["binding"]["job_id"],old_video
        for shot in plan.shots:
            handler=video_jobs.pop(shot.shot_id+"_handler",None)
            if handler and s.quality.video_enabled:
                video_jobs[shot.shot_id]=await VideoQuality(self,plan,revision).run_shot(shot,video_jobs[shot.shot_id],handler)
        video_acceptance = {}
        for shot in plan.shots:
            if shot.shot_id in video_jobs:
                if s.quality.video_enabled:
                    video_acceptance[shot.shot_id]=self.store.video_quality(plan.project_id,revision)[shot.shot_id].get("assessment")
                elif self.director:
                    video_acceptance[shot.shot_id]=self.director.video_acceptances[shot.shot_id]
                elif plan.character_lock_enabled:
                    video_acceptance[shot.shot_id]=require_manual(self.store,video_jobs[shot.shot_id],task_requirements(plan,shot,"video"),s.quality.model_dump(),scope="video_visual")
        if upscale_workflow:
            upscaler=VideoUpscale(self, plan, revision, upscale_workflow)
            video_jobs = await upscaler.run(video_jobs,video_acceptance)
            video_acceptance.update(upscaler.assessments)
            for shot in plan.shots:
                if shot.shot_id in video_jobs and plan.character_lock_enabled:
                    video_acceptance[shot.shot_id]=require_manual(self.store,video_jobs[shot.shot_id],task_requirements(plan,shot,"upscale"),{"quality":s.quality.model_dump(),"upscale":s.upscale.model_dump()},scope="upscale_visual")
        clip_jobs, requests = {}, []
        for shot in plan.shots:
            source_jid = video_jobs.get(shot.shot_id, images[shot.shot_id])
            source = self.store.get(source_jid)["result"]
            is_video = shot.shot_id in video_jobs
            payload = {"source_sha256": source["files"][0]["sha256"], "duration": durations[shot.shot_id], "is_video": is_video, "camera": shot.camera, "media": {"width": s.media.width, "height": s.media.height, "fps": s.media.fps, "renderer_version": 2}, "simulated": self.simulated,"native_audio":shot.native_audio}
            if is_video:
                if native:
                    payload["native_audio"] = "wan_native"
                payload.update(source_job=source_jid, upscale=upscale_policy(s), upscale_generation=shot.upscale_generation)
            elif self.director and shot.shot_id in video_workflows:
                payload.update(camera=shot.camera if any(x in shot.camera for x in ("推","拉","平移")) else "缓慢推近",native_audio="mute")
            acceptance = video_acceptance.get(shot.shot_id) if is_video else editorial.get(shot.shot_id,{}).get("assessment")
            if not is_video and not acceptance and s.quality.enabled:
                acceptance=self.store.quality_reports(plan.project_id,revision).get(shot.shot_id,{}).get("assessment")
            deps = [source_jid]
            donor = fallback_audio(self, shot.shot_id, payload, deps) if native and not is_video and shot.dialogue_ids else {}
            jid = register(plan.project_id, revision, "clip", shot.shot_id, payload, deps)
            attach(self.store,jid,source_jid,acceptance)
            clip_jobs[shot.shot_id] = jid
            def clip_handler(directory, source=source, duration=durations[shot.shot_id], is_video=is_video, camera=payload["camera"],native_audio=payload["native_audio"], crop=payload.get("crop_position"), donor=donor):
                options = {"crop_position":crop} if crop else {}
                options.update(donor)
                return self.media.make_clip(Path(source["path"]), directory / "clip.mp4", duration, is_video, camera,native_audio,**options)
            async def cut(shot=shot,jid=jid,handler=clip_handler,is_video=is_video):
                try:
                    await self.execute(jid,handler,self.edit_slot)
                except AgentError as exc:
                    if (not self.director or not is_video or submission_unknown(exc)
                            or exc.problem["code"] not in VIDEO_SOURCE_ERRORS):raise
                    self.director.stop_check()
                    sid=shot.shot_id
                    self.director.warn(shot,"clip","视频无法剪辑，改用关键帧运镜。"+safe_error(exc),jid)
                    video_jobs.pop(sid,None)
                    origin=images[sid]
                    still=self.store.get(origin)["result"]
                    data={"source_sha256":still["files"][0]["sha256"],"duration":durations[sid],
                          "is_video":False,"camera":"缓慢推近","media":s.media.model_dump(),"native_audio":"mute"}
                    deps = [origin]
                    options = fallback_audio(self, sid, data, deps) if native and shot.dialogue_ids else {}
                    fallback_id=register(plan.project_id,revision,"clip",sid,data,deps)
                    attach(self.store,fallback_id,origin,editorial[sid]["assessment"])
                    await self.execute(fallback_id,lambda directory:self.media.make_clip(
                        Path(still["path"]),directory/"clip.mp4",durations[sid],False,data["camera"],data["native_audio"],**options),self.edit_slot)
                    clip_jobs[sid]=fallback_id
            requests.append(cut())
        await self.batch(requests)
        clip_acceptance={}
        clips, dialogue = [], []
        offset = 0.0
        for shot in plan.shots:
            clip = self.store.get(clip_jobs[shot.shot_id])["result"]
            clips.append({"shot_id": shot.shot_id, "path": clip["path"], "duration": clip["duration"], "start": offset,"native_audio":clip.get("native_audio"),"native_policy":clip.get("native_policy")})
            cues = local_dialogues[shot.shot_id]
            if native and cues:
                if not clip.get("native_audio"):
                    if shot.shot_id in video_jobs:
                        raise AgentError(f"{shot.shot_id} 缺少原生对白音轨，请检查视频或重做本镜。未调用额外配音。")
                    clips[-1]["audio_origin"] = "static_fallback_audio_missing"
                elif clip.get("audio_origin"):
                    clips[-1]["audio_origin"] = clip["audio_origin"]
                cues = await check_speech(self, plan.project_id, revision, shot, clip, cues)
            for line in cues:
                dialogue.append({**line, "start": line["start"] + offset, "end": line["end"] + offset})
            offset += clip["duration"]
        self.review_partial = {"clips":clips,"dialogue":dialogue,"duration":offset,"dependencies":list(clip_jobs.values())+list(audio_jobs.values()),"clip_acceptance":clip_acceptance}
        quality = {"enabled": True, "scope": "keyframes_only", "shots": {sid: {k: report[k] for k in ("run_id", "status", "selected_job", "identity_checked")} for sid, report in self.store.quality_reports(plan.project_id, revision).items()}} if s.quality.enabled else {"enabled": False}
        if _clips_only:
            return {**self.review_partial,"video_jobs":video_jobs,"clip_jobs":clip_jobs}
        quality["video_review"]={"enabled":s.quality.video_enabled,"scope":"configured_sampled_frames_no_audio","shots":self.store.video_quality(plan.project_id,revision) if s.quality.video_enabled else {}}
        if plan.character_lock_enabled:
            quality["editorial"] = {"scope": "episode_keyframes", "automatic_check_enabled": s.quality.enabled,
                                     "shots": {sid: {k: r[k] for k in ("review_id", "status", "selected_job", "automatic_check")} for sid, r in editorial.items()}}
        payload = {"clip_hashes": [self.store.get(clip_jobs[x.shot_id])["result"]["files"][0]["sha256"] for x in plan.shots], "dialogue": dialogue, "audio_hashes": [self.store.get(jid)["result"]["files"][0]["sha256"] for jid in audio_jobs.values()], "media": s.media.model_dump(), "title": plan.title, "preview": no_voice, "simulated": self.simulated, "quality": quality,"tracks":fingerprint(tracks)}
        if native:
            from .util import file_hash
            payload["native_hashes"] = [file_hash(Path(c["native_audio"])) if c.get("native_audio") else None for c in clips]
        dependencies = list(clip_jobs.values()) + list(audio_jobs.values())
        jid = self.store.ensure(plan.project_id, revision, "export", "film", payload, dependencies)
        for dep in dependencies:
            attach(self.store,jid,dep)
        check_duration(s.limits.max_project_seconds,clips)
        result = await self.execute(jid, lambda directory: self.media.export(clips, dialogue, directory, plan.title, preview=no_voice, simulated=self.simulated, quality=quality,tracks=tracks,max_seconds=s.limits.max_project_seconds), self.edit_slot)
        measured = result.get("encoded_duration")
        if measured is None:
            measured = self.media.probe_video(Path(result["path"]))["duration"]
        check_duration(s.limits.max_project_seconds,clips,measured=measured)
        delivery_check=record(self.store,jid,payload,{"policy":"export-technical-v1"},scope="export_technical",status="technical_passed",actor="local_validator",evidence={"visual_acceptance":"separate", "audio_content":"not_checked", "lip_sync":"not_checked"})
        write_json(revision_dir / "delivery.json", {"revision": revision, "result": result, "job_id": jid, "simulated": self.simulated, "static_only": static_only, "identity_consistency": "needs_visual_review", "assessment":delivery_check,"story_check":"legacy_not_checked" if not plan.story_facts else "structured_and_semantic_reviewed","unverified_scopes":["audio_content","lip_sync","full_frame_video_quality"]})
        return result
