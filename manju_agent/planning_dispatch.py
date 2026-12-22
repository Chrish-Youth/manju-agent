"""Charge a planning attempt at dispatch, never when reading an existing receipt."""
import json

from .diagnostics import fail
from .util import digest


def install(client, store, settings, job, directory, strategy, *, retry_failed):
    from .director_budget import Budget
    from .planning_repair import REPAIR_CALL
    from .planning_semantics import SEMANTIC_CALL

    jid = job["job_id"]
    prefix = "planning:" + digest(job["payload"]) + ":"
    attempt = job["attempts"] + 1
    previous = prefix + str(attempt - 1)
    bundle = prefix + str(attempt)
    budget = None if strategy == "manual" else Budget(store,job["project_id"],settings.autonomy)
    original = client.call
    started = False
    cached = any(directory.glob("*-response.json"))

    def start():
        nonlocal started
        if not started:
            store.begin(jid)
            started = True

    def check_attempt():
        if job["state"]=="failed" and not retry_failed:
            fail("planning_retry_required","本地回执已检查，下一步需要新请求，请确认重试。")
        if not started and attempt > 1 + settings.limits.max_retries:
            fail("planning_retry_limit","规划重试达到上限，未发出新请求。可检查保存的回执和引用。",
                 actions=["inspect_planning_candidate"], objects=[jid])

    def reserve(kw):
        nonlocal bundle
        semantic = SEMANTIC_CALL.get()
        if semantic:
            owner = "planning-semantic-repair:" + digest([bundle,semantic["key"]])
            budget.reserve(owner,{"model":2,"repair":1},shot="planning",problem="planning_semantics")
        elif REPAIR_CALL.get():
            owner = "planning-repair:" + digest([bundle,kw])
            budget.reserve(owner,{"model":1,"repair":1},shot="planning",problem="planning_constraints")
        else:
            # A failed local validation may leave the original semantic slot
            # untouched. Bind it only to this exact draft with accounted sends.
            if cached and not started and job["state"]=="failed":
                rows = budget.rows()
                children = [r for r in rows if r["parent"]==previous]
                if (any(r["key"]==previous and json.loads(r["costs"])=={"model":3} for r in rows)
                        and 0 < len(children) < 3 and all(r["state"]=="submitted" for r in children)
                        and not any(r["key"]=="planning-call-v2:"+digest([previous,kw]) for r in children)):
                    bundle = previous
            owner = budget.reserve(bundle,{"model":3})
        key = "planning-call-v2:" + digest([owner,kw])
        budget.reserve(key,{"model":1},parent=owner)
        return key

    def dispatch(**kw):
        check_attempt()
        key = reserve(kw) if budget else None
        start()
        if budget:
            budget.submitted(key,{"stage":"dispatch"})
        response = original(**kw)
        if budget:
            budget.submitted(key,{"request_id":response.get("request_id"),"usage":response.get("usage",{})})
        return response

    if not cached and not client.planning_receipt_sources:
        check_attempt()
        if not budget:
            start()
    if budget:
        def retry_charge(request, number):
            key = "planning-retry:" + digest([prefix,attempt,request,number])
            budget.reserve(key, {"model":1})
            budget.submitted(key, {"network_retry":number})
        client.retry_charge = retry_charge
    client.call = dispatch
    client.before_planning_send = check_attempt
    client.allow_writer_completion = settings.limits.max_retries > 0 and attempt <= 1 + settings.limits.max_retries
    client.defer_plan_write = True
