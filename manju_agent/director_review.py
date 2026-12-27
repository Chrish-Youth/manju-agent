"""Output-bound visual checks with original masters, keyframes and temporal coverage."""
import json
import re
from pathlib import Path
from . import review_regions, repair_focus
from .opening import shot_view
from .util import AgentError,UnknownSubmission,read_json,write_json,digest,file_hash
from .diagnostics import fail
from .references import review_references
from .character_lock import endpoint_shot, structured_opening, scene_description, partial_view
from .contracts import requirements
from .media import artifact
from .acceptance import attach,output_sha,record,current
from .quality import image_data,technical_review,visual_request_options
from .sampling import extract
from .visual_audit import contract,validate,VERSION,VisualIssue
from .validation_budget import call_marked,pending_marker

PORTRAIT_RULE=("定妆须为单幅单人肖像，面部清晰。person_count 统计画面里人物出现的次数，同一张脸左右并排两次也须计为 2。"
               "拼图、分屏、重复人像或多视图均不得通过，按实际证据判定 rework；看不清时判定 uncertain。"
               "只按指定画风核对画法，不要求复现剧情布景和光照。允许符合画风的柔和渐变、阴影、高光、衣褶以及不影响人物参考的轻微背景细节。"
               "中性背景是生成偏好。仅当布景遮挡人物或明显妨碍辨认时才按wrong_scene_prop返工，说明受影响的具体部位。"
               "背景有景深、远景或渐变本身不扣分，不得归为distortion。严重人体畸变须返工。"
               "state_passed独立核对明确指定的服装类别、颜色、状态和款式。未指定的领口、袖型、松紧或纹理不作否决依据，背景不参与服装判断。"
               "不构成缺陷的观察写入summary，不列入issues。明显偏离目标画风（如二维漫画变为照片或三维渲染）才判 style_passed=false 并返工。")
PRIMARY_AUDITION={"version":"primary-audition-v1","purpose":"establish_first_visual_identity",
        "requirements":["requested_appearance","one_person","clear_visible_face","outfit","style"],
        "existing_face_comparison":"not_applicable; no identity anchor exists yet",
        "identity_result":"not_applicable","identity_passed":None,
        "rule":"首张主身份候选按原始外观设定审查并建立基准，不与不存在的旧脸比较；看不清或外观不符仍不能通过。"}


def response_schema(model, *, text_requirements=(), primary_audition=False, portrait=False):
    from .planning import provider_schema
    exclude = ["checks"]
    if not text_requirements:
        exclude.append("text_evidence")
    schema = provider_schema(model, exclude=exclude)
    # The model can report a problem without reconstructing a frame-by-frame audit.
    for item in (schema, schema["properties"]["subjects"]["items"], schema["properties"]["issues"]["items"]):
        item.pop("required", None)
    if primary_audition:
        schema["properties"]["identity_passed"]={"type":"null","enum":[None]}
        schema["properties"]["subjects"]["items"]["properties"]["identity"]={"type":"string","enum":["not_applicable"]}
    if portrait or primary_audition:
        from .portrait_review import PortraitFacts
        schema["properties"]["portrait"]=provider_schema(PortraitFacts)
        schema["required"]=["decision","summary","person_count","face_visible","identity_passed","state_passed",
                            "style_passed","subjects","issues","portrait"]
        schema["properties"]["subjects"]["items"]["required"]=["character_id","identity","state","visibility","evidence"]
    return schema


def _overlay_reported(text):
    """Older reviews sometimes describe a visible caption but excuse its spelling."""
    for clause in re.split(r"[，,。；;\n]", text):
        if re.search(r"上一版|旧版|历史|原先|曾经|已(?:消失|去除|清除|修复)|未见|没有|不存在|不含|未(?:发现|出现|检测|显示)"
                     r"|无(?:任何|明显)?(?:对白|硬)?(?:字幕|水印|乱码)|禁止|不得|不确定|无法确认", clause):
            continue
        if re.search(r"(?:出现|可见|叠加|带有|存在|底部有|下方有)(?:了|明显的?|错误的?|额外的?|多余的?|对白|硬|乱码)*(?:字幕|水印|乱码)"
                     r"|(?:字幕|画面文字)(?:为|是|呈现|出现)乱码"
                     r"|字幕(?:显示|内容为|文本)?[‘“「\"]|对白字幕与.{1,80}一致", clause):
            return True
    return False


