"""Explicit user judgments bound to the exact candidate and review context.

Model assessments remain untouched. A human pass is a separate acceptance,
never a fabricated vision pass or permission to change a locked identity.
"""
import json
import math
import time
from pathlib import Path
from types import SimpleNamespace
from .util import AgentError, digest, file_hash, read_json, write_json
from .acceptance import binding
from .contracts import requirements
from . import review_scope
from .review_contracts import scope_hash
from .media import artifact

VERSION = "human-shot-review-v1"
STAGES = {"image", "tail", "video", "upscale", "clip", "export"}
EXTRAS = {"rendered_media", "crop", "segment", "previous_segment", "previous_requirements",
          "episode_shots", "sampling_issues", "audio_content", "lip_sync"}
LABELS = {"identity_mismatch":"人物长相与定妆基准不一致", "missing_subject":"缺少应出场的人物", "extra_subject":"出现多余人物",
          "wrong_state":"服装或人物状态不符", "wrong_scene_prop":"场景或道具不符",
          "motion_drift":"动作或画面衔接不符", "distortion":"画面存在畸变",
          "unclear":"模型看不清，无法作出可靠判断", "prompt_conflict":"画面与分镜要求冲突"}


def workflow_files(root, settings):
    from .workflows import Workflow
    paths=[]
    for key,value in settings.comfyui.model_dump().items():
        if "workflow" in key and isinstance(value,str) and value:
            path=root/value
            if path.is_file():
                paths.append(path)
                workflow=Workflow(path)
                paths.append(path.parent/workflow.manifest["api_workflow"])
    return [artifact(p) for p in dict.fromkeys(paths)]


def check_tail_source(store, project, shot, sha):
    """An asset rename, new library version or lost old preview cannot revoke a rejection."""
    from .diagnostics import fail
    with store.lock:
        rejected = store.db.execute(
            "SELECT a.report FROM assessments a JOIN jobs j ON j.job_id=json_extract(a.report,'$.binding.job_id') "
            "WHERE j.project_id=? AND j.logical_id=? AND j.kind='end_frame_asset' "
            "AND json_extract(a.report,'$.status')='rejected_manual' "
            "AND json_extract(a.report,'$.binding.output_sha256')=?", (project, shot, sha)).fetchall()
    if rejected:
        fail("tail_replacement_required", "本镜上传尾帧已被退回，请选择不同图片、上传新尾帧或解除错误绑定。",
             category="review_inconclusive", objects=[shot], actions=["replace_tail"],
             evidence={"source_sha256": sha})


def validate_reason(item, reason):
    if reason is None:
        return
    if (not isinstance(reason, dict) or set(reason) - {"code", "object_id", "region", "at_seconds", "end_seconds"}
            or not isinstance(reason.get("code"), str) or reason["code"] not in {*LABELS, "other", "crop"}):
        raise AgentError("请从已注册的退回原因中选择")
    if "object_id" in reason and reason["object_id"] not in item["review_objects"]:
        raise AgentError("退回对象不属于本镜角色或道具")
    if reason["code"] in {"identity_mismatch","missing_subject","wrong_state"}:
        characters = item["review_characters"]
        if not characters or ("object_id" in reason and reason["object_id"] not in characters):
            raise AgentError("人物问题只能指定本镜对应的出场人物")
    if "region" in reason:
        box = reason["region"]
        if (not isinstance(box, list) or len(box) != 4 or not all(type(v) in (float, int) and 0 <= v <= 1 for v in box)
                or box[2] <= box[0] or box[3] <= box[1]):
            raise AgentError("区域需按左、上、右、下填写 0 到 1 之间的有效坐标")
    if reason["code"] == "crop":
        from .clip_repair import placement
        source = item.get("crop_source")
        if not source or "region" not in reason:
            raise AgentError("请对照本镜未裁剪原片，填写需要保留的区域")
        position = placement(source["visible"], [reason["region"]])
        if not position or position == source["position"]:
            raise AgentError("该范围超出当前画幅或与原裁剪相同，请重新选择")
        item["redo_stage"] = "clip"
        item["crop_selection"] = {"source_job":source["job_id"], "source_sha256":source["sha256"],
                                  "position":position}
    if "at_seconds" in reason or "end_seconds" in reason:
        start = reason.get("at_seconds")
        end = reason.get("end_seconds", start)
        duration = item.get("review_duration")
        if (not duration or not all(type(v) in (float, int) and 0 <= v <= duration and math.isfinite(v)
                                    for v in (start, end)) or end < start):
            raise AgentError("请填写本镜实际时长内的相对起止秒数")


