"""Episode admission and delivery constraints shared by the shot workers."""
from __future__ import annotations

import json
import math
from threading import Lock

from .diagnostics import fail
from .tts import tts_payload, voice_for, reusable_voice
from .util import digest


def shot_duration(seconds, fps, dynamic):
    """Use the renderer's frame grids for estimates and actual dialogue alike."""
    seconds = math.ceil(seconds * fps - 1e-8) / fps
    if dynamic:
        from .h3 import timing
        seconds = timing(seconds)[1]
    return seconds


def dialogue_times(lines, media, lengths):
    """One local clock for admission, acting, subtitles and mixing."""
    cursor = 0.0
    for index, line in enumerate(lines):
        delay = line.pause_before_seconds
        if delay is None:
            delay = media.dialogue_gap_seconds if index else media.dialogue_lead_seconds
        start = cursor + delay
        cursor = start + lengths[line.line_id]
        yield line, start, cursor


def timed_duration(shot, media, line_times, dynamic):
    voice_end = line_times[-1][2] + media.dialogue_tail_seconds if line_times else 0
    return shot_duration(max(shot.estimated_duration_seconds, voice_end), media.fps, dynamic)


def timeline(plan, settings, cached, *, static_only, with_voice, cloud=False):
    media = settings.media
    durations = {}
    dialogue = {line.line_id: line for line in plan.dialogue}
    for shot in plan.shots:
        lines = [dialogue[lid] for lid in shot.dialogue_ids] if with_voice else []
        line_times = list(dialogue_times(lines, media, {line.line_id: cached.get(line.line_id, 0) for line in lines}))
        dynamic = not cloud and not static_only and shot.workflow_kind != "text_to_image"
        durations[shot.shot_id] = timed_duration(shot, media, line_times, dynamic)
    return durations


def check_timeline(limit, durations):
    return check_duration(limit, [{"shot_id": sid, "duration": t} for sid, t in durations.items()])


def check_duration(limit, clips, *, measured=None):
    """Apply the hard ceiling independently of the timeline/encoder drift check."""
    durations = [c["duration"] for c in clips]
    actual = math.fsum(durations) if measured is None else measured
    if (not durations or not math.isfinite(actual) or actual <= 0 or
            any(not math.isfinite(t) or t <= 0 for t in durations)):
        fail("episode_duration_invalid", "成片或镜头时长无效，不能交付", category="execution_mapping")
    if actual > limit + 1e-9:
        fail("episode_duration_budget",
             f"整集{'实测' if measured is not None else '合成前'}时长 {actual:.3f} 秒，"
             f"超过上限 {limit:g} 秒。已保留镜头和完整对白，请核对时间线。",
             objects=[c["shot_id"] for c in clips], actions=["inspect_timeline", "edit_plan"],
             evidence={"actual_seconds": actual, "max_project_seconds": limit,
                       "measured": measured is not None,
                       "clips": [{"shot_id": c["shot_id"], "duration": c["duration"]} for c in clips]})
    return actual


class VoiceUsage:
    """One meter per top-level production invocation, including splits and re-exports."""

    def __init__(self):
        self.lock = Lock()
        self.attempts = {}

    @property
    def used(self):
        with self.lock:
            return sum(self.attempts.values())

    def admit(self, budget, key, line_id, characters, limit, *, recovering=False):
        # No worker may enter dispatch between checking the shared total and
        # reserving its model slot. A denied slot must not consume characters.
        with self.lock:
            if recovering or key in self.attempts:
                return
            used = sum(self.attempts.values())
            if used + characters > limit:
                fail("episode_tts_budget", f"本轮配音已派发 {used} 字，再生成 {characters} 字会超过 {limit} 字上限",
                     objects=[line_id], actions=["inspect_budget", "edit_plan"],
                     evidence={"used": used, "additional": characters, "limit": limit})
            budget.reserve(key, {"model": 1})
            self.attempts[key] = characters


def voice_recovery(store, project, key, job):
    if not job or job["state"] not in {"unknown", "running", "queued", "submitting", "validating"}:
        return None
    folder = store.path.parent.parent / "projects" / project / "assets" / key / f"attempt-{job['attempts']}"
    return "receipt" if (folder / "provider-result.json").is_file() else "unknown"