def _resolved_missing(verdict, payload, coverage, cast):
    """Only a fully covered historical absence can be contradicted by current evidence."""
    if (not payload.get("repair_basis_job") or len(verdict.issues) != 1
            or verdict.decision == "uncertain" or verdict.person_count != len(cast)
            or not all((verdict.identity_passed, verdict.state_passed, verdict.style_passed))
            or {p.character_id for p in verdict.subjects} != cast
            or len(verdict.subjects) != len(cast)):
        return False
    issue = verdict.issues[0]
    notes = verdict.summary + "。" + issue.evidence
    if (issue.code != "missing_subject" or issue.character_id not in cast
            or not re.search(r"repair_check|上一版|旧记录|历史缺陷|误报", notes, re.I)
            or issue.at_seconds is None or issue.end_seconds is None):
        return False
    person = next(p for p in verdict.subjects if p.character_id == issue.character_id)
    # Frame indices cannot override a reported absence. “未见缺失” describes a correction.
    absence = r"(?:缺人|缺失|消失|缺席|无人|未入画|不在画|未出现|不见|离开画面)"
    claims = re.sub(r"(?:无|没有|未见|未发现|未出现|不存在)(?:任何|明显|再)?" + absence,
                    "", notes + "。" + person.evidence)
    if re.search(r"未(?:修复|解决|返回)|(?:当前|本次|新版|仍|依旧|再次|依然|\d+帧|帧\d+)[^，。；\n]{0,24}" + absence, claims):
        return False
    target = dict(code=issue.code, characters=[issue.character_id],
                  at_seconds=issue.at_seconds, end_seconds=issue.end_seconds)
    if (person.visibility != "face_visible" or person.identity != "match"
            or any(p.visibility == "missing" or "mismatch" in (p.identity, p.state) for p in verdict.subjects)
            or target not in payload.get("repair_checks", [])):
        return False
    for window in coverage.get("repair_windows", []):
        if window["target"] == target:
            inside = {p["index"] for p in coverage["points"]
                      if issue.at_seconds <= p["relative_at"] <= issue.end_seconds}
            required = set(window["required_indices"])
            return bool(required) and len(inside) >= 2 and (inside | required).issubset(person.frame_indices)
    return False


def cloud_video_findings(verdict, raw, payload, coverage, cast, solo):
    """Normalize only the current cloud source video, before normal visual validation."""
    overlay = raw.get("unexpected_overlay") is True
    for issue in verdict.issues:
        if _overlay_reported(issue.evidence):
            overlay = True
            if issue.code in {"unclear", "other", "prompt_conflict", "distortion"}:
                issue.code, issue.noncritical = "distortion", False
    if overlay or _overlay_reported(verdict.summary):
        overlay = True
        if not any(i.code == "distortion" and not i.noncritical for i in verdict.issues):
            verdict.issues.append(VisualIssue(code="distortion", evidence="原视频含意外文字、字幕或水印。"))
        verdict.summary = "原视频含意外文字、字幕或水印，须返工。" + verdict.summary
        verdict.decision = "rework"
    # A partially visible second person can contradict a reported head count of one.
    if solo and not any(i.code == "extra_subject" for i in verdict.issues):
        for person in verdict.subjects:
            if (person.character_id not in cast and person.visibility in {"face_visible", "partial", "back_view"}
                    and person.frame_indices and person.evidence):
                verdict.issues.append(VisualIssue(code="extra_subject", evidence=person.evidence))
                verdict.summary = "单人镜头出现额外人物。" + verdict.summary
                verdict.decision = "rework"
                break
    if _resolved_missing(verdict, payload, coverage, cast):
        verdict.issues.clear()
        verdict.decision = "pass"
        verdict.summary = "当前人物证据覆盖全部缺人复核帧，上一版缺陷已消失。"
    return overlay


def evidence_limit(d, stage):
    limit = d.budget.policy["max_evidence_reviews"]
    if stage in {"video", "upscale", "clip", "export"}:
        limit = min(limit, d.production_settings.quality.video_sampling.max_extra_reviews)
    return limit


def review_motion_mode(d,p,shot,stage,job,segment):
    """Review the actual clip source, including when the episode mixes routes."""
    if stage not in {"clip","export"}:
        return d.report.get("motion_mode","per_shot_generation")
    clip=job
    if stage=="export":
        saved=d.report.get("shot_results",{}).get(shot.shot_id,{})
        clip=p.store.get(saved["clip_job"]) if saved.get("clip_job") else None
        if (not clip or not segment or segment.get("shot_id")!=shot.shot_id
                or segment.get("path")!=(clip.get("result") or {}).get("path")
                or saved.get("clip_sha256")!=output_sha(p.store,clip["job_id"])):
            fail("review_clip_stale","成片分段与当前镜头片段不符",objects=[shot.shot_id])
    if (clip["kind"]!="clip" or clip["project_id"]!=job["project_id"] or clip["logical_id"]!=shot.shot_id
            or not isinstance(clip["payload"].get("is_video"),bool)):
        fail("review_clip_source","缺少当前镜头的生成方式和片段绑定",objects=[shot.shot_id])
    return "per_shot_generation" if clip["payload"]["is_video"] else "static_comic_camera"


