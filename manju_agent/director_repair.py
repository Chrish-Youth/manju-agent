"""Checks and audit records for bounded repairs, separate from output adoption."""
import json
from collections import Counter

from .acceptance import current, output_sha
from .diagnostics import fail
from .util import digest


def verify_rejection(d, shot, stage, source, token, verdict):
    """A pending repair must still refer to the exact completed visual rejection."""
    from .director_review import review_inputs, unresolved_review
    from .human_review import EXTRAS
    from .review_contracts import scope_hash
    store = d.store
    checked = store.assessment(token)
    binding = (checked or {}).get("binding", {})
    evidence = (checked or {}).get("evidence", {})
    if (not checked or checked["status"] != "needs_review" or checked["actor"] != "vision_reviewer"
            or digest(binding) != token or binding.get("job_id") != source
            or binding.get("input_hash") != store.get(source)["input_hash"]
            or binding.get("scope") != stage + "_visual" or binding.get("output_sha256") != output_sha(store, source)
            or verdict.get("decision") != "rework" or verdict != evidence.get("verdict")
            or not evidence.get("review_job") or not store.reusable(evidence["review_job"])):
        fail("director_final_repair_stale", "原始返工依据已改变，不能继续派发", category="review_inconclusive")
    review = store.get(evidence["review_job"])
    payload = review["payload"]
    context = payload["context"]
    if (review["kind"] != "director_review" or review["project_id"] != d.plan.project_id
            or review["logical_id"] != shot.shot_id + "_" + stage
            or review["result"]["verdict"] != verdict or digest(payload) != review["input_hash"]
            or digest(context) != binding["requirements_hash"] or digest(payload["policy"]) != binding["policy_hash"]):
        fail("director_final_repair_stale", "返工问题与原始视觉回执不符", category="review_inconclusive")
    extra = {k:v for k,v in context.items() if k in EXTRAS}
    expected = review_inputs(d,d.p,d.plan,shot,source,stage,context_extra=extra)[-1]
    if scope_hash(payload) != scope_hash(expected):
        fail("director_final_repair_stale", "分镜、角色基准或制作检查要求已改变", category="review_inconclusive")
    unresolved_review(d.p,d.plan,expected,review["job_id"])
    return checked


def verify_intent(d, shot, pending, action):
    """Load a durable proposal only after checking the original decision and inputs."""
    from .director import Proposal
    token = pending["final_assessment"]
    stage = pending["origin_stage"]
    checked = verify_rejection(d,shot,stage,pending["export_job"],token,pending["verdict"])
    with d.store.lock:
        row = d.store.db.execute(
            "SELECT * FROM director_decisions WHERE decision_id=? AND project=?",
            (pending["decision"], d.plan.project_id)).fetchone()
    obs = json.loads(row["observation"]) if row else {}
    if (not row or row["state"] not in {"validated","done"} or obs.get("snapshot_hash") != d.report["snapshot_hash"]
            or obs.get("origin_stage") != stage or obs.get("target_id") != shot.shot_id
            or obs.get("candidate_id") != pending["basis_job"] or obs.get("verdict") != pending["verdict"]
            or token not in obs.get("evidence_ids",[]) or pending["proposal"] != json.loads(row["proposal"])
            or pending.get("recipes") != [*obs.get("failed_recipes",[]),pending["proposal"]["recipe"]]
            or (action == "repair_image" and (pending["keyframe_job"] != pending["basis_job"]
                or pending["basis_job"] != d.report["stage_results"][shot.shot_id]["image"]["job_id"]))
            or pending["bundle"] != d.budget.bundle_key(pending["decision"])):
        fail("director_final_repair_stale","待执行的返工提案与记录不一致",category="review_inconclusive")
    choice = Proposal.model_validate(pending["proposal"])
    d.validate_proposal(choice,obs,[action])
    return choice, checked


def video_basis(d, shot, source, stage):
    """Follow the checked segment back through any upscale to its approved video."""
    store = d.store
    def stale():
        fail("director_final_repair_stale","视频、已采用关键帧或镜头片段绑定已改变", category="review_inconclusive")

    def accepted(name, jid):
        item = d.report.get("stage_results",{}).get(shot.shot_id,{}).get(name,{})
        review = store.assessment(item.get("assessment",""))
        if (item.get("job_id") != jid or not current(store,review) or review["status"] not in {"accepted_agent","accepted_manual"}
                or review["binding"]["job_id"] != jid or output_sha(store,jid) != item.get("sha256")):
            stale()
        return item

    clip_id = source if stage == "clip" else d.report["shot_results"][shot.shot_id]["clip_job"]
    clip = store.get(clip_id)
    origin = clip["payload"].get("source_job")
    if (not origin or not clip["payload"].get("is_video") or clip["logical_id"] != shot.shot_id
            or clip["payload"]["source_sha256"] != output_sha(store,origin)):
        stale()
    if store.get(origin)["kind"] == "upscale":
        accepted("upscale",origin)
        origin = store.get(origin)["payload"]["source_job"]
    video = store.get(origin)
    if video["logical_id"] != shot.shot_id or video["kind"] not in {"video","video_candidate"}:
        stale()
    video_record = accepted("video",origin)
    frame = accepted("image",video["payload"]["keyframe_job"])
    if frame["sha256"] != video["payload"]["keyframe_sha256"]:
        stale()
    return video_record, frame


