"""Query existing receipts, tasks and checks; guard material repair strategies.

No parallel task system: events remain the attempt journal. The small strategy
table owns only the cross-restart deduplication claim, never provider completion.
"""
import json
import re
import time
from pathlib import Path
from .util import canonical, digest, read_json, file_hash, UnknownSubmission
from .diagnostics import fail

VERSION = "attempt-memory-v1"

PROPOSAL_FILES = (
    ("request.json",("proposal.json",)),
    ("decision-request.json",("decision-response.json",)),
    ("decision-correction-request.json",("decision-correction-proposal.json","decision-correction-response.json")),
)


def origin(value):
    return re.sub(r"(?:_p\d+)+$", "", value)


def pending_proposals(store, project, directory, observation):
    """The desktop can reopen the frozen plan from a different director directory."""
    from .validation_budget import pending_marker
    with store.lock:
        rows = store.db.execute(
            "SELECT decision_id,observation FROM director_decisions WHERE project=? AND proposal IS NULL "
            "AND json_extract(observation,'$.target_id')=? AND json_extract(observation,'$.stage')=? "
            "AND json_extract(observation,'$.candidate_id') IS ?",
            (project,observation["target_id"],observation["stage"],observation.get("candidate_id"))).fetchall()
    saved = {}
    for row in rows:
        did = row["decision_id"]
        old = json.loads(row["observation"])
        if not re.fullmatch(r"[a-f0-9]{32}",did):
            continue
        if not observation.get("candidate_id") and old.get("evidence_ids") != observation.get("evidence_ids"):
            continue
        # Include both the injected provider and the structured SDK receipts.
        # A changed schema or action list is not permission to resend either.
        for folder in directory.parent.glob("*/decisions/" + did):
            if not folder.resolve().is_relative_to(directory.parent.resolve()):
                continue
            for marker,receipts in PROPOSAL_FILES:
                if pending_marker(folder / marker) and not any((folder / name).is_file() for name in receipts):
                    raise UnknownSubmission("当前候选的导演决策响应未知，须先对账，不能从其他制作快照再次提交")
                if any((folder / name).is_file() for name in receipts):
                    saved[did] = folder
    return saved


def material(value):
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return [material(v) for v in value]
    if isinstance(value, dict):
        ignored = {"seed", "generation", "version", "policy", "compiler_version",
                   "director_bundle", "director_decision", "casting_decision", "job_id",
                   "task_name", "prefix", "path", "asset_id", "repair_basis_job",
                   "strategy_fingerprint", "repair_problem", "confirmed_at", "actor", "evidence"}
        ignored.update({"shot_id","logical_id","source_revision"})
        return {k: material(v) for k, v in value.items() if k not in ignored}
    return value


def strategy_fingerprint(stage, problems, payload):
    # Reference list ordering and content SHA are intentionally significant.
    if payload.get("repair_intent"):
        # A registered correction is defined by its recipe, targets, frozen
        # contract, media inputs and rendering settings. Prose is not a retry.
        ignored = {"prompt", "compiled_prompt", "prompt_job", "keyframe_job", "first_frame_job",
                   "repair_checks", "source_job", "clip_origin", "reference_prompt_version", "validator_version"}
        payload = {k:v for k,v in payload.items() if k not in ignored}
        for name in ("references","refs","reference_input_map"):
            if payload.get(name):
                # Identical bytes in the same slot and role remain the same
                # guide after a library rename or a different description.
                payload[name] = [{k:v for k,v in ref.items() if k != "description"}
                                 if ref.get("sha256") else ref for ref in payload[name]]
        return digest([stage, material(payload)])
    return digest([stage, sorted(set(problems)), material(payload)])


