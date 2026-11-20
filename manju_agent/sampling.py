"""Deterministic bounded sampling; coverage is evidence, never all-frame assurance."""
import math
from .util import AgentError

VERSION = "temporal-sampling-v1"
RISK_WORDS = ("转头", "转身", "遮挡", "交叉", "穿过", "擦肩", "turn", "occlu", "cross")


def choose(duration, fps, policy, *, offset=0, action="", issues=()):
    if not all(math.isfinite(v) for v in (duration, fps, offset)) or duration <= 0 or fps <= 0 or offset < 0:
        raise AgentError("视频采样区间或帧率无效")
    last=max(0,duration-1/fps)
    points={}
    def add(at,reason):
        at=max(0,min(last,at))
        # Keep the local timestamp and quantize selection to actual frame grid.
        index=round(at*fps)
        points.setdefault(index,{"at":round(offset+index/fps,6),"relative_at":round(index/fps,6),"reasons":[]})["reasons"].append(reason)
    for n in range(policy.base_frames):add(last*n/(policy.base_frames-1),"baseline")
    intervals=[]
    if any(word in action.lower() for word in RISK_WORDS):
        intervals.append((last*.25,last*.75,"heuristic_turn_occlusion_crossing_timing_unknown"))
    for issue in issues:
        at=issue.get("at_seconds")
        if at is None:continue
        end=issue.get("end_seconds") if issue.get("end_seconds") is not None else at
        if not all(isinstance(v,(int,float)) and math.isfinite(v) and 0<=v<=duration for v in (at,end)) or end<at:
            raise AgentError("审查的问题区间超出本镜头时长")
        intervals.append((max(0,at-policy.risk_window_seconds),min(last,end+policy.risk_window_seconds),"observed_problem_interval"))
    # Baseline endpoints are retained; extra frames fill available capacity.
    truncated=[]
    for start,end,reason in intervals:
        for n in range(policy.interval_frames):
            at=start+max(0,end-start)*n/(policy.interval_frames-1)
            index=round(max(0,min(last,at))*fps)
            if index not in points and len(points)>=policy.max_frames:
                truncated.append({"start":start,"end":end,"reason":reason});continue
            add(at,reason)
    values=sorted(points.values(),key=lambda p:p["at"])
    for index,value in enumerate(values):value["index"]=index;value["reasons"]=sorted(set(value["reasons"]))
    return {"version":VERSION,"duration":duration,"offset":offset,"fps":fps,"points":values,
            "configured":policy.model_dump(),"intervals":[{"start":a,"end":b,"reason":r} for a,b,r in intervals],
            "uncovered_requested_intervals":truncated,"scope":"selected_frames_only","all_frames_checked":False,
            "risk_timing_basis":"heuristic_and_explicit_review_intervals_not_motion_detection"}


def extract(media, source, directory, policy, *, segment=None, action="", issues=()):
    from .media import artifact
    metrics=media.video_metrics(source)
    segment=segment or {"start":0,"duration":metrics["duration"]}
    start=segment.get("start",0);duration=segment["duration"]
    if start+duration>metrics["duration"]+2/metrics["fps"]:
        raise AgentError("采样镜头段超出实际视频")
    coverage=choose(min(duration,metrics["duration"]-start),metrics["fps"],policy,offset=start,action=action,issues=issues)
    directory.mkdir(parents=True,exist_ok=True)
    frames=[]
    for point in coverage["points"]:
        file=directory/f"frame-{point['index']:02d}.jpg"
        media.run(["-v","error","-ss",str(point["at"]),"-i",str(source),"-frames:v","1","-vf",f"scale={policy.frame_width}:-2","-q:v","3",str(file)])
        if not file.is_file():raise AgentError("视频采样未产生有效图片")
        frames.append({**point,"role":"result","transform":{"kind":"ffmpeg_sample","source_sha256":artifact(source)["sha256"],"absolute_seconds":point["at"],"relative_seconds":point["relative_at"],"frame_width":policy.frame_width,"scale":"width:-2","encoding":"JPEG q:v=3","all_frames_checked":False},**artifact(file)})
    return frames,coverage
