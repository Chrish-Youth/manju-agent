"""Bounded planning corrections. Structural validity never approves semantics."""
import contextvars
import copy
from .diagnostics import fail
from .source_evidence import source_sha
from .util import digest, file_hash, read_json, write_json

REPAIR_CALL=contextvars.ContextVar("planning_constraint_repair",default=False)
POLICY="planning-constraints-v1"


def canonicalize(plan):
    from .planning_cast import align_framing

    result=plan.model_copy(deep=True);changes=[]
    outfits={(o.entity_id,o.outfit_id):o for o in result.story_facts.outfits}
    for c in result.characters:
        for outfit in c.outfits:
            fact=outfits.get((c.character_id,outfit.outfit_id))
            if fact is None:continue
            for field in ("description","state"):
                before=getattr(outfit,field);after=getattr(fact,field)
                if before!=after:
                    setattr(outfit,field,after)
                    changes.append({"object":c.character_id+"/"+outfit.outfit_id,"field":field,
                                    "before":before,"after":after,"reason":"canonical_story_outfit"})
    previous=None;scenes={s.scene_id for s in result.story_facts.scenes}
    for shot in result.shots:
        ct=shot.continuity
        if ct is None:continue
        if ct.start.visible_characters is None:
            align_framing(shot, result.characters, changes)
            ct.start.visible_characters=[c.character_id for c in shot.characters]
        if ct.end.visible_characters is None:
            ct.end.visible_characters=list(ct.start.visible_characters)
        # Visibility is given by the shot and its endpoints, including real entrances/exits.
        ct.incoming_changes=[c for c in ct.incoming_changes if c.field!="visible_cast"]
        ct.changes=[c for c in ct.changes if c.field!="visible_cast" or
                    set(ct.start.visible_characters)!=set(ct.end.visible_characters)]
        pairs=[("changes",ct.start.scene_id,ct.end.scene_id)]
        if previous is not None:pairs.append(("incoming_changes",previous.scene_id,ct.start.scene_id))
        for field,before,after in pairs:
            for change in getattr(ct,field):
                if (change.field=="scene" and change.target_id in scenes and before!=after
                        and change.target_id in (before,after) and (change.before,change.after)==(before,after)):
                    changes.append({"object":shot.shot_id,"field":field+".scene.target_id",
                                    "before":change.target_id,"after":"scene","reason":"scene_slot_name"})
                    change.target_id="scene"
        previous=ct.end
    return result,changes


def frozen(plan):
    """Repair may edit continuity, never identity, prose, order, or event IDs."""
    data=plan.model_dump()
    for shot in data["shots"]:
        ct=shot.pop("continuity")
        shot["event_ids"]=ct["event_ids"] if ct else None
    return digest(data)


def require_frozen(before,after):
    if frozen(before)==frozen(after):
        return
    message="分镜修复改变了冻结字段，已拒绝。只允许修正连续性记录，剧情事件编号也必须保留。"
    changed=[]
    if [s.shot_id for s in before.shots]==[s.shot_id for s in after.shots]:
        for index,(original,proposal) in enumerate(zip(before.shots,after.shots),1):
            old_ids=[c.character_id for c in original.characters]
            new_ids=[c.character_id for c in proposal.characters]
            if old_ids!=new_ids:
                changed.append({"index":index,"shot_id":original.shot_id,"field":"characters",
                                "before":old_ids,"after":new_ids})
        if changed:
            shots="、".join(str(i["index"]) for i in changed[:6])+(" 等" if len(changed)>6 else "")
            message=f"分镜修复改动了第 {shots} 镜的出场人物，已拒绝该修复。只允许修正连续性记录。"
    fail("planning_repair_scope",message,actions=["inspect_planning_candidate"],
         objects=[i["shot_id"] for i in changed],evidence={"cast_changes":changed})


def corrections(directory,plan,*,stage="shot-plan"):
    path=directory/(stage+"-corrections.json")
    if not path.is_file():return plan,None
    supplied=read_json(path)
    if (supplied.get("policy")!=POLICY or supplied.get("source_sha256")!=source_sha(plan.story_facts.source_text)
            or supplied.get("response_sha256")!=file_hash(directory/(stage+"-response.json"))
            or supplied.get("base_sha256")!=digest(plan.model_dump()) or supplied.get("actor") not in {"agent","user"}):
        fail("planning_correction_stale","分镜修正与当前原文/响应/候选不符，不能沿用",objects=[str(path)])
    result=plan.model_copy(deep=True);seen=set();changes=[]
    from .story import Continuity
    for patch in supplied.get("patches",[]):
        sid=patch.get("shot_id");shot=next((s for s in result.shots if s.shot_id==sid),None)
        if (shot is None or sid in seen or shot.continuity is None
                or patch.get("expected_sha256")!=digest(shot.continuity.model_dump()) or not patch.get("reason")):
            fail("planning_correction_invalid","分镜修正目标、理由或原状态不符",objects=[sid])
        seen.add(sid);before=shot.continuity.model_dump()
        shot.continuity=Continuity.model_validate(patch["continuity"])
        changes.append({"shot_id":sid,"before":before,"after":shot.continuity.model_dump(),"reason":patch["reason"]})
    require_frozen(plan,result)
    return result,{"path":str(path),"sha256":file_hash(path),"actor":supplied["actor"],"changes":changes}


def writer_view(value,schema):
    if isinstance(value,dict) and "anyOf" in schema:
        schema=next((option for option in schema["anyOf"] if option.get("type")=="object"),schema)
    if isinstance(value,dict) and schema.get("type")=="object":
        return {k:writer_view(v,schema["properties"][k]) for k,v in value.items() if k in schema["properties"]}
    if isinstance(value,list) and "items" in schema:return [writer_view(v,schema["items"]) for v in value]
    return copy.deepcopy(value)


def write_audit(directory,report):
    target=directory/"planning-normalization.json"
    if target.is_file():
        previous=read_json(target)
        if previous!=report:write_json(directory/"evidence-history"/("planning-"+digest(previous)[:16]+".json"),previous)
    write_json(target,report)


def blocked(directory,issues,*,repaired=False):
    details="；".join(f"{'/'.join(p['objects'])}：{p['message']}" for p in issues[:3])
    prefix="有限修复后仍存在分镜约束问题" if repaired else "分镜约束需要修复"
    fail("planning_constraints",f"{prefix}（{len(issues)}项）：{details}。已保留候选和检查记录",
         objects=list(dict.fromkeys(o for p in issues for o in p["objects"])),
         actions=["inspect_planning_candidate","edit_plan"],
         evidence={"issues":issues,"candidate":str(directory/"planning-candidate.json")})