def issue_keys(verdict):
    return sorted({i["code"] + ("/" + i["character_id"] if i.get("character_id") else "")
                   for i in verdict.get("issues",[])})


def prior_recipes(d, shot, basis, prior, checked):
    """Carry the selected producer's actual decisions into clip and export rework."""
    job=d.store.get(basis)
    did=job["payload"].get("director_decision")
    if not did:
        return list(prior)
    with d.store.lock:
        row=d.store.db.execute(
            "SELECT observation,proposal,result FROM director_decisions "
            "WHERE project=? AND decision_id=? AND state='done'",(d.plan.project_id,did)).fetchone()
    if not row:
        return list(prior)
    obs,choice,result=(json.loads(row[key]) for key in ("observation","proposal","result"))
    if (obs.get("target_id")!=shot.shot_id or result.get("candidate_id")!=basis
            or choice["action"] not in {"repair_image","repair_video"}):
        return list(prior)
    entry=d.report.get("repair_attempts",{}).get(did)
    if entry and entry["candidate_job"]==basis:
        repeated=set(entry["before"]) & set(issue_keys(checked["evidence"]["verdict"]))
        if repeated:
            entry.update(outcome="reappeared",later_assessment=checked["token"],reappeared=sorted(repeated))
    return list(dict.fromkeys([*prior,*obs.get("previous_recipe_attempts",[]),
                               *obs.get("failed_recipes",[]),choice["recipe"]]))


def candidate(report, shot, stage, origin, did, choice, checked, job):
    """Keep one entry per admitted decision. Replays never count as new repairs."""
    attempts = report.setdefault("repair_attempts",{})
    attempts.setdefault(did, {"shot_id":shot.shot_id,"stage":stage,"origin_stage":origin,
        "recipe":choice.recipe,"source_assessment":checked["token"],"source_job":checked["binding"]["job_id"],
        "candidate_job":job,"before":issue_keys(checked["evidence"]["verdict"]),"outcome":"awaiting_review"})


def compare(report, shot, stage, job, checked):
    """Compare the same stage on both sides. No comparison grants acceptance."""
    for entry in report.get("repair_attempts",{}).values():
        if entry["shot_id"] != shot.shot_id:
            continue
        if entry["stage"] == stage and entry["candidate_job"] == job:
            entry["candidate_assessment"] = checked["token"]
            if entry["origin_stage"] != stage:
                if checked["evidence"]["verdict"]["decision"] != "pass":
                    entry.update(outcome="candidate_rejected",candidate_issues=issue_keys(checked["evidence"]["verdict"]))
                else:
                    entry["outcome"]="awaiting_review"
        if entry["origin_stage"] != stage:
            continue
        selected = report.get("stage_results",{}).get(shot.shot_id,{}).get(entry["stage"],{})
        actual = job if entry["stage"] == stage else selected.get("job_id")
        if actual != entry["candidate_job"]:
            continue
        verdict = checked["evidence"]["verdict"]
        before, after = set(entry["before"]), set(issue_keys(verdict))
        entry.update(after=sorted(after), remaining=sorted(before & after), newly_reported=sorted(after - before),
                     no_longer_reported=sorted(before - after), result_assessment=checked["token"],
                     result_job=job, outcome="verified" if verdict["decision"]=="pass" else verdict["decision"])


def statistics(report):
    entries = list(report.get("repair_attempts",{}).values())
    states = Counter(e["outcome"] for e in entries)
    reasons = Counter(issue.split("/")[0] for e in entries for issue in e["before"])
    return {"attempts":len(entries),"passed_recheck":states["verified"],"outcomes":dict(states),
            "cause_counts":dict(reasons),
            "manual_adoptions":sum(len(resolutions) for resolutions in report.get("human_resolutions",{}).values())}

def local_export_defect(shot, detail):
    """Only local, positively identified defects may share one frozen cut."""
    from .sampling import RISK_WORDS
    verdict = detail["evidence"]["verdict"]
    issues = {i["code"] for i in verdict["issues"]}
    return (bool(issues) and issues <= {"distortion", "identity_mismatch", "missing_subject"}
            and not any(w in shot.action.lower() for w in RISK_WORDS)
            and not any(s["visibility"] == "occluded" for s in verdict["subjects"])
            and any(c["category"] == "continuity" and c["status"] == "pass" for c in verdict["checks"]))


