"""Local re-framing keeps the verified source, timebase, audio and output geometry."""
import json
from pathlib import Path

from .acceptance import output_sha
from .diagnostics import fail
from .repair_focus import targets
from .util import digest


def visible_size(metrics, media):
    ratio = (media["width"] * metrics["height"]) / (media["height"] * metrics["width"])
    return min(1, ratio), min(1, 1 / ratio)


def placement(visible, boxes):
    """Find the closest feasible center for the complete cast without padding or zoom."""
    if not boxes or not all(boxes):
        return None
    result = []
    for axis, extent in enumerate(visible):
        if extent == 1:
            result.append(.5)
            continue
        left = min(b[axis] for b in boxes)
        right = max(b[axis+2] for b in boxes)
        lo, hi = max(0, right-extent), min(1-extent, left)
        if hi < lo:
            return None
        position = min(hi, max(lo, (left+right-extent)/2))
        result.append(round(position/(1-extent), 8))
    return result


def conflict(checked, message):
    fail("review_conflict", message, category="review_inconclusive",
         evidence={"assessment":checked, "verdict":checked["evidence"]["verdict"]})


def same_defects(issues, other, fps):
    def match(a, b):
        if any(a.get(k) != b.get(k) for k in ("code", "character_id", "prop_id")):
            return False
        for key in ("at_seconds", "end_seconds"):
            t, u = a.get(key), b.get(key)
            if t != u and (t is None or u is None or abs(t-u) > 1/fps):
                return False
        return True
    return all(any(match(a, b) for b in other) for a in issues)


async def diagnose(d, shot, source, stage, checked):
    """Confirm the defect on the actual input before changing an ambiguous producer."""
    sid = shot.shot_id
    clip_id = source if stage == "clip" else d.report["shot_results"][sid]["clip_job"]
    base = d.store.get(clip_id)["payload"]
    if base.get("crop_position"):
        conflict(checked, "调整裁剪后仍有问题，不能重复同一裁剪或推断原片有误")
    origin = d.store.get(base["source_job"])
    metrics = d.p.media.video_metrics(Path(origin["result"]["path"]))
    visible = visible_size(metrics, base["media"])
    upstream = "upscale" if origin["kind"] == "upscale" else "video"
    if visible == (1,1) and upstream == "video":
        return False
    verdict = checked["evidence"]["verdict"]
    issues = verdict["issues"]
    checks = targets(shot, issues, base["duration"])
    extra = {"source_diagnosis":{"stage":stage, "assessment":checked["token"],
                                "visible_size":list(visible), "targets":checks}}
    if origin["payload"].get("repair_intent", {}).get("recipe") == "retry_upscale":
        conflict(checked, "放大返工后仍有争议，不再重复同一方案")
    async def inspect(job_id, level):
        from .director_review import evidence_limit
        from .util import AgentError
        if not evidence_limit(d, level):
            conflict(checked, "未授权补证，无法确认问题由原片、放大或裁剪引入")
        try:
            return await d.review(d.p, d.plan, shot, job_id, level, supplement=1, context_extra=extra)
        except AgentError as exc:
            if exc.problem["code"] == "evidence_review_limit":
                conflict(checked, "原片补证次数已用完，保留当前版本供复核")
            raise

    result, proof = await inspect(origin["job_id"], upstream)
    codes = {i["code"] for i in issues}
    if result["decision"] == "rework":
        if not same_defects(issues, result["issues"], metrics["fps"]):
            conflict(checked, "补证发现的问题对象或时段不同，不能直接归因")
        if upstream == "video":
            return False
        before = origin["payload"]["source_job"]
        original, comparison = await inspect(before, "video")
        if original["decision"] == "rework" and same_defects(issues, original["issues"], metrics["fps"]):
            return False
        if original["decision"] != "pass" or codes != {"distortion"}:
            conflict(checked, "原片与放大输出的证据无法确定返工来源")
        await d.plan_upscale_repair(shot, source, stage, checked, origin, proof, comparison)
        return True
    if (result["decision"] != "pass" or not codes <= {"missing_subject", "identity_mismatch"}
            or visible == (1,1)):
        conflict(checked, "补证未能定位到具体裁剪或原片问题，保留当前版本复核")
    people = result["subjects"]
    impacted = {i.get("character_id") for i in issues} - {None}
    if not impacted:
        if len(people) != 1:
            conflict(checked, "多人同框缺少受影响的人物标识，无法自动移动裁剪")
        impacted = {people[0]["character_id"]}
    fps = proof["evidence"]["coverage"]["fps"]
    stamps = {f["index"]: f["relative_at"] for f in proof["evidence"]["frames"] if f["role"] == "result"}
    for person in people:
        if person["character_id"] not in impacted:
            continue
        box = person.get("bbox")
        if not box or all(box[a] >= (1-size)/2 and box[a+2] <= (1+size)/2 for a,size in enumerate(visible)):
            conflict(checked, "原片人物区域没有被居中裁剪切到，不能用移框代替复核")
        for issue in issues:
            at = issue.get("at_seconds")
            if at is not None and not any(abs(stamps[i]-at) <= 1/fps for i in person["frame_indices"] if i in stamps):
                conflict(checked, "原片补证未覆盖被质疑的人物和时刻")
    position = placement(visible, [p["bbox"] for p in people])
    if not position or position == [.5, .5]:
        conflict(checked, "在当前画幅内无法同时保留所有人物，未改动原片")
    evidence = {"stage":stage, "job":source, "assessment":checked["token"], "diagnosis":proof["token"]}
    intent = {"recipe":"reframe_crop", "position":position}
    decision = digest([d.plan.project_id, sid, evidence, intent])[:32]
    payload = {**base, "crop_position":position, "clip_origin":evidence,
               "repair_intent":intent, "repair_checks":checks,
               "director_decision":decision, "director_bundle":d.budget.bundle_key(decision)}
    d.budget.claim_candidate(sid, "clip", sorted(codes), payload, decision,
                             "原片补证确认人物在居中裁剪之外，保持原时间轴和全员可见范围")
    d.report.setdefault("clip_repairs", {})[sid] = {"decision":decision, "source_job":origin["job_id"]}
    d.persist()
    return True


