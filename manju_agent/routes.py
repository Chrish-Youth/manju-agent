"""Registration and node/model availability do not assert generation quality."""
from pathlib import Path

from .workflows import Workflow
from .util import safe_error

def paths(settings):
    c=settings.comfyui
    return {"text":(c.image_workflow,None),"reference":(c.reference_image_workflow,"reference_image"),"first_frame":(c.video_workflow,None),"first_last":(c.first_last_workflow,"first_last"),"ref2va":(c.ref2va_workflow,"ref2va"),"first_frame_fine":(c.fine_video_workflow,None),"first_last_fine":(c.fine_first_last_workflow,"first_last"),"ref2va_fine":(c.fine_ref2va_workflow,"ref2va"),"upscale":(settings.upscale.workflow,"video_upscale")}

def required(plan,settings,*,static_only=False,keyframes_only=False):
    # The director enables locks even for a freshly imported, unbound plan.
    if plan.production_strategy!="manual" and not plan.character_lock_enabled:
        from .character_lock import enable
        plan=enable(plan)
    wanted=set()
    if any(not i.reference_lock for i in plan.visual_identities):
        wanted.add("text")
        if len(plan.visual_identities)>1:wanted.add("reference")
    if any(not o.reference_lock for c in plan.characters for o in c.outfits) and plan.character_lock_enabled:
        wanted.add("reference")
    for shot in plan.shots:
        needs_reference=shot.image_route=="reference" or (plan.character_lock_enabled and shot.characters)
        wanted.add("reference" if needs_reference else "text")
        if static_only or keyframes_only or shot.workflow_kind=="text_to_image":
            continue
        wanted.add(shot.video_mode+("_fine" if settings.media.export_profile=="fine" else ""))
        if shot.video_mode=="first_last" and not shot.end_frame:wanted.add("reference")
        if settings.upscale.enabled and plan.production_strategy == "manual":
            wanted.add("upscale")
    return wanted


def status(root,settings,client=None,*,required_routes=None):
    from .capabilities import Catalog
    catalog=Catalog(root)
    result={}
    for name,(path,capability) in paths(settings).items():
        detail={"registered":False,"available":False,"path":path,"validation":"not_generated"}
        try:
            w=Workflow(settings.local_path(root,path))
            if capability: w.require(capability)
            detail={"registered":True,"available":False,"nodes_weights":"not_checked","path":path,"hash":w.hash,"validation":"not_generated","evidence":catalog.summary(w.hash),"note":"工作流已登记；真实执行、内容质量与生产参数仍需分别核验"}
            if client and (required_routes is None or name in required_routes):
                client.preflight(w)
                detail.update(available=True,nodes_weights="available",note="节点与权重选项可用；可按项目预算制作，实际结果仍需审片通过后采用")
            result[name]=detail
        except FileNotFoundError as exc:
            missing = Path(exc.filename).name if exc.filename else path
            result[name]={**detail,"note":f"找不到工作流文件 {missing}，请在设置中核对路径及配套的执行图。"}
        except Exception as exc:
            result[name]={**detail,"note":safe_error(exc)}
    return result