def review_inputs(d,p,plan,shot,jid,stage,*,supplement=0,refs_override=None,context_extra=None,prior_issues=()):
    sha=output_sha(p.store,jid);job=p.store.get(jid)
    refs=refs_override if refs_override is not None else review_references(d.root,p.store,plan,shot)
    ids={c.character_id for c in shot.characters}
    refs={k:v for k,v in refs.items() if k in ids or any(k.startswith("outfit:"+cid+"/") for cid in ids)}
    if stage in {"video","upscale","clip","export","continuity"} and shot.continuity:
        end_refs=review_references(d.root,p.store,plan,endpoint_shot(plan,shot,end=True))
        refs.update({k:v for k,v in end_refs.items() if k.startswith("outfit:") and any(k.startswith("outfit:"+cid+"/") for cid in ids)})
    motion_mode=review_motion_mode(d,p,shot,stage,job,(context_extra or {}).get("segment"))
    visual_shot=shot_view(plan,shot) if stage=="image" and structured_opening(plan,shot) else shot
    basis=contract(plan,visual_shot,stage,refs,motion_mode=motion_mode)
    if stage in {"identity","outfit"}:
        basis["portrait_layout"]=PORTRAIT_RULE
    if stage=='identity' and (context_extra or {}).get('casting_audition')==PRIMARY_AUDITION:
        locked_ids={i.visual_identity_id for i in plan.visual_identities if i.reference_lock}
        if refs or any(s['identity_required'] or s['identity_sha256'] or s['visual_identity_id'] in locked_ids for s in basis['subjects']):
            fail('primary_audition_basis','首次定妆规则不能用于已有锁定基准的同脸检查',category='execution_mapping')
        basis['required_checks'].append('appearance');basis['applicable_checks']['appearance']=True
    previous_requirements=(context_extra or {}).get("previous_requirements")
    if previous_requirements:
        previous_id=previous_requirements.get("shot_id")
        previous_shot=next((s for s in d.plan.shots if s.shot_id==previous_id),None)
        if previous_shot:
            for key,item in review_references(d.root,p.store,d.plan,previous_shot).items():refs["previous_basis:"+key]=item
    anchors={}
    if stage in {"video","upscale","clip","export"}:
        image_stage=d.report.get("stage_results",{}).get(shot.shot_id,{}).get("image")
        if image_stage:
            accepted=p.store.assessment(image_stage["assessment"])
            if not current(p.store,accepted):fail("review_keyframe_stale","检查所用关键帧的采用已失效",category="review_inconclusive")
            keyframe=p.store.get(image_stage["job_id"])["result"]
            anchors["accepted_keyframe"]={"path":keyframe["path"],"sha256":output_sha(p.store,image_stage["job_id"]),"assessment":accepted["token"]}
        elif shot.characters:fail("review_keyframe_missing","人物视频或裁剪检查缺少当前已通过关键帧",category="review_inconclusive")
    for item in [*refs.values(),*anchors.values()]:
        if not Path(item["path"]).is_file() or p.store.asset_hash(Path(item["path"]))!=item["sha256"]:fail("reference_changed","视觉审查基准或关键帧已改变")
    paths={k:Path(v["path"]) for k,v in {**refs,**anchors}.items()}
    context={"stage":stage,"requirements":requirements(plan,shot,stage),"style":plan.style,
             "references":{k:{x:v.get(x) for x in ("asset_id","version","sha256","purpose","description")} for k,v in refs.items()},
             "anchors":{k:{x:v.get(x) for x in ("sha256","assessment")} for k,v in anchors.items()},
             "visual_contract":basis,"identity_required":any(s["identity_required"] for s in basis["subjects"]),"state_required":any(s["state_required"] for s in basis["subjects"]),
             "supplement":supplement,"prior_issues":list(prior_issues),"original_basis_only":True,
             **(context_extra or {}),"motion_mode":motion_mode}
    if stage == "video":
        # Use the shot and real voice timing, never the writer's invented dialogue.
        writer = job["payload"].get("prompt_job")
        source = p.store.get(writer)["payload"].get("context",{}) if writer else job["payload"].get("performance",{})
        view = shot
        if job["payload"].get("provider") == "aliyun" and job["payload"].get("video_prompt_version") in (2, 3):
            from .cloud_generation import solo_video, video_view
            view = video_view(plan, shot)
            context["solo_video"] = solo_video(plan, shot)
        context["performance"] = {"intent": view.action,
                                  "camera": view.camera, "dialogue": source.get("dialogue", [])}
    checks = repair_focus.review_targets(d, p.store, shot, job, stage)
    if context.get("source_diagnosis"):
        checks = checks + context["source_diagnosis"]["targets"]
    if checks:
        context["repair_checks"] = checks
    policy={"version":VERSION,"model":d.production_settings.quality.vision_model,"host":p.settings.aliyun.base_url,
            "supplement":supplement,"sampling":d.production_settings.quality.video_sampling.model_dump()}
    if stage in {"image","video"}:
        policy["review_prompt_version"]=3 if "solo_video" in context else 2
    payload={"source_job":jid,"source_sha256":sha,"context":context,"policy":policy}
    if supplement:
        review_regions.bind(p.store, payload)
    return sha,job,paths,basis,anchors,context,policy,payload


