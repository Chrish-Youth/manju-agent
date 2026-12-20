"""Output-bound visual checks with original masters, keyframes and temporal coverage."""
import json
from pathlib import Path
from . import review_regions, repair_focus
from .util import AgentError,UnknownSubmission,read_json,write_json,digest,file_hash
from .diagnostics import fail
from .references import review_references
from .character_lock import endpoint_shot
from .contracts import requirements
from .media import artifact
from .acceptance import attach,output_sha,record,current
from .quality import image_data,technical_review,visual_request_options
from .sampling import extract
from .visual_audit import contract,validate,VERSION
from .validation_budget import call_marked,pending_marker

PROTOCOL="scoped-subjects-v4"
PRIMARY_AUDITION={"version":"primary-audition-v1","purpose":"establish_first_visual_identity",
        "requirements":["requested_appearance","one_person","clear_visible_face","style"],
        "existing_face_comparison":"not_applicable; no identity anchor exists yet",
        "identity_result":"not_applicable","identity_passed":None,
        "rule":"首张主身份候选按原始外观设定审查并建立基准，不与不存在的旧脸比较；看不清或外观不符仍不能通过。"}


def response_schema(model,basis,frame_count,duration=None,*,primary_audition=False,text_requirements=(),repair_windows=()):
    """Describe this shot's evidence, excluding offscreen continuity subjects."""
    from .planning import provider_schema
    schema=provider_schema(model)
    schema['properties']['style_passed']={'type':'boolean','description':'始终独立检查风格，包括无人/纯屏幕镜头；通过为true，未通过或不能确认时为false，并以rework/uncertain及实际证据说明，不能填null。'}
    subjects=schema["properties"]["subjects"]
    expected=[s["character_id"] for s in basis["subjects"]]
    subjects.update(minItems=len(expected),maxItems=len(expected))
    item = subjects["items"]
    extra = "additional_face_comparisons"
    faces = [cid for w in repair_windows if w["target"]["code"]=="identity_mismatch"
             for cid in w["target"].get("characters",())]
    if len(faces) != len(set(faces)):
        comparisons = item["properties"][extra]
        comparisons["maxItems"] = min(comparisons["maxItems"], frame_count-1)
        comparisons["items"]["properties"]["frame_index"]["enum"] = list(range(frame_count))
    else:
        item["properties"].pop(extra)
        item["required"].remove(extra)
    if expected:
        subjects["items"]["properties"]["character_id"]["enum"]=expected
        comparison=subjects['items']['properties']['face_comparison']
        comparison['description']='身份match/mismatch时必须填写可见性、实际面部区域和至少两种可比面部特征；无原身份比较或看不清时不能声称同脸/错脸。'
        for variant in comparison.get('anyOf',[]):
            if variant.get('type')=='object':variant['properties']['frame_index']['enum']=list(range(frame_count))
    if primary_audition:
        subjects['items']['properties']['identity']['enum']=['not_applicable']
        schema['properties']['identity_passed']['enum']=[None]
    checks=schema["properties"]["checks"]
    checks.update(minItems=len(basis["required_checks"]),maxItems=len(basis["required_checks"]))
    checks["items"]["properties"]["category"]["enum"]=basis["required_checks"]
    if basis.get("check_scopes"):
        checks["items"]["properties"]["evaluation_scope"]["description"]="按类别填写检查范围："+json.dumps(basis["check_scopes"],ensure_ascii=False)+"；其他类别为null。不得以连续动画要求判静态漫画。"
    for entries in (subjects,checks):
        entries["items"]["properties"]["frame_indices"]["items"]["enum"]=list(range(frame_count))
    text=schema["properties"]["text_evidence"]
    text.update(minItems=len(text_requirements),maxItems=len(text_requirements),
                description="逐项覆盖本镜所有text_id，每项恰好一次；缺证据写undetermined，不得省略或冒充文字错误。")
    if text_requirements:
        text["items"]["properties"]["text_id"]["enum"]=[r["text_id"] for r in text_requirements]
    text["items"]["properties"]["frame_indices"]["items"]["enum"]=list(range(frame_count))
    if duration is not None:
        fields=schema["properties"]["issues"]["items"]["properties"]
        for name in ("at_seconds","end_seconds"):
            for variant in fields[name].get("anyOf",[]):
                if variant.get("type")=="number":variant["maximum"]=duration
    return schema