def suggested_reason(item):
    """Only one unambiguous, validated location can prefill the single selection."""
    if len(item["issues"]) != 1:
        return None
    issue = item["issues"][0]
    objects = [issue[k] for k in ("character_id","prop_id") if issue.get(k)]
    if len(objects)>1 or not objects and "at_seconds" not in issue:
        return None
    reason = {k:issue[k] for k in ("code","at_seconds","end_seconds") if k in issue}
    if objects:
        reason["object_id"] = objects[0]
    validate_reason(item,reason)
    return reason


def context(d,p,plan,shot,jid,stage,extra=None,*,inputs=None):
    from .director_review import review_inputs
    review=review_inputs(d,p,plan,shot,jid,stage,context_extra=extra)
    paths,payload=review[2],review[-1]
    inputs=inputs or review_scope.ReviewInputs(d.root,d.production_settings)
    workflows=inputs.manifest(d.plan,d.report)[1]
    original=shot.model_dump()
    # Technical counters owned solely by a downstream producer do not alter
    # this artifact. Keep the full source job, output, references, story,
    # prompts and review policy in scope. A stale UI action still binds the
    # entire snapshot via review_id.
    scoped=original.copy()
    # The review payload binds only the feedback applicable at this stage.
    scoped.pop("rework_decision", None)
    if stage not in {"clip", "export"}:
        scoped.pop("clip_crop_decision", None)
    if stage == "image":
        scoped.pop("tail_generation", None)
        if shot.video_mode == "first_last":
            # Only the end asset is downstream. Keep the original end-state
            # text, continuity, cast, workflow manifest and drawing contract.
            scoped["end_frame"] = None
    if stage in {"image","tail"}:
        scoped["video_generation"]=0
    if stage in {"image","tail","video"}:
        scoped["upscale_generation"]=0
    scope={"version":VERSION,"review":scope_hash(payload),"shot":scoped,
           "workflows":workflows}
    settings_key = inputs.fingerprint(stage)
    key=digest({**scope,"settings":settings_key})
    # Existing manual records are immutable. Keep their exact scope when
    # reading a decision made before the planning settings were separated.
    with p.store.lock:
        rows=p.store.db.execute(
            "SELECT json_extract(report,'$.evidence.human_review.scope_key') FROM assessments "
            "WHERE json_extract(report,'$.binding.job_id')=? AND json_extract(report,'$.evidence.human_review.version')=? "
            "ORDER BY json_extract(report,'$.at') DESC",(jid,VERSION)).fetchall()
    if rows and rows[0][0]!=key:
        prior = {**scoped, "end_frame":original["end_frame"]}
        legacy = digest({**scope, "shot":prior, "settings":settings_key})
        if rows[0][0] == legacy:
            return legacy,payload,paths,workflows
        fingerprints=set(review_scope.historical_hashes(d.production_settings,p.store,plan.project_id))
        try:
            old_files=workflow_files(d.root,d.production_settings)
        except (AgentError,OSError,ValueError,KeyError,TypeError):
            # Do not infer an old scope if its full manifest is unavailable.
            return key,payload,paths,workflows
        compatible={key} | {digest({**scope,"workflows":old_files,"shot":version,"settings":fp})
                            for fp in fingerprints for version in (scoped,prior,original)}
        key=next((row[0] for row in rows if row[0] in compatible),key)
    return key,payload,paths,workflows


def valid_report(report):
    """No network or mutation; also used by downstream acceptance gates."""
    return _valid_decision(report, "pass", "accepted_manual")


def _valid_decision(report, decision, status):
    value=report.get("evidence",{}).get("human_review",{})
    try:
        return bool(value.get("version")==VERSION and value.get("decision")==decision
                    and value.get("stage") in STAGES and report.get("actor")=="user"
                    and report.get("status")==status and value.get("confirmed_current_candidate") is True
                    and value['files'] and value['files']==value['policy']['files']
                    and value['scope_key']==value['policy']['scope_key'] and value['policy']['decision']==decision
                    and digest(report["binding"])==report["token"]
                    and report["binding"]["policy_hash"]==digest(value["policy"])
                    and all(Path(f["path"]).is_file() and file_hash(Path(f["path"]))==f["sha256"] for f in value["files"]))
    except (KeyError,TypeError,OSError):return False


