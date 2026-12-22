"""Independent, recoverable SeedVR2 tasks after the selected video has passed review."""
import asyncio
from pathlib import Path

from .util import AgentError, read_json, write_json, safe_error
from .workflows import Workflow


def policy(settings):
    return settings.upscale.model_dump() if settings.upscale.enabled else {"enabled": False}


def prepare(production):
    path = production.settings.local_path(production.root, production.settings.upscale.workflow)
    if not path.is_file():
        raise AgentError(f"已启用视频放大，但缺少工作流登记 {path.name}；请在设置中配置 SeedVR2 路线或关闭放大")
    workflow = Workflow(path)
    workflow.require("video_upscale")
    production.comfy.preflight(workflow)
    return workflow


class VideoUpscale:
    def __init__(self, production, plan, revision, workflow):
        self.p, self.plan, self.revision, self.workflow = production, plan, revision, workflow
        self.assessments = {}

    async def run(self, sources, acceptances=None):
        selected = dict(sources)
        settings = self.p.settings.upscale
        for shot in self.plan.shots:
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
                if self.plan.character_lock_enabled and not accepted:
                    accepted=require_manual(self.p.store,source_job,requirements(self.plan,shot,"video"),self.p.settings.quality.model_dump(),scope="video_visual")
                jid = self.p.ensure(self.plan.project_id, self.revision, "upscale", shot.shot_id, payload, [source_job])
                attach(self.p.store,jid,source_job,accepted)

                def generate(directory, jid=jid, source=source, payload=payload):
                    values = {k: payload[k] for k in ("multiplier", "split_latent", "seed")}
                    values["prefix"] = f"manju/{self.plan.project_id}/{jid}/upscaled"
                    result = self.p.comfy.run(jid, self.workflow, values, directory, source_video=Path(source["path"]))
                    measured = self.p.media.validate_upscale(Path(source["path"]), Path(result["path"]), payload["multiplier"])
                    return {**result, "source_job": payload["source_job"], "upscale": measured}

                await self.p.execute(jid, generate, self.p.gpu_slot, external="comfy")
                self.assessments[shot.shot_id]=record(self.p.store,jid,payload,{"validator":"upscale-technical-v1"},scope="upscale_technical",status="technical_passed",actor="local_validator",evidence=self.p.store.get(jid)["result"].get("upscale",{}))
                selected[shot.shot_id] = jid
            except Exception as exc:
                if not self.p.director:raise
                self.p.director.stop_check()
                self.p.director.report["hd_warnings"][shot.shot_id]=safe_error(exc)
        return selected


async def enhance(d,plan):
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
    state=d.report["result_state"]
    result=d.report["delivery"]
    revision=d.report["snapshot_hash"][:20]
    warnings={}
    d.persist(stage="upscale",hd_warnings=warnings)
    try:
        timeline=read_json(Path(result["path"]).parent/"timeline.json")
        sources,accepted={},{}
        for shot in plan.shots:
            sid=shot.shot_id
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
        wf=await asyncio.to_thread(prepare,p)
        scaler=VideoUpscale(p,plan,revision,wf)
        videos=await scaler.run(sources,accepted)
        deps=list(direct["payload"]["dependencies"])
        enhanced=[]
        for shot,clip in zip(plan.shots,timeline["clips"],strict=True):
            sid=shot.shot_id
            source=videos.get(sid)
            if not source or source==sources[sid]:continue
            try:
                old=d.report["shot_results"][sid]["clip_job"]
                data=d.store.get(source)["result"]
                payload={**d.store.get(old)["payload"],"source_job":source,
                         "source_sha256":data["files"][0]["sha256"],"upscale":policy(p.settings)}
                jid=p.ensure(plan.project_id,revision,"clip",sid,payload,[source])
                attach(d.store,jid,source,scaler.assessments[sid])
                cut=await p.execute(jid,lambda folder:p.media.make_clip(Path(data["path"]),folder/"clip.mp4",
                    clip["duration"],True,shot.camera,shot.native_audio),p.edit_slot)
                deps[deps.index(old)]=jid
                clip.update(path=cut["path"],native_audio=cut.get("native_audio"),native_policy=cut.get("native_policy"))
                enhanced.append(sid)
            except Exception as exc:
                d.stop_check()
                warnings[sid]=safe_error(exc)
        if enhanced:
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
    return {**result,"plan":str(d.directory/"plan.json"),"director":d.report,"hd":d.report.get("hd"),"hd_warnings":warnings}