def replay(d, shot, base):
    if shot.clip_crop_decision:
        from .human_review import _valid_decision
        record = d.store.assessment(shot.clip_crop_decision)
        human = (record or {}).get("evidence", {}).get("human_review", {})
        policy = human.get("policy", {})
        selected = policy.get("crop_selection", {})
        if (not record or record["token"] != shot.clip_crop_decision
                or human.get("project_id") != d.plan.project_id or human.get("shot_id") != shot.shot_id
                or policy.get("redo_stage") != "clip" or not _valid_decision(record,"reject","rejected_manual")):
            fail("director_final_repair_stale","手动移框缺少有效的原片退回记录",category="review_inconclusive")
        if selected.get("source_job") == base["source_job"] and selected.get("source_sha256") == base["source_sha256"]:
            result = {**base, "clip_crop_decision":record["token"], "crop_position":selected["position"]}
            reason = policy["reason"]
            if reason.get("at_seconds") is not None:
                # The verified selection only contributes the exact position and
                # time. Free text cannot add tasks or change model instructions.
                target = {"code":"crop", "at_seconds":reason["at_seconds"],
                          "end_seconds":reason.get("end_seconds",reason["at_seconds"])}
                target_id = reason.get("object_id")
                if target_id in {c.character_id for c in shot.characters}:
                    target["characters"] = [target_id]
                if target_id in shot.prop_ids:
                    target["props"] = [target_id]
                result["repair_checks"] = [target]
            return result
    entry = d.report.get("clip_repairs", {}).get(shot.shot_id)
    if not entry or entry["source_job"] != base.get("source_job"):
        return base

    def stale():
        fail("director_final_repair_stale", "裁剪依据、原始文件或审片范围已变化，停止复用",
             category="review_inconclusive")

    with d.store.lock:
        row = d.store.db.execute("SELECT detail,fingerprint FROM repair_strategies WHERE project=? AND owner=?",
                                 (d.plan.project_id,entry["decision"])).fetchone()
    if not row:
        stale()
    payload = json.loads(row["detail"])["payload"]
    evidence = payload.get("clip_origin", {})
    if (any(payload.get(k) != v for k,v in base.items())
            or entry["decision"] != digest([d.plan.project_id,shot.shot_id,evidence,payload["repair_intent"]])[:32]
            or payload["crop_position"] != payload["repair_intent"]["position"]):
        stale()
    for key, jid in (("assessment",evidence["job"]), ("diagnosis",base["source_job"])):
        check = d.store.assessment(evidence[key])
        if (not check or digest(check["binding"]) != evidence[key] or check["binding"]["job_id"] != jid
                or check["binding"]["output_sha256"] != output_sha(d.store,jid)
                or not d.store.reusable(check["evidence"]["review_job"])):
            stale()
    return {**payload,"strategy_fingerprint":row["fingerprint"]}
