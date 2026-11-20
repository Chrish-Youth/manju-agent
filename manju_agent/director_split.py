"""Constrained shot splitting. Model text never carries operational asset fields."""
from .models import Plan, Dialogue
from .story import Continuity, Change, Claim
from .diagnostics import fail

FIELDS={"character_ids","dialogue_ids","event_ids","duration","action","positive_prompt","video_prompt","framing","line_chunks"}


def split(plan,shot_id,segments,max_seconds):
    old=next((s for s in plan.shots if s.shot_id==shot_id),None)
    if not old or not 2<=len(segments)<=6:fail("director_split_invalid","拆镜需要2–6个有限分段")
    if any(set(s)-FIELDS for s in segments):fail("director_split_operational_field","拆镜不能写入资产、路线、代码或预算字段")
    original_cast={c.character_id:c for c in old.characters}
    cast=set();lines=[];events=[];new=[];p=plan.model_copy(deep=True)
    chunks={};chunk_references=[]
    for index,part in enumerate(segments):
        if "line_chunks" in part and part.get("dialogue_ids"):fail("director_split_dialogue","分段不能同时指定原句与拆句")
        for item in part.get("line_chunks",[]):
            if set(item)!={"line_id","text"} or item["line_id"] not in old.dialogue_ids or not item["text"]:fail("director_split_dialogue","拆句对象或字段不合法")
            chunks.setdefault(item["line_id"],[]).append(item["text"])
            chunk_references.append(item["line_id"])
    if chunks:
        if any(part.get("dialogue_ids") for part in segments):fail("director_split_dialogue","有拆句时全部对白使用原句文本分段")
        order=[]
        for lid in chunk_references:
            if not order or order[-1]!=lid:order.append(lid)
        if order!=old.dialogue_ids:fail("director_split_dialogue_order","拆句改变了对白顺序或漏句")
        for lid,texts in chunks.items():
            line=next(l for l in p.dialogue if l.line_id==lid)
            if "".join(texts)!=line.text:fail("director_split_dialogue_content","拆句必须逐字保留完整对白")
        children={};counter={}
        for lid,texts in chunks.items():
            line=next(l for l in p.dialogue if l.line_id==lid)
            known=next(l for l in p.story_facts.dialogue if l.line_id==lid)
            made=[];facts=[]
            for n,text in enumerate(texts):
                child=f"{lid[:52]}_p{n+1}"
                if any(l.line_id==child for l in p.dialogue):fail("director_split_id","拆句 ID 已存在")
                made.append(line.model_copy(update={"line_id":child,"text":text}))
                # Preserve provenance of the original utterance. Exact concatenation
                # is checked above; a semantic reviewer checks the resulting scene.
                facts.append(known.model_copy(update={"line_id":child,"text":text}))
            at=p.dialogue.index(line);p.dialogue[at:at+1]=made
            at=p.story_facts.dialogue.index(known);p.story_facts.dialogue[at:at+1]=facts
            children[lid]=[l.line_id for l in made];counter[lid]=0
        segments=[dict(s) for s in segments]
        for part in segments:
            part["dialogue_ids"]=[]
            for item in part.get("line_chunks",[]):
                lid=item["line_id"];part["dialogue_ids"].append(children[lid][counter[lid]]);counter[lid]+=1
        expected_lines=[lid for source in old.dialogue_ids for lid in children[source]]
    else:expected_lines=old.dialogue_ids
    previous=old.continuity.start.model_copy(deep=True)
    old_at=p.shots.index(next(s for s in p.shots if s.shot_id==shot_id))
    previous_visible=p.shots[old_at-1].continuity.end.visible_characters if old_at and p.shots[old_at-1].continuity else None
    for index,part in enumerate(segments):
        ids=part.get("character_ids",[])
        if (original_cast and not ids) or len(set(ids))!=len(ids) or not set(ids)<=set(original_cast):fail("director_split_cast","拆镜不能虚构或重复人物")
        cast.update(ids);lines.extend(part.get("dialogue_ids",[]));events.extend(part.get("event_ids",[]))
        duration=part.get("duration",0)
        if not isinstance(duration,(int,float)) or not 0<duration<=max_seconds:fail("director_split_duration","分段时长超过路线预算")
        sid=f"{shot_id[:50]}_p{index+1}"
        if any(s.shot_id==sid for s in p.shots):fail("director_split_id","拆镜 ID 已存在")
        start=previous.model_copy(deep=True);end=(old.continuity.end if index==len(segments)-1 else start).model_copy(deep=True)
        # Scene/cast/outfit/ownership changes remain explicit original facts.
        # Null visible lists retain the older perspective representation; cast
        # coverage and semantic review independently reject omitted interactions.
        if start.visible_characters is not None:start.visible_characters=ids
        if end.visible_characters is not None:end.visible_characters=ids
        incoming=[c for c in old.continuity.incoming_changes if c.field!="visible_cast"] if index==0 else []
        if start.visible_characters is not None and previous_visible is not None and set(previous_visible)!=set(ids):
            incoming.append(Change(field="visible_cast",target_id="cast",before=",".join(sorted(previous_visible)),after=",".join(sorted(ids)),provenance=Claim(basis="creative",note="拆分同一场景的观察视角；身份和关键剧情保持，待独立语义审查")))
        ct=Continuity(start=start,end=end,changes=[c for c in old.continuity.changes if c.field!="visible_cast"] if index==len(segments)-1 else [],incoming_changes=incoming,event_ids=part.get("event_ids",[]),time_transition=old.continuity.time_transition if index==0 else "cut",transition_evidence=old.continuity.transition_evidence if index==0 else None)
        child=old.model_copy(deep=True,update={"shot_id":sid,"characters":[original_cast[c].model_copy(deep=True) for c in ids],"dialogue_ids":part.get("dialogue_ids",[]),"estimated_duration_seconds":duration,"positive_prompt":part.get("positive_prompt",old.positive_prompt),"video_prompt":part.get("video_prompt",old.video_prompt),"action":part.get("action",old.action),"framing":part.get("framing",old.framing),"continuity":ct,"image_references":[r for r in old.image_references if r.purpose not in {"character","outfit"}],"video_references":[r for r in old.video_references if r.purpose not in {"character","outfit"}],"end_frame":None})
        # An explicit uploaded endpoint cannot be silently retargeted; keep it on
        # the final segment with the new shot target.
        if index==len(segments)-1 and old.end_frame:child.end_frame=old.end_frame.model_copy(update={"target_id":sid})
        new.append(child);previous=end;previous_visible=end.visible_characters
    if cast!=set(original_cast) or lines!=expected_lines or events!=old.continuity.event_ids:fail("director_split_omission","拆镜遗漏人物、改变对白顺序或关键事件")
    at=p.shots.index(next(s for s in p.shots if s.shot_id==shot_id));p.shots[at:at+1]=new
    p.source_revision+=1;p.semantic_review=None
    return Plan.model_validate(p.model_dump())
