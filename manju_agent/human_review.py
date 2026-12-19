"""Explicit user judgments bound to the exact candidate and review context.

Model assessments remain untouched. A human pass is a separate acceptance,
never a fabricated vision pass or permission to change a locked identity.
"""
import json
import time
from pathlib import Path
from types import SimpleNamespace
from .util import AgentError, digest, file_hash, read_json, write_json
from .acceptance import binding
from .contracts import requirements
from .review_contracts import scope_hash
from .media import artifact

VERSION = "human-shot-review-v1"
STAGES = {"image", "tail", "video", "upscale", "clip", "export"}
EXTRAS = {"rendered_media", "crop", "segment", "previous_segment", "previous_requirements",
          "episode_shots", "sampling_issues", "audio_content", "lip_sync"}
LABELS = {"identity_mismatch":"人物长相与定妆基准不一致", "missing_subject":"缺少应出场的人物",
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


def context(d,p,plan,shot,jid,stage,extra=None):
    from .director_review import review_inputs
    from .director import settings_fingerprint,legacy_settings_fingerprints
    payload=review_inputs(d,p,plan,shot,jid,stage,context_extra=extra)[-1]
    original=shot.model_dump()
    # Technical counters owned solely by a downstream producer do not alter
    # this artifact. Keep the full source job, output, references, story,
    # prompts and review policy in scope. A stale UI action still binds the
    # entire snapshot via review_id.
    scoped=original.copy()
    if stage in {"image","tail"}:
        scoped["video_generation"]=0
    if stage in {"image","tail","video"}:
        scoped["upscale_generation"]=0
    scope={"version":VERSION,"review":scope_hash(payload),"shot":scoped,
           "workflows":workflow_files(d.root,d.production_settings)}
    key=digest({**scope,"settings":settings_fingerprint(d.production_settings)})
    # Existing manual records are immutable. Keep their exact scope when
    # reading a decision made before the planning settings were separated.
    with p.store.lock:
        rows=p.store.db.execute(
            "SELECT json_extract(report,'$.evidence.human_review.scope_key') FROM assessments "
            "WHERE json_extract(report,'$.binding.job_id')=? AND json_extract(report,'$.evidence.human_review.version')=? "
            "ORDER BY json_extract(report,'$.at') DESC",(jid,VERSION)).fetchall()
    if rows and rows[0][0]!=key:
        fingerprints={settings_fingerprint(d.production_settings),
                      *legacy_settings_fingerprints(d.production_settings,p.store,plan.project_id)}
        compatible={digest({**scope,"shot":version,"settings":fp})
                    for fp in fingerprints for version in (scoped,original)}
        key=next((row[0] for row in rows if row[0] in compatible),key)
    return key,payload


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
    key,payload=context(d,p,plan,shot,jid,stage,extra)
    report=latest(p.store,key)
    if report and report["binding"]["job_id"]==jid and valid_report(report):
        from .director_review import unresolved_review
        unresolved_review(p,plan,payload,None)
        return report
    return None


def entries(root,store,settings,plan,report):
    """Only current, known, completed visual outputs are approvable."""
    if not report or report.get("snapshot_hash")!=digest(plan.model_dump()):return []
    d=SimpleNamespace(root=root,production_settings=settings,report=report,plan=plan)
    p=SimpleNamespace(root=root,store=store,settings=settings)
    result=[]
    for index,shot in enumerate(plan.shots,1):
        for problem in report.get("remaining_problems",[]):
            if shot.shot_id not in problem.get("objects",[]):continue
            evidence=problem.get("evidence",{});checked=evidence.get("assessment")
            if isinstance(checked,str):checked=store.assessment(checked)
            checked=store.assessment(checked.get("token","")) if isinstance(checked,dict) else None
            rid=(checked or {}).get("evidence",{}).get("review_job") or evidence.get("job_id")
            item={"shot_id":shot.shot_id,"index":index,"problem":problem["message"],"can_decide":False,
                  "issues":[],"status":"pending","action":shot.action,"framing":shot.framing}
            try:
                review=store.get(rid) if rid else None
                if not review or review["project_id"]!=plan.project_id or review["kind"]!="director_review":raise AgentError("缺少当前镜头的视觉检查依据")
                original=review["payload"];stage=original["context"]["stage"];jid=original["source_job"]
                source=store.get(jid)
                if stage not in STAGES or source["kind"]=="review_preview" or source["project_id"]!=plan.project_id:raise AgentError("此项不是可人工审核的单镜素材")
                if problem.get("category")=="submission_unknown" or review["state"] in {"unknown","submitting","queued","running","validating"}:raise AgentError("请求结果尚未核对，需先完成对账，不能用人工通过替代")
                if not store.reusable(jid):raise AgentError("候选文件或上游文件已失效，请重新制作")
                if checked and (digest(checked["binding"])!=checked["token"]
                                or checked["binding"]["job_id"]!=jid
                                or checked["binding"]["output_sha256"]!=original["source_sha256"]
                                or not store.reusable(rid)):
                    raise AgentError("原检查与候选或采样文件不再匹配，请重新检查")
                # Match Production.render's two tail paths. A cast or outfit
                # change at the end must not be compared with the opening pose.
                review_shot=shot
                if stage=="tail":
                    from .character_lock import endpoint_references,endpoint_shot
                    review_shot=(endpoint_shot(plan,shot,end=True) if shot.end_frame
                                 else endpoint_references(root,store,plan,shot)[0])
                extra={k:v for k,v in original["context"].items() if k in EXTRAS}
                key,payload=context(d,p,plan,review_shot,jid,stage,extra)
                if scope_hash(original)!=scope_hash(payload):raise AgentError("分镜、参考或检查要求已改变，旧检查不能直接采用")
                from .director_review import review_inputs,unresolved_review
                unresolved_review(p,plan,payload,rid)
                paths=review_inputs(d,p,plan,review_shot,jid,stage,context_extra=extra)[2]
                frames=(checked or {}).get("evidence",{}).get("frames",[])
                if not frames:
                    folder=root/"projects"/plan.project_id/"assets"/rid/('attempt-'+str(review['attempts']))
                    if (folder/"frames.json").is_file():frames=json.loads((folder/"frames.json").read_text('utf-8'))['frames']
                files=[*source["result"]["files"],*[artifact(path) for path in paths.values()],*frames,*workflow_files(root,settings)]
                guards=[{"path":f["path"],"sha256":f["sha256"]} for f in files]
                if any(not Path(f['path']).is_file() or file_hash(Path(f['path']))!=f['sha256'] for f in guards):raise AgentError("检查图片已改变，请重新检查")
                verdict=(checked or {}).get("evidence",{}).get("verdict",{}) or evidence.get("verdict",{})
                issues=[{"code":i["code"],"title":LABELS.get(i["code"],"画面与要求不符"),"expected":i.get("expected",""),"evidence":i.get("evidence","")} for i in verdict.get("issues",[])]
                for issue in issues:
                    issue['model_expected']=issue['expected']
                    if issue['code']=='identity_mismatch':issue['expected']='保持与人物定妆基准相同的五官、脸型和发型。'
                    elif issue['code']=='wrong_state':issue['expected']='服装和人物状态应与已锁定的服装 / 状态基准一致。'
                    elif issue['code']=='missing_subject':issue['expected']='本镜应出现：'+ '、'.join(next(c.name for c in plan.characters if c.character_id==s.character_id) for s in review_shot.characters)
                previous=latest(store,key)
                status="passed" if previous and valid_report(previous) else "rejected" if previous and previous['status']=='rejected_manual' else "pending"
                references=[{"label":("已采用关键帧" if name=="accepted_keyframe" else "服装 / 状态基准" if name.startswith('outfit:') else "人物定妆基准"),"target":name,**artifact(path)} for name,path in paths.items()]
                for ref in references:
                    name=ref['target']
                    if name=='accepted_keyframe':continue
                    is_previous=name.startswith('previous_basis:');key_name=name.removeprefix('previous_basis:')
                    cid=key_name.removeprefix('outfit:').split('/')[0]
                    character=next((c.name for c in plan.characters if c.character_id==cid),cid)
                    version=payload['context']['references'].get(name,{}).get('version')
                    ref['label']=('前镜' if is_previous else '')+('服装 / 状态基准' if key_name.startswith('outfit:') else '人物定妆基准')+' · '+character+(f' · v{version}' if version else '')
                redo_stage = stage if stage in {"video","upscale"} else "image"
                if stage in {"clip","export"} and payload["context"]["motion_mode"] == "per_shot_generation":
                    # review_inputs verified the actual clip route (also for mixed episodes).
                    redo_stage = "video"
                item.update(review_id=digest([key,report["snapshot_hash"],guards]),scope_key=key,stage=stage,job_id=jid,
                            redo_stage=redo_stage,
                            source_assessment=(checked or {}).get("token"),review_job=rid,files=guards,
                            path=source["result"]["path"],frames=frames,references=references,
                            issues=issues,model_summary=verdict.get("summary",problem["message"]),can_decide=True,
                            status=status,note=(previous or {}).get('evidence',{}).get('human_review',{}).get('note',''),
                            payload=payload)
            except (AgentError,KeyError,TypeError,ValueError,OSError) as exc:item['disabled_reason']=str(exc)
            if not any(v.get('review_id') and v.get('review_id')==item.get('review_id') for v in result):result.append(item)
    return result


def queue_rejections(plan, routes):
    """Change only the requested generations. No work is dispatched here."""
    if isinstance(routes, set):
        routes=dict.fromkeys(routes,"image")
    for shot in plan.shots:
        if shot.shot_id not in routes:
            continue
        route=routes[shot.shot_id]
        if route == "video":
            shot.video_generation += 1
        elif route == "upscale":
            shot.upscale_generation += 1
        elif route == "image":
            shot.generation += 1
            shot.seed = (shot.seed + 1) % (2**63 - 1)
        else:
            raise AgentError("返工阶段无效，请重新审核")
        plan.source_revision += 1


def review_queue(root, store, settings, plan, report):
    """Only replay verified rejections from the same immutable review batch.

    Matching this queue never makes an old preview or delivery current.
    """
    from .director import matches_snapshot
    from .models import Plan
    if not report or not report.get("remaining_problems"):
        return []
    if matches_snapshot(store, settings, plan, report):
        return entries(root, store, settings, plan, report)
    try:
        path = Path(report["snapshot_path"]).resolve()
        if not path.is_relative_to((root / "projects" / plan.project_id / "director").resolve()):
            return []
        frozen = Plan.model_validate(read_json(path))
        if (frozen.project_id != plan.project_id or frozen.source_revision >= plan.source_revision
                or not matches_snapshot(store, settings, frozen, report)):
            return []
    except (KeyError, TypeError, ValueError, OSError):
        return []
    items = entries(root, store, settings, frozen, report)
    rejected = {}
    for item in items:
        if item["status"] != "rejected":
            continue
        record = latest(store, item["scope_key"])
        if not record or not _valid_decision(record, "reject", "rejected_manual"):
            return []
        evidence = record["evidence"]["human_review"]
        if (evidence.get("review_id") != item["review_id"] or evidence.get("snapshot_hash") != report["snapshot_hash"]
                or record["binding"]["job_id"] != item["job_id"]):
            return []
        # A legacy rejection always changed the drawing. New decisions bind
        # the verified downstream route inside the hashed human policy.
        route=evidence["policy"].get("redo_stage")
        if route is not None and route != item["redo_stage"]:
            return []
        rejected[item["shot_id"]]=route or "image"
    queue_rejections(frozen, rejected)
    if digest(frozen.model_dump()) != digest(plan.model_dump()):
        return []
    for item in items:
        if item["shot_id"] in rejected:
            item.update(status="rejected", can_decide=False, disabled_reason="该镜头已排入重做，继续制作时统一执行。")
    return items


def decide(root,store,settings,plan,report,review_id,decision,note=""):
    return decide_many(root,store,settings,plan,report,decision,[{"review_id":review_id,"note":note}])[0]


def decide_many(root, store, settings, plan, report, decision, reviews):
    """Validate the whole selection before recording any decision. Pass is always individual."""
    if decision not in ("pass","reject") or not isinstance(reviews,list) or not reviews:
        raise AgentError("请选择需要审核的镜头和操作")
    if len(reviews)>len(plan.shots) or (decision=="pass" and len(reviews)!=1):
        raise AgentError("通过必须逐项确认，每镜只能选择一次")
    items = {v["review_id"]:v for v in review_queue(root,store,settings,plan,report) if v.get("can_decide")}
    selected = []
    seen = set()
    for review in reviews:
        if not isinstance(review,dict) or set(review)-{"review_id","note"}:
            raise AgentError("审核条目格式无效")
        rid, note = review.get("review_id"), review.get("note","")
        item = items.get(rid) if isinstance(rid,str) else None
        if (not item or item["shot_id"] in seen or (item["status"]=="rejected" and decision=="pass")
                or (len(reviews)>1 and item["status"]!="pending")):
            raise AgentError("审核对象重复或已改变，请刷新后重新审核",code="human_review_stale")
        if not isinstance(note,str) or len(note)>1000:raise AgentError("审核备注最多1000字")
        selected.append((item,note))
        seen.add(item["shot_id"])
    return [_record_decision(root,store,plan,report,item,decision,note) for item,note in selected]


def _record_decision(root,store,plan,report,item,decision,note):
    review_id=item["review_id"]
    previous=latest(store,item['scope_key'])
    if previous and previous['evidence']['human_review']['decision']==decision and previous['evidence']['human_review']['note']==note:return previous,item
    policy={"version":VERSION,"scope_key":item['scope_key'],"decision":decision,"note":note,"files":item['files']}
    if decision=="reject":
        policy["redo_stage"]=item["redo_stage"]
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
