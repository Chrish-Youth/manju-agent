"""Per-character evidence and coverage validation shared by visual reviewers."""
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field,model_validator,model_serializer
from .diagnostics import fail

VERSION="visual-evidence-v3"
MAX_SUBJECT_FRAMES = 64


class FaceFeature(BaseModel):
    model_config=ConfigDict(extra="forbid")
    feature: Literal["eyes","brows","nose","mouth","jaw"]
    reference: str = Field(min_length=1,max_length=250)
    result: str = Field(min_length=1,max_length=250)


class FaceComparison(BaseModel):
    model_config=ConfigDict(extra="forbid")
    observability: Literal["clear","limited","unobservable"]
    frame_index: int = Field(ge=0)
    face_bbox: list[float] | None = Field(default=None,min_length=4,max_length=4)
    features: list[FaceFeature] = Field(default_factory=list,max_length=5)
    limitations: str = Field(default="",max_length=500)

    @model_validator(mode="after")
    def region(self):
        b=self.face_bbox
        if b and (not all(0<=v<=1 for v in b) or b[2]<=b[0] or b[3]<=b[1]):raise ValueError("面部区域无效")
        return self


class SubjectEvidence(BaseModel):
    model_config=ConfigDict(extra="forbid")
    character_id: str
    identity: Literal["match","mismatch","uncertain","not_applicable"]
    state: Literal["match","mismatch","uncertain","not_applicable"]
    visibility: Literal["face_visible","partial","occluded","back_view","missing"]
    position: str = Field(min_length=1,max_length=200)
    evidence: str = Field(min_length=1,max_length=1000)
    frame_indices: list[int] = Field(min_length=1,max_length=MAX_SUBJECT_FRAMES)
    bbox: list[float] | None = Field(default=None,min_length=4,max_length=4)
    identity_evidence: str | None = Field(default=None,max_length=1000)
    state_evidence: str | None = Field(default=None,max_length=1000)
    face_comparison: FaceComparison | None = None
    additional_face_comparisons: list[FaceComparison] = Field(default_factory=list, max_length=MAX_SUBJECT_FRAMES-1)

    @model_serializer(mode="wrap")
    def compatible_dump(self, handler):
        value = handler(self)
        if not self.additional_face_comparisons:
            value.pop("additional_face_comparisons", None)
        return value

    @model_validator(mode="after")
    def coherent(self):
        if self.additional_face_comparisons:
            if self.identity != "match" or not self.face_comparison:
                raise ValueError("补充同脸证据需要本人的主比较帧和明确同脸结论")
            indices = [c.frame_index for c in [self.face_comparison, *self.additional_face_comparisons]]
            if len(set(indices)) != len(indices):
                raise ValueError("同一人物的同一帧不能重复提交面部比较")
        if self.identity in {"match","mismatch"} and self.state_evidence and not self.identity_evidence:
            raise ValueError("服装证据不能单独证明身份")
        if self.identity in {"match","mismatch"} and self.visibility in {"occluded","back_view","missing"}:
            raise ValueError("遮挡、背影或缺失不能据此认定同脸")
        if self.bbox and (not all(0<=v<=1 for v in self.bbox) or self.bbox[2]<=self.bbox[0] or self.bbox[3]<=self.bbox[1]):
            raise ValueError("人物区域无效")
        if any(v<0 for v in self.frame_indices):raise ValueError("帧编号无效")
        return self


class CheckEvidence(BaseModel):
    model_config=ConfigDict(extra="forbid")
    category: Literal["person_count","action","scene","props","continuity","appearance"]
    status: Literal["pass","fail","uncertain","not_applicable"]
    evidence: str = Field(min_length=1,max_length=1000)
    frame_indices: list[int] = Field(default_factory=list,max_length=64)
    evaluation_scope: Literal["representative_pose","temporal_motion","camera_and_edit"] | None = None


