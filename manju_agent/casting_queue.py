"""Collect independent auditions. A positive model verdict is never a user lock."""
from types import SimpleNamespace
from pathlib import Path

from .acceptance import current
from .character_lock import bind, cast_target, locked_item, make_lock, single_outfit
from .outfit_portrait import matches_lock
from .diagnostics import fail
from .director_review import unresolved_review
from .review_scope import review_block, basis
from .util import AgentError, UnknownSubmission, digest


def check_pending_look(store, project, shot, payload=None):
    """Allow the original reconciliation path, including a repair of the same portrait."""
    with store.lock:
        pending=store.db.execute("""
            SELECT CASE WHEN j.kind='look_candidate' THEN j.input_hash ELSE base.input_hash END
            FROM jobs j LEFT JOIN jobs base ON base.job_id=json_extract(j.payload,'$.repair_basis_job')
                AND base.kind='look_candidate' AND base.project_id=j.project_id AND base.logical_id=j.logical_id
            WHERE j.project_id=? AND j.logical_id=? AND j.kind IN ('look_candidate','image_candidate')
            AND (j.state IN ('submitting','queued','running','validating','unknown') OR EXISTS (
                SELECT 1 FROM jobs r WHERE r.project_id=j.project_id AND r.kind='director_review'
                AND r.state IN ('submitting','queued','running','validating','unknown')
                AND json_extract(r.payload,'$.source_job')=j.job_id
            ))""",(project,shot)).fetchall()
    expected=digest(payload)
    if any(payload is None or row[0]!=expected for row in pending):
        raise UnknownSubmission("同一角色定妆已有未对账的生成或审核请求，不能因构图变化再次提交")


def portrait_options(root,store,plan,report,row,c,outfit,identity):
    """Only jobs belonging to this unresolved audition. Old reports kept just the best job."""
    if (plan.production_strategy!="autonomous" or report.get("result_state")!="needs_confirmation"
            or row.get("code")!="director_visual_blocked" or row.get("reference")
            or row["target_id"]!=(c.character_id+"_"+outfit.outfit_id if outfit else c.visual_identity_id)):
        return []
    from .director_review import PRIMARY_AUDITION
    if outfit:
        face=identity.reference_lock
        if not face:
            return []
        decision=digest([row["target_id"],face.sha256,outfit.description,outfit.state])
    else:
        context={"appearance":c.appearance,"casting_audition":PRIMARY_AUDITION}
        combined=single_outfit(plan,c)
        if combined:
            context.update(outfit=combined.description,state=combined.state)
        decision=digest([row["target_id"],context,plan.style])
    logical="look_"+digest([c.character_id,outfit.outfit_id if outfit else None])[:16]
    ids=[r[0] for r in store.db.execute("""
        SELECT job_id FROM jobs WHERE project_id=? AND logical_id=? AND state='succeeded'
        AND kind IN ('look_candidate','image_candidate') AND json_extract(payload,'$.casting_decision')=?
        ORDER BY json_extract(payload,'$.redraw'),updated""",(plan.project_id,logical,decision))]
    if row["job_id"] not in ids:
        return []
    options=[]
    for jid in ids:
        if "portrait_jobs" in row and jid not in row["portrait_jobs"]:
            continue
        job=store.verified_job(jid,invalidate=False)
        if not job or digest(job["payload"])!=job["input_hash"] or not job["result"].get("files"):
            continue
        refs=job["payload"].get("refs",[])
        if outfit and (len(refs)!=1 or not matches_lock(refs[0],face) or refs[0].get("target_id")!=c.character_id):
            continue
        file=job["result"]["files"][0]
        path=Path(file["path"]).resolve()
        if (not path.is_relative_to((root/"projects"/plan.project_id/"assets"/jid).resolve())
                or path!=Path(job["result"]["path"]).resolve()):
            continue
        receipt=store.db.execute("""
            SELECT job_id FROM jobs WHERE project_id=? AND kind='director_review' AND state='succeeded'
            AND json_extract(payload,'$.source_job')=? AND json_extract(payload,'$.source_sha256')=?
            AND json_extract(payload,'$.context.stage')=? ORDER BY updated DESC LIMIT 1""",
            (plan.project_id,jid,file["sha256"],"outfit" if outfit else "identity")).fetchone()
        if not receipt and "portrait_jobs" not in row and jid!=row["job_id"]:
            continue
        review=store.verified_job(receipt[0],invalidate=False) if receipt else None
        if receipt and (not review or digest(review["payload"])!=review["input_hash"]):
            continue
        verdict=(review["result"] or {}).get("verdict",{}) if review else {}
        token=digest([plan.project_id,report.get("run_id"),row["target_id"],jid,job["input_hash"],file["sha256"],
                      receipt[0] if receipt else None,verdict])
        options.append(dict(job_id=jid,path=str(path),sha256=file["sha256"],token=token,
                            redraw=job["payload"].get("redraw",0),review_job=receipt[0] if receipt else None,
                            summary=verdict.get("summary") or "自动检查未通过，请自行核对",
                            issues=verdict.get("issues",[])))
    return options


