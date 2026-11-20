"""Exact-profile capability evidence. Registration/weights are never production proof."""
import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from .util import AgentError,digest,file_hash,read_json,write_json
from .diagnostics import fail
from .workflows import Workflow
from .media import artifact

VERSION="capability-evidence-v1"
GPU_KINDS={"image","image_candidate","look_candidate","end_frame","video","video_candidate","upscale"}
PRODUCTION_POLICY="generate_review_repair-v1"
LEGACY_CERTIFICATION_BLOCKS={"capability_route_unverified","capability_profile_unverified"}


def profile(payload,kind):
    references=payload.get("refs",payload.get("references",[]))
    count=len(references)
    if kind in {"video","video_candidate"} and payload.get("mode")!="ref2va":count=2 if payload.get("mode")=="first_last" else 1 if payload.get('mode')=='first_frame' else None
    return {"kind":"upscale" if kind=="upscale" else "video" if kind in {"video","video_candidate"} else "image",
            "aspect_ratio":payload.get("aspect_ratio"),"megapixels":payload.get("megapixels"),"references":count,
            "duration":payload.get("duration") if kind in {"video","video_candidate"} else None,
            "mode":payload.get("mode"),"multiplier":payload.get("multiplier"),"split_latent":payload.get("split_latent"),
            "source_dimensions":payload.get("source_dimensions"),"source_frames":payload.get("source_frames")}


def case_for(plan,shot,kind):
    if kind=="look_candidate":return "casting_candidate"
    if kind=="upscale":return "upscale_identity"
    if kind=="end_frame":return "end_state"
    if kind in {"video","video_candidate"}:return "turn_or_occlusion" if any(k in shot.action.lower() for k in ("转","遮挡","交叉","turn","cross","occlu")) else "motion_identity"
    identities={c.visual_identity_id for c in plan.characters if c.character_id in {b.character_id for b in shot.characters}}
    return "two_independent_people" if len(identities)>1 else "shared_identity_states" if len(shot.characters)>1 else "single_identity_pose" if shot.characters else "scene_only"


def actual_profile(root,store,media,job):
    from PIL import Image
    from .models import AssetRef
    from .references import resolve
    value=profile(job["payload"],job["kind"])
    payload=job["payload"];geometry=[];known=True
    if job["kind"]=="upscale":
        source=store.get(payload["source_job"])["result"]
        measured=media.video_metrics(Path(source["path"]))
        value.update(source_dimensions=[measured["width"],measured["height"]],source_frames=measured["frames"],source_fps=measured["fps"])
    elif job["kind"] in {"video","video_candidate"} and payload.get("mode")!="ref2va":
        # Before dispatch there is no video result. Inspect the actual, pinned
        # input files; saved upload receipts are only a historical fallback.
        def image_geometry(item,expected=None):
            try:
                path=Path(item["path"])
                files=item.get("files") or []
                recorded=item.get("sha256") or (files[0].get("sha256") if files else None)
                if not (recorded or expected) or not path.is_file():return None
                actual=file_hash(path)
                if recorded and actual!=recorded or expected and actual!=expected:return None
                with Image.open(path) as image:
                    image.load()
                    return [image.width,image.height]
            except (KeyError,TypeError,ValueError,OSError):return None
        def job_image(identifier):
            try:return store.get(identifier).get("result") or {}
            except (AgentError,KeyError):return {}
        roles=["first_frame"] if value["references"]==1 else ["first_frame","last_frame"] if value["references"]==2 else []
        inputs={}
        first=job_image(payload["keyframe_job"]) if payload.get("keyframe_job") else {}
        inputs["first_frame"]=image_geometry(first,payload.get("first_frame_sha256") or payload.get("keyframe_sha256"))
        if "last_frame" in roles:
            expected=payload.get("last_frame_sha256")
            inputs["last_frame"]=None
            if expected:
                for row in store.db.execute("SELECT dependency FROM dependencies WHERE job_id=?",(job["job_id"],)).fetchall():
                    measured=image_geometry(job_image(row[0]),expected)
                    if measured:
                        inputs["last_frame"]=measured
                        break
                # Unlocked legacy plans can bind a concrete library tail
                # without creating an end_frame_asset dependency.
                if inputs["last_frame"] is None:
                    for ref in payload.get("references",[]):
                        if ref.get("sha256")!=expected or not ref.get("asset_id"):continue
                        try:
                            item=resolve(root,store,[AssetRef.model_validate({k:ref[k] for k in ("asset_id","version","purpose","target_id") if k in ref})],media_type="image")[0]
                            inputs["last_frame"]=image_geometry(item,expected)
                        except (AgentError,KeyError,ValueError,OSError):continue
                        if inputs["last_frame"] is not None:break
        result=job.get("result") or {}
        if roles and any(inputs.get(role) is None for role in roles) and result.get("path"):
            auditfile=Path(result["path"]).parent/"submission.json"
            if auditfile.is_file():
                saved=read_json(auditfile)
                files=[f for f in saved.get("resolved_files",[]) if f.get("semantic") in roles]
                valid=saved.get("input_hash") in {None,job.get("input_hash")} and sorted(f["semantic"] for f in files)==sorted(roles)
                if valid:
                    for item in files:
                        role=item["semantic"]
                        if inputs.get(role) is None:
                            inputs[role]=image_geometry(item,payload.get(role+"_sha256"))
        geometry=[inputs[role] for role in roles if inputs.get(role) is not None]
        known=bool(roles) and all(inputs.get(role) is not None for role in roles)
    else:
        for ref in payload.get("refs",payload.get("references",[])):
            try:
                if ref.get("asset_id")=="first_frame" and payload.get("first_frame_job"):
                    source=store.get(payload["first_frame_job"])["result"]
                    with Image.open(source["path"]) as image:geometry.append([image.width,image.height])
                    continue
                item=resolve(root,store,[AssetRef.model_validate({k:ref[k] for k in ("asset_id","version","purpose","target_id") if k in ref})])[0]
                if item["media_type"]=="image":
                    with Image.open(item["path"]) as image:geometry.append([image.width,image.height])
                else:
                    measured=media.video_metrics(Path(item["path"]));geometry.append({k:measured[k] for k in ("width","height","frames","fps")})
            except (AgentError,KeyError,ValueError,OSError):known=False
    value.update(input_geometry=geometry,input_geometry_known=known)
    return value


