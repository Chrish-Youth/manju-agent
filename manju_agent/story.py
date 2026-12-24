"""Evidence-backed episode facts and deterministic continuity checks.

These checks validate structured claims, not unrestricted language semantics.
An independent semantic review is separately bound to the current plan.
"""
from __future__ import annotations
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .util import digest
import hashlib


def source_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
from .diagnostics import fail, problem


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(Strict):
    # The writer supplies the quote. The local aligner fills both offsets before use.
    start: int = Field(default=0,ge=0)
    end: int = Field(default=1,gt=0)
    quote: str = Field(min_length=1)


class Claim(Strict):
    basis: Literal["explicit", "creative", "ambiguous"]
    evidence: list[Evidence] = Field(default_factory=list)
    note: str = ""

    @model_validator(mode="after")
    def sourced(self):
        if self.basis == "explicit" and not self.evidence:
            raise ValueError("原文明示必须提供原文引文")
        return self


class StoryEntity(Strict):
    entity_id: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    provenance: Claim


class IdentityRelation(Strict):
    entity_ids: list[str] = Field(min_length=2)
    relation: Literal["same_face", "different_people", "uncertain"]
    provenance: Claim


class StoryOutfit(Strict):
    entity_id: str
    outfit_id: str
    description: str
    state: str
    provenance: Claim


class StoryLocation(Strict):
    scene_id: str
    description: str
    provenance: Claim


class StoryProp(Strict):
    prop_id: str
    description: str
    owner_id: str | None = None
    provenance: Claim


class StoryLine(Strict):
    line_id: str
    speaker_id: str
    text: str
    delivery: Literal["on_screen", "off_screen", "voiceover", "narration"] = "on_screen"
    provenance: Claim


class StoryEvent(Strict):
    event_id: str
    order: int = Field(ge=0)
    description: str
    provenance: Claim


class StoryFacts(Strict):
    version: str = "story-facts-v1"
    source_text: str = ""
    source_sha256: str = ""  # Set locally, never trusted from the provider.
    entities: list[StoryEntity]
    identity_relations: list[IdentityRelation] = Field(default_factory=list)
    outfits: list[StoryOutfit] = Field(default_factory=list)
    scenes: list[StoryLocation]
    props: list[StoryProp] = Field(default_factory=list)
    dialogue: list[StoryLine] = Field(default_factory=list)
    events: list[StoryEvent] = Field(default_factory=list)


class State(Strict):
    scene_id: str
    outfits: dict[str, str] = Field(default_factory=dict)
    prop_owners: dict[str, str | None] = Field(default_factory=dict)
    prop_states: dict[str, str] = Field(default_factory=dict)
    visible_characters: list[str] | None = None


class Change(Strict):
    field: Literal["scene", "outfit", "prop_owner", "prop_state", "visible_cast"]
    target_id: str
    before: str | None
    after: str | None
    provenance: Claim


class Continuity(Strict):
    start: State
    end: State
    changes: list[Change] = Field(default_factory=list)
    incoming_changes: list[Change] = Field(default_factory=list)
    event_ids: list[str] = Field(default_factory=list)
    time_transition: Literal["continuous", "cut", "jump", "flashback"] = "continuous"
    transition_evidence: Claim | None = None

    @model_validator(mode="before")
    @classmethod
    def inherit_unchanged_end(cls, value):
        if isinstance(value,dict) and value.get("end") is None and "start" in value:
            return {**value,"end":value["start"]}
        return value


class SemanticIssue(Strict):
    code: str
    objects: list[str] = Field(default_factory=list)
    expected: str
    evidence: str


class SemanticReview(Strict):
    decision: Literal["pass", "blocked", "uncertain"]
    issues: list[SemanticIssue] = Field(default_factory=list)
    requirements_hash: str = ""  # Runtime fills all binding fields.
    actor: str = ""
    model: str = ""
    policy: str = "story-semantics-v1"
    note: str = ""

    @model_validator(mode="after")
    def coherent(self):
        if self.decision == "pass" and self.issues:
            raise ValueError("语义通过结论不能同时含未解决问题")
        if self.decision != "pass" and not self.issues:
            raise ValueError("阻止或无法判断必须给出问题")
        return self


