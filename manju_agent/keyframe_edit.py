"""Editorial adoption is required even when automatic vision review passes."""
from pathlib import Path
import json
import time

from .quality import context_for, owned_asset, technical_review
from .references import review_references
from .util import AgentError, digest


def report_identity(root,store,settings,plan,shot,source_job):
    source = store.get(source_job)
    refs = review_references(root, store, plan, shot)
    context = context_for(plan, shot, refs)
    from .acceptance import output_sha
    review_id = digest(["editorial-v1", source_job, source["payload"], source["result"]["files"][0]["sha256"], context,
                        settings.quality.model_dump(), settings.aliyun.base_url])[:32]
    if output_sha(store,source_job)!=source["result"]["files"][0]["sha256"]:
        raise AgentError("关键帧源内容已改变",code="adoption_stale")
    return review_id,context


def report_for(root, store, settings, plan, shot, source_job, selected_job=None, quality=None, *, persist=True):
    source=store.get(source_job)
    review_id,context=report_identity(root,store,settings,plan,shot,source_job)
    existing = store.keyframe_edit(review_id)
    candidate_checks = {quality["selected_job"]: quality["status"]} if quality and quality["status"] in {"passed", "accepted_manual"} else {}
    if existing and existing["status"] == "accepted_manual" and store.reusable(existing["selected_job"]):
        selected = store.get(existing["selected_job"])["result"]
        if existing.get("selected_sha256") == selected["files"][0]["sha256"] and not technical_review(owned_asset(root, plan.project_id, selected["files"][0]), plan.aspect_ratio):
            return {**existing, "candidate_checks": candidate_checks,
                    "automatic_check": candidate_checks.get(existing["selected_job"], "not_checked")}
    candidates = [{"job_id": source_job, "label": "本次关键帧"}]
    if selected_job and selected_job != source_job:
        candidates.append({"job_id": selected_job, "label": "质检采用版本"})
    signature = lambda p: {k: v for k, v in p.items() if k not in {"seed", "generation"}}
    rows = store.db.execute("SELECT job_id,payload FROM jobs WHERE project_id=? AND logical_id=? AND kind='image' ORDER BY updated DESC", (plan.project_id, shot.shot_id)).fetchall()
    for row in rows:
        if row["job_id"] not in {c["job_id"] for c in candidates} and signature(json.loads(row["payload"])) == signature(source["payload"]) and store.reusable(row["job_id"]):
            candidates.append({"job_id": row["job_id"], "label": "保留候选 " + row["job_id"][:6]})
    report = {"review_id": review_id, "source_job": source_job, "selected_job": selected_job or source_job,
              "status": "needs_review", "candidate_checks": candidate_checks,
              "automatic_check": candidate_checks.get(selected_job or source_job, "not_checked"),
              "note": "请集中检查人物、服装状态、场景、道具与前后衔接，明确采用关键帧后再制作视频。" + (" 未自动检查。" if not quality else ""),
              "candidates": candidates, "context_hash": digest(context), "decisions": []}
    from .acceptance import output_sha
    for c in report["candidates"]:
        c["sha256"] = output_sha(store, c["job_id"])
    if persist:
        store.put_keyframe_edit(plan.project_id, shot.shot_id, report)
    return report


def adopt(root, store, plan, shot, report, jid):
    if jid not in {c["job_id"] for c in report["candidates"]} or not store.reusable(jid):
        raise AgentError("候选不属于本次有效要求或素材已损坏，请刷新后重新检查")
    job = store.get(jid)
    if job["project_id"] != plan.project_id or job["logical_id"] != shot.shot_id:
        raise AgentError("候选不属于当前镜头")
    result = job["result"]
    candidate = next(c for c in report["candidates"] if c["job_id"] == jid)
    from .acceptance import output_sha, record
    if candidate.get("sha256") != output_sha(store, jid):
        raise AgentError("候选内容已改变，旧画面采用已失效", code="adoption_stale", category="review_inconclusive")
    context=context_for(plan,shot,review_references(root,store,plan,shot))
    if report.get("context_hash")!=digest(context):
        raise AgentError("分镜或固定人物要求改变，旧采用记录不能使用",code="adoption_requirements_changed",category="review_inconclusive")
    from .models import Settings
    settings=Settings.load(root) if (root/"config.json").exists() else Settings()
    source=store.get(report["source_job"])
    expected=digest(["editorial-v1",report["source_job"],source["payload"],output_sha(store,report["source_job"]),context,settings.quality.model_dump(),settings.aliyun.base_url])[:32]
    if expected!=report["review_id"]:
        raise AgentError("检查策略、原图或工作流要求改变，请重新检查",code="adoption_requirements_changed",category="review_inconclusive")
    path = owned_asset(root, plan.project_id, result["files"][0])
    if technical_review(path, plan.aspect_ratio):
        raise AgentError("关键帧无法解码或画幅错误，请重做")
    report.update(status="accepted_manual", selected_job=jid, selected_sha256=result["files"][0]["sha256"],
                  automatic_check=report.get("candidate_checks", {}).get(jid, "not_checked"))
    report["decisions"].append({"job_id": jid, "actor": "user", "at": time.time(),
                                "scope": ["identity", "outfit_state", "scene", "props", "continuity"]})
    report["assessment"] = record(store, jid, {"review_id":report["review_id"], "context_hash":report["context_hash"]}, {"scope":"episode_keyframes"}, scope="keyframe_editorial", status="accepted_manual", actor="user")
    store.put_keyframe_edit(plan.project_id, shot.shot_id, report)
    return report
