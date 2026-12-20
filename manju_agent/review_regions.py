"""Bind supplemental crops to verified observations, never a mutable list position."""
from pathlib import Path

from PIL import Image

from .diagnostics import fail
from .media import artifact
from .review_contracts import scope_hash
from .util import digest, read_json


def catalog(frames):
    def entry(frame):
        item = {k: frame.get(k) for k in ("index", "at", "relative_at", "role", "source_index")}
        if frame.get("character_id"):
            item.update(character_id=frame["character_id"], original_index=frame["transform"]["original_index"])
        return item
    return [entry(f) for f in frames]


def conflict(origin, message):
    fail("review_conflict", message, category="review_inconclusive",
         evidence={"assessment": origin["assessment"], "unmapped_regions": origin["regions"]})


def bind(store, payload):
    """Rebuild from the hashed input, stored result and its actual frame manifest."""
    ctx = payload["context"]
    dispute = ctx.get("review_disagreement", {})
    token = dispute.get("clip_assessment") if dispute else ctx.get("supplement_source")

    def stale():
        fail("review_region_stale", "原审片回执、人物、时间窗或采样文件已改变，不能沿用局部框",
             category="review_inconclusive")

    if not token:
        if dispute:
            stale()
        return
    checked = store.assessment(token) or {}
    binding = checked.get("binding", {})
    evidence = checked.get("evidence", {})
    rid = evidence.get("review_job")
    source = store.get(payload["source_job"])
    if (digest(binding) != token or checked.get("status") not in {"needs_review", "review_conflict"}
            or checked.get("actor") != "vision_reviewer" or binding.get("input_hash") != source["input_hash"]
            or binding.get("scope") != ctx["stage"] + "_visual"
            or binding.get("job_id") != payload["source_job"] or binding.get("output_sha256") != payload["source_sha256"]
            or not rid or not store.reusable(rid)):
        stale()
    job = store.get(rid)
    old, result = job["payload"], job["result"]
    if (job["kind"] != "director_review" or job["input_hash"] != digest(old)
            or job["project_id"] != source["project_id"]
            or job["logical_id"] != ctx["requirements"]["shot_id"] + "_" + ctx["stage"]
            or digest(old["context"]) != binding["requirements_hash"] or digest(old["policy"]) != binding["policy_hash"]
            or scope_hash(payload) != scope_hash(old) or result["verdict"] != evidence["verdict"]
            or result["frames"] != evidence["frames"] or ctx["prior_issues"] != result["verdict"]["issues"]
            or (dispute and dispute["subjects"] != result["verdict"]["subjects"])):
        stale()
    report = read_json(Path(result["path"]))
    if (report["source_sha256"] != payload["source_sha256"] or report["frames"] != result["frames"]
            or report["verdict"] != result["verdict"]):
        stale()

    originals = {f["index"]: {k: f[k] for k in ("index", "sha256", "at", "relative_at")}
                 for f in result["frames"] if f["role"] == "result"}
    regions = []
    origin = {"assessment": token, "source_sha256": payload["source_sha256"], "segment": ctx.get("segment"),
              "frames": list(originals.values()), "regions": regions}
    for subject in result["verdict"]["subjects"]:
        face = subject.get("face_comparison") or {}
        required = bool(dispute and subject["identity"] == "mismatch")
        if not required and subject["identity"] not in {"uncertain", "mismatch"}:
            continue
        index, box = face.get("frame_index"), face.get("face_bbox")
        if not box and len(subject["frame_indices"]) == 1 and not required:
            index, box = subject["frame_indices"][0], subject.get("bbox")
        if not box and not required:
            continue
        if not box or index not in originals or index not in subject["frame_indices"]:
            conflict(origin, "角色局部框无法定位到原始画面，保留待核验状态")
        regions.append({"character_id": subject["character_id"], "original_index": index,
                        "box": box, "required": required})
    if dispute:
        disputed = {i["character_id"] for i in ctx["prior_issues"] if i.get("character_id")}
        required = {r["character_id"] for r in regions if r["required"]}
        if not required or not disputed <= required:
            conflict(origin, "缺少被质疑角色的明确脸框，不能替换为其他区域")
    if len(originals) + len(regions) > payload["policy"]["sampling"]["max_frames"]:
        conflict(origin, "采样额度不能同时保留原帧及各人物局部证据，未增加调用")
    ctx["region_evidence"] = origin


def add_crops(frames, directory, capacity, origin):
    matched = {}
    if origin:
        for old in origin["frames"]:
            matches = [f for f in frames if f["role"] == "result"
                       and all(old[k] == f[k] for k in ("at", "relative_at", "sha256"))]
            if len(matches) != 1:
                conflict(origin, "无法在原片同一时刻核实原始像素，保留争议")
            matched[old["index"]] = matches[0]
    regions = (origin or {}).get("regions", [])
    targets = [(matched[r["original_index"]], r) for r in regions]
    if not targets:
        # Generic overview crops for unclear evidence have no subject/face attribution.
        targets = [(f, None) for f in frames[:capacity-len(frames)]]
    for item, region in targets:
        if len(frames) >= capacity:
            conflict(origin, "采样额度不足以核对全部区域")
        with Image.open(item["path"]) as source:
            w, h = source.size
            if region:
                left, top, right, bottom = region["box"]
                pixels = [max(0, int((left-.05)*w)), max(0, int((top-.05)*h)),
                          min(w, int((right+.05)*w)), min(h, int((bottom+.05)*h))]
            else:
                pixels = [int(w*.15), 0, int(w*.85), int(h*.75)]
            target = directory / f"crop-{len(frames)}.jpg"
            source.crop(pixels).convert("RGB").save(target)
        transform = {"kind": "crop", "source_sha256": item["sha256"], "source_size": [w, h],
                     "crop_pixels": pixels, "output_encoding": "Pillow JPEG default"}
        crop = {"index": len(frames), "role": "detail_crop", "source_index": item["index"],
                "at": item["at"], "relative_at": item["relative_at"], "transform": transform, **artifact(target)}
        if region:
            crop["character_id"] = region["character_id"]
            transform.update(original_index=region["original_index"], assessment=origin["assessment"],
                             media_sha256=origin["source_sha256"], segment=origin["segment"])
        frames.append(crop)


def validate_regions(verdict, frames, origin):
    if not origin or verdict.decision != "pass":
        return
    subjects = {s.character_id: s for s in verdict.subjects}
    for region in origin["regions"]:
        if not region["required"]:
            continue
        cid = region["character_id"]
        subject = subjects[cid]
        crop = next((f for f in frames if f.get("character_id") == cid
                     and f["transform"].get("original_index") == region["original_index"]), None)
        comparison = subject.face_comparison
        if (not crop or subject.visibility != "face_visible" or subject.identity != "match"
                or not comparison or comparison.observability != "clear"
                or comparison.frame_index not in {crop["index"], crop["source_index"]}):
            conflict(origin, "补审未在争议原帧或该人物对应局部给出清晰同脸证据")
        if comparison.frame_index == crop["source_index"]:
            a, b = comparison.face_bbox, region["box"]
            if not a or any(a[axis] >= b[axis+2] or b[axis] >= a[axis+2] for axis in (0,1)):
                conflict(origin, "同一帧中补审引用的脸框不在该角色争议区域")
