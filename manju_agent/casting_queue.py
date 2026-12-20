"""Collect independent auditions. A positive model verdict is never a user lock."""
from types import SimpleNamespace

from .acceptance import current
from .character_lock import bind, locked_item, make_lock
from .diagnostics import fail
from .director_review import unresolved_review
from .review_scope import review_block, basis
from .util import AgentError, digest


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
    lock=make_lock(root,store,row["reference"],kind)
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
            lock.evidence={"assessment":row["assessment"]["token"],"confirmation_id":token,"source_job":row["job_id"]}
            ready[token]=(outfit or identity,lock,members if shared else [])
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
        slot,lock,members=ready.pop(choice["confirmation_id"])
        if choice["confirm_shared"] is not bool(members):
            raise AgentError("共享同一张脸需要单独明确确认。")
        slot.reference_lock=lock
        for member in members:
            member.shared_identity_confirmed=True
            member.shared_identity_actor="user"
            member.shared_identity_evidence={"policy":"manual-v1","confirmed_at":lock.confirmed_at,
                                             "confirmation_id":choice["confirmation_id"]}
    plan.source_revision+=1
    return bind(root,store,plan,strict=False)[0]
