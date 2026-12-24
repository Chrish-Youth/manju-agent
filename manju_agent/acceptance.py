"""Unified output-bound checks/adoption and immutable downstream gates."""
import time
from .util import digest, AgentError
from .diagnostics import fail

ACCEPTED = {"passed", "accepted_manual", "accepted_agent", "technical_passed", "accepted_defective"}


def output_sha(store, jid):
    job = store.verified_job(jid)
    if not job:
        fail("output_changed", "任务输出缺失或被修改", objects=[jid], actions=["restore_or_regenerate"])
    # verified_job compared every saved digest to the actual file bytes.
    return job["result"]["files"][0]["sha256"]


def binding(store, jid, requirements, policy, *, scope):
    job = store.get(jid)
    return {"version": "acceptance-v1", "job_id": jid, "output_sha256": output_sha(store, jid),
            "requirements_hash": digest(requirements), "policy_hash": digest(policy), "scope": scope,
            "input_hash": job["input_hash"], "workflow_hash": job["payload"].get("workflow_hash")}


def record(store, jid, requirements, policy, *, scope, status, actor, evidence=None):
    value = binding(store, jid, requirements, policy, scope=scope)
    if scope in {"identity_visual","outfit_visual"}:
        correction=(evidence or {}).get("verdict",{}).get("portrait_correction")
        if correction:
            value["portrait_correction"]=correction
    token = digest(value)
    report = {"token": token, "binding": value, "status": status, "actor": actor,
              "evidence": evidence or {}, "at": time.time()}
    from .judgment import validate_adoption
    if status in ACCEPTED:
        if store.get(jid)["kind"]=="review_preview":
            fail("review_preview_not_adoptable","审片预览不能作为正式采用；请处理待审镜头后重新合成",category="review_inconclusive")
        validate_adoption(report)
        if status=="accepted_manual":
            from .judgment import require_no_stored_conflict
            require_no_stored_conflict(store,jid)
    store.put_assessment(report)
    return report


def current(store, report):
    if not report or report.get("status") not in ACCEPTED:
        return False
    b = report["binding"]
    try:
        if store.get(b["job_id"])["kind"]=="review_preview":return False
        # validate_adoption also verifies every bound human-review file.
        from .judgment import validate_adoption
        validate_adoption(report)
        if "portrait_correction" in b:
            from .portrait_review import valid_correction
            if not valid_correction(store,report):
                return False
        # Old quality assessments did not embed their verdict. Reparse their
        # linked local report before a downstream gate can borrow that pass.
        run_id=report.get("evidence",{}).get("run_id")
        if run_id and report["status"]=="passed":
            from .judgment import cached_visual_valid
            if b["scope"]=="keyframe_visual":
                from .quality import Verdict
                linked=store.quality_run(run_id)
                if linked and not cached_visual_valid(linked,Verdict):return False
            elif b["scope"]=="video_visual":
                from .video_quality import VideoVerdict
                with store.lock:
                    row=store.db.execute("SELECT report FROM video_quality_runs WHERE run_id=?",(run_id,)).fetchone()
                if row:
                    import json
                    if not cached_visual_valid(json.loads(row[0]),VideoVerdict):return False
        return (output_sha(store, b["job_id"]) == b["output_sha256"]
                and store.get(b["job_id"])["input_hash"] == b["input_hash"]
                and digest(b) == report["token"])
    except AgentError:
        return False


def require_manual(store, jid, requirements, policy, *, scope):
    b = binding(store, jid, requirements, policy, scope=scope)
    token = digest(b)
    report = store.assessment(token)
    if not current(store, report) or report["status"] != "accepted_manual":
        store.put_assessment({"token": token, "binding": b, "requirements":requirements,"policy":policy, "status": "needs_review", "actor": "system", "at": time.time()})
        fail("artifact_adoption_required", "该阶段输出需要检查并明确采用，生成成功不能代替验收", category="review_inconclusive",
             objects=[jid], actions=["inspect_artifact", "accept_artifact"],
             evidence={"token": token, "scope": scope, "output_sha256": b["output_sha256"]})
    return report


def adopt_token(store, token, *, actor="user"):
    report = store.assessment(token)
    if not report:
        fail("adoption_missing", "找不到本次采用要求")
    b = report["binding"]
    if store.get(b["job_id"])["kind"]=="review_preview":
        fail("review_preview_not_adoptable","审片预览不能直接采用为正式成片",category="review_inconclusive")
    from .judgment import validate_adoption
    validate_adoption(report)
    verdict=report.get("evidence",{}).get("verdict",{})
    if verdict.get("decision") not in {None,"pass"} and verdict.get("issues"):
        fail("critical_adoption_forbidden","必需人物、身份或关键事实仍未通过，需修复或记录独立争议处置证据",category="review_inconclusive")
    if report.get("evidence",{}).get("review_conflict"):
        fail("review_conflict", "身份判定争议尚未解除，不能采用此候选", category="review_inconclusive")
    if digest(b) != token or output_sha(store, b["job_id"]) != b["output_sha256"] or store.get(b["job_id"])["input_hash"] != b["input_hash"]:
        fail("adoption_stale", "文件或要求已改变，旧采用不能继续使用")
    report.update(status="accepted_manual", actor=actor, at=time.time())
    store.put_assessment(report)
    return report


def attach(store, downstream, upstream, report=None):
    store.gate(downstream, upstream, output_sha(store, upstream), report["token"] if report else None)


def adopt_checked(store, checked, *, evidence):
    """Agent adoption is a separate, traceable operation requiring a live pass."""
    from .judgment import validate_adoption
    validate_adoption(checked,automatic=True)
    if not current(store,checked) or checked["status"] not in {"passed","accepted_agent"} or not evidence:
        fail("automatic_adoption_without_pass","自动采用需要当前输出的有效视觉通过证据",category="review_inconclusive")
    report={**checked,"status":"accepted_agent","actor":"agent","at":time.time(),
            "evidence":{**checked.get("evidence",{}),"director":evidence}}
    store.put_assessment(report)
    return report
