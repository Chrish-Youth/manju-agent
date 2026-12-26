"""Hard adoption boundaries, independent of generation success or budget."""
import json
import math
from .diagnostics import fail

HARD_CODES = {"identity_mismatch", "missing_subject", "extra_subject", "wrong_state", "wrong_scene_prop",
              "prompt_conflict", "review_conflict", "unclear", "other"}
NONCRITICAL = {"distortion", "motion_drift"}


def fallback_severity(verdict):
    """An available file may be used for playback without a positive visual verdict."""
    issues = verdict.get("issues", [])
    if (verdict.get("unexpected_overlay") or any(i["code"] in HARD_CODES - {"unclear","other"} for i in issues)
            or False in (verdict.get("identity_passed"),verdict.get("state_passed"),verdict.get("style_passed"))
            or any(c.get("status") in {"fail","rework"} for c in verdict.get("checks",[]))):
        return "critical"
    if verdict.get("decision") != "rework" or not issues or any(i["code"] in {"unclear","other"} for i in issues):
        return "unverified"
    return "minor" if defect_eligible(verdict, True) else "critical"


def defect_eligible(verdict, permission):
    issues = verdict.get("issues", [])
    # motion_drift can mean identity drift: explicit per-person match is needed.
    return bool(permission and verdict.get("decision") == "rework" and issues
                and {i["code"] for i in issues} <= NONCRITICAL
                and all(i.get("noncritical") is True for i in issues)
                and verdict.get("identity_passed") is not False
                and verdict.get("state_passed") is not False
                and all(s.get("identity") in {"match", "not_applicable"} and s.get("state") in {"match", "not_applicable"} and s.get("visibility") not in {"missing", "occluded"} for s in verdict.get("subjects", []))
                and all(c.get("status") in {"pass", "not_applicable"} for c in verdict.get("checks", [])))


def validate_defect_basis(verdict, basis):
    subjects={s["character_id"]:s for s in verdict.get("subjects",[])}
    expected={s["character_id"]:s for s in basis.get("subjects",[])}
    if set(subjects)!=set(expected) or verdict.get("person_count")!=len(expected):return False
    if any(s["identity_required"] for s in expected.values()) and verdict.get("identity_passed") is not True:return False
    if any(s["state_required"] for s in expected.values()) and verdict.get("state_passed") is not True:return False
    for cid,required in expected.items():
        actual=subjects[cid]
        if required["identity_required"] and (actual["identity"]!="match" or actual["visibility"] not in {"face_visible","partial"} or not actual.get("bbox")):return False
        if required["state_required"] and actual["state"]!="match":return False
    checks={c["category"]:c for c in verdict.get("checks",[])}
    for category in basis.get("required_checks",[]):
        if category not in checks or (basis.get("applicable_checks",{}).get(category) and checks[category]["status"]!="pass"):return False
    return True


def validate_adoption(report, *, automatic=False):
    evidence = report.get("evidence", {})
    verdict = evidence.get("verdict", {})
    binding=report.get("binding",{})
    if "portrait_correction" in binding or "portrait_correction" in verdict or "portrait_review" in evidence:
        from .portrait_review import valid_audit
        if not valid_audit(binding,evidence):
            fail("invalid_portrait_evidence","定妆原判、纠正依据或素材绑定不一致",category="review_inconclusive")
    if evidence.get('human_review'):
        from .human_review import valid_report
        if automatic or not valid_report(report):
            fail('invalid_human_adoption','人工审核必须绑定当前文件，并单独保留为人工决定，不能冒充自动通过',category='review_inconclusive')
    if report.get("status") in {"passed","accepted_agent"} and verdict.get("decision") not in {None,"pass"}:
        fail("unresolved_review_adoption","未通过的检查不能记录为通过或自动采用",category="review_inconclusive")
    if evidence.get("review_only") or report.get("review_only"):
        fail("preview_adoption_forbidden", "仅审片预览不能进入正式采用", category="review_inconclusive")
    if evidence.get("automatic_fallback"):
        # Director v3 fallback authorizes playback only. Never turn this into a pass,
        # or relabel a hard finding as minor. Old records lack both disclosure fields.
        severity = fallback_severity(verdict)
        if (automatic or report.get("status")!="accepted_defective" or report.get("actor")!="agent"
                or report.get("binding",{}).get("scope") not in {"image_fallback","tail_fallback","video_fallback"}
                or evidence["automatic_fallback"] is not True or not evidence.get("reason")
                or evidence.get("requires_review",True) is not True
                or evidence.get("fallback_severity",severity) != severity):
            fail("invalid_automatic_fallback","自动回退仅可保留带待复看标记的素材，不能标为通过或降低缺陷等级",category="review_inconclusive")
        return
    if report.get("status") == "accepted_defective" and not defect_eligible(verdict, evidence.get("noncritical_permission")):
        fail("critical_defect_delivery_forbidden", "身份、人数、事实、争议或证据不足不能通过缺陷交付旁路", category="review_inconclusive")
    if report.get("status")=="accepted_defective" and not validate_defect_basis(verdict,evidence.get("defect_basis",{})):
        fail("critical_defect_delivery_forbidden","缺陷交付缺少必要逐人、人数或关键事实通过证据",category="review_inconclusive")
    if automatic and (verdict.get("decision") not in {None, "pass"} or evidence.get("review_conflict")):
        fail("unresolved_review_adoption", "自动采用不能覆盖未解决的审片问题", category="review_inconclusive")


