"""Independent, recoverable SeedVR2 tasks after the selected video has passed review."""
from pathlib import Path

from .util import AgentError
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

            try:
                await self.p.execute(jid, generate, self.p.gpu_slot, external="comfy")
            except AgentError as exc:
                if not self.p.director:raise
                selected[shot.shot_id],self.assessments[shot.shot_id]=await self.p.director.upscale_failure(self.p,shot,jid,accepted,exc)
                continue
            self.assessments[shot.shot_id]=record(self.p.store,jid,payload,{"validator":"upscale-technical-v1"},scope="upscale_technical",status="technical_passed",actor="local_validator",evidence=self.p.store.get(jid)["result"].get("upscale",{}))
            selected[shot.shot_id] = jid
        return selected