def latest(store,key):
    with store.lock:
        row=store.db.execute("SELECT report FROM assessments WHERE json_extract(report,'$.evidence.human_review.scope_key')=? ORDER BY json_extract(report,'$.at') DESC LIMIT 1",(key,)).fetchone()
    return json.loads(row[0]) if row else None


def approved(d,p,plan,shot,jid,stage,extra=None):
    if stage not in STAGES:return None
    with p.store.lock:
        if not p.store.db.execute("SELECT 1 FROM assessments WHERE json_extract(report,'$.binding.job_id')=? AND json_extract(report,'$.evidence.human_review.version')=? LIMIT 1",(jid,VERSION)).fetchone():return None
    key,payload,_,_=context(d,p,plan,shot,jid,stage,extra)
    report=latest(p.store,key)
    if report and report["binding"]["job_id"]==jid and valid_report(report):
        from .director_review import unresolved_review
        unresolved_review(p,plan,payload,None)
        return report
    return None


def clip_options(store, report, shot, clip, item):
    """Show the actual uncropped producer only when its selection is still valid."""
    from .acceptance import current, output_sha
    from .clip_repair import visible_size
    job = store.get(clip["payload"]["source_job"])
    stage = "upscale" if job["kind"] == "upscale" else "video"
    selected = report["stage_results"][shot.shot_id][stage]
    checked = store.assessment(selected["assessment"])
    if (selected["job_id"] != job["job_id"] or not current(store, checked)
            or checked["binding"]["job_id"] != job["job_id"]
            or output_sha(store, job["job_id"]) != clip["payload"]["source_sha256"]):
        raise AgentError("本镜原片或放大输出已变更，请刷新后重新检查")
    evidence = checked["evidence"]
    coverage = evidence.get("coverage", {})
    if evidence.get("human_review"):
        review = store.get(evidence["human_review"]["source_review_job"])
        coverage = review["result"]["coverage"]
    size = coverage.get("source_size")
    if size:
        visible = visible_size({"width":size[0],"height":size[1]}, clip["payload"]["media"])
        if visible != (1,1):
            item["crop_source"] = {**job["result"]["files"][0], "job_id":job["job_id"], "visible":visible,
                                   "position":clip["payload"].get("crop_position",[.5,.5])}
    return stage