def environment(workflow,settings,client):
    # Read-only local service inspection; never executes a workflow.
    client.preflight(workflow)
    info=client.json("/system_stats")
    system=info.get("system",{})
    devices=[{k:d.get(k) for k in ("name","type","index","vram_total")} for d in info.get("devices",[])]
    model_root=Path(settings.comfyui.models_path).resolve()
    models=[]
    for value in sorted({v for node in workflow.graph.values() for v in node["inputs"].values() if isinstance(v,str) and v.lower().endswith((".safetensors",".gguf",".pt",".pth",".ckpt",".onnx"))}):
        # Local model identity is filename + size + mtime, explicitly not a byte hash.
        matches=[p for p in model_root.rglob(Path(value).name) if p.is_file()] if model_root.is_dir() else []
        if len(matches)!=1:fail("capability_model_identity","无法唯一定位登记权重的本机版本",objects=[value],actions=["inspect_model_directory"])
        path=matches[0]
        if not path.resolve().is_relative_to(model_root):fail("capability_model_path","模型标识路径越界")
        stat=path.stat();models.append({"name":value,"path":str(path),"bytes":stat.st_size,"mtime_ns":stat.st_mtime_ns})
    value={"system":{k:system.get(k) for k in ("os","python_version","pytorch_version","comfyui_version")},"devices":devices,
           "models":models,"node_types":sorted({n["class_type"] for n in workflow.graph.values()}),
           "model_identity_basis":"local_filename_size_mtime_not_full_weight_sha256"}
    source_root=model_root.parent
    code=[]
    for folder in (source_root/"comfy_extras",source_root/"custom_nodes"):
        if not folder.is_dir():continue
        for file in sorted(folder.rglob("*.py")):
            if any(part in {"__pycache__",".git",".venv","node_modules","site-packages"} for part in file.parts):continue
            stat=file.stat();code.append((str(file.relative_to(source_root)),stat.st_size,stat.st_mtime_ns))
    node_file=source_root/"nodes.py"
    if node_file.is_file():code.append(("nodes.py",node_file.stat().st_size,node_file.stat().st_mtime_ns))
    value["local_node_implementation_id"]=digest(code)
    value["node_implementation_identity_basis"]="python_source_paths_size_mtime_not_full_byte_hash"
    return {**value,"fingerprint":digest(value),"observed_at":time.time(),"nodes_weights":"available"}


