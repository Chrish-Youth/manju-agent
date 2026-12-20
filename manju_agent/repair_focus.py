"""Compile verified repair targets and carry their timing through the actual media chain."""
from .diagnostics import fail
from .director_actions import CAUSES
from .util import canonical

VERSION = "directed-repair-v2"


def targets(shot, issues, duration=None):
    """Free-form model evidence, proposals and human notes never become instructions."""
    cast = {c.character_id for c in shot.characters}
    props = set(shot.prop_ids)
    result = {}
    for issue in issues:
        code = issue["code"]
        character, prop = issue.get("character_id"), issue.get("prop_id")
        if (character and character not in cast) or (prop and prop not in props):
            fail("visual_unknown_subject", "返工目标未绑定到当前分镜", category="review_inconclusive")
        value = {"code": code}
        if code == "wrong_scene_prop":
            value["scene_id"] = shot.scene_id
            value["props"] = [prop] if prop else sorted(props)
        if character or code in {"identity_mismatch", "missing_subject", "wrong_state", "motion_drift"}:
            value["characters"] = [character] if character else sorted(cast)
        if duration is not None and issue.get("at_seconds") is not None:
            # Review times are segment-local. make_clip starts at source frame
            # zero and upscale preserves timing. Never add the episode offset.
            start = issue["at_seconds"]
            end = issue["end_seconds"] if issue.get("end_seconds") is not None else start
            if not 0 <= start <= end <= duration:
                fail("repair_window_unmapped", "问题位置超出原视频时长，不能推断其他修正时刻",
                     category="review_inconclusive")
            value.update(at_seconds=start, end_seconds=end)
        result[canonical(value)] = value
    return [result[key] for key in sorted(result)]


def intent(shot, verdict, recipe, duration=None):
    selected = [i for i in verdict["issues"] if i["code"] in CAUSES[recipe]]
    if not selected:
        fail("director_recipe_without_cause", "修正方案没有对应的已核验问题")
    return {"recipe": recipe, "targets": targets(shot, selected, duration)}


def instructions(shot, focus, references):
    """H3 uses English body text. Refer to objects by frozen, schema-checked IDs."""
    directions = []
    continuity = shot.continuity
    cast = {c.character_id:c.outfit_id for c in shot.characters}
    for target in focus["targets"]:
        parts = []
        if "at_seconds" in target:
            start, end = target["at_seconds"], target["end_seconds"]
            when = f"around {start:g} seconds" if start == end else f"from {start:g} to {end:g} seconds"
            parts.append(f"Focus {when} and maintain continuity on both sides")
        if "scene_id" in target:
            if continuity and continuity.end.scene_id != shot.scene_id:
                parts.append("follow only the prescribed scene change from " + shot.scene_id + " to " + continuity.end.scene_id)
            else:
                parts.append("retain the specified setting " + shot.scene_id)
        for cid in target.get("characters", []):
            text = "track character " + cid
            if cast[cid]:
                text += " in the assigned starting outfit " + cast[cid]
                if continuity:
                    end = continuity.end.outfits.get(cid)
                    if end and end != cast[cid]:
                        text += " with only the prescribed transition to " + end
            parts.append(text)
        for pid in target.get("props", []):
            text = "track the original prop " + pid
            if continuity:
                start = continuity.start.prop_owners.get(pid)
                end = continuity.end.prop_owners.get(pid)
                if start and end:
                    if start == end:
                        text += " with the assigned owner " + start + " at both endpoints"
                    else:
                        text += " through the prescribed transfer from " + start + " to " + end
                elif start:
                    text += " initially held by " + start
                elif end:
                    text += " held at the end by " + end
                if pid in continuity.start.prop_states and pid in continuity.end.prop_states:
                    if continuity.start.prop_states[pid] != continuity.end.prop_states[pid]:
                        text += " with only the specified change in its physical state"
                    else:
                        text += " preserving its specified physical state"
            parts.append(text)
        ids = set(target.get("props", [])) | set(target.get("characters", []))
        if target.get("scene_id"):
            ids.add(target["scene_id"])
        ids.update(cid+"/"+cast[cid] for cid in target.get("characters", []) if cast[cid])
        labels = [r["label"] for r in references if r.get("target_id") in ids]
        if labels:
            parts.append("use the already assigned references " + ", ".join(labels))
        if parts:
            directions.append(". ".join(parts) + ".")
    if not directions:
        return ""
    return (" " + " ".join(directions) +
            " Preserve the original action, endpoint poses and timing. Allow only the scripted state changes."
            " Object identifiers are tracking labels and must never appear as captions.")


def manual_target(item):
    """Only a validated selection enters review. Neither notes nor model prose are instructions."""
    reason = item["reason"]
    target = {"code":reason["code"]}
    obj = reason.get("object_id")
    if obj:
        target["characters" if obj in item["review_characters"] else "props"] = [obj]
    elif reason["code"] in {"identity_mismatch","missing_subject","wrong_state","motion_drift"}:
        target["characters"] = item["review_characters"]
    if reason["code"] == "wrong_scene_prop":
        target["scene_id"] = item["payload"]["context"]["requirements"]["scene_id"]
    if "at_seconds" in reason:
        target.update(at_seconds=reason["at_seconds"], end_seconds=reason.get("end_seconds",reason["at_seconds"]))
    if "region" in reason:
        target["region"] = reason["region"]
    return target


