"""Independent, recoverable SeedVR2 tasks after the selected video has passed review."""
import asyncio
from pathlib import Path

from .util import AgentError, read_json, write_json, safe_error
from .workflows import Workflow


def policy(settings):
    return settings.upscale.model_dump() if settings.upscale.enabled else {"enabled": False}


def load_workflow(production):
    path = production.settings.local_path(production.root, production.settings.upscale.workflow)
    if not path.is_file():
        raise AgentError(f"本地放大缺少工作流登记 {path.name}，请在设置中核对 SeedVR2 工作流路径。")
    workflow = Workflow(path)
    workflow.require("video_upscale")
    return workflow


def prepare(production):
    workflow = load_workflow(production)
    production.comfy.preflight(workflow)
    return workflow


class VideoUpscale:
    def __init__(self, production, plan, revision, workflow, *, preflighted=True):
        self.p, self.plan, self.revision, self.workflow = production, plan, revision, workflow
        self._preflighted = preflighted
        self.assessments = {}

    async def run(self, sources, acceptances=None, *, direct=None):
        selected = dict(sources)
        settings = self.p.settings.upscale
        for index, shot in enumerate(self.plan.shots):
            if shot.shot_id not in sources:
                continue
            try:
                source_job = sources[shot.shot_id]
                if not self.p.store.reusable(source_job):
                    raise AgentError(f"镜头 {shot.shot_id} 的已选视频缺失或被修改，请先恢复视频")
                source = self.p.store.get(source_job)["result"]
                payload = {"source_job": source_job, "source_sha256": source["files"][0]["sha256"],
                           "multiplier": settings.multiplier, "split_latent": settings.split_latent,
                           "seed": (shot.seed + shot.upscale_generation) % (2**63 - 1),
                           "generation": shot.upscale_generation, "workflow_hash": self.workflow.hash,
                           "service": self.p.settings.comfyui.base_url, "validator_version": 1}
                from .contracts import requirements
                from .acceptance import attach, record, require_manual
                payload["requirements"]=requirements(self.plan,shot,"upscale")
                payload["native_audio"]=shot.native_audio
                accepted=(acceptances or {}).get(shot.shot_id)
                if direct:
                    # The approved edit already binds its reviewed inputs. Do not attach
                    # a raw video assessment to a different file (the final cut).
                    job = self.p.store.get(source_job)
                    if (job["kind"] != "clip" or job["project_id"] != self.plan.project_id
                            or source["path"] != source["files"][0]["path"]
                            or job["logical_id"] != shot.shot_id or source_job not in direct["payload"]["dependencies"]
                            or source["files"][0]["sha256"] != direct["payload"]["clips"][index]["sha256"]):
                        raise AgentError("镜头与当前原版不一致，无法本地放大。")
                elif self.plan.character_lock_enabled and not accepted:
                    accepted=require_manual(self.p.store,source_job,requirements(self.plan,shot,"video"),self.p.settings.quality.model_dump(),scope="video_visual")
                jid = self.p.ensure(self.plan.project_id, self.revision, "upscale", shot.shot_id, payload, [source_job])
                attach(self.p.store,jid,source_job,accepted)

                def generate(directory, jid=jid, source=source, payload=payload):
                    values = {k: payload[k] for k in ("multiplier", "split_latent", "seed")}
                    values["prefix"] = f"manju/{self.plan.project_id}/{jid}/upscaled"
                    result = self.p.comfy.run(jid, self.workflow, values, directory, source_video=Path(source["path"]))
                    measured = self.p.media.validate_upscale(Path(source["path"]), Path(result["path"]), payload["multiplier"])
                    return {**result, "source_job": payload["source_job"], "upscale": measured}

                if not self._preflighted and not self.p.store.reusable(jid):
                    await asyncio.to_thread(self.p.comfy.preflight, self.workflow)
                    self._preflighted = True
                await self.p.execute(jid, generate, self.p.gpu_slot, external="comfy")
                self.assessments[shot.shot_id]=record(self.p.store,jid,payload,{"validator":"upscale-technical-v1"},scope="upscale_technical",status="technical_passed",actor="local_validator",evidence=self.p.store.get(jid)["result"].get("upscale",{}))
                selected[shot.shot_id] = jid
            except Exception as exc:
                if not self.p.director:raise
                self.p.director.stop_check()
                self.p.director.report["hd_warnings"][shot.shot_id]=safe_error(exc)
        return selected