class Catalog:
    def __init__(self,root):self.root=Path(root);self.directory=self.root/"data/capabilities"

    def records(self):
        values=[]
        for path in sorted(self.directory.glob("*.json")):
            try:
                value=read_json(path)
                if value.get("version")==VERSION:values.append(value)
            except (OSError,ValueError):continue
        return values

    def current(self,value,*,workflow_hash=None,environment_hash=None):
        if workflow_hash is not None and value.get("workflow_hash")!=workflow_hash:return False
        if environment_hash is not None and value.get("environment",{}).get("fingerprint")!=environment_hash:return False
        try:
            for proof in value.get("artifacts",[]):
                file=Path(proof["path"])
                if not file.is_file() or file_hash(file)!=proof["sha256"]:return False
        except (OSError,KeyError,TypeError,ValueError):return False
        return bool(value.get("artifacts"))

    def find(self,workflow,env,requested,case):
        matches=[r for r in self.records() if self.current(r,workflow_hash=workflow.hash,environment_hash=env["fingerprint"]) and r.get("profile")==requested and case in r.get("cases",[]) and r.get("execution",{}).get("status")=="succeeded" and r.get("execution",{}).get("proof")!="legacy_missing" and r.get('execution',{}).get('mapping')=='saved_input_graph_history_verified' and r.get("technical",{}).get("status")=="passed" and r.get("content",{}).get("status")=="independent_pass"]
        return matches[-1] if matches else None

    def require(self,workflow,env,requested,case):
        """Strict evidence lookup for explicit certification tools, not dispatch."""
        match=self.find(workflow,env,requested,case)
        if not match:fail("capability_profile_unverified","该参数组合没有匹配的独立验收记录；正式制作可按项目预算生成并检查实际结果",actions=["inspect_capability_evidence"],evidence={"workflow_hash":workflow.hash,"requested":requested,"case":case,"environment":env["fingerprint"]})
        return match

    def route_readiness(self,workflow,env):
        """Explain the existing production gate without executing or approving it."""
        records=[v for v in self.records() if v.get("workflow_hash")==workflow.hash]
        rows=[]
        for value in records:
            missing=[]
            if not self.current(value):missing.append("artifact_changed_or_missing")
            fingerprint=value.get("environment",{}).get("fingerprint")
            if not fingerprint:missing.append("environment_not_recorded")
            elif fingerprint!=env["fingerprint"]:missing.append("environment_changed")
            execution=value.get("execution",{})
            if execution.get("status")!="succeeded" or execution.get("proof") in {None,"legacy_missing"}:missing.append("execution_evidence_incomplete")
            if execution.get("mapping")!="saved_input_graph_history_verified":missing.append("input_mapping_not_verified")
            if value.get("technical",{}).get("status")!="passed":missing.append("technical_not_passed")
            if value.get("content",{}).get("status")!="independent_pass":missing.append("independent_content_not_passed")
            rows.append({"id":value.get("id"),"missing":missing})
        return {"workflow_hash":workflow.hash,"environment":env["fingerprint"],"records":len(rows),
                "eligible_records":sum(not r["missing"] for r in rows),"record_gaps":rows,
                "scope":"route_precheck_only_exact_profile_and_case_checked_before_dispatch"}

    def summary(self,workflow_hash):
        values=[v for v in self.records() if v.get("workflow_hash")==workflow_hash]
        current=[v for v in values if self.current(v)]
        return {"records":len(values),"valid_artifacts":len(current),"real_execution":sum(v.get("execution",{}).get("status")=="succeeded" for v in current),
                "technical_passed":sum(v.get("technical",{}).get("status")=="passed" for v in current),
                "independent_content_passed":sum(v.get("content",{}).get("status")=="independent_pass" for v in current),
                "profiles":[{"id":v["id"],"profile":v.get("profile"),"cases":v.get("cases",[]),"content":v.get("content",{}).get("status"),"environment_known":bool(v.get("environment",{}).get("fingerprint"))} for v in current],
                "scope":"exact_recorded_profiles_only_no_low_resolution_or_reference_count_extrapolation"}

    def record_job(self,store,job,media,*,environment_snapshot=None,cases=(),historical=False,elapsed=None,source_root=None):
        # A UUID prompt receipt and actual saved graph/history are required.
        if not store.reusable(job["job_id"]) or job["payload"].get("simulated") or job["payload"].get("workflow_hash") in {None,"simulated"}:raise AgentError("不能将模拟任务或失效输出登记为真实能力")
        try:uuid.UUID(job["prompt_id"])
        except (ValueError,TypeError,AttributeError):raise AgentError("缺少真实Comfy提交标识") from None
        output=Path(job["result"]["path"])
        directory=output.parent
        graph=directory/"workflow.json";history=directory/"history.json"
        artifacts=[artifact(output)]
        proof="legacy_missing"
        if graph.is_file() and history.is_file():
            api=read_json(graph);saved=read_json(history)
            # Some earlier executors saved the one record, others the history map.
            record=saved.get(job["prompt_id"],saved)
            prompt=record.get("prompt",[])
            if len(prompt)>2 and digest(prompt[2])==digest(api) and record.get("status",{}).get("status_str")=="success":
                proof="saved_graph_and_history_audited";artifacts += [artifact(graph),artifact(history)]
        # Hash submitted-input receipts too. Legacy files may lack these, which
        # is reported rather than reconstructed as if observed at execution.
        for name in ("resolved-references.json","reference-inputs.json","submission.json","environment.json"):
            file=directory/name
            if file.is_file():artifacts.append(artifact(file))
        complete=directory/"execution-evidence.json"
        if complete.is_file():
            completed=read_json(complete)
            if completed.get("simulated") or completed.get("comfy_transport")=="injected":raise AgentError("测试替身回执不能登记为真实执行")
            if completed.get("job_id")!=job["job_id"] or completed.get("input_hash")!=job["input_hash"] or completed.get("prompt_id")!=job["prompt_id"] or completed.get("generation_status")!="succeeded":
                raise AgentError("能力登记执行证据与实际任务不符")
            artifacts.append(artifact(complete))
            if proof!="legacy_missing":proof="execution_evidence_and_history_audited"
        submission=directory/"submission.json";mapping="not_recorded"
        if submission.is_file():
            submitted=read_json(submission)
            valid=submitted.get('input_hash')==job['input_hash'] and submitted.get('graph_sha256')==digest(read_json(graph)) and submitted.get('history_graph_sha256')==submitted.get('graph_sha256') and submitted.get('input_evidence')=='local_uploads_hashed'
            files=submitted.get('resolved_files',[])
            valid=valid and all(Path(f['path']).is_file() and file_hash(Path(f['path']))==f['sha256'] for f in files)
            mapping="saved_input_graph_history_verified" if valid else "incomplete_or_changed"
            if valid:artifacts.extend(artifact(Path(f['path'])) for f in files)
        if output.suffix.lower() in {".mp4",".webm",".mov"}:metrics=media.video_metrics(output)
        else:
            from PIL import Image
            with Image.open(output) as image:image.load();metrics={"width":image.width,"height":image.height,"decoded":True}
        parameters=[{"node":key,"type":node['class_type'],"parameters":{k:v for k,v in node['inputs'].items() if k in {'steps','cfg','sampler_name','scheduler','seed','noise_seed','shift','denoise','multiplier','split_latent'}}} for key,node in (read_json(graph) if graph.is_file() else {}).items() if isinstance(node,dict) and node.get('inputs')]
        value={"version":VERSION,"workflow_hash":job["payload"]["workflow_hash"],"profile":actual_profile(source_root or self.root,store,media,job),"sampling_parameters":parameters,"input_requirements_hash":digest(job['payload']),"source_workspace":str(source_root or self.root),
               "cases":list(cases),"environment":environment_snapshot or {"fingerprint":None,"at_execution":"not_recorded"},
               "execution":{"status":"succeeded","job_id":job["job_id"],"prompt_id":job["prompt_id"],"proof":proof,"mapping":mapping,"historical":historical},
               "technical":{"status":"passed","metrics":metrics,"scope":"decode_dimensions_duration_frames_audio_presence"},
               "content":{"status":"not_checked","independent_review":None},
               "resources":{"elapsed_seconds":elapsed,"peak_vram_bytes":None,"peak_vram_basis":"not_measured","device":(environment_snapshot or {}).get("devices")},"artifacts":artifacts}
        value["id"]=digest(value)[:32];write_json(self.directory/(value["id"]+".json"),value)
        return value

    def confirm(self,identifier,*,annotation_path,note):
        from .util import safe_error
        import re
        if not re.fullmatch(r"[0-9a-f]{32}",identifier):raise AgentError("能力记录ID无效")
        path=self.directory/(identifier+".json")
        value=read_json(path)
        if not self.current(value) or value["execution"]["proof"]=="legacy_missing" or value['execution'].get('mapping')!='saved_input_graph_history_verified' or not value.get("environment",{}).get("fingerprint") or not value["profile"].get("input_geometry_known"):
            raise AgentError("执行/版本证据不完整或失效，不能确认生产能力")
        annotation=read_json(Path(annotation_path))
        if annotation.get("capability_id")!=identifier or annotation.get("output_sha256")!=value["artifacts"][0]["sha256"] or annotation.get("verdict")!="pass" or not annotation.get("independent_observer"):
            raise AgentError("独立内容核对未绑定当前实际结果")
        if not note.strip():raise AgentError("请填写实际独立核对说明")
        value["content"]={"status":"independent_pass","independent_review":artifact(Path(annotation_path)),"note":safe_error(RuntimeError(note)),"at":time.time()}
        value["artifacts"].append(artifact(Path(annotation_path)));write_json(path,value)
        return value