def adopt_portrait(root,store,plan,report,c,outfit,identity,token):
    """Recompute membership and provenance on submit. Never promote a failed verdict to a pass."""
    from .references import import_asset
    from .models import AssetRef
    if (outfit or identity).reference_lock:
        raise AgentError("该版本已经锁定，请刷新角色页。")
    oid=outfit.outfit_id if outfit else ""
    for row in report.get("casting_problems",{}).values():
        if row["character_id"]!=c.character_id or row["outfit_id"]!=oid:
            continue
        for option in portrait_options(root,store,plan,report,row,c,outfit,identity):
            if option["token"]!=token:
                continue
            jid=option["job_id"]
            kind="outfit" if outfit else "character"
            aid="agent_"+digest([plan.project_id,row["target_id"],kind,jid])[:30]
            source=Path(option["path"])
            face=identity.reference_lock
            origin=({"asset_id":face.reference.asset_id,"version":face.reference.version,
                     "sha256":face.sha256} if outfit else None)
            item=next((a for a in store.library() if a["asset_id"]==aid and a.get("source_job")==jid),None)
            if not item:
                item=import_asset(root,store,asset_id=aid,name=c.name,kind=kind,
                                  description=outfit.description if outfit else c.appearance,
                                  content=source.read_bytes(),suffix=source.suffix,source_job=jid,identity_origin=origin,
                                  casting_origin={**cast_target(plan,c,outfit),"character_id":c.character_id})
            ref=AssetRef(asset_id=aid,version=item["version"],purpose=kind)
            lock=make_lock(root,store,ref,kind,plan=plan,character=c,outfit=outfit)
            if lock.sha256!=option["sha256"]:
                raise AgentError("定妆文件已经改变，请刷新候选。")
            lock.evidence.update(manual_choice=token,review_job=option["review_job"],
                                 automatic_check="not_passed",issues=option["issues"],summary=option["summary"])
            return lock
    raise AgentError("候选已失效或不属于本次定妆，请刷新后重新选择。")


def current_casting_report(root, store, plan, report):
    """Project an old failed outfit attempt onto the current locks for display only."""
    failed=report.get("casting_problems",{})
    if not failed or report.get("snapshot_hash")==digest(plan.model_dump()):
        return report
    stale={}
    for key,row in failed.items():
        if not row.get("outfit_id") or row.get("code")!="strategy_ineffective":
            continue
        try:
            c=next(c for c in plan.characters if c.character_id==row["character_id"])
            identity=next(i for i in plan.visual_identities if i.visual_identity_id==c.visual_identity_id)
            current=locked_item(root,store,identity.reference_lock,"character")
            job=store.get(row["job_id"])
            refs=job["payload"].get("refs",[])
            if (job["project_id"]==plan.project_id and job["kind"] in {"look_candidate","image_candidate"}
                    and job["state"]=="succeeded" and len(refs)==1 and refs[0].get("purpose")=="character"
                    and refs[0].get("target_id")==c.character_id and refs[0].get("sha256")
                    and refs[0]["sha256"]!=current["sha256"]):
                stale[key]=job["logical_id"]
        except (AgentError, StopIteration, KeyError, OSError):
            continue
    if not stale:
        return report
    view={**report,"casting_problems":{k:v for k,v in failed.items() if k not in stale}}
    last=report.get("last_problem") or {}
    if last.get("code")=="strategy_ineffective" and last.get("objects") and set(last["objects"])<=set(stale.values()):
        view["historical_blocks"]=[*report.get("historical_blocks",[]),view.pop("last_problem")]
    return view


def audition(d, character, outfit, job_id, *, reference=None, assessment=None, problem=None):
    target = (character.character_id+"_"+outfit.outfit_id if outfit else character.visual_identity_id)
    row = {"character_id":character.character_id, "outfit_id":outfit.outfit_id if outfit else "",
           "target_id":target, "job_id":job_id, "basis":basis(d.report)}
    if reference:
        row.update(reference=reference.model_dump(),assessment=assessment)
        pending = d.report.setdefault("pending_castings",[])
        pending.append(row)
        d.report["pending_casting"]=pending[0]  # Older readers expect a single candidate.
    else:
        evidence=problem.get("evidence",{})
        if evidence.get("portrait_jobs"):
            row["portrait_jobs"]=evidence["portrait_jobs"]
        row["issues"]=evidence.get("verdict",{}).get("issues",[])
        check=evidence.get("assessment") or evidence.get("repair_source_assessment")
        if isinstance(check,str):
            check=d.store.assessment(check)
        if check:
            source=check["binding"]["job_id"]
            row["job_id"]=source
            row["issues"]=check["evidence"].get("verdict",{}).get("issues",[])
        row.update(code=problem["code"],message=problem["message"])
        d.report.setdefault("casting_problems",{})[row["job_id"]]=row
    d.persist()


