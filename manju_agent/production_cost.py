"""Image/video estimates and an on-demand summary of existing job events."""
from __future__ import annotations

import json
import math
import re
import uuid
from decimal import Decimal, ROUND_HALF_UP

from .character_lock import enable, single_outfit
from .util import AgentError

IMAGE = {"image", "image_candidate", "look_candidate", "end_frame"}
VIDEO = {"video", "video_candidate"}


def valid_cloud_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _prices(image, video):
    return {"image_yuan_per_output": image if _positive(image) else None,
            "video_yuan_per_second": video if _positive(video) else None}


def _subtotal(quantity, price):
    if quantity == 0:
        return Decimal(0)
    if quantity is None or price is None:
        return None
    return (Decimal(str(quantity)) * Decimal(str(price))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _summary(prices, images, seconds, *, repairs=0, repair_images=0, repair_seconds=0, unknown=0):
    image, video = prices["image_yuan_per_output"], prices["video_yuan_per_second"]
    stills, motion = _subtotal(images, image), _subtotal(seconds, video)
    redraw, redo = _subtotal(repair_images, image), _subtotal(repair_seconds, video)
    total = motion if images is None and seconds else None
    if stills is not None and motion is not None:
        total = stills + motion
    return {**prices, "images": images, "seconds": seconds,
            "image_cost": None if stills is None else float(stills),
            "video_cost": None if motion is None else float(motion),
            "total": None if total is None else float(total),
            "repair_cost": None if None in (redraw, redo) else float(redraw + redo),
            "repairs": repairs, "unknown": unknown}


def _looks(plan):
    # Match the director's combined portrait when only one outfit is needed.
    if not plan.character_lock_enabled:
        if plan.production_strategy == "manual":
            return 0
        plan = enable(plan)
    pending = {i.visual_identity_id for i in plan.visual_identities if not i.reference_lock}
    return len(pending) + sum(
        not outfit.reference_lock
        for c in plan.characters
        if not (c.visual_identity_id in pending and single_outfit(plan, c))
        for outfit in c.outfits
    )


def estimate(plan, seconds, static_only, *, image_yuan_per_output, video_yuan_per_second,
             request_seconds=None):
    """Before planning, only video can be estimated. Never use local H3 timing."""
    prices = _prices(image_yuan_per_output, video_yuan_per_second)
    if plan is None:
        if not _positive(seconds):
            raise AgentError("请填写有效的目标时长")
        return {"planned": False, **_summary(prices, None, 0 if static_only else seconds)}
    images = _looks(plan) + len(plan.shots)
    duration = 0
    video_requests = {}
    for shot in plan.shots:
        if static_only or shot.workflow_kind == "text_to_image":
            continue
        if shot.video_mode == "first_last" and not shot.end_frame:
            images += 1
        requested = (request_seconds or {}).get(shot.shot_id, math.ceil(shot.estimated_duration_seconds))
        if type(requested) is not int or requested < 1:
            raise AgentError("视频申请秒数应为正整数")
        duration += requested
        # A fallback from the script duration is not a preflighted video request.
        if request_seconds and shot.shot_id in request_seconds:
            cost = _subtotal(requested, prices["video_yuan_per_second"])
            video_requests[shot.shot_id] = {"seconds": requested, "video_cost": None if cost is None else float(cost)}
    return {"planned": True, **_summary(prices, images, duration), "video_requests": video_requests}


def start_round(store, project_id, *, image_yuan_per_output, video_yuan_per_second):
    """Only for a new round, including an export with no new tasks. Resume reuses its ID."""
    run_id = uuid.uuid4().hex
    store.event(None, {"type": "cloud_round", "project_id": project_id, "run_id": run_id,
                       **_prices(image_yuan_per_output, video_yuan_per_second)})
    return run_id


def _round(store, project_id, run_id):
    row = store.db.execute(
        "SELECT detail FROM events WHERE job_id IS NULL AND json_extract(detail,'$.type')='cloud_round' "
        "AND json_extract(detail,'$.project_id')=? AND (? IS NULL OR json_extract(detail,'$.run_id')=?) "
        "ORDER BY event_id DESC LIMIT 1", (project_id, run_id, run_id)).fetchone()
    return json.loads(row[0]) if row else None


def _active_round(store, project_id):
    row = store.db.execute(
        "SELECT detail FROM events WHERE job_id IS NULL AND json_extract(detail,'$.project_id')=? "
        "AND json_extract(detail,'$.type') IN ('cloud_round','cloud_round_finished') "
        "ORDER BY event_id DESC LIMIT 1", (project_id,)).fetchone()
    event = json.loads(row[0]) if row else {}
    return event.get("run_id") if event.get("type") == "cloud_round" else None


def resume_round(store, project_id, run_id=None, **rates):
    """All workers share the same price snapshot until successful delivery."""
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        active = _active_round(store, project_id)
        if run_id is not None and active != run_id:
            raise AgentError("本次云端制作已结束或不属于当前项目。")
        return active or start_round(store, project_id, **rates)


def finish_round(store, project_id, run_id):
    with store.lock, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        if _active_round(store, project_id) == run_id:
            store.event(None, {"type": "cloud_round_finished", "project_id": project_id, "run_id": run_id})


def record_submission(store, jid, run_id, *, repair=False):
    """After Store.begin, before sending. Downloads and cache hits must skip this."""
    with store.lock:
        job = store.get(jid)
        if (job["kind"] not in IMAGE | VIDEO or job["payload"].get("provider") != "aliyun"
                or job["state"] != "submitting" or not job["attempts"]
                or not run_id or _active_round(store, job["project_id"]) != run_id):
            raise AgentError("云端图像或视频任务与本次制作不匹配")
        store.event(jid, {"type": "cloud_submission", "attempt": job["attempts"], "run_id": run_id,
                          "repair": repair or job["kind"] in {"image_candidate", "video_candidate"}})


def receipt_event(store, jid, state, usage, prompt_id, *, request_id=None):
    """Called in Store.update's transaction. A provider may confirm before download."""
    if not isinstance(usage, dict) or usage.get("confirmed", state == "succeeded") is not True:
        return {}, {}
    job = store.db.execute("SELECT attempts,prompt_id,kind FROM jobs WHERE job_id=? "
                           "AND json_extract(payload,'$.provider')='aliyun'", (jid,)).fetchone()
    if not job or job["kind"] not in IMAGE | VIDEO:
        return {}, {}
    image = job["kind"] in IMAGE
    unit = "outputs" if image else "billed_seconds"
    quantity = usage.get(unit)
    if not _positive(quantity) or (image and type(quantity) is not int):
        return {}, {}
    # Sync image request IDs can deduplicate receipts but are never queryable task IDs.
    remote_id = prompt_id or job["prompt_id"]
    if image and not remote_id and valid_cloud_id(request_id):
        remote_id = request_id
    receipt = {"type": "cloud_receipt", "attempt": job["attempts"],
               "prompt_id": remote_id, "quantity": quantity}
    return receipt, {unit: quantity}


def production_cost(store, project_id, *, run_id=None):
    """Attribute each provider task to its first submission, across all revisions."""
    with store.lock:
        current = _round(store, project_id, run_id)
        if not current:
            return None
        rows = store.db.execute(
            "SELECT e.detail,j.job_id,j.kind,j.state,j.prompt_id,j.attempts FROM events e "
            "JOIN jobs j ON j.job_id=e.job_id WHERE j.project_id=? "
            "AND json_extract(e.detail,'$.type') IN ('cloud_submission','cloud_receipt') "
            "ORDER BY e.event_id", (project_id,)).fetchall()

    submissions, receipts = {}, {}
    for row in rows:
        event = json.loads(row["detail"])
        key = (row["job_id"], event["attempt"])
        if event["type"] == "cloud_submission":
            submissions.setdefault(key, (row, event))
        else:
            first = receipts.setdefault(key, event)
            if not first["prompt_id"]:
                first["prompt_id"] = event["prompt_id"]

    # A synchronous request can lack a provider ID. Its persisted attempt is unique.
    tasks = {}
    for key, (row, submission) in submissions.items():
        receipt = receipts.get(key)
        latest = row["attempts"] == submission["attempt"]
        if not receipt and (row["state"] == "failed" or not latest):
            continue
        image = row["kind"] in IMAGE
        prompt = (receipt or {}).get("prompt_id") or (row["prompt_id"] if latest else None)
        task = tasks.setdefault((image, prompt or key), {**submission, "quantity": None})
        if receipt and (image or prompt) and task["quantity"] is None:
            task["quantity"] = receipt["quantity"]

    images = repair_images = repairs = unknown = 0
    seconds = repair_seconds = Decimal(0)
    for (image, _), task in tasks.items():
        if task["run_id"] != current["run_id"]:
            continue
        if task["quantity"] is None:
            unknown += 1
            continue
        if task["repair"]:
            repairs += 1
        if image:
            images += task["quantity"]
            if task["repair"]:
                repair_images += task["quantity"]
        else:
            seconds += Decimal(str(task["quantity"]))
            if task["repair"]:
                repair_seconds += Decimal(str(task["quantity"]))
    prices = _prices(current["image_yuan_per_output"], current["video_yuan_per_second"])
    return {"run_id": current["run_id"], **_summary(prices, images, float(seconds), repairs=repairs,
            repair_images=repair_images, repair_seconds=repair_seconds, unknown=unknown)}
