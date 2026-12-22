"""Grounded planning review and one bounded semantic correction/review cycle."""
import contextvars
import json
import re
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field
from .planning import provider_schema,validate_writer_output
from .story import SemanticReview,issues_for,requirements,Claim,validate_facts
from .util import digest,write_json,read_json,file_hash
from .diagnostics import fail

POLICY="story-semantics-v2"
SEMANTIC_CALL=contextvars.ContextVar("planning_semantic_call",default=None)
FIELD_RULES="continuity.start/end记录全剧情状态，包含未入画人物的服装与道具归属。保留场外状态不表示该对象应被画出，也不表示场外对象不存在。实际出场由shots.characters和visible_characters决定，实际画面道具由prop_ids决定。UI特写characters为空是合法的。仅手部/过肩镜头未重复写性别，不足以证明人物换脸。区分实际矛盾与可能生成风险；只因可能、冗余、没有重复描述不能blocked。风险写note，无法核实的关键要求写uncertain。不得清除场外状态来讨好审查。"


class Ground(BaseModel):
    model_config=ConfigDict(extra="forbid")
    path: str
    quote: str = Field(min_length=1,max_length=1500)


class Finding(BaseModel):
    model_config=ConfigDict(extra="forbid")
    code: str
    objects: list[str]
    expected: str
    evidence: str
    kind: Literal["contradiction","uncertain"] = "contradiction"
    grounds: list[Ground] = Field(default_factory=list,max_length=6)


class Verdict(BaseModel):
    model_config=ConfigDict(extra="forbid")
    decision: Literal["pass","blocked","uncertain"]
    issues: list[Finding] = Field(default_factory=list,max_length=8)
    note: str


class Edit(BaseModel):
    model_config=ConfigDict(extra="forbid")
    field: Literal["positive_prompt","video_prompt","framing","action","scene_description","prop_description",
                   "fact_scene_description","fact_entity_aliases","fact_outfit_provenance"]
    target_id: str
    expected_sha256: str
    value: str | list[str] | Claim
    reason: str
    provenance: Claim


class Repair(BaseModel):
    model_config=ConfigDict(extra="forbid")
    edits: list[Edit] = Field(default_factory=list,max_length=12)
    note: str


def pointer(document,path):
    if not path.startswith("/"):raise ValueError("ground path must be a JSON pointer")
    value=document
    for item in path[1:].split("/"):
        key=item.replace("~1","/").replace("~0","~")
        if isinstance(value,list):
            if not key.isdecimal():raise ValueError("invalid list index")
            value=value[int(key)]
        elif isinstance(value,dict):value=value[key]
        else:raise ValueError("not a container")
    return value


def context(plan):
    return {"source":plan.story_facts.source_text,"plan":plan.model_dump(),
            "field_contract":FIELD_RULES,
            "render_projection":[{"shot_id":s.shot_id,"visible_character_ids":[c.character_id for c in s.characters],
                                  "visible_prop_ids":s.prop_ids,"framing":s.framing,
                                  "world_state_is_not_render_request":True} for s in plan.shots]}


def grounded(value,document):
    verdict=Verdict.model_validate(value)
    if (verdict.decision=="pass")!= (not verdict.issues):
        fail("planning_review_invalid","审查通过与问题清单不一致，未采用",category="review_inconclusive")
    unsupported=[]
    for issue in verdict.issues:
        valid=bool(issue.grounds)
        for ground in issue.grounds:
            try:
                actual=pointer(document,ground.path)
                text=actual if isinstance(actual,str) else json.dumps(actual,ensure_ascii=False)
                valid=valid and ground.quote in text
            except (KeyError,IndexError,ValueError):valid=False
        if re.search(r"可能|潜在|\b(?:might|may|could|potential)\b",issue.evidence,re.I):valid=False
        if not valid:unsupported.append(issue.code)
    decision=verdict.decision
    if unsupported or any(i.kind=="uncertain" for i in verdict.issues):decision="uncertain"
    review=SemanticReview(decision=decision,issues=[{"code":i.code,"objects":i.objects,"expected":i.expected,
                           "evidence":i.evidence} for i in verdict.issues],note=verdict.note,policy=POLICY)
    return review,{"grounding":verdict.model_dump(),"unsupported":unsupported,"status":"inconclusive" if unsupported else "grounded"}