def wait_for_user(d):
    pending = d.report.get("pending_castings",[])
    failed=d.report.get("casting_problems",{})
    if failed and d.plan.production_strategy=="autonomous":
        d.report.pop("last_problem",None)
        d.persist(stage="casting_confirmation",result_state="needs_confirmation")
        fail("director_casting_unresolved","定妆未通过，请在角色页选用候选、重新生成或上传参考后继续。",
             category="generation_content",actions=["supplement_casting"],
             objects=[r["target_id"] for r in failed.values()])
    if pending:
        d.report.pop("last_problem",None)
        d.persist(stage="casting_confirmation",result_state="needs_confirmation")
        fail("director_casting_confirmation","定妆候选已检查，请在角色页逐项确认。",category="review_inconclusive",
             actions=["confirm_casting"],objects=[r["target_id"] for r in pending])


def _verified(root, store, plan, report, row, target, identity, kind):
    jid=row["job_id"]
    stage="identity" if kind=="character" else "outfit"
    checked=store.assessment(row["assessment"]["token"])
    if (not current(store,checked) or checked!=row["assessment"] or checked["status"]!="accepted_agent"
            or checked["binding"]["job_id"]!=jid or checked["binding"]["scope"]!=stage+"_visual"
            or checked["evidence"]["verdict"].get("decision")!="pass"):
        raise AgentError("该候选缺少有效通过证据，请重新检查。")
    rid=checked["evidence"]["review_job"]
    review=store.get(rid)
    raw=review["payload"]
    if (raw["source_job"]!=jid or raw["source_sha256"]!=checked["binding"]["output_sha256"]
            or raw["context"]["stage"]!=stage or review["project_id"]!=plan.project_id
            or review["kind"]!="director_review" or not store.reusable(rid,invalidate=False)
            or digest(raw)!=review["input_hash"] or digest(raw["context"])!=checked["binding"]["requirements_hash"]
            or digest(raw["policy"])!=checked["binding"]["policy_hash"]):
        raise AgentError("定妆检查或原始回执失效，请重新检查。")
    unresolved_review(SimpleNamespace(store=store,root=root),plan,raw,rid)
    expected="agent_"+digest([plan.project_id,target,kind,jid])[:30]
    c=next(c for c in plan.characters if c.character_id==row["character_id"])
    outfit=next((o for o in c.outfits if o.outfit_id==row["outfit_id"]),None)
    lock=make_lock(root,store,row["reference"],kind,plan=plan,character=c,outfit=outfit)
    item=locked_item(root,store,lock,kind)
    if (item["asset_id"]!=expected or item.get("source_job")!=jid
            or item["sha256"]!=checked["binding"]["output_sha256"]):
        raise AgentError("入库版本与审核的候选不一致。")
    if kind=="outfit":
        face=identity.reference_lock
        locked_item(root,store,face,"character")
        if item.get("identity_origin")!={"asset_id":face.reference.asset_id,"version":face.reference.version,"sha256":face.sha256}:
            raise AgentError("服装引用的身份版本已改变，请重新检查。")
    return lock


def batch_blocker(report, rows):
    """Only pending auditions belong to the atomic confirmation, not earlier failed attempts."""
    pending=report.get("pending_castings",[])
    ready=[r for r in rows if r["can_confirm"]]
    jobs={r["job_id"] for r in ready}
    missing=[p for p in pending if p["job_id"] not in jobs]
    if not missing and len(ready)==len(jobs)==len({r["confirmation_id"] for r in ready})==len(pending):
        return ""
    names={r["job_id"]:r["name"]+(" · "+r["outfit_id"] if r["outfit_id"] else "") for r in rows}
    targets="、".join(names.get(p["job_id"],p["character_id"]) for p in missing)
    return f"{targets or '本批定妆'} 需要重新核对。请先处理失效候选，整批确认尚未保存。"