def validate_facts(facts, source=None):
    source = facts.source_text if source is None else source
    def walk(value):
        if isinstance(value, dict):
            if set(("start", "end", "quote")) <= value.keys():
                if source[value["start"]:value["end"]] != value["quote"] or not 0 <= value["start"] < value["end"] <= len(source):
                    fail("story_evidence_mismatch", "故事引文或位置与原文不符", evidence=value)
            for child in value.values(): walk(child)
        elif isinstance(value, list):
            for child in value: walk(child)
    walk(facts.model_dump())
    if facts.source_sha256 and facts.source_sha256 != source_hash(source):
        fail("story_source_changed", "故事原文哈希已改变")
    groups = ((facts.entities, "entity_id"), (facts.scenes, "scene_id"), (facts.props, "prop_id"),
              (facts.dialogue, "line_id"), (facts.events, "event_id"))
    for items, key in groups:
        ids = [getattr(i, key) for i in items]
        if len(ids) != len(set(ids)):
            fail("story_duplicate_id", f"故事事实 {key} 重复")
    ids = {e.entity_id for e in facts.entities}
    for relation in facts.identity_relations:
        if len(set(relation.entity_ids)) != len(relation.entity_ids) or not set(relation.entity_ids) <= ids:
            fail("story_relation_target", "身份关系引用未知或重复实体")
    for item in [*facts.outfits, *facts.dialogue, *facts.props]:
        target = getattr(item, "entity_id", getattr(item, "speaker_id", getattr(item, "owner_id", None)))
        if target and target not in ids:
            fail("story_unknown_entity", "故事事实引用未知实体", objects=[target])
    if len({(o.entity_id, o.outfit_id) for o in facts.outfits}) != len(facts.outfits):
        fail("story_duplicate_outfit", "故事事实服装 ID 重复")
    return facts


def requirements(plan):
    """Semantic binding excludes technical assets, seeds, voice regeneration and locks."""
    chars = [{"character_id": c.character_id, "name": c.name, "appearance": c.appearance,
              "outfits": [{"outfit_id": o.outfit_id, "description": o.description, "state": o.state} for o in c.outfits]} for c in plan.characters]
    shots = [{k: s.model_dump()[k] for k in ("shot_id", "scene_id", "characters", "action", "framing", "camera", "positive_prompt", "video_prompt", "end_frame_prompt", "prop_ids", "dialogue_ids", "continuity")} for s in plan.shots]
    return digest({"facts": plan.story_facts.model_dump() if plan.story_facts else None, "characters": chars,
                   "scenes": [s.model_dump() for s in plan.scenes], "props": [p.model_dump() for p in plan.props],
                   "dialogue": [{k: v for k, v in l.model_dump().items() if k != "generation"} for l in plan.dialogue], "shots": shots})


def shot_facts(plan, shot):
    """Only relevant facts enter visual cache; audio edits don't redraw the episode."""
    f = plan.story_facts
    if not f:
        return None
    ids = {c.character_id for c in shot.characters}
    outfits = {(c.character_id, c.outfit_id) for c in shot.characters}
    return {"version": f.version, "entities": [e.model_dump() for e in f.entities if e.entity_id in ids],
            "relations": [r.model_dump() for r in f.identity_relations if ids.intersection(r.entity_ids)],
            "outfits": [o.model_dump() for o in f.outfits if (o.entity_id, o.outfit_id) in outfits],
            "scene": [s.model_dump() for s in f.scenes if s.scene_id == shot.scene_id],
            "props": [p.model_dump() for p in f.props if p.prop_id in shot.prop_ids],
            "events": [e.model_dump() for e in f.events if shot.continuity and e.event_id in shot.continuity.event_ids],
            "continuity": shot.continuity.model_dump() if shot.continuity else None}


def identity_proposals(facts):
    """Compile symbolic visual groups from explicit claims; never confirm a face asset."""
    groups=[{e.entity_id} for e in facts.entities]
    for rel in facts.identity_relations:
        if rel.relation != "same_face" or rel.provenance.basis != "explicit":continue
        hit=[g for g in groups if g.intersection(rel.entity_ids)]
        merged=set(rel.entity_ids).union(*hit)
        groups=[g for g in groups if g not in hit]+[merged]
    result=[]
    for group in sorted(groups,key=lambda g:sorted(g)):
        claims=[r.provenance.model_dump() for r in facts.identity_relations if r.relation=="same_face" and r.provenance.basis=="explicit" and set(r.entity_ids)<=group]
        result.append({"visual_identity_id":"visual_"+digest(sorted(group))[:16],"entity_ids":sorted(group),
                       "evidence":claims,"status":"proposed_from_story" if len(group)>1 else "independent_entity", "asset_confirmed":False})
    return result