def review(client,plan,directory,stage):
    schema=provider_schema(Verdict)
    document=context(plan)
    system="独立审查原文、事实与分镜的实际语义矛盾。"+FIELD_RULES+"核对身份/服装/归属/剧情事件，creative允许合理补充，explicit必须有相符原文。blocked必须有确定矛盾；每项给出实际JSON pointer路径和该字段中的逐字quote（source在/source，计划在/plan）。没有有效证据不得假定错误。只返回JSON："+json.dumps(schema,ensure_ascii=False)
    value,_=client.structured_stage(directory,stage,system,json.dumps(document,ensure_ascii=False),schema)
    validate_writer_output(value,schema)
    result,audit=grounded(value,document)
    result.requirements_hash=requirements(plan);result.actor="cloud_reviewer";result.model=client.settings.llm_model
    write_json(directory/(stage+"-audit.json"),audit)
    write_json(directory/(stage+".json"),result.model_dump())
    return result


def semantic_frozen(plan):
    from .models import Plan
    # Revalidation normalizes numeric defaults (30 -> 30.0) without changing
    # their meaning. Compare both sides in the same validated representation.
    data=Plan.model_validate(plan.model_dump()).model_dump();data.pop("semantic_review")
    facts=data["story_facts"]
    for c in data["scenes"]:c.pop("description")
    for p in data["props"]:p.pop("description")
    for s in data["shots"]:
        for key in ("positive_prompt","video_prompt","framing","action"):s.pop(key)
    for scene in facts["scenes"]:scene.pop("description")
    for entity in facts["entities"]:entity.pop("aliases")
    for outfit in facts["outfits"]:outfit.pop("provenance")
    return digest(data)


def apply(plan,proposal):
    result=plan.model_copy(deep=True);seen=set();audit=[]
    for edit in proposal.edits:
        key=(edit.field,edit.target_id)
        if key in seen:fail("semantic_repair_duplicate","同一语义字段重复修正")
        seen.add(key)
        if edit.field in {"positive_prompt","video_prompt","framing","action"}:
            obj=next((s for s in result.shots if s.shot_id==edit.target_id),None);field=edit.field
        elif edit.field=="scene_description":obj=next((s for s in result.scenes if s.scene_id==edit.target_id),None);field="description"
        elif edit.field=="prop_description":obj=next((p for p in result.props if p.prop_id==edit.target_id),None);field="description"
        elif edit.field=="fact_scene_description":obj=next((s for s in result.story_facts.scenes if s.scene_id==edit.target_id),None);field="description"
        elif edit.field=="fact_entity_aliases":obj=next((e for e in result.story_facts.entities if e.entity_id==edit.target_id),None);field="aliases"
        else:
            obj=next((o for o in result.story_facts.outfits if o.entity_id+"/"+o.outfit_id==edit.target_id),None);field="provenance"
        if obj is None:fail("semantic_repair_target","语义修复对象不存在")
        before=getattr(obj,field);serialized=before.model_dump() if hasattr(before,"model_dump") else before
        if digest(serialized)!=edit.expected_sha256:fail("semantic_repair_stale","语义修复的原值不符")
        if field=="aliases":
            if not isinstance(edit.value,list) or not all(isinstance(v,str) for v in edit.value) or not set(edit.value)<=set(before):
                fail("semantic_repair_alias","只允许删除无依据的旧别名，不新增或合并人物")
        elif field=="provenance":
            if not isinstance(edit.value,Claim):fail("semantic_repair_type","证据修复类型错误")
        elif not isinstance(edit.value,str) or not edit.value.strip() or len(edit.value)>6000:fail("semantic_repair_type","语义修复文本类型或长度错误")
        for evidence in edit.provenance.evidence:
            source=result.story_facts.source_text
            if not 0<=evidence.start<evidence.end<=len(source) or source[evidence.start:evidence.end]!=evidence.quote:
                fail("semantic_repair_evidence","语义修复依据不匹配原文")
        setattr(obj,field,edit.value)
        audit.append({"field":edit.field,"target":edit.target_id,"before":serialized,"after":edit.value.model_dump() if hasattr(edit.value,"model_dump") else edit.value,"reason":edit.reason,"provenance":edit.provenance.model_dump()})
    from .models import Plan
    result=Plan.model_validate(result.model_dump())
    validate_facts(result.story_facts)
    if semantic_frozen(plan)!=semantic_frozen(result):fail("semantic_repair_scope","语义修复改变了冻结的身份、服装、剧情顺序或运行字段")
    problems=issues_for(result,semantic=False)
    if problems:fail("semantic_repair_constraints","语义修复引入结构错误",evidence={"issues":problems})
    return result,audit