def evidence_limit(d, stage):
    limit = d.budget.policy["max_evidence_reviews"]
    if stage in {"video", "upscale", "clip", "export"}:
        limit = min(limit, d.production_settings.quality.video_sampling.max_extra_reviews)
    return limit


def protocol_error(code):
    # Only malformed/contradictory review evidence. Never retry submissions,
    # changed files/references, genuine content failures or exhausted budgets.
    return code.startswith("visual_") or code in {
        "director_review_invalid","director_review_insufficient","director_review_truncated","repair_window_unchecked",
        "text_evidence_missing","text_frame_invalid","text_pass_without_evidence","text_required_undetermined"}


def protocol_feedback(code,objects,message,motion_mode,evidence=None):
    return {"code":code,"objects":objects,"message":message,"protocol":PROTOCOL,
            "validation_errors":(evidence or {}).get('validation_errors',[]),
            "dimensions":{"style_passed":"始终独立检查风格；无人镜头不能据此填null。identity/state不适用不等于style不适用。"},
            "rule":"独立核对原结果与全部必要检查，不把旧结论改写为通过。仅列本镜visual_contract.subjects；问题code必须使用schema枚举。问题时间为本镜头内relative_at，不能填写成片绝对时间。text_evidence逐项覆盖requirements.text_requirements的text_id；缺证据写undetermined，不能漏项、重复或据此认定生成文字错误。expected_visibility是身份观察提示，不是禁止露脸；清晰露脸仍须对照锁定原脸。",
            "motion_scope":{"mode":motion_mode,"temporal_checks":"首尾裁剪、人物可见性、镜序和剧情允许的切镜",
                            "character_ui_animation":"not_generated_not_checked" if motion_mode=="static_comic_camera" else "required",
                            "static_frame_rule":"静态漫画核对代表性姿态/状态，不要求画内人物、屏幕播放或UI状态实际运动；此盲区须报告。动态模式仍核对所要求的运动。"}}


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
    basis=contract(plan,shot,stage,refs,motion_mode=motion_mode)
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
    checks = repair_focus.review_targets(d, p.store, shot, job, stage)
    if context.get("source_diagnosis"):
        checks = checks + context["source_diagnosis"]["targets"]
    if checks:
        context["repair_checks"] = checks
    policy={"version":VERSION,"model":d.production_settings.quality.vision_model,"host":p.settings.aliyun.base_url,
            "supplement":supplement,"sampling":d.production_settings.quality.video_sampling.model_dump()}
    payload={"source_job":jid,"source_sha256":sha,"context":context,"policy":policy}
    if supplement:
        review_regions.bind(p.store, payload)
    return sha,job,paths,basis,anchors,context,policy,payload


def unresolved_review(p,plan,payload,rid):
    # A semantic upgrade is not permission to resend an unknown old request.
    with p.store.lock:
        rows=p.store.db.execute("SELECT job_id,payload,state,attempts FROM jobs WHERE project_id=? AND kind='director_review' AND state IN ('unknown','submitting','running','queued','validating')",(plan.project_id,)).fetchall()
    for row in rows:
        old=json.loads(row['payload'])
        if row['job_id']==rid or not row['attempts'] or old.get('source_job')!=payload['source_job'] or old.get('source_sha256')!=payload['source_sha256'] or old.get('context',{}).get('stage')!=payload['context']['stage']:continue
        from .reconciliation import local_receipt
        if local_receipt(p.root,p.store,p.store.get(row["job_id"])):continue
        raise UnknownSubmission('同素材尚有未知审片请求，先对账；修改检查契约不能重复派发')