async def repair_export(d, jid, errors):
    """Never change a producer while the old edition is still being inspected."""
    if not errors or any(e["code"] != "director_visual_blocked"
                         or e["evidence"].get("verdict", {}).get("decision") != "rework" for _, e in errors):
        return set(), False
    from .util import AgentError
    completed = set()
    local = [i for i,(s,e) in enumerate(errors) if local_export_defect(s,e)]
    # Continuity, ambiguous visibility and state changes depend on old neighbors.
    # Finish the independent group first, or one dependent repair at a time.
    group = local or [0]
    for index in group:
        shot, detail = errors[index]
        d.stop_check()
        clip = d.store.get(d.report["shot_results"][shot.shot_id]["clip_job"])
        try:
            await d.repair_rendered_shot(shot, jid, detail, "export", video=clip["payload"]["is_video"])
        except AgentError as exc:
            if exc.problem["code"] == "director_stopped":
                raise
            d.stop_check()
            issue = dict(exc.problem)
            issue["objects"] = list(dict.fromkeys([*issue["objects"], shot.shot_id]))
            errors[index] = shot, issue
            if issue["category"] == "submission_unknown":
                break
        else:
            completed.add(shot.shot_id)
    remaining = [e for s,e in errors if s.shot_id not in completed]
    if remaining and len(local)==len(errors) and all(e["code"]=="director_job_budget"
            and e["evidence"].get("export_source")==jid for e in remaining):
        d.report["repair_batch"] = d.budget.export_batch(jid,[e["evidence"] for e in remaining])
    return completed, len(completed) == len(group)


def pending_export(report, items):
    """Only a complete, unchanged batch of budget-held rejections can resume."""
    batch = report.get("repair_batch")
    problems = report.get("remaining_problems",[])
    if (batch and items and len(items)==len(problems)
            and batch["pending"]==[i["shot_id"] for i in items]
            and all(i.get("can_decide") and i["status"]=="pending" and i["stage"]=="export"
                    and i["job_id"]==batch["source"] and p["code"]=="director_job_budget"
                    and (i["shot_id"],batch["source"],batch["scope"])==tuple(
                        p["evidence"].get(k) for k in ("shot_id","export_source","scope"))
                    and i["source_assessment"]==p["evidence"].get("assessment")
                    for i,p in zip(items,problems))):
        return batch


async def resume_export(d):
    """Finish the independent repairs before making any new cut."""
    from .human_review import review_queue
    from .reconciliation import outstanding
    items = review_queue(d.root,d.store,d.production_settings,d.plan,d.report)
    batch = pending_export(d.report,items)
    if items and all(i["status"] in {"passed","rejected"} for i in items):
        d.report.pop("repair_batch")
        return
    if not batch or batch["scope"]!=d.budget.repair_scope():
        fail("director_final_repair_stale","待返工镜头、原片或审核依据已改变，请核对当前版本",category="review_inconclusive")
    if any(not r.get("recovered") for r in outstanding(d.root,d.store,d.plan.project_id)):
        fail("director_repair_unknown","仍有未核对的提交，不能继续返工",category="submission_unknown")
    if batch["estimated_jobs"] > d.budget.job_limit(d.production_settings):
        return d.report["remaining_problems"]
    shots = {s.shot_id:s for s in d.plan.shots}
    errors = []
    for item,problem in zip(items,d.report["remaining_problems"]):
        checked = d.store.assessment(item["source_assessment"])
        detail = {**problem, "code":"director_visual_blocked","category":"generation_content",
                  "message":"原成片片段未通过，待完成返工", "actions":[],
                  "evidence":{"assessment":checked,"verdict":checked["evidence"]["verdict"]}}
        shot = shots[item["shot_id"]]
        if not local_export_defect(shot,detail):
            fail("director_final_repair_stale","该问题需要重新核对相邻镜头",category="review_inconclusive")
        errors.append((shot,detail))
    d.report.pop("repair_batch")
    completed, ready = await repair_export(d,batch["source"],errors)
    if not ready:
        return [e for s,e in errors if s.shot_id not in completed]


def restore_repairs(d, previous):
    """A desktop restart may open the cast-bound snapshot in a new directory."""
    from pathlib import Path
    from .review_scope import review_block
    from .util import read_json
    repairs = ("final_repairs", "video_repairs", "upscale_repairs", "clip_repairs", "repair_batch")
    if (not previous or previous.get("motion_mode") != d.report["motion_mode"]
            or not any(previous.get(key) for key in repairs)
            or review_block(d.root,d.store,d.production_settings,d.plan,previous)):
        return
    fields = (*repairs, "repair_attempts", "stage_results", "shot_results")
    try:
        path = Path(previous["snapshot_path"]).resolve()
        directory = (d.root/"projects"/d.plan.project_id/"director").resolve()
        if (not path.is_relative_to(directory) or path.name != "plan.json"
                or digest(read_json(path)) != previous["snapshot_hash"]):
            raise ValueError
        saved = read_json(path.with_name("state.json"))
        if any(saved.get(key) != previous.get(key) for key in fields):
            raise ValueError
    except (KeyError, ValueError, TypeError, OSError):
        fail("director_final_repair_stale", "冻结分镜与原返工记录不一致，不能恢复候选",
             category="review_inconclusive")
    # These pointers are still passed through verify_intent, current and
    # check_stage. No budget, previous delivery or pass is imported.
    d.report.update({key:previous[key] for key in fields if key in previous})
