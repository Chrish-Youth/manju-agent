"""Registration and node/model availability do not assert generation quality."""
from .workflows import Workflow
from .util import safe_error

def paths(settings):
    c=settings.comfyui
    return {"text":(c.image_workflow,None),"reference":(c.reference_image_workflow,"reference_image"),"first_frame":(c.video_workflow,None),"first_last":(c.first_last_workflow,"first_last"),"ref2va":(c.ref2va_workflow,"ref2va"),"first_frame_fine":(c.fine_video_workflow,None),"first_last_fine":(c.fine_first_last_workflow,"first_last"),"ref2va_fine":(c.fine_ref2va_workflow,"ref2va"),"upscale":(settings.upscale.workflow,"video_upscale")}

def status(root,settings,client=None):
    from .capabilities import Catalog
    catalog=Catalog(root)
    result={}
    for name,(path,capability) in paths(settings).items():
        detail={"registered":False,"available":False,"path":path,"validation":"not_generated"}
        try:
            w=Workflow(settings.local_path(root,path))
            if capability: w.require(capability)
            detail={"registered":True,"available":False,"nodes_weights":"not_checked","path":path,"hash":w.hash,"validation":"not_generated","evidence":catalog.summary(w.hash),"note":"工作流已登记；真实执行、内容质量与生产参数仍需分别核验"}
            if client:
                client.preflight(w)
                detail.update(available=True,nodes_weights="available",note="节点与权重选项可用；可按项目预算制作，实际结果仍需审片通过后采用")
            result[name]=detail
        except Exception as exc:
            result[name]={**detail,"note":safe_error(exc)}
    return result