def issues_for(plan, *, semantic=True):
    f = plan.story_facts
    if not f:
        return []  # Explicit legacy mode, never pretend an analysis occurred.
    validate_facts(f)
    result = []
    def add(code, message, *objects, category="input_constraint", evidence=None):
        result.append(problem(code, message, objects=objects, category=category, evidence=evidence))
    chars = {c.character_id: c for c in plan.characters}
    scene_ids = {s.scene_id for s in f.scenes}
    prop_ids = {p.prop_id for p in f.props}
    for field, label, expected, actual in (
        ("scenes", "场景", scene_ids, {s.scene_id for s in plan.scenes}),
        ("props", "道具", prop_ids, {p.prop_id for p in plan.props}),
    ):
        if expected != actual:
            missing, unknown = sorted(expected - actual), sorted(actual - expected)
            details = "，".join(name + " " + "、".join(ids) for name, ids in (("缺少", missing), ("未知", unknown)) if ids)
            add("story_objects_changed", f"分镜{label} ID 与故事事实不一致（{details}）", plan.project_id,
                evidence={"field": field, "missing": missing, "unknown": unknown})
    outfit_facts = {(o.entity_id, o.outfit_id): o for o in f.outfits}
    for c in plan.characters:
        for o in c.outfits:
            known = outfit_facts.get((c.character_id, o.outfit_id))
            if not known or (o.description, o.state) != (known.description, known.state):
                add("story_outfit_changed", "服装/状态不符合统一故事事实", c.character_id, o.outfit_id)
    # Evidence and explicit human confirmation are independent authorizations.
    shared = {}
    evidenced_groups = [set(g["entity_ids"]) for g in identity_proposals(f)]
    for c in plan.characters:
        if c.visual_identity_id: shared.setdefault(c.visual_identity_id, []).append(c)
    for group in shared.values():
        for i, a in enumerate(group):
            for b in group[i+1:]:
                pair = {a.character_id, b.character_id}
                different = any(pair <= set(r.entity_ids) and r.relation == "different_people" and r.provenance.basis == "explicit" for r in f.identity_relations)
                supported = any(pair <= group for group in evidenced_groups)
                if different or not supported and not (a.shared_identity_confirmed and b.shared_identity_confirmed):
                    add("identity_merge_without_evidence", "人物共享身份与故事证据或确认不符", a.character_id, b.character_id)
    for rel in f.identity_relations:
        if rel.relation=="same_face" and rel.provenance.basis=="explicit":
            visual_ids={chars[cid].visual_identity_id for cid in rel.entity_ids if cid in chars and chars[cid].visual_identity_id}
            if len(visual_ids)>1:
                add("same_face_identity_split","原文明示同脸的人物绑定了不同视觉身份；请明确确认共同身份基准",*rel.entity_ids)
    line_facts = {l.line_id: l for l in f.dialogue}
    if {l.line_id for l in plan.dialogue} != set(line_facts):
        add("story_dialogue_changed", "对白 ID 与故事事实不一致", plan.project_id)
    previous = None
    highest_event = -1
    events = {e.event_id: e.order for e in f.events}
    for shot in plan.shots:
        sid, ct = shot.shot_id, shot.continuity
        if not ct:
            add("continuity_missing", "新事实计划缺少镜头开始/结束状态", sid); continue
        # Validate change/transition evidence against the same source as all facts.
        for claim in [*(c.provenance for c in [*ct.changes,*ct.incoming_changes]), ct.transition_evidence]:
            if claim:
                for ev in claim.evidence:
                    if not 0 <= ev.start < ev.end <= len(f.source_text) or f.source_text[ev.start:ev.end] != ev.quote:
                        add("continuity_evidence_mismatch", "状态变化引文不匹配", sid)
        cast = {c.character_id: c.outfit_id for c in shot.characters}
        if ct.start.scene_id != shot.scene_id or any(ct.start.outfits.get(cid) != outfit for cid, outfit in cast.items()):
            add("shot_state_mismatch", "镜头人物服装或场景与开始状态不符", sid)
        if ct.start.visible_characters is not None and set(ct.start.visible_characters)!=set(cast):
            add("visible_cast_mismatch","开始状态的入画人物与分镜出场人物不符",sid)
        for state in (ct.start, ct.end):
            if (state.scene_id not in scene_ids or not state.outfits.keys() <= chars.keys()
                    or not state.prop_owners.keys() <= prop_ids or not state.prop_states.keys() <= prop_ids):
                add("state_unknown_target", "连续性状态引用未知对象", sid)
            for cid, outfit in state.outfits.items():
                if (cid, outfit) not in outfit_facts:
                    add("state_wrong_outfit", "连续性引用错误人物服装", sid, cid, outfit)
            for owner in state.prop_owners.values():
                if owner and owner not in chars:
                    add("state_wrong_owner", "道具归属未知人物", sid, owner)
            if state.visible_characters is not None and (not set(state.visible_characters)<=set(chars) or len(state.visible_characters)!=len(set(state.visible_characters))):
                add("visible_cast_unknown","入画状态引用未知或重复人物",sid)
        for pid in shot.prop_ids:
            if pid not in ct.start.prop_owners or pid not in ct.end.prop_owners:
                add("prop_ownership_missing", "镜头道具缺少起止归属状态", sid, pid)
        if previous is None:
            for prop in f.props:
                if prop.owner_id and prop.provenance.basis == "explicit" and ct.start.prop_owners.get(prop.prop_id) != prop.owner_id and ct.time_transition not in {"jump","flashback"}:
                    add("prop_owner_fact_mismatch", "初始道具归属与原文事实不符", sid, prop.prop_id)
        def flat(state):
            return {("scene", "scene"): state.scene_id, **{("outfit", k): v for k, v in state.outfits.items()},
                    **{("prop_owner", k): v for k, v in state.prop_owners.items()}, **{("prop_state", k): v for k, v in state.prop_states.items()}}
        start, end = flat(ct.start), flat(ct.end)
        actual = {(kind, key, start.get((kind, key)), end.get((kind, key))) for kind, key in start.keys() | end.keys() if start.get((kind,key)) != end.get((kind,key))}
        allowed = {(c.field, c.target_id, c.before, c.after) for c in ct.changes if c.field!="visible_cast" and c.provenance.basis != "ambiguous"}
        if actual != allowed:
            add("unapproved_state_change", "状态变化与允许变化清单不一致", sid, evidence={"actual": sorted(map(str, actual)), "allowed": sorted(map(str, allowed))})
        if ct.time_transition in {"jump", "flashback"} and (not ct.transition_evidence or ct.transition_evidence.basis == "ambiguous"):
            add("time_jump_unjustified", "时间跳转缺少明确或创作补充依据", sid)
        if previous and ct.time_transition in {"continuous", "cut"}:
            prev = flat(previous)
            changed={(k[0],k[1],prev[k],start[k]) for k in prev.keys() & start.keys() if prev[k]!=start[k]}
            allowed_incoming={(c.field,c.target_id,c.before,c.after) for c in ct.incoming_changes if c.field!="visible_cast" and c.provenance.basis!="ambiguous"}
            if changed != allowed_incoming:
                add("continuity_break","镜头之间状态变化与允许变化不符",sid,evidence={"actual":sorted(map(str,changed)),"allowed":sorted(map(str,allowed_incoming))})
        previous = ct.end
        for eid in ct.event_ids:
            if eid not in events or events[eid] < highest_event and ct.time_transition != "flashback":
                add("event_order", "关键事件未知或剧情顺序错误", sid, eid)
            if eid in events and ct.time_transition != "flashback": highest_event = events[eid]
        for lid in shot.dialogue_ids:
            line = next(l for l in plan.dialogue if l.line_id == lid)
            known = line_facts.get(lid)
            if not known or (line.speaker_id, line.text, line.delivery) != (known.speaker_id, known.text, known.delivery):
                add("dialogue_fact_mismatch", "对白、说话者或出画方式与事实不符", sid, lid)
            if line.delivery == "on_screen" and line.speaker_id not in cast:
                add("speaker_missing", "入画对白的说话者未在镜头中；画外音请明确标记", sid, lid)
    if semantic:
        review = plan.semantic_review
        if not review or review.requirements_hash != requirements(plan):
            add("semantic_review_stale", "自然语言语义审查缺失或已失效", plan.project_id, category="review_inconclusive")
        elif review.decision != "pass":
            add("semantic_review_blocked", "语义审查存在未解决问题", plan.project_id, category="review_inconclusive", evidence=review.model_dump())
    return result


def require_valid(plan):
    problems = issues_for(plan)
    if problems:
        p = problems[0]
        fail(p["code"], p["message"], category=p["category"], objects=p["objects"], evidence={"problems": problems})