def exhausted_recipes(d, observation):
    """Offer alternatives before paying for a new proposal. Never change a saved decision."""
    from .repair_focus import intent
    from .director_actions import CAUSES
    stage = observation["stage"]
    sid = observation["target_id"]
    if stage not in {"image", "video", "tail", "upscale"} or not observation.get("candidate_id"):
        return set()
    with d.store.lock:
        rows = d.store.db.execute(
            "SELECT r.detail,r.attempts,d.observation,d.proposal FROM repair_strategies r "
            "JOIN director_decisions d ON d.project=r.project AND d.decision_id=r.owner "
            "WHERE r.project=? AND r.shot=? AND r.state='ineffective' AND d.proposal IS NOT NULL",
            (d.plan.project_id,origin(sid))).fetchall()
    if not rows:
        return set()
    shot = next((s for s in d.plan.shots if s.shot_id==sid),None)
    if shot is None:
        return set()
    verdict = observation["verdict"]
    retry = d.random_retry_policy(verdict) if stage in {"image","tail"} else None
    base = d.store.get(observation["candidate_id"])["payload"]
    duration = base.get("duration") if stage == "video" else None
    blocked = set()
    for row in rows:
        old = json.loads(row["observation"])
        choice = json.loads(row["proposal"])
        recipe = choice["recipe"]
        if (old["stage"] != stage or choice["action"] != "repair_"+stage
                or not any(i["code"] in CAUSES.get(recipe,()) for i in verdict["issues"])):
            continue
        prior = json.loads(row["detail"])["payload"]
        if not prior.get("repair_intent"):
            # Older compilers had no structured intent. Only use a complete
            # recorded proposal and rejection on the same material.
            if not old.get("verdict",{}).get("issues"):
                continue
            from .util import AgentError
            try:
                prior["repair_intent"] = intent(shot, old["verdict"], recipe, duration)
            except AgentError:
                continue
        elif retry and row["attempts"] <= retry["max_retries"]:
            continue
        proposed = {**base, "repair_intent":intent(shot, verdict, recipe, duration)}
        if strategy_fingerprint(stage, (), prior) == strategy_fingerprint(stage, (), proposed):
            blocked.add(recipe)
    return blocked


def query(store, project, shot=None):
    """Complete read-only history; unknown legacy fields stay unknown."""
    with store.lock:
        jobs = [dict(r) for r in store.db.execute("SELECT * FROM jobs WHERE project_id=? ORDER BY updated,job_id", (project,))]
        checks = [json.loads(r[0]) for r in store.db.execute("SELECT report FROM assessments")]
        tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        decisions = [dict(r) for r in store.db.execute("SELECT * FROM director_decisions WHERE project=?", (project,))] if "director_decisions" in tables else []
        budgets = [dict(r) for r in store.db.execute("SELECT * FROM director_reservations WHERE project=?", (project,))] if "director_reservations" in tables else []
        strategies = [dict(r) for r in store.db.execute("SELECT * FROM repair_strategies WHERE project=?", (project,))] if "repair_strategies" in tables else []
        result = []
        for job in jobs:
            payload = json.loads(job["payload"])
            logical = job["logical_id"]
            # Review IDs append their stage, but their source is authoritative.
            source = next((j for j in jobs if j["job_id"] == payload.get("source_job")), None)
            target = payload.get("context",{}).get("requirements",{}).get("shot_id") or (source["logical_id"] if source else logical)
            decision = next((d for d in decisions if d["decision_id"] == payload.get("director_decision", payload.get("casting_decision"))), None)
            if job["kind"]=="look_candidate" and decision:
                target=json.loads(decision["observation"])["target_id"]
            if shot is not None and origin(target) != origin(shot):
                continue
            saved = json.loads(job["result"]) if job["result"] else {}
            assessments = [c for c in checks if c.get("binding", {}).get("job_id") == job["job_id"]]
            events = [json.loads(r[0]) for r in store.db.execute("SELECT detail FROM events WHERE job_id=? ORDER BY event_id", (job["job_id"],))]
            declared = [e for e in events if e.get("type") == "director_attempt"]
            for number in range(1, max(1, job["attempts"]) + 1):
                meta = next((e for e in reversed(declared) if e["attempt"] == number), {})
                proposal = json.loads(decision["proposal"]) if decision and decision["proposal"] else {}
                check = max(assessments, key=lambda c: c.get("at", 0)) if assessments and number == job["attempts"] else None
                root=store.path.parent.parent if store.path.parent.name=="data" else store.path.parent
                folder=root/"projects"/project/"assets"/job["job_id"]/f"attempt-{number}"
                receipts={}
                for name in ("request.json","provider-result.json","raw-response.json","problem.json","submission.json","execution-evidence.json"):
                    path=folder/name
                    if path.is_file():receipts[name]={"path":str(path),"sha256":file_hash(path),"value":read_json(path)}
                error=receipts.get("problem.json",{}).get("value",{})
                execution=receipts.get("execution-evidence.json",{}).get("value",{})
                submission=receipts.get("submission.json",{}).get("value",{})
                provider=receipts.get("raw-response.json",receipts.get("provider-result.json",{})).get("value",{})
                row = {"job_id": job["job_id"], "attempt": number if job["attempts"] else None, "stage": payload.get("context", {}).get("stage",meta.get("stage",job["kind"])),
                       "shot_id": target, "original_shot_id": origin(target), "snapshot_hash": meta.get("snapshot_hash"),
                       "input_hash": job["input_hash"], "request_fingerprint": digest(payload),
                       "strategy_fingerprint": payload.get("strategy_fingerprint"), "problem_id": payload.get("repair_problem"),
                       "parent_candidate": payload.get("repair_basis_job", payload.get("source_job")),
                       "recipe": proposal.get("recipe"), "improvement_rationale": proposal.get("reason"),
                       "state": job["state"] if number == job["attempts"] else "historical_receipt_required",
                       "prompt_id": job["prompt_id"] if number == job["attempts"] else None,
                       "request_id":provider.get("request_id",meta.get("request_id")),
                       "output_sha256": (saved.get("files") or [{}])[0].get("sha256") if number == job["attempts"] else None,
                       "assessment": check, "failure_reason": job["error"] if number == job["attempts"] else None,
                       "receipt_folder": "assets/" + job["job_id"] + "/attempt-" + str(number),
                       "budget": [b for b in budgets if b["key"] == "job:" + job["job_id"] + ":" + str(number) or b["key"] == payload.get("director_bundle")],
                       "events": events, "legacy_unknown": not bool(meta)}
                if error:row.update(failure_reason=error,state="unknown" if error.get("code")=="submission_unknown" else "failed")
                if number!=job["attempts"]:
                    row["prompt_id"]=submission.get("prompt_id")
                    row["output_sha256"]=(execution.get("output_files") or submission.get("outputs") or [{}])[0].get("sha256")
                row["receipt_sources"]={k:{"path":v["path"],"sha256":v["sha256"]} for k,v in receipts.items()}
                result.append(row)
    return {"version": VERSION, "project_id": project, "attempts": result, "strategies": strategies}