def workflow_for(settings,root,wanted):
    from .routes import paths
    for name,(path,_) in paths(settings).items():
        try:
            workflow=Workflow(settings.local_path(root,path))
            if workflow.hash==wanted:return name,workflow
        except (AgentError,OSError,ValueError):continue
    fail("capability_workflow_missing","实际任务工作流未在当前配置登记",objects=[wanted])


def require_job(d,p,job):
    if p.simulated or job["kind"] not in GPU_KINDS:return
    name,workflow=workflow_for(p.settings,p.root,job["payload"].get("workflow_hash"))
    env=environment(workflow,p.settings,p.comfy)
    shot=next((s for s in d.plan.shots if s.shot_id==job["logical_id"]),None)
    case=case_for(d.plan,shot,job["kind"]) if shot else "casting_candidate"
    requested=actual_profile(p.root,p.store,p.media,job)
    if not requested["input_geometry_known"]:
        fail("capability_input_geometry_unknown","实际输入参考缺失、改变或无法确定尺寸；未派发GPU任务",category="input_constraint",objects=[job["job_id"]],evidence={"requested":requested})
    evidence=Catalog(p.root).find(workflow,env,requested,case)
    d.report.setdefault("capability_choices",{})[job["job_id"]]={"route":name,"evidence":evidence["id"] if evidence else None,"profile":requested,"environment":env["fingerprint"],
            "independent_validation":"matched_record" if evidence else "not_verified","production_policy":PRODUCTION_POLICY,"quality_status":"not_implied"}
    # Keep evidence from the actual production attempt, without certifying it.
    directory=p.root/"projects"/job["project_id"]/"assets"/job["job_id"]/f"attempt-{job['attempts']+1}"
    write_json(directory/"environment.json",env)