def entries(root,store,settings,plan,report,*,inputs=None,rejections=None):
    """Only current, known, completed visual outputs are approvable."""
    from .director_repair import visible_problems
    if not report or report.get("snapshot_hash")!=digest(plan.model_dump()):return []
    inputs=inputs or review_scope.ReviewInputs(root,settings)
    d=SimpleNamespace(root=root,production_settings=settings,report=report,plan=plan)
    p=SimpleNamespace(root=root,store=store,settings=settings)
    result=[]
    problems=visible_problems(report)
    for index,shot in enumerate(plan.shots,1):
        for problem in problems:
            if shot.shot_id not in problem.get("objects",[]):continue
            if problem.get("category")=="delivery_warning":
                evidence=problem["evidence"]
                result.append({"shot_id":shot.shot_id,"index":index,"action":shot.action,"framing":shot.framing,
                    "category":"delivery_warning","status":"pending","can_decide":False,"blocking":False,
                    "stage":problem["stage"],"severity":problem["severity"],"code":problem["code"],
                    "problem":problem["message"],"job_id":evidence.get("job_id"),
                    "review_id":digest([report["snapshot_hash"],problem]),
                    "issues":[{**i,"title":LABELS.get(i["code"],i["code"])} for i in evidence.get("issues",[])],
                    "disabled_reason":"此项只供复看，可在分镜中重做。不会自动通过或触发生成。"})
                continue
            evidence=problem.get("evidence",{});checked=evidence.get("assessment")
            token=checked.get("token") if isinstance(checked,dict) else checked
            checked=store.assessment(token) if isinstance(token,str) else None
            rid=(checked or {}).get("evidence",{}).get("review_job") or evidence.get("job_id")
            item={"shot_id":shot.shot_id,"index":index,"problem":problem["message"],"can_decide":False,
                  "issues":[],"status":"pending","action":shot.action,"framing":shot.framing}
            if problem.get("code") == "tail_replacement_required":
                item.update(redo_stage="replace_tail", stage="tail", status="rejected", disabled_reason=problem["message"])
                result.append(item)
                continue
            try:
                review=store.get(rid) if rid else None
                if not review or review["project_id"]!=plan.project_id or review["kind"]!="director_review":raise AgentError("缺少当前镜头的视觉检查依据")
                original=review["payload"];stage=original["context"]["stage"];jid=original["source_job"]
                source=store.get(jid)
                if stage not in STAGES or source["kind"]=="review_preview" or source["project_id"]!=plan.project_id:raise AgentError("此项不是可人工审核的单镜素材")
                if problem.get("category")=="submission_unknown" or review["state"] in {"unknown","submitting","queued","running","validating"}:raise AgentError("请求结果尚未核对，需先完成对账，不能用人工通过替代")
                if (not checked or checked.get("actor")!="vision_reviewer"
                        or checked.get("status") not in {"needs_review","review_conflict"}
                        or checked["evidence"].get("verdict",{}).get("decision") not in {"uncertain","rework"}
                        or problem.get("code") not in {"director_visual_blocked","review_conflict","director_budget_exhausted",
                                                       "director_repair_budget","director_job_budget","strategy_ineffective",
                                                       "strategy_review_retry_limit"}):
                    raise AgentError("没有可裁决的完整视觉争议，需先处理执行或检查问题。")
                saved=report.get("settings_scopes") or {}
                if (stage=="export" and saved.get("full")==report.get("settings_hash")
                        and report.get("review_delivery",saved.get("delivery"))!=inputs.scopes["delivery"]):
                    raise AgentError("交付参数已改变，请重新导出并检查当前片段。")
                if not store.reusable(jid,invalidate=False):raise AgentError("候选文件或上游文件已失效，请重新制作")
                binding=checked["binding"]
                if (digest(binding)!=checked["token"] or binding["job_id"]!=jid
                        or binding["output_sha256"]!=original["source_sha256"]
                        or binding["input_hash"]!=source["input_hash"] or binding["scope"]!=stage+"_visual"
                        or digest(original)!=review["input_hash"]
                        or digest(original["context"])!=binding["requirements_hash"]
                        or digest(original["policy"])!=binding["policy_hash"]
                        or not store.reusable(rid,invalidate=False)
                        or review["result"]["verdict"]!=checked["evidence"]["verdict"]):
                    raise AgentError("原检查与候选或采样文件不再匹配，请重新检查")
                # Match Production.render's two tail paths. A cast or outfit
                # change at the end must not be compared with the opening pose.
                review_shot=shot
                if stage=="tail":
                    from .character_lock import endpoint_references,endpoint_shot
                    review_shot=(endpoint_shot(plan,shot,end=True) if shot.end_frame
                                 else endpoint_references(root,store,plan,shot)[0])
                extra={k:v for k,v in original["context"].items() if k in EXTRAS}
                key,payload,paths,workflows=context(d,p,plan,review_shot,jid,stage,extra,inputs=inputs)
                if scope_hash(original)!=scope_hash(payload):raise AgentError("分镜、参考或检查要求已改变，旧检查不能直接采用")
                from .director_review import unresolved_review
                unresolved_review(p,plan,payload,rid)
                frames=(checked or {}).get("evidence",{}).get("frames",[])
                if not frames:
                    folder=root/"projects"/plan.project_id/"assets"/rid/('attempt-'+str(review['attempts']))
                    if (folder/"frames.json").is_file():frames=json.loads((folder/"frames.json").read_text('utf-8'))['frames']
                basis={**payload["context"]["references"],**payload["context"]["anchors"]}
                reference_files={name:{"path":str(path.resolve()),"sha256":basis[name]["sha256"]}
                                 for name,path in paths.items()}
                files=[*source["result"]["files"],*reference_files.values(),*frames,*workflows]
                guards=[{"path":f["path"],"sha256":f["sha256"]} for f in files]
                if any(not Path(f['path']).is_file() or store.asset_hash(Path(f['path']))!=f['sha256'] for f in guards):raise AgentError("检查图片已改变，请重新检查")
                verdict=(checked or {}).get("evidence",{}).get("verdict",{}) or evidence.get("verdict",{})
                issues=[{"code":i["code"],"title":LABELS.get(i["code"],"画面与要求不符"),"expected":i.get("expected",""),"evidence":i.get("evidence","")} for i in verdict.get("issues",[])]
                for issue, reported in zip(issues, verdict.get("issues", [])):
                    issue.update({k:reported[k] for k in ("character_id","prop_id","at_seconds","end_seconds")
                                  if reported.get(k) is not None})
                    issue['model_expected']=issue['expected']
                    if issue['code']=='identity_mismatch':issue['expected']='保持与人物定妆基准相同的五官、脸型和发型。'
                    elif issue['code']=='wrong_state':issue['expected']='服装和人物状态应与已锁定的服装 / 状态基准一致。'
                    elif issue['code']=='missing_subject':issue['expected']='本镜应出现：'+ '、'.join(next(c.name for c in plan.characters if c.character_id==s.character_id) for s in review_shot.characters)
                previous=latest(store,key)
                if previous and valid_report(previous):
                    status="passed"
                elif previous and _valid_decision(previous,"reject","rejected_manual"):
                    status="rejected"
                    if rejections is not None:
                        rejections[key]=previous
                else:
                    status="pending"
                references=[{"label":"已采用关键帧","target":name,**file} for name,file in reference_files.items()]
                for ref in references:
                    name=ref['target']
                    if name=='accepted_keyframe':continue
                    is_previous=name.startswith('previous_basis:');key_name=name.removeprefix('previous_basis:')
                    cid=key_name.removeprefix('outfit:').split('/')[0]
                    character=next((c.name for c in plan.characters if c.character_id==cid),cid)
                    version=payload['context']['references'].get(name,{}).get('version')
                    ref['label']=('前镜' if is_previous else '')+('服装 / 状态基准' if key_name.startswith('outfit:') else '人物定妆基准')+' · '+character+(f' · v{version}' if version else '')
                redo_stage = stage if stage in {"video","upscale"} else "image"
                if stage == "tail":
                    expected = "end_frame_asset" if shot.end_frame else "end_frame"
                    if source["kind"] != expected or source["logical_id"] != shot.shot_id:
                        raise AgentError("尾帧来源与当前镜头不一致，请重新检查")
                    redo_stage = "replace_tail" if shot.end_frame else "tail"
                if stage in {"clip","export"} and payload["context"]["motion_mode"] == "per_shot_generation":
                    clip = source if stage == "clip" else store.get(report["shot_results"][shot.shot_id]["clip_job"])
                    redo_stage = clip_options(store, report, shot, clip, item)
                    if status == "rejected" and previous["evidence"]["human_review"]["policy"].get("redo_stage") == "clip":
                        redo_stage = "clip"
                item.update(review_id=digest([key,report["snapshot_hash"],guards]),scope_key=key,stage=stage,job_id=jid,
                            redo_stage=redo_stage, review_duration=review["result"]["coverage"].get("duration"),
                            review_start=(original["context"].get("segment") or {}).get("start", 0),
                            review_characters=[c.character_id for c in review_shot.characters],
                            review_objects=[c.character_id for c in review_shot.characters] + list(review_shot.prop_ids),
                            reason=(previous or {}).get("evidence",{}).get("human_review",{}).get("policy",{}).get("reason"),
                            source_assessment=(checked or {}).get("token"),review_job=rid,files=guards,
                            path=source["result"]["path"],frames=frames,references=references,
                            issues=issues,model_summary=verdict.get("summary",problem["message"]),can_decide=True,
                            status=status,note=(previous or {}).get('evidence',{}).get('human_review',{}).get('note',''),
                            payload=payload)
                try:
                    if suggestion := suggested_reason(item):
                        item["suggested_reason"] = suggestion
                except AgentError as exc:
                    item["location_warning"] = str(exc)
            except (AgentError,KeyError,TypeError,ValueError,OSError) as exc:item['disabled_reason']=str(exc)
            if not any(v.get('review_id') and v.get('review_id')==item.get('review_id') for v in result):result.append(item)
    return result