def summary(store, project, shot, *, limit=8, max_chars=9000):
    history = query(store, project, shot)
    compact = []
    for row in history["attempts"]:
        verdict = (row.get("assessment") or {}).get("evidence", {}).get("verdict", {})
        compact.append({k: row[k] for k in ("job_id", "attempt", "stage", "state", "parent_candidate", "strategy_fingerprint", "recipe", "improvement_rationale", "output_sha256", "receipt_folder", "legacy_unknown")} | {"decision": verdict.get("decision"), "issues": verdict.get("issues", []), "failure_reason": row["failure_reason"]})
    # Counts and hard failures survive truncation; full durable query is retained.
    failed = [r for r in history["strategies"] if r["state"] == "ineffective" and origin(r["shot"]) == origin(shot)]
    recent = compact[-limit:]
    from .acceptance import current
    valid = [r["job_id"] for r in history["attempts"] if r["assessment"] and current(store, r["assessment"])]
    scoped=[r for r in history["strategies"] if origin(r["shot"])==origin(shot)]
    result={"version": VERSION, "total_attempt_records": len(compact), "actual_task_attempts":sum(r["attempt"] is not None for r in compact), "omitted_records": len(compact)-len(recent),
            "recent": recent, "ineffective_strategy_fingerprints": [r["fingerprint"] for r in failed],
            "strategy_attempt_counts": {r["fingerprint"]: r["attempts"] for r in history["strategies"] if origin(r["shot"]) == origin(shot)},
            "current_valid_candidates": sorted(set(valid)), "full_history": {"query": "Store.attempt_history", "project_id": project, "original_shot_id": origin(shot)}}
    result["strategy_ledger"]={"entries":len(scoped),"attempts":sum(r["attempts"] for r in scoped),"ineffective_count":len(failed),"set_sha256":digest([(r["fingerprint"],r["attempts"],r["state"]) for r in scoped]),"all_ineffective_strategies_remain_blocked":True}
    if len(canonical(result))>max_chars:
        # Full exact sets remain authoritative in the database, not in a model
        # token window. Preserve totals, digest and a complete query reference.
        result["ineffective_strategy_fingerprints"]=result["ineffective_strategy_fingerprints"][-8:]
        result["strategy_attempt_counts"]={}
        result["strategy_details_truncated"]=True
        result["current_valid_candidates"]=result["current_valid_candidates"][-8:]
    while recent and len(canonical(result))>max_chars:
        recent.pop(0);result["omitted_records"]=len(compact)-len(recent)
    return result


def reviewed_completion(store, row):
    """An inconclusive content review is not an unknown provider submission."""
    from .acceptance import output_sha
    from .util import AgentError
    try:
        outcome=json.loads(row["outcome"] or "null")
        if not outcome:return False
        jid=outcome["candidate_id"];assessment=store.assessment(outcome["assessment"])
        if not assessment or assessment["token"]!=digest(assessment["binding"]):return False
        binding=assessment["binding"];job=store.get(jid)
        if job['project_id']!=row['project'] or binding['job_id']!=jid or binding['input_hash']!=job['input_hash']:return False
        if job['payload'].get('director_decision',job['payload'].get('casting_decision'))!=row['owner']:return False
        if output_sha(store,jid)!=binding['output_sha256'] or binding['output_sha256']!=outcome['output_sha256']:return False
        evidence=assessment.get('evidence',{})
        if digest(evidence.get('verdict'))!=digest(outcome['verdict']) or outcome['verdict']['decision']!='uncertain':return False
        review=store.get(evidence['review_job'])
        return bool(store.reusable(review['job_id']) and review['kind']=='director_review' and review['payload'].get('source_job')==jid and review['payload'].get('source_sha256')==outcome['output_sha256'])
    except (AgentError,KeyError,TypeError,ValueError,OSError):return False