def precheck(d,*,static_only=False,keyframes_only=False):
    """Check executable configuration; historical certification is informative.

    Each production result still needs current inspection and adoption. A new
    workflow/profile can be tried within the ordinary, cumulative project budget.
    """
    p=d.p
    if p.simulated or p.validation_budget is not None:return
    from .routes import paths
    wanted=set()
    casting=any(not i.reference_lock for i in d.plan.visual_identities)
    if casting:wanted.add("text")
    for shot in d.plan.shots:
        wanted.add("reference" if shot.characters or shot.image_route=="reference" else "text")
        if not static_only and not keyframes_only and shot.workflow_kind!="text_to_image":
            wanted.add(shot.video_mode+("_fine" if d.production_settings.media.export_profile=="fine" else ""))
            if shot.video_mode=="first_last":wanted.add("reference")
            if d.production_settings.upscale.enabled:wanted.add("upscale")
    registered=paths(d.production_settings);catalog=Catalog(p.root)
    for name in sorted(wanted):
        if name not in registered:fail("capability_workflow_missing","路线未登记",objects=[name])
        workflow=Workflow(d.production_settings.local_path(p.root,registered[name][0]))
        # Existing output can be checked/exported without dispatching its route.
        kinds={"image","image_candidate","look_candidate","end_frame"} if name in {"text","reference"} else {"upscale"} if name=="upscale" else {"video","video_candidate"}
        jobs=[p.store.get(j["job_id"]) for j in p.store.listing(d.plan.project_id) if j["kind"] in kinds]
        existing=[j for j in jobs if j["payload"].get("workflow_hash")==workflow.hash]
        if existing and all(p.store.reusable(j["job_id"]) or j.get("prompt_id") for j in existing):continue
        capability=registered[name][1]
        if capability:workflow.require(capability)
        env=environment(workflow,d.production_settings,p.comfy)
        readiness=catalog.route_readiness(workflow,env)
        d.report.setdefault("route_readiness",{})[name]=readiness
