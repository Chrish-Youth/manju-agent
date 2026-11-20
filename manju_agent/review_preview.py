"""Local, visibly marked episode review. These products cannot be adopted.

Inputs are exact results collected from the current frozen run, never a query
for the newest asset. Missing/unverifiable work occupies its original slot.
"""
from pathlib import Path
from .util import digest, file_hash, write_json, AgentError
from .media import artifact

VERSION = "episode-review-preview-v1"


def specification(plan, store, results, pending, problems, media, *, no_voice=False):
    segments, dependencies = [], []
    offset = 0.0
    for shot in plan.shots:
        sid = shot.shot_id
        result = results.get(sid) or pending.get(sid)
        # Full receipts and timestamps remain in director/state.json. Only the
        # stable problem identity belongs in the media cache key.
        issues = [{"code":p["code"],"objects":sorted(set(p.get("objects",[])))} for p in problems if sid in p.get("objects", [])]
        valid = bool(result and result.get("clips"))
        if valid:
            valid = all(store.get(j)["project_id"] == plan.project_id and store.reusable(j) for j in result["dependencies"])
        clip = result["clips"][0] if valid else None
        if clip:
            files = {str(Path(f["path"]).resolve()): f["sha256"] for j in result["dependencies"] for f in store.get(j)["result"]["files"]}
            valid = files.get(str(Path(clip["path"]).resolve())) == file_hash(Path(clip["path"]))
        if not valid:
            clip = None
        duration = clip["duration"] if clip else round(shot.estimated_duration_seconds * media.fps) / media.fps
        state = "ready" if sid in results and valid and not issues else "pending_candidate" if clip else "placeholder"
        lines = result.get("dialogue", []) if clip and not no_voice else []
        if clip:
            dependencies.extend(result["dependencies"])
        segments.append({"shot_id": sid, "start": offset, "duration": duration, "state": state,
                         "clip": clip, "dialogue": lines, "problems": issues,
                         "audio_status": "available_not_content_checked" if lines else "absent_or_not_requested",
                         "source_sha256": file_hash(Path(clip["path"])) if clip else None})
        offset += duration
    return {"version": VERSION, "snapshot_hash": digest(plan.model_dump()), "media": media.model_dump(),
            "review_only": True, "adopted": False, "duration": offset, "segments": segments,
            "dependencies": sorted(set(dependencies)), "quality_status": "needs_review",
            "audio_content": "not_checked", "lip_sync": "not_checked"}


def render(media, spec, directory, title, *, simulated=False):
    clips, dialogue = [], []
    for index, segment in enumerate(spec["segments"], 1):
        clip = segment["clip"]
        if clip:
            if file_hash(Path(clip["path"])) != segment["source_sha256"]:
                raise AgentError("审片预览源文件已改变，请恢复制作重新汇总")
            clip = {**clip, "start": segment["start"]}
        else:
            path = directory / ("missing-" + str(index) + ".mp4")
            s = media.settings
            media.run(["-v", "error", "-f", "lavfi", "-i", f"color=c=0x171c23:s={s.width}x{s.height}:r={s.fps}:d={segment['duration']}", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)])
            clip = {"shot_id": segment["shot_id"], "path": str(path.resolve()), "duration": segment["duration"], "start": segment["start"]}
        clips.append(clip)
        dialogue.extend({**d, "start": segment["start"] + d["start"], "end": segment["start"] + d["end"]} for d in segment["dialogue"])
    result = media.export(clips, dialogue, directory, title, simulated=simulated, review=spec)
    manifest = directory / "review-preview.json"
    write_json(manifest, {**spec, "output": artifact(Path(result["path"]))})
    result.update(review_only=True, adopted=False, result_state="needs_review", files=result["files"] + [artifact(manifest)])
    return result
