"""Facts for a single casting review. No model call or text-based verdict inference."""
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .util import digest
from .visual_audit import SubjectEvidence, VisualIssue, VisualVerdict


VERSION = "portrait-facts-v1"
Match = Literal["match", "mismatch", "uncertain"]
Variation = Literal["background_scenery", "soft_lighting", "natural_folds", "natural_expression",
                    "unspecified_neckline", "unspecified_sleeves", "unspecified_fit", "unspecified_texture"]


class PortraitFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    single_view: Match
    gender_age: Match
    hair: Match
    appearance: Match
    anatomy: Match
    clothing_type: Match
    clothing_color: Match
    clothing_state: Match
    specified_details: Literal["match", "mismatch", "uncertain", "not_specified"]
    background: Match
    affected_parts: list[str]
    variations: list[Variation]
    reason: Literal["compliant", "variation_only", "defect", "uncertain"]


INSTRUCTIONS = (
    "只核对单人定妆，不审剧情、场景还原和道具。填写portrait的每一项。single_view核对单幅单视角，"
    "gender_age、hair、appearance核对设定的性别年龄、发型及其余外貌，anatomy核对人体有无严重畸变。"
    "clothing_type、clothing_color、clothing_state分别核对服装类别、颜色和状态，specified_details只核对明确要求的款式，"
    "无款式要求填not_specified。无指定服装时只要求穿着完整。符合适用要求填match，确实冲突填mismatch，看不清填uncertain。"
    "background只判断是否妨碍辨认，无妨碍填match且affected_parts=[]，有妨碍填mismatch并列出具体部位。"
    "subjects只填当前角色一次，visibility填face_visible/partial/back_view/occluded/missing，"
    "identity、state填match/mismatch/uncertain/not_applicable，evidence写清可见的外貌、衣着及与要求的对照。"
    "variations只列图中实际观察到且不违反明确要求的差异，不要照抄枚举清单。没有差异时填[]，reason=compliant，"
    "仅有允许差异reason=variation_only，两者都应decision=pass且issues=[]。"
    "实际缺陷reason=defect，issues写明违反的具体要求、可见事实及影响，decision=rework。"
    "关键项目无法判断时reason和decision均为uncertain。"
)

# Only these explicit failures can supply a repair directive. Never derive a
# defect (or erase one) by searching the model's prose for a keyword.
FAILURES = {
    "single_view": ("extra_subject", "须为单幅单人单视角"),
    "gender_age": ("identity_mismatch", "性别或年龄段不符"),
    "hair": ("identity_mismatch", "发型不符"),
    "appearance": ("identity_mismatch", "外貌不符"),
    "anatomy": ("distortion", "人体结构严重异常"),
    "clothing_type": ("wrong_state", "服装类别不符"),
    "clothing_color": ("wrong_state", "服装颜色不符"),
    "clothing_state": ("wrong_state", "服装状态不符"),
    "specified_details": ("wrong_state", "明确要求的服装款式不符"),
    "background": ("wrong_scene_prop", "背景妨碍人物辨认"),
}


def _positive(raw, subject, primary):
    # Inspect the original data. VisualDetail deliberately tolerates missing,
    # malformed or omitted annotations in the general-purpose review path.
    people = raw.get("subjects")
    if not isinstance(people, list) or len(people) != 1 or not isinstance(people[0], dict):
        return False
    person = people[0]
    if (person.get("character_id") != subject["character_id"] or person.get("visibility") != "face_visible"
            or not isinstance(person.get("evidence"), str) or not person["evidence"].strip()
            or "state_passed" not in raw
            or type(raw.get("person_count")) is not int or raw["person_count"] != 1
            or raw.get("face_visible") is not True or raw.get("style_passed") is not True):
        return False
    if raw["decision"] == "rework" and (person.keys() - SubjectEvidence.model_fields.keys()
            or not isinstance(raw.get("summary"), str) or not raw["summary"].strip()):
        return False
    if primary:
        if (subject["identity_required"] or subject.get("identity_sha256") or "identity_passed" not in raw
                or raw["identity_passed"] is not None or person.get("identity") != "not_applicable"):
            return False
    elif (not subject["identity_required"] or not subject.get("identity_sha256")
          or raw.get("identity_passed") is not True or person.get("identity") != "match"):
        return False
    if subject["state_required"]:
        if raw.get("state_passed") is not True or person.get("state") != "match":
            return False
    elif (raw.get("state_passed") is not None and raw["state_passed"] is not True
          or person.get("state") not in ("not_applicable", "match")):
        return False
    checks = raw.get("checks", [])
    return (isinstance(checks, list) and all(isinstance(c, dict) and c.get("status") == "pass" for c in checks)
            and not raw.get("text_evidence") and not (raw.keys() - VisualVerdict.model_fields.keys() - {"portrait"}))


def _details_consistent(facts, context):
    # A model cannot call a named detail unspecified. These plan terms can
    # veto a correction, never authorize one by matching the reviewer's prose.
    if any(v.startswith("unspecified_") for v in facts.variations) and facts.specified_details != "not_specified":
        return False
    return facts.specified_details != "not_specified" or not re.search(
        r"领|袖|落肩|修身|宽松|紧身|收腰|贴身|宽大|罗纹|纹理|印花|图案|条纹|格纹|"
        r"neck|collar|sleeve|oversiz|slim|fitted|loose|ribbed|pattern|striped", context.get("outfit", ""), re.I)