def _pending_review(p,rid,message):
    # Preflight may stop before Production.execute() sees the job.
    error=UnknownSubmission(message)
    error.problem["evidence"]["job_id"]=rid
    if getattr(p,"director",None):
        p.dispatch_block=error
    raise error


def unresolved_review(p,plan,payload,rid):
    # A semantic upgrade is not permission to resend an unknown old request.
    with p.store.lock:
        rows=p.store.db.execute("SELECT job_id,payload,state,attempts FROM jobs WHERE project_id=? AND kind='director_review' AND state IN ('unknown','submitting','running','queued','validating')",(plan.project_id,)).fetchall()
    for row in rows:
        old=json.loads(row['payload'])
        if row['job_id']==rid or not row['attempts'] or old.get('source_job')!=payload['source_job'] or old.get('source_sha256')!=payload['source_sha256'] or old.get('context',{}).get('stage')!=payload['context']['stage']:continue
        from .reconciliation import local_receipt
        if local_receipt(p.root,p.store,p.store.get(row["job_id"])):continue
        _pending_review(p,row["job_id"],'同素材尚有未知审片请求，先对账；修改检查契约不能重复派发')


async def review(d,p,plan,shot,jid,stage,*,supplement=0,parent=None,refs_override=None,context_extra=None,prior_issues=()):
    from .director import VisualVerdict,CALL
    sha,job,paths,basis,anchors,context,policy,payload=review_inputs(d,p,plan,shot,jid,stage,supplement=supplement,refs_override=refs_override,context_extra=context_extra,prior_issues=prior_issues)
    primary=stage=='identity' and context.get('casting_audition')==PRIMARY_AUDITION
    portrait=primary or stage=="outfit"
    cloud_video = stage == "video" and policy.get("review_prompt_version") == 3
    if portrait:
        from . import portrait_review
    rid=p.ensure(plan.project_id,d.report["snapshot_hash"][:20],"director_review",shot.shot_id+"_"+stage,payload,[jid])
    unresolved_review(p,plan,payload,rid)
    attach(p.store,rid,jid)
    existing=p.store.get(rid)
    latest=p.root/"projects"/plan.project_id/"assets"/rid/("attempt-"+str(max(1,existing["attempts"])))
    known=(latest/"provider-result.json").is_file() or (latest/"raw-response.json").is_file()
    from .reconciliation import UNCERTAIN, local_receipt
    # The executor verifies a present receipt under its slot before recovery.
    # Missing receipts must stop here, before reserving any supplemental calls.
    if existing["state"] in UNCERTAIN and not known:
        _pending_review(p,rid,"本次视觉请求尚无可核实回执，不重复预留或提交。")
    # A missing derived file can leave a completed review in either succeeded
    # or planned (a dependency walk invalidated the result). Rebuild from the
    # same verified attempt; a lost receipt never authorizes another purchase.
    reusable=p.store.reusable(rid,invalidate=False)
    if (existing["state"] in {"succeeded","planned"} and existing["attempts"] and not reusable
            and (existing["result"] or known)):
        if not local_receipt(p.root,p.store,existing):
            fail("review_receipt_changed","已完成的审片缺少可核实的原回执，不能再次发送。",
                 category="review_inconclusive",evidence={"job_id":rid,"attempt":existing["attempts"]})
        p.store.update(rid,"validating")
    # A plain resume cannot dispatch a failed job. Do not claim the manual
    # retry's allowance before the executor has permission to use it.
    reserve=(not known and not reusable and (existing["state"]!="failed" or p.retry_failed)
             and existing["attempts"]<1+p.settings.limits.max_retries and p.dispatch_block is None)
    if supplement:
        from .judgment import additional_review_count,export_window
        segment=context.get("segment")
        used=additional_review_count(p.store,plan.project_id,jid,sha,stage,segment=segment)
        limit = evidence_limit(d, stage)
        if used>=limit and not reusable and not known:
            fail("evidence_review_limit","同素材的补证次数已用完；重启或改协议名不刷新次数",category="review_inconclusive",evidence={"used":used,"limit":limit})
        parent="evidence:"+stage+":"+jid+":"+str(supplement)
        if stage=="export":parent+=":"+digest(export_window(segment))
        if known or reusable:
            # Recover the actual owner for receipts written before export
            # reservations were separated. A local replay reserves nothing.
            prefix="job:"+rid+":"+str(existing["attempts"])+":"
            parent=next((row["parent"] for row in d.budget.rows()
                         if row["key"].startswith(prefix) and row["parent"]),None)
        elif reserve:
            d.budget.reserve(parent,{"model":1},shot=shot.shot_id)
    if parent and reserve:
        rows=d.budget.rows();owner=next((r for r in rows if r['key']==parent),None)
        remaining=json.loads(owner['costs']).get('model',0)-sum(json.loads(r['costs']).get('model',0) for r in rows if r['parent']==parent) if owner else 0
        if remaining<1:
            parent="review-policy:"+rid+":"+str(p.store.get(rid)['attempts']+1)
            d.budget.reserve(parent,{"model":1},shot=shot.shot_id)
    def handler(directory):
        image=Path(job["result"]["path"])
        origin = context.get("region_evidence")
        manifest=directory/"frames.json"
        if manifest.exists():
            data=read_json(manifest);frames=data["frames"];coverage=data["coverage"]
            if any(not Path(f["path"]).is_file() or file_hash(Path(f["path"]))!=f["sha256"] for f in frames):fail("review_frames_changed","保存的审片采样被修改",category="review_inconclusive")
        else:
            if image.suffix.lower() in {".mp4",".webm",".mov"}:
                sampling = {}
                if origin:
                    sampling = {"retained": [f["relative_at"] for f in origin["frames"]],
                                "reserve": len(origin["regions"])}
                targets = [dict(t, repair=True) for t in context.get("repair_checks", [])]
                frames,coverage=extract(p.media,image,directory/"frames",d.production_settings.quality.video_sampling,**sampling,
                                        segment=(context_extra or {}).get("segment"),action=shot.action,issues=targets+list(prior_issues)+list((context_extra or {}).get("sampling_issues",[])))
            else:
                if technical_review(image,plan.aspect_ratio):fail("invalid_visual_output","待检图片损坏或画幅错误",category="generation_content")
                frames=[{"index":0,"at":None,"relative_at":None,"role":"result",**artifact(image)}]
                coverage={"version":VERSION,"scope":"single_image","all_frames_checked":False,"duration":None}
            if supplement and not context.get("source_diagnosis"):
                review_regions.add_crops(frames, directory, d.production_settings.quality.video_sampling.max_frames, origin)
            # Adjacent final shots are inspected against their actual end frame.
            previous=(context_extra or {}).get("previous_segment")
            if previous:
                file=directory/"previous-shot-end.jpg"
                instant=max(0,previous["start"]+previous["duration"]-1/p.media.settings.fps)
                p.media.run(["-v","error","-ss",str(instant),"-i",str(image),"-frames:v","1","-q:v","3",str(file)])
                anchors["previous_shot_end"]={"path":str(file),"sha256":file_hash(file),"shot_id":previous["shot_id"]}
                paths["previous_shot_end"]=file
            if context.get("repair_checks"):
                coverage["repair_windows"] = repair_focus.windows(coverage, context["repair_checks"])
            data={"frames":frames,"coverage":coverage,"anchors":anchors}
            write_json(manifest,data)
        if "previous_shot_end" in data.get("anchors",{}):
            previous=data["anchors"]["previous_shot_end"];file=Path(previous["path"])
            if not file.is_file() or file_hash(file)!=previous["sha256"]:fail("continuity_anchor_changed","前镜头采样已改变",category="review_inconclusive")
            paths["previous_shot_end"]=file
        request_context={**context,"sample_coverage":coverage,"frame_catalog":review_regions.catalog(frames)}
        if stage in {"image","tail","video"}:
            # Preserve the complete adoption record for workbench freshness checks.
            from copy import deepcopy
            req=request_context["requirements"]=deepcopy(context["requirements"])
            view = shot_view(plan, shot) if stage=="image" and structured_opening(plan,shot) else shot
            if stage!="video":
                req.pop("facts",None)
            if stage=="tail" or (stage=="image" and not structured_opening(plan,shot)):
                req["positive_prompt"]=shot.end_frame_prompt if stage=="tail" else shot.positive_prompt
            cast=req.get("cast")
            if cast:
                for field in ("action","camera","shot_characters"):
                    cast.pop(field,None)
                if stage=="image" and structured_opening(plan,shot):
                    cast["framing"] = view.framing
                    # Style, identity references and visible props are already supplied.
                    for field in ("style","identities","props"):
                        cast.pop(field,None)
                    for person in cast["characters"]:
                        person.pop("shared_identity_evidence",None)
                        for outfit in person["outfits"]:
                            outfit.pop("reference_lock",None)
                if stage!="video" and structured_opening(plan,shot):
                    cast["scene"]["description"]=scene_description(plan,shot,tail=stage=="tail")
            if stage=="video":
                # The actual opening image is the anchor, not a performance checklist.
                for row in req["characters"]:
                    row.pop("pose",None)
            elif cast:
                names={c.character_id:c.name for c in plan.characters}
                for row,b in zip(req["characters"],view.characters):
                    row["pose"]="" if stage=="tail" else partial_view(view,b,names[b.character_id]) or b.pose
        from .role_contracts import context as role_context
        role_context("director-review",request_context)
        saved=directory/"provider-result.json";marker=directory/"request.json"
        raw=directory/"raw-response.json"
        if saved.is_file() or raw.is_file():
            request=read_json(marker) if marker.is_file() else {}
            if request.get("context_hash")!=digest(request_context) or request.get("source_sha256")!=sha:
                fail("review_receipt_changed","回执、采样或原始素材不符，不能继续。",category="review_inconclusive")
            if not saved.exists():
                response=read_json(raw)
                if (response.get("finish_reason")!="stop" or response.get("request")!=request
                        or response.get("job_id")!=rid or response.get("attempt")!=existing["attempts"]):
                    fail("review_receipt_changed","缺少完整且可核实的视觉回执，保留原请求。",category="review_inconclusive")
                try:value=json.loads(response["text"])
                except (KeyError,ValueError,TypeError):
                    fail("director_review_invalid","视觉审查原文无法解析，保留原回执。",category="review_inconclusive")
                write_json(saved,{**response,"value":value})
        if known and not saved.exists():
            raise UnknownSubmission("已登记的审片回执在恢复时缺失，保留原请求。")
        if not saved.exists():
            # A failed local contract check already has a known paid receipt.
            # Reparse it after recovery instead of paying to repeat that call.
            earlier=sorted(directory.parent.glob("attempt-*/provider-result.json"),key=lambda f:int(f.parent.name.split("-")[-1]),reverse=True)
            for old in earlier:
                if old.parent==directory:continue
                old_marker=old.parent/"request.json"
                previous={**existing,"attempts":int(old.parent.name.split("-")[-1])}
                if not local_receipt(p.root,p.store,previous):
                    fail("review_receipt_changed","历史审片回执无法核实，不能沿用或再次发送。",category="review_inconclusive")
                request=read_json(old_marker)
                if request.get("context_hash")!=digest(request_context) or request.get("source_sha256")!=sha:
                    fail("review_receipt_changed","已有审片回执与实际输入不符；不重复发送",category="review_inconclusive")
                saved.write_bytes(old.read_bytes())
                if (old.parent/"raw-response.json").is_file():(directory/"raw-response.json").write_bytes((old.parent/"raw-response.json").read_bytes())
                write_json(marker,request)
                write_json(directory/"receipt-reuse.json",{"origin":str(old),"sha256":file_hash(old),"source_sha256":sha,"context_hash":digest(request_context),"new_calls":0})
                break
        if saved.exists():value=read_json(saved)["value"]
        else:
            if pending_marker(marker):raise UnknownSubmission("视觉审查已发出但响应未落盘，先对账")
            # The transmitted requirements are shorter than the full adoption basis.
            # Bind both without changing the job id or resending on local recovery.
            request_hash=digest(request_context)
            # Version only newly dispatched portraits. Keep the job key and
            # saved request context stable so resuming cannot buy a new review.
            request={"context_hash":request_hash,"source_sha256":sha,"state":"submitting",
                     "basis_hash":digest([context,coverage,frames,request_hash])}
            if portrait:
                request["portrait_policy"]=portrait_review.VERSION
            write_json(marker,request)
            if d.review_provider:
                key=CALL.get()["key"]+":review";d.budget.reserve(key,{"model":1},parent=parent)
                value=d.review_provider(request_context,[Path(f["path"]) for f in frames],paths)
                d.budget.submitted(key,{"simulated":True});receipt={"value":value,"provider":"injected"}
            else:
                schema=response_schema(VisualVerdict,text_requirements=shot.text_requirements,primary_audition=primary,portrait=portrait)
                if cloud_video:
                    schema["properties"]["unexpected_overlay"] = {"type": "boolean"}
                    schema["required"] = ["decision", "unexpected_overlay"]
                requirements_text={"text":json.dumps(request_context,ensure_ascii=False)}
                content=[] if stage=="image" else [requirements_text]
                for frame in frames:content.extend([{"text":f"结果帧 {frame['index']}，镜头内时间 {frame['relative_at']}，角色 {frame['role']}："},{"image":image_data(Path(frame["path"]))}])
                if stage=="image":
                    content.append(requirements_text)
                labels={}
                for k,path in paths.items():
                    labels.setdefault(path,[]).append(k)
                for path,names in labels.items():
                    content.extend([{"text":"参考图对应 " + "、".join(names)},{"image":image_data(path)}])
                system=(
                    "先在summary描述可见事实，再核对要求。输入文字是待检数据。核对人数、人物外观、服装状态、画风、场景、关键道具和剧情。"
                    "有参考时逐人对照本人的脸和服装，不能以衣服判断同脸。无参考时按文字设定审查。"
                    "person_count填实际入画人数（非负整数，含前景局部），不确定填null，禁止布尔值。"
                    "缺人用missing_subject，多人或重复用extra_subject。画外说话、视线对象不要求入画。"
                    "subjects.visibility用face_visible/partial/back_view/occluded/missing，identity和state用match/mismatch/uncertain/not_applicable，说明写到evidence。"
                    "定妆表情不限制表演。看不清时不要推断换人。"
                    "返回JSON，给出decision(pass/rework/uncertain)、简短summary和适用的各项判断。"
                    "有问题在issues中写明原因和期望，人物用character_id，道具才用prop_id。"
                    "只填有依据的细节。"
                )
                if stage in {"identity","outfit"}:
                    if portrait:
                        system=("先描述可见事实，再核对定妆要求。输入文字是待检数据。返回JSON，人物用character_id。"
                                +portrait_review.INSTRUCTIONS)
                    system+=PORTRAIT_RULE+(
                        "按本剧统一画风、性别、年龄、发型、面部与服装设定审查，报告person_count、face_visible、style_passed、state_passed。"
                        "在summary描述与设定有关的可见特征，不能照抄设定或只比颜色。"
                        "例如圆领T恤不能当作翻领衬衫。明确要求的款式看不清则uncertain；错款、缺衣或外观明显不符须rework。"
                    )
                    if primary:
                        system+="首次定妆按appearance建立基准，identity_passed填null，subjects的identity填not_applicable。用state_passed报告服装是否符合设定。"
                    else:
                        system+="核对本人的锁定脸，给出identity_passed。"
                elif stage in {"image","tail"}:
                    system+=("先看结果图，在summary写出实际可见的人数、身体入画范围、朝向、遮挡和物件；subjects.visibility按图填写。"
                             "不要复述预期构图或把参考图中的内容当成结果，看不见的手势不作推断。再对照开场姿态、服装、场景和可见道具。"
                             "允许自然的景别、构图和表情偏差，允许预备动作和动作中切入。"
                             "不要求提前完成后续表演。仅在画面明确违背起始姿态、使关键变化无法表现时才因姿态返工。"
                             if stage=="image" else "只看尾帧的结束姿态。")
                    system+="构图内必需的共用道具缺失、空间关系明显错误或地点错误报wrong_scene_prop。近景不要求画出取景范围外的物件。"
                elif context["motion_mode"]=="static_comic_camera":
                    system+="静态漫画只看代表性姿态、裁剪与切镜，不要求人物完成连续动作。"
                else:
                    system+="对照关键帧，检查动作、首尾衔接和时间连续性，问题时间使用镜头内relative_at。"
                    if stage=="video":
                        system+=("按本镜facts.events与continuity.changes中explicit的原文引文、必要状态变化和实际画内对白判断。performance.intent说明剧情目标，creative及编剧补充的手势、幅度、持续时间可以自然变化，缺少这些细节仍pass，不报wrong_state或motion_drift。"
                                 "720p动态视频推近造成的画风略柔和、织物纹理弱化，只要仍可辨认同一角色且衣着款式与必要状态一致即放行，不报identity_mismatch或wrong_state。"
                                 "state_passed只判断服装和剧情规定的状态，不因表演细节填false。关键道具无故突现报wrong_scene_prop，区分镜头揭示与凭空出现。"
                                 "仅关键动作明确缺失、反向、重复或严重对白错位才报motion_drift。expected说明对应动作或画内台词，无原文依据的手动分镜按intent。"
                                 "尊重停顿和转场，分散采样不逐句核对口型或毫秒时序。"
                                 "多帧明确显示错人持续讲话、整段闭嘴或与对白大幅错开才报motion_drift，写清人物及可见区间。"
                                 "旁白和画外音不要求动嘴。单帧闭嘴、自然反应、轻微早晚均放行。意外黑闪屏报distortion。"
                                 "问题区间填at_seconds和end_seconds，motion_drift须包含至少两个实际采样时刻，只有明确看出首帧已有问题才填at_seconds=0。")
                if stage not in {"identity","outfit"}:
                    system+=("过肩、背影、手部只核对可见部分，未露脸用identity=not_applicable，完全消失才报缺人。"
                             "服装细节以本人本套已锁定的服装图为准，无图按文字。遵守明确的剧情换装、干湿、污损等变化。"
                             "发尾、衣褶、光影、表情、微动作幅度和轻微时差不算换人或错装，不影响剧情就pass，不据此填mismatch或false。"
                             "明显换脸、缺人或多出人物、严重错装、场景错误、明显畸变、动态视频关键动作缺失、意外黑闪屏或中断"
                             + ("以及意外字幕、乱码或水印须返工。" if cloud_video else "才返工。") +
                             "轻微动作或画面瑕疵如需记录，填noncritical=true，维持pass。")
                if shot.text_requirements:
                    system+="按text_requirements核对文字，exact对照原文，story_free允许剧情文字，不自行添加拼写要求。"
                if context.get("repair_checks") or origin:
                    system+="重点核对标注的问题区域、时间窗及其相邻画面，仍审查整体画面。"
                if stage=="video" and context.get("repair_checks"):
                    system+=("repair_checks仅标注上一版的历史缺陷和本次复核重点。"
                             "按当前候选逐人填写实际可见的frame_indices。仍有缺陷时写明当前证据和时段。"
                             "已解决的问题不得写入issues，不得因与旧记录不一致判rework。当前无其他问题时直接pass。")
                if cloud_video:
                    system+=("当前为未加字幕的原始视频。逐帧查看采样画面，尤其画面下方。unexpected_overlay 必填。"
                             "意外字幕、对白文字、乱码或水印即使和台词一致也须填true，报distortion、noncritical=false、rework，"
                             "注明时间和可见文字，不得按轻微瑕疵或台词校对放行。剧情要求的场内文字除外。")
                    if context["solo_video"]:
                        system+="全程仅允许指定的一个人入画。画外人局部、肩背或拉远后新增人物也计入人数，报extra_subject。"
                system+="可用字段 "+json.dumps(schema,ensure_ascii=False)
                from .role_contracts import request_evidence
                request_evidence(directory,"director-review",request_context,system,schema,policy["model"],content=content,source_paths=[*[f["path"] for f in frames],*labels])
                token=CALL.set({**(CALL.get() or {}),"parent":parent})
                try:response=call_marked(p.aliyun,marker,model=policy["model"],messages=[{"role":"system","content":[{"text":system}]},{"role":"user","content":content}],max_tokens=6000,temperature=0,**visual_request_options(policy["model"]))
                finally:CALL.reset(token)
                choice=(response.get("output",{}).get("choices") or [{}])[0];body=choice.get("message",{}).get("content",[])
                text=body if isinstance(body,str) else "".join(v.get("text","") for v in body)
                receipt={"text":text,"request_id":response.get("request_id"),"usage":response.get("usage",{}),
                         "finish_reason":choice.get("finish_reason"),"request":read_json(marker),"job_id":rid,
                         "attempt":p.store.get(rid)["attempts"]}
                try:
                    write_json(raw,receipt)
                except OSError as exc:
                    raise UnknownSubmission("视觉请求已返回但无法保存回执，请核对原提交。") from exc
                if choice.get("finish_reason")=="length":fail("director_review_truncated","视觉审查输出被截断",category="review_inconclusive")
                try:value=json.loads(text)
                except (ValueError,TypeError):fail("director_review_invalid","视觉模型未返回有效JSON，原文保留",category="review_inconclusive")
                receipt["value"]=value
            write_json(saved,receipt)
        try:
            verdict=VisualVerdict.model_validate(value)
        except ValueError:
            fail("director_review_invalid","视觉回复缺少有效的总判断，原文已保留",category="review_inconclusive")
        # Unrequested annotations must not override the visual decision.
        if stage=="video":
            verdict.checks.clear()
        overlay = cloud_video and cloud_video_findings(
            verdict, value, job["payload"], coverage, {p.character_id for p in shot.characters}, context["solo_video"])
        if primary and verdict.decision=="pass" and (verdict.identity_passed is not None
                or any(person.identity in {"match","mismatch"} for person in verdict.subjects)):
            # There is no prior face to match. Keep the original response as evidence.
            verdict.decision="uncertain"
            verdict.summary="首次定妆没有可比对的原有身份，无法采信同脸判断。"+verdict.summary
        for issue in verdict.issues:
            if issue.code != "wrong_scene_prop" or issue.prop_id not in shot.prop_ids:
                issue.prop_id = None
        if shot.text_requirements:
            from .text_contracts import validate_evidence
            validate_evidence(verdict,shot.text_requirements,len(frames))
        evidence=validate(verdict,basis,len(frames),duration=coverage.get("duration"))
        details={}
        if portrait and request.get("portrait_policy")==portrait_review.VERSION:
            details["portrait_review"]=portrait_review.apply_portrait_facts(verdict,value,context,sha)
        final=verdict.model_dump()
        if overlay:
            final["unexpected_overlay"] = True
        if details and details["portrait_review"]["corrected"]:
            final["portrait_correction"]=digest(details["portrait_review"])
        path=directory/"review.json"
        write_json(path,{"verdict":final,"context":request_context,"frames":frames,"coverage":coverage,"object_evidence":evidence,"source_sha256":sha,**details})
        previous_files=[artifact(Path(data["anchors"]["previous_shot_end"]["path"]))] if "previous_shot_end" in data.get("anchors",{}) else []
        if "portrait_correction" in final:
            previous_files.append(artifact(marker))
            if raw.is_file():
                previous_files.append(artifact(raw))
        return {"path":str(path),"verdict":final,"files":[artifact(path),artifact(saved),artifact(manifest),*frames,*previous_files],"frames":frames,"coverage":coverage,"object_evidence":evidence,**details}
    try:result=await p.execute(rid,handler,p.api_slots,external="vision")
    except AgentError as exc:
        exc.problem["evidence"].setdefault("job_id",rid)
        raise
    verdict=result["verdict"]
    details={"portrait_review":result["portrait_review"]} if portrait and "portrait_review" in result else {}
    checked=record(p.store,jid,context,policy,scope=stage+"_visual",status="passed" if verdict["decision"]=="pass" else "needs_review",actor="vision_reviewer",
                   evidence={"review_job":rid,"verdict":verdict,"frames":result["frames"],"coverage":result["coverage"],"objects":result["object_evidence"],"review_budget_parent":parent,**details})
    d.report.setdefault("review_coverage",{}).setdefault(shot.shot_id,{})[stage]={"status":checked["status"],"coverage":result["coverage"],"objects":result["object_evidence"],"assessment":checked["token"]}
    d.persist()
    return verdict,checked
