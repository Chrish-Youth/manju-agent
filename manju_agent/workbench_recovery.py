"""Project-scoped next actions. A recovery preview has no dispatch or grant side effects."""
import json

from . import project_budget, reconciliation
from .human_review import review_queue
from .util import AgentError, digest

BUDGET_CODES={"director_job_budget","director_budget_exhausted",
              "director_repair_budget","budget_bundle_exhausted","episode_tts_budget",
              "validation_budget_exhausted","validation_bundle_exhausted","validation_gpu_time_exhausted"}


def tail_tasks(root, store, project, plan):
    """A rejected upload is waiting for a new source, not another generation."""
    from .human_review import check_tail_source
    from .references import resolve
    if not plan or project.static_only or plan.production_strategy == "manual":
        return
    for index, shot in enumerate(plan.shots, 1):
        if shot.workflow_kind == "text_to_image" or shot.video_mode != "first_last":
            continue
        if shot.end_frame:
            try:
                source = resolve(root, store, [shot.end_frame], media_type="image")[0]
                check_tail_source(store, plan.project_id, shot.shot_id, source["sha256"])
                continue
            except AgentError as exc:
                message = str(exc)
        elif not shot.end_frame_prompt.strip():
            message = "请选择新尾帧或填写尾帧要求。"
        else:
            continue
        yield {"kind":"visual","action":"replace-tail","shot_id":shot.shot_id,
               "message":f"第 {index} 镜尾帧待处理。{message}", "unbound":not shot.end_frame}


def require_tails(root, store, project, plan):
    task = next(tail_tasks(root, store, project, plan), None)
    if task:
        raise AgentError(task["message"], code="tail_replacement_required", objects=[task["shot_id"]])


def tasks(root, store, project, plan, data):
    if not project or data["busy"]:
        return []
    pid=project.project_id
    rows=[]
    def add(kind, action, message, **fields):
        # Several problems may lead to one project-level control. Keep the
        # diagnostics, but never merge distinct attempts or per-shot actions.
        if action in {"episode-budget","casting","listening-review"}:
            existing=next((r for r in rows if r["action"]==action),None)
            if existing:
                if message not in existing["message"]:
                    existing["message"]+=" "+message
                return
        row={"kind":kind,"action":action,"message":message,**fields}
        if row not in rows:
            rows.append(row)

    for request in reconciliation.outstanding(root,store,pid):
        if request.get("stage") == "upscale" and project.production_mode == "cloud" and data.get("output"):
            add("recovery", "inspect", "本地放大尚未完成。请回到成片页再次点击本地放大，按原任务恢复。", **request)
        elif request.get("recovered"):
            add("recovery","resume-original","已找到原提交依据。继续制作时复核原任务，不会重新发送该请求。",**request)
        else:
            add("unknown","reconcile-job","先查询本次提交与本地回执，不重新派发。",**request)
    director=data.get("director") or {}
    active=director if plan else {}
    problems=[p for p in active.get("remaining_problems",[]) if p.get("category")!="delivery_warning"]
    if active.get("last_problem") and active.get("result_state")!="needs_confirmation":
        if active["last_problem"].get("code")!="director_runtime_budget":
            problems.append(active["last_problem"])
    if not plan:
        with store.lock:
            result=store.db.execute("""
                SELECT p.detail FROM problems p JOIN jobs j ON j.job_id=p.job_id
                JOIN revision_jobs r ON r.job_id=j.job_id JOIN revisions v ON v.project_id=r.project_id
                AND v.revision=r.revision WHERE j.project_id=? AND j.kind='story' AND j.state='failed'
                ORDER BY p.problem_id DESC LIMIT 1""",(pid,)).fetchone()
        if result:
            problems.append(json.loads(result[0]))
    rows.extend(tail_tasks(root, store, project, plan))
    pending=[r for r in data["human_reviews"] if r["status"]=="pending" and r.get("can_decide")]
    batch=data.get("repair_batch")
    if batch:
        if batch["shortfall"]:
            add("budget","episode-budget",f"完成本批返工和复审预计需要 {batch['estimated_jobs']} 项，尚缺 {batch['shortfall']} 项。")
        elif not any(r["action"] in {"reconcile-job","replace-tail"} for r in rows):
            add("recovery","resume-preview","原片的待返工镜头已保留，可核对额度并继续自动返工。")
    elif pending:
        add("visual","human-review",f"还有 {len(pending)} 项画面争议，请逐镜对照原始证据。")
    elif data.get("review_stale_reason"):
        add("execution","inspect",data["review_stale_reason"])
    casting=data.get("casting_tasks") or []
    if casting:
        count=sum(t["can_confirm"] for t in casting)
        add("casting","casting",data.get("casting_blocker") or (
            f"{count} 项定妆待确认，其他候选可查看原因或补充基准。" if count
            else "在角色页查看审核意见，选用本角色候选、重新生成或上传参考。" if any(t.get("alternatives") for t in casting)
            else "查看候选未通过的原因，按角色设定补充或重新核对基准。"))
    planning=data.get("planning_review")
    if data.get("planning_review_error"):
        add("planning","inspect",data["planning_review_error"])
    elif planning:
        if planning["action"]=="inspect_reference_conflicts":
            add("planning","resolve-references","分镜缺少可选事实或声明，请检查冲突位置并补充原文。")
        elif planning.get("submitted"):
            add("planning","retry-plan","已保存本批选择，继续分镜校验。")
        else:
            add("planning","resolve-references","逐项确认分镜与冻结事实冲突的引用。")
    if data.get("listening_available"):
        add("listening","listening-review","对照原台词和成片听审，仅处理不符的音频。")
    for issue in problems:
        code=issue.get("code","")
        permitted=issue.get("actions",[])
        message=issue.get("message") or code
        if batch and code=="director_job_budget":
            continue
        if code in BUDGET_CODES or "inspect_budget" in permitted:
            add("budget","episode-budget" if plan and plan.production_strategy!="manual" else "inspect",message,code=code)
        elif issue.get("category")=="submission_unknown":
            if not any(r["kind"] in {"unknown","recovery"} for r in rows):
                add("unknown","inspect",message,code=code)
        elif code=="tail_replacement_required" and any(r["action"]=="replace-tail" for r in rows):
            continue
        elif code=="speech_content_uncertain" and data.get("listening_available"):
            continue
        elif not plan or code.startswith("planning_"):
            if code not in {"planning_reference_ambiguous","planning_reference_missing_fact"} or not (planning or data.get("planning_review_error")):
                add("planning","inspect",message,code=code)
        elif code.startswith(("director_casting","director_identity","casting_")) or "confirm_casting" in permitted:
            if not casting:
                add("casting","casting",message,code=code)
        elif not any(r["shot_id"] in issue.get("objects",[]) and r.get("review_id")
                     for r in data["human_reviews"]):
            add("execution","inspect",message,code=code)
    for item in data["human_reviews"]:
        if item.get("category")=="delivery_warning":
            label={"critical":"关键缺陷","minor":"轻微缺陷","unverified":"未核实"}.get(item["severity"],"待复看")
            add("delivery_warning","review-warning",f"第 {item['index']} 镜 · {label} · {item['problem']}",
                shot_id=item["shot_id"],stage=item["stage"],severity=item["severity"],code=item["code"],
                review_id=item["review_id"],blocking=False)
            continue
        if not item.get("can_decide") and item["status"]=="pending" and item.get("disabled_reason"):
            if not any(r["kind"]=="unknown" for r in rows):
                add("execution","inspect",item["disabled_reason"])
    if not rows and data.get("error"):
        add("execution","inspect",data["error"])
    return rows