def rejection_route(item, record):
    if item["redo_stage"] == "clip":
        return {"clip_crop_decision":record["token"]}
    if record["evidence"]["human_review"]["policy"].get("recheck"):
        return {"stage":item["redo_stage"], "rework_decision":record["token"]}
    return item["redo_stage"]


def queue_rejections(plan, routes):
    """Change only the requested generations. No work is dispatched here."""
    if isinstance(routes, set):
        routes=dict.fromkeys(routes,"image")
    for shot in plan.shots:
        if shot.shot_id not in routes:
            continue
        route=routes[shot.shot_id]
        if isinstance(route, dict) and set(route)=={"stage","rework_decision"}:
            shot.rework_decision = route["rework_decision"]
            route = route["stage"]
        if isinstance(route, dict) and set(route)=={"clip_crop_decision"}:
            shot.clip_crop_decision = route["clip_crop_decision"]
        elif route == "replace_tail":
            if not shot.end_frame:
                raise AgentError("当前镜头未绑定上传尾帧")
        elif route == "tail":
            if shot.end_frame or not shot.end_frame_prompt.strip():
                raise AgentError("当前镜头没有独立生成尾帧的依据")
            shot.tail_generation += 1
        elif route == "video":
            shot.video_generation += 1
        elif route == "upscale":
            shot.upscale_generation += 1
        elif route == "image":
            shot.generation += 1
            shot.seed = (shot.seed + 1) % (2**63 - 1)
        else:
            raise AgentError("返工阶段无效，请重新审核")
        if isinstance(route, str):
            shot.clip_crop_decision = None
        plan.source_revision += 1