def claim(store, project, shot, stage, problems, payload, decision, rationale, *, random_retry=None, reserve=None):
    fp = strategy_fingerprint(stage, problems, payload)
    key = digest([project, origin(shot), fp])
    with store.lock, store.db:
        if not store.db.in_transaction:store.db.execute("BEGIN IMMEDIATE")
        # A prompt change gives a different fingerprint. It cannot clear an
        # outstanding submission on this same source. Only the original job
        # may proceed to its normal receipt reconciliation.
        basis = payload.get("repair_basis_job") or (payload.get("source_job") if stage=="upscale" else None)
        if basis:
            rows = store.db.execute(
                "SELECT payload FROM jobs WHERE project_id=? AND logical_id=? "
                "AND state IN ('submitting','unknown','queued','running','validating') "
                "AND kind IN ('image_candidate','end_frame','video_candidate','upscale') "
                "AND coalesce(json_extract(payload,'$.repair_basis_job'),json_extract(payload,'$.source_job'))=?",
                (project,shot,basis)).fetchall()
            for row in rows:
                pending=json.loads(row[0])
                if pending.get("director_decision")!=decision or pending.get("strategy_fingerprint")!=fp:
                    raise UnknownSubmission("同一源素材已有未对账的返工请求，更换修复方案不能再次派发")
        old = store.db.execute("SELECT * FROM repair_strategies WHERE strategy_id=?", (key,)).fetchone()
        if old and old["owner"] != decision:
            reviewed_uncertain=old["state"]=="undetermined" and reviewed_completion(store,old)
            if old["state"] != "ineffective" and not reviewed_uncertain:
                fail("strategy_pending", "实质相同的返工尚未对账，不能重复派发", category="submission_unknown", evidence={"strategy": fp, "owner": old["owner"]})
            allowed = random_retry or {}
            if not allowed.get("reason") or old["attempts"] >= 1 + allowed.get("max_retries", 0):
                if reviewed_uncertain:fail("strategy_review_retry_limit","生成和审片已完成，但结论不确定；相同策略的有限重试额度不足",category="review_inconclusive",evidence={"strategy":fp,"attempts":old['attempts']})
                fail("strategy_ineffective", "该实质策略已失败；换seed、版本或任务名不能重新消费预算", evidence={"strategy": fp, "attempts": old["attempts"], "prior": json.loads(old["detail"])})
            store.db.execute("UPDATE repair_strategies SET owner=?,state='claimed',attempts=attempts+1,detail=?,updated=? WHERE strategy_id=?", (decision, canonical({"payload": payload, "rationale": rationale, "random_retry": allowed}), time.time(), key))
        elif not old:
            store.db.execute("INSERT INTO repair_strategies VALUES(?,?,?,?,?,?,?,?,?,?)", (key, project, origin(shot), fp, decision, "claimed", 1, canonical({"stage": stage, "problems": problems, "payload": payload, "rationale": rationale}), None, time.time()))
        # The reservation uses this same transaction. A denied budget rolls
        # back a new claim (or retry) and a duplicate never reserves anything.
        if reserve is not None:
            reserve()
    return fp


def outcome(store, project, jid, verdict, assessment):
    job = store.get(jid)
    fp = job["payload"].get("strategy_fingerprint")
    owner=job["payload"].get("director_decision",job["payload"].get("casting_decision"))
    if not fp:
        with store.lock:
            events=[json.loads(r[0]) for r in store.db.execute("SELECT detail FROM events WHERE job_id=? ORDER BY event_id DESC",(jid,))]
        event=next((e for e in events if e.get("type")=="director_strategy"),None)
        if not event:return
        fp=event["strategy_fingerprint"];owner=event["decision"]
    state = "effective" if verdict["decision"] == "pass" else "ineffective" if verdict["decision"] == "rework" else "undetermined"
    with store.lock, store.db:
        store.db.execute("UPDATE repair_strategies SET state=?,outcome=?,updated=? WHERE project=? AND fingerprint=? AND owner=?", (state, canonical({"candidate_id": jid, "output_sha256": assessment["binding"]["output_sha256"], "assessment": assessment["token"], "verdict": verdict}), time.time(), project, fp, owner))
