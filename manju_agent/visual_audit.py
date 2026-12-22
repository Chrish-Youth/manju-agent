"""Keep visual decisions independent of optional annotations."""
from typing import Literal
from pydantic import BaseModel, Field, OnErrorOmit, ValidationError, field_validator
from .text_contracts import TextEvidence

VERSION="visual-evidence-v3"
MAX_SUBJECT_FRAMES = 64


class VisualDetail(BaseModel):
    @field_validator("*", mode="wrap")
    @classmethod
    def optional_detail(cls, value, handler, info):
        try:
            return handler(value)
        except ValidationError:
            field = cls.model_fields[info.field_name]
            if field.is_required():
                raise
            return field.get_default(call_default_factory=True)


class SubjectEvidence(VisualDetail):
    character_id: str
    identity: str = "not_applicable"
    state: str = "not_applicable"
    visibility: str = ""
    evidence: str = ""
    frame_indices: list[int] = Field(default_factory=list)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)


class CheckEvidence(VisualDetail):
    category: str
    status: str
    evidence: str = ""
    frame_indices: list[int] = Field(default_factory=list)


class VisualIssue(VisualDetail):
    code: Literal["missing_subject","identity_mismatch","wrong_state","wrong_scene_prop","motion_drift","distortion","unclear","prompt_conflict","other"] = "other"
    evidence: str = ""
    expected: str = ""
    character_id: str | None = None
    prop_id: str | None = None
    at_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    end_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    noncritical: bool = False


class VisualVerdict(VisualDetail):
    decision: Literal["pass","rework","uncertain"]
    summary: str = ""
    identity_passed: bool | None = None
    state_passed: bool | None = None
    style_passed: bool | None = None
    person_count: int | None = Field(default=None, ge=0)
    face_visible: bool | None = None
    issues: list[OnErrorOmit[VisualIssue]] = Field(default_factory=list)
    subjects: list[OnErrorOmit[SubjectEvidence]] = Field(default_factory=list)
    checks: list[OnErrorOmit[CheckEvidence]] = Field(default_factory=list)
    text_evidence: list[OnErrorOmit[TextEvidence]] = Field(default_factory=list)



def contract(plan,shot,stage,refs,*,motion_mode="per_shot_generation"):
    from .review_contracts import SEMANTICS
    characters={c.character_id:c for c in plan.characters}
    subjects=[]
    framing=str(shot.framing or "").lower()
    for binding in shot.characters:
        character=characters[binding.character_id]
        pose=(binding.pose or "").lower()
        if len(shot.characters)==1:
            pose+=" "+framing
        partial=stage not in {"identity","outfit"} and (
            any(key in pose for key in ("背影","背对镜头","后脑","只露肩","手部特写","hand close-up","back view"))
            or ("前景" in pose and any(key in pose for key in ("肩","背","虚化")))
            or ("foreground" in pose and "shoulder" in pose)
            or any(prefix+character.name+suffix in framing for prefix in ("从","越过")
                   for suffix in ("肩","的肩","背后","身后")))
        face=refs.get(binding.character_id)
        outfit=refs.get("outfit:"+binding.character_id+"/"+binding.outfit_id) if binding.outfit_id else None
        subjects.append({"character_id":binding.character_id,"visual_identity_id":character.visual_identity_id,
                         "outfit_id":binding.outfit_id,"identity_sha256":face.get("sha256") if face else None,
                         "state_sha256":outfit.get("sha256") if outfit else None,
                         "identity_required":bool(face) and stage!="identity" and not partial,
                         "state_required":bool(outfit or binding.outfit_id) or stage=="outfit",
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


def validate(verdict,contract,frame_count,*,duration=None):
    expected = {s["character_id"]: s for s in contract["subjects"]}
    for item in [*verdict.subjects, *verdict.checks]:
        item.frame_indices = [i for i in item.frame_indices if 0 <= i < frame_count]
    for issue in verdict.issues:
        if issue.character_id not in expected:
            issue.character_id = None
        if duration is not None and issue.at_seconds is not None and issue.at_seconds > duration:
            issue.at_seconds = None
        if issue.end_seconds is not None and (issue.at_seconds is None or issue.end_seconds < issue.at_seconds
                                              or (duration is not None and issue.end_seconds > duration)):
            issue.end_seconds = None

    # Only substantive contradictions can change a pass. Never discard a rework.
    people = [s for s in verdict.subjects if s.character_id in expected]
    if any(s.identity == "mismatch" or s.visibility == "missing" for s in people):
        verdict.identity_passed = False
    if any(s.state == "mismatch" for s in people):
        verdict.state_passed = False
    if verdict.person_count is not None and verdict.person_count != len(expected):
        verdict.identity_passed = False
    if verdict.decision == "pass":
        portrait = "portrait_layout" in contract
        hard_issue = any(i.code in {"identity_mismatch","missing_subject","wrong_state","wrong_scene_prop","prompt_conflict"}
                         or (i.code in {"distortion","motion_drift"} and not i.noncritical) for i in verdict.issues)
        if (False in (verdict.identity_passed, verdict.state_passed, verdict.style_passed)
                or hard_issue or any(c.status in {"fail","rework"} for c in verdict.checks)
                or (portrait and (verdict.face_visible is False or any(
                    s.visibility in {"back_view","occluded","missing"} for s in people)))):
            verdict.decision = "rework"
        elif portrait and (verdict.person_count != 1 or verdict.face_visible is not True
                           or verdict.style_passed is not True
                           or any(s["state_required"] for s in contract["subjects"]) and verdict.state_passed is not True
                           or any(s["identity_required"] for s in contract["subjects"]) and verdict.identity_passed is not True
                           or any((expected[s.character_id]["identity_required"] and s.identity == "uncertain")
                                  or (expected[s.character_id]["state_required"] and s.state == "uncertain")
                                  for s in people)):
            verdict.decision = "uncertain"
        elif not verdict.summary.strip() and not (people or verdict.checks or verdict.style_passed is True):
            verdict.decision = "uncertain"
    return {"version":VERSION,"subjects":[s.model_dump() for s in people],
            "checks":[c.model_dump() for c in verdict.checks],"text":[t.model_dump() for t in verdict.text_evidence],
            "scope":"sampled_evidence_only","all_frames_checked":False,"audio_content":"not_checked","lip_sync":"not_checked",
            "motion_scope":contract.get("motion_scope"),
            "identity_blindspots":[s.character_id for s in people if s.identity=="not_applicable"]}