def _only_variations(raw, facts, context):
    if facts.reason != "variation_only" or not facts.variations:
        return False
    # A generic wrong_state or distortion is never a variation, even if marked
    # minor. The sole legacy note allowed here is an explicitly minor backdrop.
    issues = raw.get("issues")
    return isinstance(issues, list) and all(
        isinstance(i, dict) and i.get("code") == "wrong_scene_prop" and i.get("noncritical") is True
        and "background_scenery" in facts.variations and i.get("prop_id") is None
        and i.get("character_id") in (None, context["visual_contract"]["subjects"][0]["character_id"])
        and isinstance(i.get("evidence"), str) and i["evidence"].strip()
        and not (i.keys() - VisualIssue.model_fields.keys())
        for i in issues)


def apply_portrait_facts(verdict, raw, context, source_sha):
    """Resolve only a fully evidenced variation-only rework, after normal validation."""
    from .director_review import PRIMARY_AUDITION
    stage = context["stage"]
    subjects = context["visual_contract"]["subjects"]
    primary = stage == "identity" and context.get("casting_audition") == PRIMARY_AUDITION
    if stage not in {"identity", "outfit"}:
        raise ValueError("定妆判定不能用于其他阶段")
    try:
        facts = PortraitFacts.model_validate(raw.get("portrait"))
    except ValidationError:
        facts = None
    failed = [field for field in FAILURES if facts and getattr(facts, field) == "mismatch"]
    variations = bool(facts and len(subjects) == 1 and _only_variations(raw, facts, context))
    # A compliant pass can describe harmless observations. This branch can
    # only preserve an existing pass, never promote a rejection or uncertainty.
    compliant_pass = (facts and facts.reason == "compliant" and raw.get("issues") == []
                      and raw["decision"] == verdict.decision == "pass")
    if failed:
        for field in failed:
            code, reason = FAILURES[field]
            if not any(i.code == code for i in verdict.issues):
                verdict.issues.append(VisualIssue(code=code, evidence=reason, expected="符合定妆要求"))
        if any(FAILURES[field][0] == "wrong_state" for field in failed):
            verdict.state_passed = False
        verdict.decision = "rework"
        reason = "、".join(FAILURES[field][1] for field in failed)
        verdict.summary = reason
    elif (not facts or facts.affected_parts or any(getattr(facts, f) == "uncertain" for f in FAILURES)
          or len(subjects) != 1 or not (primary or stage == "outfit")
          or not _positive(raw, subjects[0], primary) or not _details_consistent(facts, context)
          or not (variations or compliant_pass)):
        reason = "定妆证据缺失、相互矛盾或仍有未解决的问题"
        if verdict.decision == "pass":
            verdict.decision = "uncertain"
            verdict.summary = reason
    elif (raw["decision"] == verdict.decision == "rework" and variations
          and not any(x is False for x in (verdict.identity_passed, verdict.state_passed, verdict.style_passed))
          and len(verdict.issues) == len(raw["issues"])):
        verdict.decision = "pass"
        verdict.issues.clear()
        reason = "必要项目逐项符合，仅有允许的视觉差异（" + "、".join(facts.variations) + "）"
        verdict.summary = reason
    else:
        reason = "保留审核结论"
    audit = {"policy": VERSION, "stage": stage, "source_sha256": source_sha,
             "original": raw, "final_decision": verdict.decision, "reason": reason,
             "corrected": raw["decision"] == "rework" and verdict.decision == "pass"}
    return audit


def valid_audit(binding, evidence):
    audit = evidence.get("portrait_review")
    verdict = evidence.get("verdict", {})
    if (not isinstance(audit, dict) or audit.get("policy") != VERSION
            or audit.get("stage") not in ("identity", "outfit")
            or binding.get("scope") != audit["stage"] + "_visual"
            or audit.get("source_sha256") != binding.get("output_sha256")
            or audit.get("final_decision") != verdict.get("decision")
            or not isinstance(audit.get("original"), dict)):
        return False
    original = audit["original"].get("decision")
    if not audit.get("corrected"):
        return ("portrait_correction" not in verdict and "portrait_correction" not in binding
                and (verdict.get("decision") != "pass" or original == "pass"))
    return (audit["corrected"] is True and original == "rework" and verdict.get("decision") == "pass"
            and not verdict.get("issues")
            and binding.get("portrait_correction") == verdict.get("portrait_correction") == digest(audit))


def valid_correction(store, report):
    """A corrected pass must still belong to this exact, intact review job."""
    evidence = report["evidence"]
    binding = report["binding"]
    try:
        review = store.verified_job(evidence["review_job"], invalidate=False)
        if not review or review["kind"] != "director_review":
            return False
        payload = review["payload"]
        result = review["result"]
        return (digest(payload) == review["input_hash"]
                and payload["source_job"] == binding["job_id"]
                and payload["source_sha256"] == binding["output_sha256"]
                and digest(payload["context"]) == binding["requirements_hash"]
                and digest(payload["policy"]) == binding["policy_hash"]
                and result["verdict"] == evidence["verdict"]
                and result["portrait_review"] == evidence["portrait_review"])
    except (KeyError, TypeError, OSError):
        return False