async def enhance(d,plan,*,cloud_project=None):
    """Keep the original export available throughout the optional GPU batch."""
    from .director import status, Budget
    from .delivery_audit import approved_export
    from .acceptance import attach, current
    p=d.p
    if d.plan is None:
        d.plan=plan
        d.report=status(d.store,plan.project_id)
        if not d.report:raise AgentError("请先生成直出版")
        d.directory=Path(d.report["snapshot_path"]).parent
        d.budget=Budget(d.store,plan.project_id,d.production_settings.autonomy)
        d.install(p)
    direct=approved_export(d.store,d.production_settings,plan,d.report)
    if not direct or direct["payload"].get("edition")!="direct":
        raise AgentError("当前分镜没有对应的直出版")
    if cloud_project:
        from .generation import Generation
        from .media import Media
        if (p.cloud or p.cloud_scope or cloud_project.project_id != plan.project_id
                or d.report.get("generation_spec") != Generation.read(cloud_project).model_dump()
                or direct["result"]["path"] != cloud_project.output_path
                or d.report["delivery"]["path"] != cloud_project.output_path):
            raise AgentError("当前项目与已交付原版不一致，未启动放大。")
        # Keep the director's original delivery settings intact for subsequent verification.
        media = p.settings.media
        scale = p.settings.upscale.multiplier
        width, height = (round(n * scale / 2) * 2 for n in (media.width, media.height))
        if max(width, height) > 4096 or min(width, height) <= min(media.width, media.height):
            raise AgentError("请调整本地放大倍率，高清版的长边不能超过 4096 像素。")
        media.width, media.height = width, height
        p.media = Media(media)
    state=d.report["result_state"]
    result=d.report["delivery"]
    revision=d.report["snapshot_hash"][:20]
    warnings={}
    d.persist(stage="upscale",hd_warnings=warnings)
    try:
        timeline=read_json(Path(result["path"]).parent/"timeline.json")
        native = bool(cloud_project and Generation.read(cloud_project).native)
        if native:
            # SeedVR2 receives silent normalized pictures. Bind the original WAV before GPU work.
            for shot, clip in zip(plan.shots, timeline["clips"], strict=True):
                original = d.store.verified_job(d.report["shot_results"][shot.shot_id]["clip_job"], invalidate=False)
                if not original or original["result"].get("native_audio") != clip.get("native_audio"):
                    raise AgentError("原声音轨缺失或已变化，请检查直出版。")
                clip["native_policy"] = original["result"].get("native_policy")
        sources,accepted={},{}
        for shot in plan.shots:
            sid=shot.shot_id
            if cloud_project:
                sources[sid] = d.report["shot_results"][sid]["clip_job"]
                continue
            video=d.report["shot_results"][sid].get("video_job")
            if not video:continue
            entry=d.report["stage_results"][sid].get("video",{})
            check=d.store.assessment(entry.get("assessment",""))
            if not current(d.store,check) or check["binding"]["job_id"]!=video:
                warnings[sid]="原视频已变化，沿用直出片段"
                continue
            sources[sid]=video
            accepted[sid]=check
        if not sources:raise AgentError("没有可增强的原视频")
        p.settings.upscale.enabled=True
        wf=load_workflow(p)
        scaler=VideoUpscale(p,plan,revision,wf,preflighted=False)
        videos=await scaler.run(sources,accepted,direct=direct if cloud_project else None)
        deps=list(direct["payload"]["dependencies"])
        enhanced=[]
        for shot,clip in zip(plan.shots,timeline["clips"],strict=True):
            sid=shot.shot_id
            source=videos.get(sid)
            if not source or source==sources[sid]:continue
            try:
                old=d.report["shot_results"][sid]["clip_job"]
                data=d.store.get(source)["result"]
                old_payload=d.store.get(old)["payload"]
                payload={**old_payload,"source_job":source,"is_video":True,
                         "source_sha256":data["files"][0]["sha256"],"upscale":policy(p.settings)}
                if cloud_project:
                    payload["media"]={**old_payload["media"],"width":width,"height":height}
                if native and clip.get("native_audio"):
                    from .util import file_hash
                    payload["original_audio_sha256"] = file_hash(Path(clip["native_audio"]))
                jid=p.ensure(plan.project_id,revision,"clip",sid,payload,[source])
                attach(d.store,jid,source,scaler.assessments[sid])
                cut=await p.execute(jid,lambda folder:p.media.make_clip(Path(data["path"]),folder/"clip.mp4",
                    clip["duration"],True,shot.camera,"mute" if native else shot.native_audio),p.edit_slot)
                deps[deps.index(old)]=jid
                clip["path"] = cut["path"]
                if not cloud_project:
                    clip.update(native_audio=cut.get("native_audio"),native_policy=cut.get("native_policy"))
                enhanced.append(sid)
            except Exception as exc:
                d.stop_check()
                warnings[sid]=safe_error(exc)
        if cloud_project and len(enhanced) != len(plan.shots):
            warnings["film"]="部分镜头未完成本地放大，已保留原版。"
        elif enhanced:
            jid,hd=await d.export({**timeline,"dependencies":deps},edition="hd")
            d.report.update(hd_job=jid,hd=hd,enhanced_shots=enhanced)
        else:
            warnings["film"]="没有镜头完成放大，保留直出版"
    except Exception as exc:
        warnings["film"]=safe_error(exc)
    finally:
        p.settings.upscale.enabled=False
        d.persist(stage="delivered",result_state=state)
        write_json(d.directory/"delivery.json",{"result":result,"director":d.report})
    if cloud_project and warnings:
        raise AgentError("本地放大未完成，原版已保留。" + next(iter(warnings.values())))
    return {**result,"plan":str(d.directory/"plan.json"),"director":d.report,"hd":d.report.get("hd"),"hd_warnings":warnings}