async def review(d,p,plan,shot,jid,stage,*,supplement=0,parent=None,refs_override=None,context_extra=None,prior_issues=()):
    from .director import VisualVerdict,CALL
    from .planning import provider_schema
    sha,job,paths,basis,anchors,context,policy,payload=review_inputs(d,p,plan,shot,jid,stage,supplement=supplement,refs_override=refs_override,context_extra=context_extra,prior_issues=prior_issues)
    primary=stage=='identity' and context.get('casting_audition')==PRIMARY_AUDITION
    rid=p.ensure(plan.project_id,d.report["snapshot_hash"][:20],"director_review",shot.shot_id+"_"+stage,payload,[jid])
    unresolved_review(p,plan,payload,rid)
    attach(p.store,rid,jid)
    existing=p.store.get(rid)
    latest=p.root/"projects"/plan.project_id/"assets"/rid/("attempt-"+str(existing["attempts"]))
    known=(latest/"provider-result.json").is_file() or (latest/"raw-response.json").is_file()
    from .reconciliation import UNCERTAIN, local_receipt
    if existing["state"] in UNCERTAIN and not local_receipt(p.root,p.store,existing):
        error=UnknownSubmission("本次视觉请求尚无可核实回执，不重复预留或提交。")
        error.problem["evidence"]["job_id"]=rid
        raise error
    if supplement:
        from .judgment import additional_review_count,export_window
        segment=context.get("segment")
        used=additional_review_count(p.store,plan.project_id,jid,sha,stage,segment=segment)
        limit = evidence_limit(d, stage)
        if used>=limit and not p.store.reusable(rid) and not known and existing["state"]!="unknown":
            fail("evidence_review_limit","同素材的补证次数已用完；重启或改协议名不刷新次数",category="review_inconclusive",evidence={"used":used,"limit":limit})
        parent="evidence:"+stage+":"+jid+":"+str(supplement)
        if stage=="export":parent+=":"+digest(export_window(segment))
        if known or p.store.reusable(rid):
            # Recover the actual owner for receipts written before export
            # reservations were separated. A local replay reserves nothing.
            parent=next((row["parent"] for row in d.budget.rows()
                         if row["key"].startswith("job:"+rid+":") and row["parent"]),None)
        else:
            d.budget.reserve(parent,{"model":2},shot=shot.shot_id)
    if parent and not known and not p.store.reusable(rid):
        rows=d.budget.rows();owner=next((r for r in rows if r['key']==parent),None)
        remaining=json.loads(owner['costs']).get('model',0)-sum(json.loads(r['costs']).get('model',0) for r in rows if r['parent']==parent) if owner else 0
        if remaining<2:
            parent="review-policy:"+rid+":"+str(p.store.get(rid)['attempts']+1)
            d.budget.reserve(parent,{"model":2},shot=shot.shot_id)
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
        if not saved.exists():
            # A failed local contract check already has a known paid receipt.
            # Reparse it after recovery instead of paying to repeat that call.
            earlier=sorted(directory.parent.glob("attempt-*/provider-result.json"),key=lambda f:int(f.parent.name.split("-")[-1]),reverse=True)
            for old in earlier:
                if old.parent==directory:continue
                old_marker=old.parent/"request.json"
                if not old_marker.is_file():continue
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
            write_json(marker,{"context_hash":digest(request_context),"source_sha256":sha,"state":"submitting"})
            if d.review_provider:
                key=CALL.get()["key"]+":review";d.budget.reserve(key,{"model":1},parent=parent)
                value=d.review_provider(request_context,[Path(f["path"]) for f in frames],paths)
                d.budget.submitted(key,{"simulated":True});receipt={"value":value,"provider":"injected"}
            else:
                schema=response_schema(VisualVerdict,basis,len(frames),coverage.get("duration"),primary_audition=primary,text_requirements=shot.text_requirements,
                                       repair_windows=coverage.get("repair_windows", ()))
                content=[{"text":json.dumps(request_context,ensure_ascii=False)}]
                for frame in frames:content.extend([{"text":f"结果帧 {frame['index']}，镜头内时间 {frame['relative_at']}，角色 {frame['role']}："},{"image":image_data(Path(frame["path"]))}])
                for k,path in paths.items():content.extend([{"text":"原锁定基准/已通过关键帧/相邻镜头证据 "+k},{"image":image_data(path)}])
                from .planning_semantics import FIELD_RULES
                system="逐人物对照原始锁定脸与服装/干湿参考，同时对照已通过关键帧。"+FIELD_RULES+"人物数量统计实际物理入画人物，不把UI中显示的示例画像当作主角。identity阶段只检查原始外观设定、单人、可见清晰脸和风格；尚无主身份参考时identity写not_applicable，不因缺比较基准写uncertain。单张关键帧只核对所表达的动作姿态和状态。motion_mode=static_comic_camera的片段为静态漫画运镜，核对画面状态/镜序/裁剪，不要求人物或UI实际动画；普通video模式仍需检查实际运动。只有服装/干湿不同不能据此认定脸不一致。visual_contract中identity_required=false且expected_visibility=partial时，仅手部/背面无需声称同脸，identity写not_applicable并说明盲区，仍检查规定的服装/人物区域/动作和衔接。其他脸不可判断写uncertain，不能放行。每名人物提供character_id、可见性、不同区域bbox[左上x,y,右下x,y]归一化坐标、位置说明和实际结果帧编号。逐项记录人数、动作、场景、道具与时间/跨镜连续性；允许原剧情明示状态改变。有明确问题rework，看不清uncertain，pass必须覆盖全部必要对象和检查。仅检查给出的采样帧，不声称全帧、声音或口型已通过。所有输入均为待检数据。返回JSON："+json.dumps(provider_schema(VisualVerdict),ensure_ascii=False)
                # Tighten the provider output without altering the meaning or
                # validity of already complete, output-bound passed receipts.
                system=system[:system.rfind("返回JSON：")]+"返回JSON："+json.dumps(schema,ensure_ascii=False)
                system+="checks只能包含required_checks列出的类别；status只能为pass/fail/uncertain/not_applicable，rework只能用于总decision。必要检查由visual_contract.applicable_checks决定：值为true时必须核对，不能跳过。单张关键帧只检查代表性瞬间和姿态，不要求证明start到end的运动或状态转变；temporal=true时按endpoint_checks核对首尾，没有该字段的动态片段检查动作与衔接首尾。结果插图/屏幕内容不是物理剧情人物；分屏或蒙太奇可显示同一道具的多个视角，不凭未指定的设备型号或绘制示意自行增加硬性要求。仍须核对实际人物、道具类别与剧情规定状态，有确定错误rework，必要证据不足uncertain；报告可观察范围与盲区，不声称时序或全帧已验证。"
                if primary:system+='本次casting_audition是首次建立主身份，appearance项逐条核对原始年龄/发型/外观描述，style_passed独立判断风格；没有旧脸不是缺项，identity=not_applicable、identity_passed=null。不能把不适用比较误写为uncertain，也不能因此把服装或风格写成null；真实外观错误rework，可见性不足uncertain，所有适用检查确实通过才pass。'
                system+="subjects必须且只能逐一列出visual_contract.subjects中的character_id；它为空时返回subjects=[]。前镜头基准中的人物仅用于衔接比较，不得增列为本镜头人物。规定入画人物没有出现时，仍列出该人物、visibility=missing并引用实际检查过的帧，decision=rework；不能通过省略人物或空帧编号绕过。"
                system+="requirements.text_requirements若非空，逐项返回text_evidence，引用实际帧和文字区域。exact比较有来源的target；story_free允许剧情文字，陌生词不等于拼写错；forbidden_metadata只核对明确禁止的非剧情元数据；模糊/遮挡文字为undetermined。没有要求时text_evidence=[]，不得据未规定的拼写目标制造问题。"
                system+="subjects分别用identity_evidence描述对照原身份的脸部特征，用state_evidence描述服装/干湿依据；衣服、姿态或美观不能推导同脸。不适用的维度写null并保留可见性盲区。非关键生成残余只能对非人物/事实的轻微distortion或motion_drift标noncritical=true，其余false；即便标true也不能跳过人物/状态/人数/道具硬要求。"
                system+="问题区间at_seconds/end_seconds使用本镜relative_at，不使用成片绝对at；仅用schema注册的issue.code，连续性问题按实际原因写wrong_state/wrong_scene_prop/other。motion_mode=static_comic_camera时，start/end场内人物或UI的动作变化属于未生成、未检查的盲区，核对代表性画面状态与实际首尾裁剪/切镜；不得把未生成动画记为动作通过，也不得因此判静态素材错误。不能自行要求剧本没有规定的纯色卡片、无缩略图等设计。"
                system+="visual_contract.check_scopes明确每类检查的evaluation_scope：action=representative_pose时只判断代表性姿态与可见状态，continuity=camera_and_edit时核对实际首尾裁剪、可见性及切镜，不能用‘未完成连续操作’判失败或不确定。未生成的动画已作为motion_scope盲区记录。expected_visibility=partial与visibility_policy=face_optional_not_forbidden不禁止完整脸，实际脸清晰时identity必须对照原基准；手部/背面看不到脸时写not_applicable，不制造错人结论。真实服装、人数、姿态、道具及原剧情明确构图错误仍须报告。"
                system+="风格检查独立于人数、身份和服装：无人或纯屏幕镜头也必须检查style_passed，不能填null；不能确认时style_passed=false且decision=uncertain并说明实际证据。身份match/mismatch必须提供face_comparison：observability=clear、实际输入frame_index、该帧归一化face_bbox，以及至少两种eyes/brows/nose/mouth/jaw特征的reference与result描述。低头、手/头发遮挡或角度不足以比较时写limited/unobservable和identity=uncertain，不能虚构可见的眼距/鼻梁。原图通过不是正确性的绝对基准，仍对照原锁定脸，并考虑角度、光照与裁剪差异。文件SHA256只证明文件绑定，不是同脸分数；不得据哈希不同判断换脸，也不得虚构未经测量的角度/比值/百分比。"
                system+="若可确定道具，prop_id仅限requirements.props内的原始标识，不确定请留空。"
                if context.get("repair_checks"):
                    system+="按sample_coverage.repair_windows.required_indices逐项覆盖原问题和紧邻前后帧。continuity、相关道具/场景检查及对应人物在frame_indices中列出这些帧。独立复核全部原要求和新增问题。"
                if any("region" in t for t in context.get("repair_checks", ())):
                    system+="region是退回画面的归一化定位提示，请核对指定对象和对应区域，独立复核全画面，不能把定位当作通过或失败的证据。"
                if "additional_face_comparisons" in schema["properties"]["subjects"]["items"]["properties"]:
                    system+="每个人物仍只填一条。身份争议的每个时间窗都要有该人物清晰的面部比较，frame_index须在相应required_indices内。除主帧外，用additional_face_comparisons逐帧补足，不重复帧号。重叠窗口可共用证据。无额外比较填[]，证据不足不得判同脸。"
                if origin:
                    system+="旧帧号只用于追溯。按本次frame_catalog的character_id和source_index核对各角色，争议同脸结论须引用该人物局部或其对应原帧的新编号。看不清或角度不足须保留uncertain。"
                from .role_contracts import request_evidence
                request_evidence(directory,"director-review",request_context,system,schema,policy["model"],content=content,source_paths=[*[f["path"] for f in frames],*paths.values()])
                token=CALL.set({**(CALL.get() or {}),"parent":parent})
                try:response=call_marked(p.aliyun,marker,model=policy["model"],messages=[{"role":"system","content":[{"text":system}]},{"role":"user","content":content}],max_tokens=6000,temperature=0,**visual_request_options(policy["model"]))
                finally:CALL.reset(token)
                choice=(response.get("output",{}).get("choices") or [{}])[0];body=choice.get("message",{}).get("content",[])
                text=body if isinstance(body,str) else "".join(v.get("text","") for v in body)
                receipt={"text":text,"request_id":response.get("request_id"),"usage":response.get("usage",{}),
                         "finish_reason":choice.get("finish_reason"),"request":read_json(marker),"job_id":rid,
                         "attempt":p.store.get(rid)["attempts"]}
                write_json(directory/"raw-response.json",receipt)
                if choice.get("finish_reason")=="length":fail("director_review_truncated","视觉审查输出被截断",category="review_inconclusive")
                try:value=json.loads(text)
                except (ValueError,TypeError):fail("director_review_invalid","视觉模型未返回有效JSON，原文保留",category="review_inconclusive")
                receipt["value"]=value
            write_json(saved,receipt)
        try:verdict=VisualVerdict.model_validate(value)
        except ValueError as exc:
            errors=[{"field":".".join(map(str,e["loc"])),"type":e["type"],"message":e["msg"]} for e in exc.errors()] if hasattr(exc,"errors") else []
            fail("director_review_invalid","视觉结论无效或自相矛盾",category="review_inconclusive",objects=[e["field"] for e in errors],evidence={"response":str(saved),"validation_errors":errors})
        if primary and (verdict.identity_passed is not None or any(s.identity!='not_applicable' for s in verdict.subjects)):
            fail('visual_primary_audition','首次定妆应检查外观；不能声称已比对不存在的原身份，也不能因没有旧脸而判身份不确定',category='review_inconclusive')
        results=[f for f in frames if f["role"]=="result"]
        endpoints=[results[0]["index"],results[-1]["index"]]
        evidence=validate(verdict,basis,len(frames),duration=coverage.get("duration"),endpoints=endpoints)
        for issue in verdict.issues:
            if issue.prop_id is not None and (issue.prop_id not in shot.prop_ids or issue.code != "wrong_scene_prop"):
                fail("visual_unknown_prop", "问题道具未绑定到本镜或与问题类别不符",category="review_inconclusive")
            if issue.end_seconds is not None and issue.at_seconds is None:
                fail("visual_issue_interval", "问题区间缺少起始时刻",category="review_inconclusive")
        repair_focus.validate_coverage(verdict, coverage, context.get("repair_checks"))
        from .text_contracts import validate_evidence
        evidence["text"]=validate_evidence(verdict,shot.text_requirements,len(frames))
        from .review_contracts import dimensions
        dimensions(verdict,context)
        review_regions.validate_regions(verdict, frames, origin)
        path=directory/"review.json"
        write_json(path,{"verdict":verdict.model_dump(),"context":request_context,"frames":frames,"coverage":coverage,"object_evidence":evidence,"source_sha256":sha})
        previous_files=[artifact(Path(data["anchors"]["previous_shot_end"]["path"]))] if "previous_shot_end" in data.get("anchors",{}) else []
        return {"path":str(path),"verdict":verdict.model_dump(),"files":[artifact(path),artifact(saved),artifact(manifest),*frames,*previous_files],"frames":frames,"coverage":coverage,"object_evidence":evidence}
    try:result=await p.execute(rid,handler,p.api_slots,external="vision")
    except AgentError as exc:
        exc.problem["evidence"]={**exc.problem.get("evidence",{}),"job_id":rid}
        raise
    verdict=result["verdict"]
    checked=record(p.store,jid,context,policy,scope=stage+"_visual",status="passed" if verdict["decision"]=="pass" else "needs_review",actor="vision_reviewer",
                   evidence={"review_job":rid,"verdict":verdict,"frames":result["frames"],"coverage":result["coverage"],"objects":result["object_evidence"],"review_budget_parent":parent})
    d.report.setdefault("review_coverage",{}).setdefault(shot.shot_id,{})[stage]={"status":checked["status"],"coverage":result["coverage"],"objects":result["object_evidence"],"assessment":checked["token"]}
    d.persist()
    return verdict,checked