def candidates(root, store, settings, plan, report, *, decision=None, inputs=None):
    """Rebuild the batch on submit. No reference, lock or role is supplied by the browser."""
    pending=report.get("pending_castings",[])
    failed=list(report.get("casting_problems",{}).values())
    rows=[]
    ready={}
    if not (pending or failed):
        if decision is not None:
            raise AgentError("当前没有待确认候选。")
        return rows
    blocked=review_block(root,store,settings,plan,report,inputs=inputs)
    for row in [*pending,*failed]:
        c=next((c for c in plan.characters if c.character_id==row["character_id"]),None)
        if not c:
            continue
        identity=next((i for i in plan.visual_identities if i.visual_identity_id==c.visual_identity_id),None)
        outfit=next((o for o in c.outfits if o.outfit_id==row["outfit_id"]),None)
        if not identity or (row["outfit_id"] and not outfit) or (outfit or identity).reference_lock:
            continue
        members=[m for m in plan.characters if m.visual_identity_id==identity.visual_identity_id]
        shared=not outfit and len(members)>1 and not all(m.shared_identity_confirmed for m in members)
        target=c.character_id+"_"+outfit.outfit_id if outfit else identity.visual_identity_id
        entry={"character_id":c.character_id,"name":c.name,"appearance":c.appearance,"outfit_id":row["outfit_id"],
               "description":(outfit.description+" "+outfit.state) if outfit else c.appearance,
               "members":[{"id":m.character_id,"name":m.name} for m in members],"shared":shared,
               "message":row.get("message","已通过定妆检查，等待本人确认。"),"issues":row.get("issues",[]),
               "job_id":row["job_id"],"can_confirm":False}
        rows.append(entry)
        if "reference" not in row:
            entry["alternatives"]=portrait_options(root,store,plan,report,row,c,outfit,identity)
        try:
            job=store.get(row["job_id"])
            if (job["project_id"]!=plan.project_id or job["kind"] not in {"look_candidate","image_candidate"}
                    or not store.reusable(row["job_id"],invalidate=False)):
                raise AgentError("候选文件失效，请补充符合角色设定的参考图。")
            entry["path"]=job["result"]["path"]
            if "reference" not in row:
                continue
            if (blocked or row["basis"]!=basis(report) or plan.production_strategy!="casting_confirm"
                    or report.get("result_state")!="needs_confirmation" or row["target_id"]!=target):
                raise AgentError(blocked or "候选或本批审核状态已改变，请核对后继续。")
            lock=_verified(root,store,plan,report,row,target,identity,"outfit" if outfit else "character")
            token=digest([plan.project_id,report["snapshot_hash"],target,row["job_id"],row["assessment"]["token"],
                          lock.reference.model_dump(),lock.sha256])
            entry.update(can_confirm=True,confirmation_id=token)
            lock.evidence.update(assessment=row["assessment"]["token"],confirmation_id=token,source_job=row["job_id"])
            combined = None if outfit else single_outfit(plan, c)
            if combined:
                review = store.get(row["assessment"]["evidence"]["review_job"])
                ctx = review["payload"]["context"]
                if (ctx.get("outfit"), ctx.get("state")) != (combined.description, combined.state):
                    combined = None
            ready[token]=(outfit or identity,lock,members if shared else [],combined)
        except (AgentError,KeyError,OSError,TypeError,ValueError) as exc:
            entry["message"]=str(exc) if isinstance(exc,AgentError) else "候选证据不完整，请重新检查。"
    if decision is None:
        return rows
    blocker=batch_blocker(report,rows)
    if blocker:
        raise AgentError(blocker)
    choices=decision.get("confirmations")
    if (set(decision)!={"project_id","confirmations"} or decision["project_id"]!=plan.project_id
            or not isinstance(choices,list) or not ready or len(choices)!=len(ready)):
        raise AgentError("请逐项核对本批有效候选。未保存任何定妆。")
    for choice in choices:
        if (not isinstance(choice,dict) or set(choice)!={"confirmation_id","confirm","confirm_shared"}
                or choice["confirm"] is not True or not isinstance(choice["confirmation_id"],str)
                or choice["confirmation_id"] not in ready):
            raise AgentError("候选已改变、重复或未经明确确认。")
        slot,lock,members,combined=ready.pop(choice["confirmation_id"])
        if choice["confirm_shared"] is not bool(members):
            raise AgentError("共享同一张脸需要单独明确确认。")
        slot.reference_lock=lock
        if combined and not combined.reference_lock:
            combined.reference_lock=lock.model_copy(deep=True)
        for member in members:
            member.shared_identity_confirmed=True
            member.shared_identity_actor="user"
            member.shared_identity_evidence={"policy":"manual-v1","confirmed_at":lock.confirmed_at,
                                             "confirmation_id":choice["confirmation_id"]}
    plan.source_revision+=1
    return bind(root,store,plan,strict=False)[0]