def active_batch(report):
    return report.get("retained_reviews",report) if report else {}


def retain_batch(d, previous):
    """A desktop restart may open the frozen plan in a new director directory."""
    if not previous or previous.get("motion_mode")!=d.report["motion_mode"]:
        return
    exact=previous.get("snapshot_hash")==digest(d.plan.model_dump())
    if exact and previous.get("casting_problems"):
        d.report["casting_problems"]=previous["casting_problems"]
    batch=active_batch(previous)
    if not any(p.get("category")!="delivery_warning" for p in batch.get("remaining_problems",[])):
        return
    if not exact:
        # Only an exact replay of recorded rejections may cross revisions.
        items=review_queue(d.root,d.store,d.production_settings,d.plan,batch)
        if not any(i.get("status")=="rejected" for i in items):
            return
    # Keep review evidence independent of the new preflight. No old delivery,
    # spending authority, controller state or preview is imported.
    fields={"snapshot_path","snapshot_hash","motion_mode","settings_hash","settings_scopes",
            "review_basis","review_delivery","remaining_problems","stage_results","shot_results"}
    d.report["retained_reviews"]={k:batch[k] for k in fields if k in batch}
    d.report["remaining_problems"]=batch["remaining_problems"]


def review_queue(root, store, settings, plan, report, *, inputs=None):
    """Only replay verified rejections from the same immutable review batch.

    Matching this queue never makes an old preview or delivery current.
    """
    from .models import Plan
    report=active_batch(report)
    from .director_repair import visible_problems
    if not visible_problems(report):
        return []
    inputs=inputs or review_scope.ReviewInputs(root,settings)
    if not review_scope.review_block(root, store, settings, plan, report, inputs=inputs):
        return entries(root, store, settings, plan, report, inputs=inputs)
    try:
        path = Path(report["snapshot_path"]).resolve()
        if not path.is_relative_to((root / "projects" / plan.project_id / "director").resolve()):
            return []
        frozen = Plan.model_validate(read_json(path))
        if (frozen.project_id != plan.project_id or frozen.source_revision >= plan.source_revision
                or review_scope.review_block(root, store, settings, frozen, report, inputs=inputs)):
            return []
    except (KeyError, TypeError, ValueError, OSError):
        return []
    # Reconstruct the frozen batch from the same verified records that established each status.
    records = {}
    items = entries(root, store, settings, frozen, report, inputs=inputs, rejections=records)
    rejected = {}
    for item in items:
        # A replacement reminder is not a fresh decision on the frozen batch.
        if item["status"] != "rejected" or not item.get("scope_key"):
            continue
        record = records.get(item["scope_key"])
        if not record:
            return []
        evidence = record["evidence"]["human_review"]
        if (evidence.get("review_id") != item["review_id"] or evidence.get("snapshot_hash") != report["snapshot_hash"]
                or record["binding"]["job_id"] != item["job_id"]):
            return []
        # A legacy rejection always changed the drawing. New decisions bind
        # the verified downstream route inside the hashed human policy.
        route=evidence["policy"].get("redo_stage")
        legacy_tail = route == "image" and item["stage"] == "tail"
        if route is not None and route != item["redo_stage"] and not legacy_tail:
            return []
        rejected[item["shot_id"]] = rejection_route(item,record) if route and not legacy_tail else "image"
    queue_rejections(frozen, rejected)
    if digest(frozen.model_dump()) != digest(plan.model_dump()):
        return []
    for item in items:
        if item["shot_id"] in rejected:
            message = ("请重新选择或上传尾帧，或解除原绑定后填写尾帧要求。" if item["redo_stage"] == "replace_tail"
                       else "该镜头已排入重做，继续制作时统一执行。")
            item.update(status="rejected", can_decide=False, disabled_reason=message)
    return items