def voice_demand(store, settings, plan, simulated):
    """Match the actual TTS payload, including voice, version and endpoint."""
    pending, reused, recovering, unknown = {}, {}, [], []
    for line in plan.dialogue:
        voice = "offline-tone" if simulated else voice_for(settings, plan, line)
        payload = tts_payload(settings, line.text, voice, line.emotion, line.generation, simulated)
        key = digest([plan.project_id, "tts", line.line_id, digest(payload)])[:32]
        with store.lock:
            job = store.db.execute("SELECT state,attempts FROM jobs WHERE job_id=?", (key,)).fetchone()
        state = None if simulated else voice_recovery(store, plan.project_id, key, job)
        if state:
            (recovering if state == "receipt" else unknown).append(line.line_id)
            continue
        saved = store.get(key) if job and store.reusable(key, invalidate=False) else None
        if not saved and not simulated:
            saved = reusable_voice(store, payload, exclude=key)
        if saved:
            reused[line.line_id] = saved["result"]["duration"]
        else:
            pending[line.line_id] = len(line.text)
    return pending, reused, recovering, unknown


def possible_reuse(store, settings, plan, needed, simulated, *, cloud=False):
    """Exclude known mismatches. Final cache validation stays with the worker."""
    from .character_lock import shot_context
    from .workflows import Workflow
    shots = {s.shot_id: s for s in plan.shots}
    snapshot = digest(plan.model_dump())
    workflows = {}
    with store.lock:
        rows = store.db.execute(
            "SELECT kind,logical_id,payload,job_id,state FROM jobs WHERE project_id=? AND state IN "
            "('succeeded','submitting','running','queued','validating','unknown')", (plan.project_id,)).fetchall()
    possible, exports = set(), set()
    for row in rows:
        kind, target = row["kind"], row["logical_id"]
        if kind == "export" and json.loads(row["payload"]).get("snapshot_hash") == snapshot:
            exports.add(row["job_id"])
        if kind != "look_candidate" and (kind, target) not in needed:
            continue
        payload = json.loads(row["payload"])
        if kind == "image":
            shot = shots[target]
            expected = {"seed":shot.seed, "generation":shot.generation, "prompt":shot.positive_prompt,
                        "aspect_ratio":plan.aspect_ratio, "megapixels":settings.comfyui.megapixels,
                        "service":settings.comfyui.base_url, "simulated":simulated,
                        "locked_cast":shot_context(plan,shot)}
            if cloud:
                expected.pop("megapixels")
                expected.pop("service")
                expected["provider"] = "aliyun"
            if any(payload.get(k) != v for k,v in expected.items()):
                continue
            if not simulated and not cloud:
                route = (settings.comfyui.reference_image_workflow if shot.image_route == "reference"
                         else settings.comfyui.image_workflow)
                if route not in workflows:
                    workflows[route] = Workflow(settings.local_path(store.path.parent.parent, route)).hash
                if payload.get("workflow_hash") != workflows[route]:
                    continue
            if row["state"]=="succeeded" and not store.reusable(row["job_id"], invalidate=False):
                continue
        elif kind == "end_frame_asset":
            ref = shots[target].end_frame
            if not ref or not any(r["asset_id"]==ref.asset_id and r["version"]==ref.version
                                  for r in payload.get("reference", [])):
                continue
        elif kind == "end_frame" and payload.get("generation", 0) != shots[target].tail_generation:
            continue
        elif kind == "video" and payload.get("generation") != shots[target].video_generation:
            continue
        elif kind == "upscale" and payload.get("generation") != shots[target].upscale_generation:
            continue
        elif kind == "director_review":
            policy = payload.get("policy", {})
            if policy.get("model") != settings.quality.vision_model or policy.get("host") != settings.aliyun.base_url:
                continue
        elif kind in {"speech_audit", "subtitle_align"} and payload.get("model") != settings.quality.asr_model:
            continue
        possible.add((kind, target))
    for sid in shots:
        if not exports:
            possible.discard(("director_review",sid+"_export"))
        if shots[sid].clip_crop_decision and not any(
                row["kind"]=="clip" and row["logical_id"]==sid
                and json.loads(row["payload"]).get("clip_crop_decision")==shots[sid].clip_crop_decision
                for row in rows):
            possible.discard(("clip",sid))
            possible.discard(("director_review",sid+"_clip"))
        if any((kind,sid) in needed and (kind,sid) not in possible for kind in ("end_frame", "end_frame_asset")):
            for stage in ("tail", "video", "upscale", "clip", "export"):
                possible.discard(("director_review", sid+"_"+stage))
            for kind in ("video_prompt", "prompt_semantic_review", "video", "upscale"):
                possible.discard((kind, sid))
        if ("image",sid) not in possible:
            for stage in ("image","clip","export","tail","video","upscale"):
                possible.discard(("director_review",sid+"_"+stage))
            for kind in ("video_prompt","prompt_semantic_review","video","upscale","end_frame"):
                possible.discard((kind,sid))
    return possible