def run(client,plan,directory,*,allow_repair=False,prepare_only=False):
    initial=review(client,plan,directory,"semantic-review-v2")
    if initial.decision=="pass":plan.semantic_review=initial;return plan
    write_json(directory/"semantic-review.json",initial.model_dump())
    if not allow_repair:
        fail("planning_semantic_blocked","规划语义审查需要复核或修正；已保留具体证据",category="review_inconclusive",evidence=initial.model_dump())
    key=digest([POLICY,requirements(plan),initial.model_dump()])
    token=SEMANTIC_CALL.set({"key":key,"kind":"repair"})
    try:
        schema=provider_schema(Repair)
        values=[{"field":field,"target_id":target,"expected_sha256":digest(value)} for field,target,value in (
            [(f,s.shot_id,getattr(s,f)) for s in plan.shots for f in ("positive_prompt","video_prompt","framing","action")]
            +[("scene_description",s.scene_id,s.description) for s in plan.scenes]
            +[("prop_description",p.prop_id,p.description) for p in plan.props]
            +[("fact_scene_description",s.scene_id,s.description) for s in plan.story_facts.scenes]
            +[("fact_entity_aliases",e.entity_id,e.aliases) for e in plan.story_facts.entities]
            +[("fact_outfit_provenance",o.entity_id+"/"+o.outfit_id,o.provenance.model_dump()) for o in plan.story_facts.outfits])]
        system="依据原文和实际问题给出最小语义修复提案，只从allowed_fields修改。不换身份、角色ID、服装定义、场景/道具ID、对白、事件、顺序、连续性或运行字段。"+FIELD_RULES+"可以澄清提示词/描述、删除无依据别名、把未明示服装细节标creative；保留原文逐字证据。expected_sha256必须来自allowed_fields。无法安全修复则edits为空，不能伪造pass。JSON："+json.dumps(schema,ensure_ascii=False)
        value,_=client.structured_stage(directory,"semantic-repair-v2",system,json.dumps({**context(plan),"review":initial.model_dump(),"allowed_fields":values},ensure_ascii=False),schema)
        validate_writer_output(value,schema);proposal=Repair.model_validate(value)
        from .source_evidence import resolve
        proposal=Repair.model_validate(resolve(directory,"semantic-repair-v2",proposal.model_dump(),plan.story_facts.source_text))
        if not proposal.edits:fail("semantic_repair_unresolved","语义问题无法在注册范围安全修复，未采用",category="review_inconclusive",evidence=initial.model_dump())
        candidate,audit=apply(plan,proposal)
        write_json(directory/"semantic-correction-v2.json",{"policy":POLICY,"actor":"agent","edits":audit,"note":proposal.note})
        write_json(directory/"planning-semantic-candidate.json",candidate.model_dump())
        SEMANTIC_CALL.set({"key":key,"kind":"recheck"})
        checked=review(client,candidate,directory,"semantic-recheck-v2")
        if checked.decision!="pass":
            fail("planning_semantic_blocked","有限语义修复后仍未通过复核，保留候选与原证据",category="review_inconclusive",evidence=checked.model_dump())
        candidate.semantic_review=checked
        return candidate
    finally:SEMANTIC_CALL.reset(token)