def manual_checks(store, project, shot, stage=None):
    if not shot.rework_decision:
        return []
    from .human_review import _valid_decision
    record = store.assessment(shot.rework_decision)
    human = (record or {}).get("evidence", {}).get("human_review", {})
    check = human.get("policy", {}).get("recheck", {})
    if (not record or record["token"] != shot.rework_decision
            or check.get("project") != project or check.get("shot") != shot.shot_id
            or not _valid_decision(record, "reject", "rejected_manual")):
        fail("director_final_repair_stale","人工返工定位与原退回记录不符，请核对原始证据",category="review_inconclusive")
    origin = check["stage"]
    if stage and stage != origin:
        if origin in {"image","tail"} or stage not in {"clip","export"} and not (origin=="video" and stage=="upscale"):
            return []
    return [check["target"]]


def review_targets(d, store, shot, job, stage):
    feedback = manual_checks(store, d.plan.project_id, shot, stage)
    if stage not in {"video", "upscale", "clip", "export"}:
        return feedback
    if stage == "export":
        job = store.get(d.report["shot_results"][shot.shot_id]["clip_job"])
    local = job["payload"].get("repair_checks", []) if job["kind"] == "clip" else []
    if job["kind"] == "clip":
        if not job["payload"]["is_video"]:
            return feedback
        job = store.get(job["payload"]["source_job"])
    if job["kind"] == "upscale":
        local = local + job["payload"].get("repair_checks", [])
        job = store.get(job["payload"]["source_job"])
    checks = local + job["payload"].get("repair_checks", [])
    return checks + [t for t in feedback if t not in checks]


def windows(coverage, checks):
    """Return the actual local indices, including both immediate neighbors."""
    timed = [target for target in checks if "at_seconds" in target]
    if not timed:
        return []
    from .visual_audit import MAX_SUBJECT_FRAMES
    fps = coverage["fps"]
    points = {round(p["relative_at"]*fps):p["index"] for p in coverage["points"]}
    if len(points) > MAX_SUBJECT_FRAMES or any(
            t["code"] == "identity_mismatch" and not t.get("characters") for t in timed):
        fail("repair_window_unmapped", "当前证据无法逐人覆盖争议位置，停止返工", category="review_inconclusive")
    last = max(points)
    result = []
    for target in timed:
        start, end = target["at_seconds"], target["end_seconds"]
        first, final = min(last, round(start*fps)), min(last, round(end*fps))
        required = {first, final, min(last, round((start+end)*fps/2)), max(0,first-1), min(last,final+1)}
        if end > coverage["duration"] or not required <= points.keys():
            fail("repair_window_unmapped", "无法在当前帧数和时长内核对问题区间及相邻帧，未扩大采样额度",
                 category="review_inconclusive", evidence={"target":target, "missing_frames":sorted(required-points.keys())})
        result.append({"target":target, "required_indices":sorted(points[n] for n in required)})
    return result


def validate_coverage(verdict, coverage, checks):
    """A sampled endpoint elsewhere cannot testify about the repaired interval."""
    if not checks or verdict.decision != "pass":
        return
    by_name = {c.category: set(c.frame_indices) for c in verdict.checks if c.status == "pass"}
    subjects = {s.character_id:s for s in verdict.subjects}
    for window in windows(coverage, checks):
        target = window["target"]
        required = set(window["required_indices"])
        names = ["continuity"]
        if target.get("props"):
            names.append("props")
        if target.get("scene_id"):
            names.append("scene")
        def covered(cid):
            subject = subjects.get(cid)
            if not subject or not required.issubset(subject.frame_indices):
                return False
            if target["code"] != "identity_mismatch":
                return True
            faces = [subject.face_comparison, *getattr(subject, "additional_face_comparisons", ())]
            return (subject.identity == "match" and subject.visibility == "face_visible"
                    and any(f and f.observability == "clear" and f.frame_index in required for f in faces))
        if (any(not required <= by_name.get(name, set()) for name in names)
                or not all(covered(cid) for cid in target.get("characters", []))):
            fail("repair_window_unchecked", "复审没有覆盖原问题位置、相邻帧或对应对象，不能自动采用",
                 category="review_inconclusive", evidence={"validation_errors":[window]})


def check_sampling(settings, shot, duration, checks, fps):
    from .sampling import choose
    for rate in {fps, settings.media.fps}:
        coverage = choose(duration, rate, settings.quality.video_sampling, action=shot.action,
                          issues=[dict(t, repair=True) for t in checks])
        windows(coverage, checks)


def check_capacity(d, shot, obs, duration, checks):
    """Do not pay for a repair if its required recheck cannot fit the frozen policy."""
    from .util import AgentError
    if not any("at_seconds" in t for t in checks):
        return
    checked = d.store.assessment(obs["evidence_ids"][0])
    fps = checked["evidence"]["coverage"]["fps"]
    try:
        check_sampling(d.production_settings, shot, duration, checks, fps)
    except AgentError as exc:
        fail("review_conflict", str(exc), category="review_inconclusive",
             evidence={"assessment":checked,"verdict":checked["evidence"]["verdict"], "coverage":exc.problem})