def contract(plan,shot,stage,refs,*,motion_mode="per_shot_generation"):
    from .review_contracts import SEMANTICS
    characters={c.character_id:c for c in plan.characters}
    subjects=[]
    framing=str(shot.framing or "").lower()
    prompt=str(shot.positive_prompt or "").lower()
    partial=(stage not in {"identity","outfit"} and
             ("手部特写" in framing or "背影" in framing or "hand close-up" in framing
              or ("over-the-shoulder" in prompt and "hand is visible" in prompt)))
    for binding in shot.characters:
        character=characters[binding.character_id]
        face=refs.get(binding.character_id)
        outfit=refs.get("outfit:"+binding.character_id+"/"+binding.outfit_id) if binding.outfit_id else None
        subjects.append({"character_id":binding.character_id,"visual_identity_id":character.visual_identity_id,
                         "outfit_id":binding.outfit_id,"identity_sha256":face.get("sha256") if face else None,
                         "state_sha256":outfit.get("sha256") if outfit else None,
                         "identity_required":stage!="identity" and not partial,"state_required":bool(outfit) or stage=="outfit",
                         "expected_visibility":"partial" if partial else "face"})
        if partial:
            subjects[-1].update(visibility_policy="face_optional_not_forbidden",
                               identity_if_face_visible=True,
                               visibility_rule="局部可见是身份观察范围提示，不禁止露脸；实际清晰露脸时仍须对照原身份。构图是否符合要求另按原始分镜核对。")
        if shot.continuity and stage in {"video","upscale","clip","export","continuity"}:
            from .character_lock import endpoint_shot
            end=next((c for c in endpoint_shot(plan,shot,end=True).characters if c.character_id==binding.character_id),None)
            end_ref=refs.get("outfit:"+binding.character_id+"/"+end.outfit_id) if end and end.outfit_id else None
            subjects[-1].update(end_outfit_id=end.outfit_id if end else None,end_state_sha256=end_ref.get("sha256") if end_ref else None,allowed_state_change=end.outfit_id!=binding.outfit_id if end else False)
    categories=["person_count"]
    if stage not in {"identity","outfit"}:categories += ["action","scene","props"]
    if stage in {"video","upscale","clip","export","continuity"}:categories.append("continuity")
    value={"version":VERSION,"subjects":subjects,"required_checks":categories,"temporal":stage in {"video","upscale","clip","export","continuity"},
            "review_semantics":SEMANTICS,"independent_dimensions":{"style_passed":"always_required_including_no_subject_shots",
                "identity_passed":"original_face_when_applicable_and_observable","state_passed":"locked_outfit_when_applicable"},
            "applicable_checks":{"person_count":True,"scene":stage not in {"identity","outfit"},"action":bool(shot.action),"props":bool(shot.prop_ids),"continuity":bool(shot.continuity)},
            "scope":"provided_images_only_not_audio_or_lip_sync","aggregate_similarity_is_not_identity_evidence":True}
    if value["temporal"] and motion_mode=="static_comic_camera":
        value.update(inspection_policy="static-pose-camera-v1",endpoint_checks=["continuity"],
                     check_scopes={"action":"representative_pose","continuity":"camera_and_edit"},
                     motion_scope={"generated":"still_drawing_with_camera_and_edit","action":"representative_pose_and_visible_state",
                                   "continuity":"actual_crop_visibility_and_shot_order","character_ui_animation":"not_generated_not_checked",
                                   "rule":"原剧情首尾描述用于理解代表画面，不要求静态人物/UI完成连续动作；实际裁剪丢人、错状态或镜序错误仍须拒绝。"})
    return value