def resource_estimate(store, settings, plan, needed, snapshot, *, simulated, with_voice, voice_used,
                      static_only, keyframes_only, cloud=False, native=False):
    """Forecast the clean path. Reservations, never this estimate, admit real calls."""
    pending, reused, recovering, unknown = voice_demand(store, settings, plan, simulated) if with_voice else ({}, {}, [], [])
    durations = {} if keyframes_only else timeline(plan, settings, reused, static_only=static_only, with_voice=with_voice, cloud=cloud)
    if native and not keyframes_only:
        from .native_voice import durations as native_durations
        durations = native_durations(plan)
    possible = possible_reuse(store, settings, plan, needed, simulated, cloud=cloud)
    missing = needed - possible
    draws = sum(k in {"image", "end_frame", "video", "upscale"} for k, _ in missing)
    from .character_lock import single_outfit
    looks, combined = set(), set()
    for identity in plan.visual_identities:
        if not identity.reference_lock:
            member = next((c for c in plan.characters if c.visual_identity_id == identity.visual_identity_id), None)
            if member is None:
                fail("episode_identity_unbound", "视觉身份没有对应角色，请核对定妆信息", objects=[identity.visual_identity_id])
            looks.add(("look_candidate", "look_" + digest([member.character_id, None])[:16]))
            if single_outfit(plan, member):
                combined.add(member.character_id)
    for character in plan.characters:
        if character.character_id in combined:
            continue
        for outfit in character.outfits:
            if not outfit.reference_lock:
                looks.add(("look_candidate", "look_" + digest([character.character_id, outfit.outfit_id])[:16]))
    new_looks = len(looks - possible)
    reviews = sum(k == "director_review" for k, _ in missing)
    writing = sum(k in {"video_prompt", "prompt_semantic_review"} for k, _ in missing)
    speech = int(("speech_audit", "film") in missing and settings.quality.asr_max_calls > 0)
    speech += sum(kind == "subtitle_align" for kind, _ in missing)
    model = reviews + writing + speech + len(pending) + new_looks
    gpu = draws + new_looks
    available = snapshot["remaining"]
    minimum = model
    return {
        "pending_casting": len(looks), "new_casting_estimate": new_looks,
        "shot_seconds": durations, "minimum_seconds": math.fsum(durations.values()),
        "seconds_limit": settings.limits.max_project_seconds,
        "possible_existing_tasks": len(needed & possible),
        "remaining": available, "model_calls": model, "gpu_tasks": gpu,
        "model_breakdown": {"casting": new_looks, "visual": reviews, "writing": writing,
                            "tts": len(pending), "asr": speech},
        "model_shortfall": max(0, minimum - available["model"]),
        "gpu_shortfall": max(0, gpu - available["gpu"]),
        "tts_characters": sum(pending.values()), "tts_used": voice_used,
        "tts_limit": settings.aliyun.max_tts_characters_per_run,
        "tts_pending": pending, "tts_reused": list(reused), "tts_receipts": recovering, "tts_unknown": unknown,
        "tts_shortfall": max(0, voice_used + sum(pending.values()) - settings.aliyun.max_tts_characters_per_run),
    }


def enforce_resources(estimate):
    if estimate["shot_seconds"]:
        check_timeline(estimate["seconds_limit"], estimate["shot_seconds"])
    if estimate["tts_shortfall"]:
        fail("episode_tts_budget",
             f"本轮已派发 {estimate['tts_used']} 字，整集待配音 {estimate['tts_characters']} 字，"
             f"超过单次上限 {estimate['tts_limit']} 字。请核对配音预算与台词。",
             objects=list(estimate["tts_pending"]), actions=["inspect_budget", "edit_plan"], evidence=estimate)
    if estimate["model_shortfall"] or estimate["gpu_shortfall"]:
        fail("director_budget_exhausted",
             f"整集基础制作预计还需模型 {estimate['model_calls']} 次、GPU {estimate['gpu_tasks']} 次，"
             f"预留缺口分别为 {estimate['model_shortfall']} 和 {estimate['gpu_shortfall']}。补审及返工另计。",
             actions=["inspect_budget"], evidence=estimate)
