"""Deterministic task requirements, actual-file validation and input evidence."""
from pathlib import Path
from .diagnostics import fail
from .util import file_hash, digest
from .character_lock import shot_context, input_map, reference_prompt
from .story import shot_facts


def requirements(plan, shot, stage):
    value={"version": "task-contract-v1", "stage": stage, "shot_id": shot.shot_id,
            "cast": shot_context(plan, shot), "facts": shot_facts(plan, shot),
            "characters": [c.model_dump() for c in shot.characters], "scene_id": shot.scene_id,
            "props": shot.prop_ids, "aspect_ratio": plan.aspect_ratio}
    if shot.text_requirements:value["text_requirements"]=shot.text_requirements
    return value


def validate_targets(plan, shot, items):
    cast = {c.character_id for c in shot.characters}
    outfits = {c.outfit_id for c in shot.characters}
    if not plan.character_lock_enabled and not plan.story_facts:
        # Older plans allowed a named reference on an empty establishing shot.
        # Retain that behavior, explicitly reported as legacy/not analyzed.
        cast = {c.character_id for c in plan.characters}
        outfits = {o.outfit_id for c in plan.characters for o in c.outfits}
    for item in items:
        target, purpose = item.get("target_id"), item.get("purpose")
        if not target: continue  # Unassigned composition inputs remain explicit.
        allowed = cast if purpose == "character" else outfits if purpose == "outfit" else {shot.scene_id} if purpose == "scene" else set(shot.prop_ids) if purpose == "prop" else {shot.shot_id} if purpose == "end_frame" else None
        if allowed is not None and target not in allowed:
            fail("reference_wrong_target", "参考绑定到本镜头之外的人物、服装、场景或道具", objects=[shot.shot_id, item["asset_id"], target])


def image_contract(plan, shot, workflow, items, prompt, *, stage="image"):
    validate_targets(plan, shot, items)
    if items:
        workflow.require_reference_count(len(items))
    elif plan.character_lock_enabled and shot.characters and plan.production_strategy != "autonomous":
        fail("identity_reference_missing", "有角色的锁定镜头缺少实际身份输入", objects=[shot.shot_id])
    prompt = reference_prompt(plan, shot, prompt, items, stage=stage)
    return {"requirements": requirements(plan, shot, stage), "reference_input_map": input_map(plan, shot, items),
            "prompt": prompt, "workflow_hash": workflow.hash}


def validate_video(plan, shot, workflow, items, duration, settings, *, voice_active=False):
    import math
    validate_targets(plan, shot, items)
    if not math.isfinite(duration) or duration <= 0 or duration > settings.comfyui.max_video_seconds:
        fail("video_duration", "动态镜头时长超出预算", objects=[shot.shot_id])
    if settings.comfyui.megapixels > .98:
        fail("video_resolution", "H3 生成像素预算超过0.98MP", objects=[shot.shot_id])
    if voice_active and shot.native_audio != "mute" and not shot.allow_native_dialogue:
        fail("native_audio_conflict", "外置对白与 H3 不可分离原声可能重复，需静音或明确允许混用", objects=[shot.shot_id])
    if shot.video_mode == "ref2va":
        workflow.require("ref2va")
        images = sum(i["media_type"] == "image" for i in items)
        videos = sum(i["media_type"] == "video" for i in items)
        if not 1 <= images <= 8 or videos > 2 or len(items) != images + videos:
            fail("video_reference_capacity", "Ref2VA 需要1–8张图片和最多2段动作视频，不允许音频输入", objects=[shot.shot_id])
        for prefix, count in (("reference", images), ("motion", videos)):
            workflow.require_media_slots(prefix, count)
    elif shot.video_mode == "first_last":
        workflow.require("first_last")
    else:
        workflow.require_media_slots("first_frame", 1, numbered=False)


def actual_files(media):
    items = []
    for semantic, path in media:
        path = Path(path)
        if not path.is_file():
            fail("input_file_missing", "实际提交文件不存在", objects=[semantic])
        items.append({"semantic": semantic, "path": str(path.resolve()), "sha256": file_hash(path)})
    return items


def verify_files(items):
    for item in items:
        path = Path(item["path"])
        if not path.is_file() or file_hash(path) != item["sha256"]:
            fail("input_file_changed", "实际输入文件在编译后被修改", objects=[item["semantic"]])


def verify_uploaded_graph(workflow, graph, uploads):
    from .workflows import ancestor_graph
    reachable = ancestor_graph(graph, workflow.target)
    for item in uploads:
        bindings = workflow.manifest["bindings"].get(item["semantic"], [])
        if not bindings or any(b["node_id"] not in reachable or graph[b["node_id"]]["inputs"].get(b["input_name"]) != item["uploaded_name"] for b in bindings):
            fail("submitted_media_mapping", "上传文件没有进入登记的实际执行图输入", category="execution_mapping", objects=[item["semantic"]])
