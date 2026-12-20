"""Read-only estimates and explicit project budget increases for the workbench."""
import time
from types import SimpleNamespace

from .character_lock import enable
from .director_budget import Budget, check_episode_jobs
from .models import AutonomySettings
from .speech_audit import recognition_attempts
from .util import AgentError, canonical, digest


# Costs, repair policy, ASR and per-run character/time limits are not editable here.
ADJUSTABLE = ("max_model_calls", "max_gpu_tasks", "max_jobs", "max_runtime_seconds")


def quote(store, settings, plan, *, static_only, reviews=None):
    """Reading a plan must not freeze policy, advance runtime or invalidate jobs."""
    plan = enable(plan)
    budget = Budget(store, plan.project_id, settings.autonomy, preview=True)
    snapshot = budget.snapshot()
    limits = {**snapshot["limits"], "max_jobs": budget.job_limit(settings)}
    caps = {k: limits[k] for k in ADJUSTABLE}
    estimate = check_episode_jobs(store, settings, plan, static_only=static_only,
                                  max_jobs=caps["max_jobs"], funding=snapshot, enforce=False)
    from .director import status
    from .director_repair import pending_export
    from .human_review import review_queue
    report = status(store,plan.project_id) or {}
    if report.get("repair_batch") and report.get("snapshot_hash")==digest(plan.model_dump()):
        if reviews is None:
            reviews = review_queue(store.path.parent.parent,store,settings,plan,report)
        batch = pending_export(report,reviews)
        if batch:
            total = max(estimate["estimated_jobs"],batch["estimated_jobs"])
            costs = estimate["model_breakdown"]
            for kind in ("visual","writing","asr"):
                costs[kind] = max(costs[kind],batch[kind])
            model = sum(costs.values())
            gpu = max(estimate["gpu_tasks"],batch["gpu"])
            available = estimate["remaining"]
            estimate.update(repair_batch=batch,estimated_jobs=total,additional_jobs=total-estimate["registered"],
                            shortfall=max(0,total-caps["max_jobs"]),model_calls=model,gpu_tasks=gpu,
                            model_shortfall=max(estimate["model_shortfall"],model-available["model"]),
                            gpu_shortfall=max(0,gpu-available["gpu"]))
    attempts = recognition_attempts(SimpleNamespace(store=store, root=store.path.parent.parent),plan.project_id)
    recognition = {"enabled":bool(plan.dialogue and settings.quality.asr_model),
                   "attempts":attempts,"remaining":max(0,settings.quality.asr_max_calls-attempts)}
    grants = budget.grants()
    progress = store.db.execute("SELECT count(*),max(updated) FROM jobs WHERE project_id=?",
                                (plan.project_id,)).fetchone()
    scope = digest([plan.project_id, plan.model_dump(), settings.model_dump(), static_only,
                    snapshot, caps, estimate, recognition, list(progress), [g["grant_id"] for g in grants]])
    return {"project": plan.project_id, "scope": scope, "frozen": budget.started is not None,
            "limits": caps, "estimate": estimate, "budget": snapshot, "grants": grants,
            "recognition":recognition}


def propose(quote, targets):
    if not quote["frozen"]:
        raise AgentError("本项目尚未建立冻结预算，请先生成分镜")
    if not isinstance(targets, dict) or not targets or set(targets) - set(ADJUSTABLE):
        raise AgentError("请选择要增加的项目额度")
    current = quote["limits"]
    for key, value in targets.items():
        if type(value) is not int or value <= current[key] or value > 2**53 - 1:
            raise AgentError("新上限必须是大于现有上限的整数")
    policy = {**quote["budget"]["limits"], **targets}
    policy.pop("max_jobs", None)
    AutonomySettings.model_validate(policy)
    return {"project": quote["project"], "scope": quote["scope"], "previous": current,
            "approved": dict(targets), "increase": {k: v - current[k] for k, v in targets.items()}}


def authorize(store, settings, plan, static_only, request, grant_id):
    """Called only after explicit confirmation. The original freeze and usage stay intact."""
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        live = quote(store, settings, plan, static_only=static_only)
        if request["scope"] != live["scope"] or request != propose(live, request["approved"]):
            raise AgentError("项目、额度或工作进度已变化，请重新预览")
        record = {**request, "actor": "user", "at": time.time(), "grant_id": grant_id}
        store.db.execute(Budget.GRANT_SCHEMA)
        store.db.execute("INSERT INTO director_budget_grants VALUES(?,?,?,?)",
                         (plan.project_id, grant_id, canonical(record), record["at"]))
    return record