def next_action(data):
    """Route Continue for the open version. The command still checks live authority."""
    if data["busy"] or not data["project_id"]:
        return None
    if data.get("output") and data.get("director_current"):return "make"
    actions={r["action"] for r in data["recovery_tasks"]}
    for action in ("reconcile-job","replace-tail","resolve-references","retry-plan"):
        if action in actions:
            return action
    if data.get("casting_tasks"):
        return "casting"
    if data.get("repair_batch"):
        return "episode-budget" if data["repair_batch"]["shortfall"] else "resume-preview"
    if "human-review" in actions:
        return "human-review"
    reviews=data["human_reviews"]
    if reviews and all(r["status"] in {"passed","rejected"} for r in reviews):
        return "resume-preview"
    return "resume-original" if "resume-original" in actions else "make"


def resume_preview(root, store, project, plan, settings, report):
    """Confirm the last adjudication before dispatch; apply the *live* limits."""
    if (not project or not plan or not report or project.project_id!=plan.project_id
            or project.production_strategy!=plan.production_strategy or plan.production_strategy=="manual"):
        raise AgentError("请先打开当前自主制作或定妆确认项目。")
    settings.validate_plan(plan,check_dimensions=True)
    require_tails(root,store,project,plan)
    items=[i for i in review_queue(root,store,settings,plan,report) if i.get("blocking",True)]
    from .director_repair import pending_export
    batch=pending_export(report,items)
    decided=all(i["status"] in {"passed","rejected"} and i.get("review_id") for i in items)
    if (not items or not (decided or batch)
            or report.get("result_state") not in {"needs_review","blocked"}
            or any(not any(i["shot_id"] in q.get("objects",[]) for i in items)
                   for q in report.get("remaining_problems",[]) if q.get("category")!="delivery_warning")):
        raise AgentError("本批审核尚未完成、存在其他阻塞或依据已变更，请先核对任务。")
    estimate=project_budget.quote(store,settings,plan,static_only=project.static_only,reviews=items)
    e=estimate["estimate"]
    unknown=list(reconciliation.outstanding(root,store,project.project_id))
    blockers=[]
    if any(not request.get("recovered") for request in unknown) or e["tts_unknown"]:
        blockers.append("仍有待核对的请求，请按任务和尝试次数分别对账。")
    if (e["shortfall"] and e["additional_jobs"]) or any(e[k] for k in ("model_shortfall","gpu_shortfall","tts_shortfall")):
        blockers.append("本次预计超出当前授权额度，请查看预算明细。")
    if e["minimum_seconds"]>e["seconds_limit"]:
        blockers.append("本次时长超出整集限制。")
    last=report.get("last_problem",{}).get("code")
    if last not in (None,"director_remaining_problems","director_job_budget","director_budget_exhausted",
                    "episode_tts_budget","director_runtime_budget") and not (batch and last=="director_repair_unknown"):
        blockers.append("仍有其他制作问题，请先查看任务。")
    decisions=[(i["review_id"],i["status"],i.get("note","")) for i in items]
    return {"project_id":project.project_id, "scope":digest([estimate["scope"],decisions,unknown,report,blockers]),
            "estimate":e,"blockers":blockers,"passed":[i["shot_id"] for i in items if i["status"]=="passed"],
            "redo":batch["pending"] if batch else [i["shot_id"] for i in items if i["status"]=="rejected"]}