def validate(verdict,contract,frame_count,*,duration=None,endpoints=()):
    subjects=verdict.subjects;checks=verdict.checks
    expected={s["character_id"]:s for s in contract["subjects"]}
    by_id={s.character_id:s for s in subjects}
    if len(by_id)!=len(subjects) or set(by_id)!=set(expected):
        fail("visual_subject_coverage","审片没有逐人物覆盖全部出场对象",category="review_inconclusive",evidence={"expected":list(expected),"observed":list(by_id)})
    by_check={c.category:c for c in checks}
    if len(by_check)!=len(checks) or not set(contract["required_checks"])<=set(by_check):
        fail("visual_check_coverage","审片缺少人数、动作、场景、道具或连续性检查",category="review_inconclusive")
    for item in [*subjects,*checks]:
        if any(index<0 or index>=frame_count for index in item.frame_indices):
            fail("visual_frame_evidence","审片引用了未输入的帧",category="review_inconclusive")
    for category,scope in contract.get("check_scopes",{}).items():
        item=by_check.get(category)
        if item and not (item.status=="not_applicable" and not contract["applicable_checks"].get(category)) and item.evaluation_scope!=scope:
            fail("visual_check_scope","审片使用了不适用于当前制作模式的检查范围，需要按当前契约复核",category="review_inconclusive",
                 objects=[category],evidence={"expected":scope,"observed":item.evaluation_scope})
    for issue in verdict.issues:
        if issue.character_id and issue.character_id not in expected:fail("visual_unknown_subject","问题引用了未出场人物",category="review_inconclusive")
        if duration is not None and issue.at_seconds is not None and (issue.at_seconds>duration or (issue.end_seconds is not None and (issue.end_seconds<issue.at_seconds or issue.end_seconds>duration))):
            fail("visual_issue_interval","问题区间超过实际镜头",category="review_inconclusive")
    from .review_contracts import validate_identity
    validate_identity(verdict,contract,frame_count)
    if verdict.decision=="pass" and any(s.identity in {"mismatch","uncertain"} or s.state in {"mismatch","uncertain"} for s in subjects):
        fail("visual_contradictory_pass","整体通过与逐人物不一致/无法判断矛盾",category="review_inconclusive")
    if verdict.decision=="pass":
        if verdict.person_count is None or verdict.person_count!=len(expected):fail("visual_missing_subject","实际入画人数不符合规定对象，不能忽略漏人或多余人物",category="review_inconclusive")
        positions=set()
        boxes=set()
        for cid,item in by_id.items():
            basis=expected[cid]
            if basis.get("expected_visibility")=="partial" and item.visibility in {"partial","back_view"} and item.identity!="not_applicable":
                fail("visual_partial_identity_claim","手部或背影的同脸不可观察，不能声称已通过身份检查",category="review_inconclusive",objects=[cid])
            if basis["identity_required"] and (not basis["identity_sha256"] or item.identity!="match"):
                fail("visual_identity_evidence","没有对照锁定主身份的逐人物同脸证据",category="review_inconclusive",objects=[cid])
            if basis.get("identity_if_face_visible") and item.visibility=="face_visible" and (not basis["identity_sha256"] or item.identity!="match" or verdict.identity_passed is not True):
                fail("visual_identity_evidence","实际露脸时必须对照原锁定身份，不能以局部可见提示跳过",category="review_inconclusive",objects=[cid])
            if basis["state_required"] and item.state!="match":fail("visual_state_evidence","缺少逐人物服装和干湿状态证据",category="review_inconclusive",objects=[cid])
            hidden=item.visibility in {"missing","occluded","back_view"}
            if basis.get("expected_visibility")=="partial" and item.visibility in {"partial","back_view"}:hidden=False
            if hidden or not item.bbox:
                fail("visual_visibility_uncertain","人物缺失、脸不可判断或未提供区域，不能直接通过",category="review_inconclusive",objects=[cid])
            position=item.position.strip().lower();box=tuple(item.bbox)
            if position in positions or box in boxes:fail("visual_subject_duplicate","同一个人物区域被重复用于多个剧情人物",category="review_inconclusive")
            positions.add(position);boxes.add(box)
        for category in contract["required_checks"]:
            check=by_check[category]
            if check.status not in {"pass","not_applicable"} or (check.status=="pass" and not check.frame_indices):
                fail("visual_incomplete_check","通过结论缺少具体检查和帧证据",category="review_inconclusive",objects=[category])
            if contract["applicable_checks"].get(category) and check.status!="pass":fail("visual_incomplete_check","已有的必要要求不能跳过检查",category="review_inconclusive",objects=[category])
            if contract["temporal"] and category in contract.get("endpoint_checks",["action","continuity"]) and contract["applicable_checks"].get(category) and not set(endpoints)<=set(check.frame_indices):
                fail("visual_endpoint_evidence","关键动作或连续性检查未覆盖实际开始与结束",category="review_inconclusive",objects=[category])
    return {"version":VERSION,"subjects":[{**s.model_dump(),"unobserved_frame_indices":[n for n in range(frame_count) if n not in s.frame_indices]} for s in subjects],"checks":[c.model_dump() for c in checks],
            "scope":"sampled_evidence_only","all_frames_checked":False,"audio_content":"not_checked","lip_sync":"not_checked",
            "motion_scope":contract.get("motion_scope"),
            "identity_blindspots":[s.character_id for s in subjects if s.identity=="not_applicable"]}