def decide(root,store,settings,plan,report,review_id,decision,note=""):
    return decide_many(root,store,settings,plan,report,decision,[{"review_id":review_id,"note":note}])[0]


def decide_many(root, store, settings, plan, report, decision, reviews):
    """Validate the whole selection before recording any decision. Pass is always individual."""
    if decision not in ("pass","reject") or not isinstance(reviews,list) or not reviews:
        raise AgentError("请选择需要审核的镜头和操作")
    if len(reviews)>len(plan.shots) or (decision=="pass" and len(reviews)!=1):
        raise AgentError("通过必须逐项确认，每镜只能选择一次")
    report=active_batch(report)
    items = {v["review_id"]:v for v in review_queue(root,store,settings,plan,report) if v.get("can_decide")}
    selected = []
    seen = set()
    for review in reviews:
        if not isinstance(review,dict) or set(review)-{"review_id","note","reason"}:
            raise AgentError("审核条目格式无效")
        rid, note = review.get("review_id"), review.get("note","")
        item = items.get(rid) if isinstance(rid,str) else None
        if (not item or item["shot_id"] in seen or (item["status"]=="rejected" and decision=="pass")
                or (len(reviews)>1 and item["status"]!="pending")):
            raise AgentError("审核对象重复或已改变，请刷新后重新审核",code="human_review_stale")
        if not isinstance(note,str) or len(note)>1000:raise AgentError("审核备注最多1000字")
        if decision != "reject" and review.get("reason") is not None:
            raise AgentError("只有退回可填写返工原因")
        reason = review.get("reason")
        if decision == "reject" and reason is None:
            reason = item.get("suggested_reason")
        validate_reason(item, reason)
        item["reason"] = reason
        selected.append((item,note))
        seen.add(item["shot_id"])
    return [_record_decision(root,store,plan,report,item,decision,note) for item,note in selected]


def _record_decision(root,store,plan,report,item,decision,note):
    review_id=item["review_id"]
    previous=latest(store,item['scope_key'])
    saved = (previous or {}).get("evidence", {}).get("human_review", {})
    if (saved.get("decision") == decision and saved.get("note") == note
            and saved.get("policy", {}).get("reason") == item.get("reason")):
        return previous,item
    policy={"version":VERSION,"scope_key":item['scope_key'],"decision":decision,"note":note,"files":item['files']}
    if decision=="reject":
        policy["redo_stage"]=item["redo_stage"]
        if item.get("reason"):
            policy["reason"] = item["reason"]
        if item.get("crop_selection"):
            policy["crop_selection"] = item["crop_selection"]
        elif item.get("reason"):
            from .repair_focus import manual_target
            policy["recheck"] = {"project":plan.project_id, "shot":item["shot_id"], "stage":item["stage"],
                                 "target":manual_target(item)}
    value=binding(store,item['job_id'],item['payload']['context'],policy,scope='human_visual')
    human={"version":VERSION,"policy":policy,"scope_key":item['scope_key'],"review_id":review_id,
           "project_id":plan.project_id,"shot_id":item['shot_id'],"stage":item['stage'],"decision":decision,"note":note,
           "source_assessment":item['source_assessment'],"source_review_job":item['review_job'],"files":item['files'],
           "confirmed_current_candidate":True,"snapshot_hash":report['snapshot_hash']}
    accepted={"token":digest(value),"binding":value,"status":"accepted_manual" if decision=='pass' else 'rejected_manual',
              "actor":"user","at":time.time(),"evidence":{"human_review":human,"automatic_check":"unchanged"}}
    store.put_assessment(accepted)
    store.event(item['job_id'],{"type":"human_review","decision":decision,"assessment":accepted['token']})
    write_json(root/'projects'/plan.project_id/'human-reviews'/(accepted['token']+'.json'),accepted)
    return accepted,item