def cached_visual_valid(report,model):
    if report.get("status")=="accepted_manual":return True
    if report.get("status")!="passed":return False
    candidate=next((c for c in report.get("candidates",[]) if c.get("job_id")==report.get("selected_job")),None)
    if not candidate or not candidate.get("verdict"):return False
    try:return model.model_validate(candidate["verdict"]).decision=="pass"
    except ValueError:return False


def require_no_stored_conflict(store, jid):
    """Every adoption entry shares this gate, including legacy manual buttons.

No configured checker still permits explicit manual review. A recorded required
identity failure/conflict must be resolved by a new bound check, not a new token.
"""
    from .acceptance import output_sha
    sha=output_sha(store,jid)
    with store.lock:
        reports=[json.loads(r[0]) for r in store.db.execute("SELECT report FROM assessments WHERE json_extract(report,'$.binding.job_id')=?",(jid,))]
    latest={}
    for report in reports:
        if report["binding"]["output_sha256"]!=sha:continue
        scope=report["binding"]["scope"]
        if scope not in latest or latest[scope].get("at",0)<report.get("at",0):latest[scope]=report
    for report in latest.values():
        verdict=report.get("evidence",{}).get("verdict",{})
        if report.get("status")=="review_conflict" or report.get("evidence",{}).get("review_conflict") or (verdict.get("decision") not in {None,"pass"} and any(i.get("code") in HARD_CODES for i in verdict.get("issues",[]))):
            fail("required_review_unresolved","当前素材的必需检查或身份争议未解除，不能换入口采用",category="review_inconclusive",evidence={"blocked_assessment":report["token"]})


def conflict_audit(store, image_check, clip_check, payload):
    """Audit binding sameness without claiming equal pixels or a quality truth."""
    from .acceptance import current
    def details(check):
        evidence = check.get("evidence", {})
        job=store.get(evidence["review_job"]) if evidence.get("review_job") else {}
        context=job.get("payload",{}).get("context",{})
        return {"assessment": check["token"], "output_sha256": check["binding"]["output_sha256"],
                "requirements_hash": check["binding"]["requirements_hash"], "policy_hash": check["binding"]["policy_hash"],
                "locked_reference_mapping":context.get("references"),"subject_contract":context.get("visual_contract",{}).get("subjects"),
                "frames": [{k:f.get(k) for k in ("index", "sha256", "at", "relative_at", "role", "source_index", "transform")} for f in evidence.get("frames", [])]}
    return {"version":"evidence-comparison-v1", "image":details(image_check), "clip":details(clip_check),
            "current_bindings":current(store,image_check), "same_generation_source":payload.get("source_sha256")==image_check["binding"]["output_sha256"],
            "same_review_evidence":False, "provider_input_equivalence":"not_proven", "attribution":"undetermined",
            "next_step":"bounded_region_review_against_original_identity"}


def export_window(segment):
    """Stable location in a rendered file, independent of labels and protocols."""
    if not isinstance(segment,dict):return None
    start,duration=segment.get("start"),segment.get("duration")
    if not all(type(v) in (int,float) and math.isfinite(v) for v in (start,duration)):return None
    if start<0 or duration<=0:return None
    return float(start),float(start+duration)


def additional_review_count(store, project, jid, sha, stage, *, segment=None):
    # Count actual supplementary tasks/receipts, irrespective of protocol name.
    # Frozen requirements may change what can be reused, never reset history.
    with store.lock:
        rows=store.db.execute("SELECT job_id,payload,attempts,state FROM jobs WHERE project_id=? AND kind='director_review'",(project,)).fetchall()
    window=export_window(segment) if stage=="export" else None
    count=0
    for row in rows:
        payload=json.loads(row["payload"])
        if payload.get("source_sha256")==sha and payload.get("context",{}).get("stage")==stage and payload.get("context",{}).get("supplement",0)>0:
            # An export is one file reviewed in multiple non-overlapping windows.
            # A legacy request without a proven window still counts conservatively.
            if window:
                prior=export_window(payload["context"].get("segment"))
                if prior and (prior[1]<=window[0] or window[1]<=prior[0]):continue
            from .review_contracts import known_reparse
            count+=sum(not known_reparse(store,project,row['job_id'],attempt,payload) for attempt in range(1,row['attempts']+1))
    return count
