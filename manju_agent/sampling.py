"""Deterministic bounded sampling; coverage is evidence, never all-frame assurance."""
import math
from .util import AgentError

VERSION = "temporal-sampling-v1"
RISK_WORDS = ("转头", "转身", "遮挡", "交叉", "穿过", "擦肩", "turn", "occlu", "cross")


def choose(duration, fps, policy, *, offset=0, action="", issues=(), retained=(), reserve=0):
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
    for position in retained:
        if position < 0 or position > duration:
            raise AgentError("补审原始位置超出当前视频")
        add(position, "retained")
    limit = policy.max_frames - reserve
    if reserve < 0 or len(points) > limit:
        raise AgentError("采样容量不足以同时保留原位置和必要的局部证据")
    intervals, requests = [], []

    def request(start, stop, reason, targets):
        intervals.append((start, stop, reason))
        requests.append([(at, reason, start, stop) for at in dict.fromkeys(targets)])

    for issue in issues:
        at = issue.get("at_seconds")
        end = issue.get("end_seconds")
        if at is None and end is None:
            continue
        if end is None:
            end = at
        if not all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= duration
                   for v in (at, end)) or end < at:
            raise AgentError("审查的问题区间超出本镜头时长")
        start, stop = max(0, at-policy.risk_window_seconds), min(last, end+policy.risk_window_seconds)
        # Never shift a reported point inward when the window crosses an endpoint.
        targets = [at, end, (at+end)/2]
        if issue.get("repair"):
            targets.extend([max(0, min(last,at)-1/fps), min(last,end+1/fps)])
        targets.extend([start, stop, (start+at)/2, (end+stop)/2])
        targets.extend(start + (stop-start)*n/(policy.interval_frames-1) for n in range(policy.interval_frames))
        request(start, stop, "observed_problem_interval", list(dict.fromkeys(targets))[:policy.interval_frames])
    if any(word in action.lower() for word in RISK_WORDS):
        request(last*.25, last*.75, "heuristic_turn_occlusion_crossing_timing_unknown",
                [last*(.25 + .5*n/(policy.interval_frames-1)) for n in range(policy.interval_frames)])
    # A first pass for each explicit risk, then their neighbors. Heuristics
    # cannot consume the remaining capacity before an observed location.
    truncated = []
    for n in range(policy.interval_frames):
        for group in requests:
            if n >= len(group):
                continue
            at, reason, start, stop = group[n]
            index = round(max(0, min(last, at))*fps)
            if index not in points and len(points) >= limit:
                truncated.append({"start":start, "end":stop, "reason":reason, "requested_at":at})
                continue
            add(at, reason)
    values=sorted(points.values(),key=lambda p:p["at"])
    for index,value in enumerate(values):value["index"]=index;value["reasons"]=sorted(set(value["reasons"]))
    return {"version":VERSION,"duration":duration,"offset":offset,"fps":fps,"points":values,
            "configured":policy.model_dump(),"intervals":[{"start":a,"end":b,"reason":r} for a,b,r in intervals],
            "uncovered_requested_intervals":truncated,"scope":"selected_frames_only","all_frames_checked":False,
            "risk_timing_basis":"heuristic_and_explicit_review_intervals_not_motion_detection"}


def extract(media, source, directory, policy, *, segment=None, action="", issues=(), retained=(), reserve=0):
    from .media import artifact
    metrics=media.video_metrics(source)
    segment=segment or {"start":0,"duration":metrics["duration"]}
    start=segment.get("start",0);duration=segment["duration"]
    if start+duration>metrics["duration"]+2/metrics["fps"]:
        raise AgentError("采样镜头段超出实际视频")
    coverage=choose(min(duration,metrics["duration"]-start),metrics["fps"],policy,offset=start,action=action,issues=issues,retained=retained,reserve=reserve)
    coverage["source_size"] = [metrics["width"], metrics["height"]]
    directory.mkdir(parents=True,exist_ok=True)
    frames=[]
    for point in coverage["points"]:
        file=directory/f"frame-{point['index']:02d}.jpg"
        media.run(["-v","error","-ss",str(point["at"]),"-i",str(source),"-frames:v","1","-vf",f"scale={policy.frame_width}:-2","-q:v","3",str(file)])
        if not file.is_file():raise AgentError("视频采样未产生有效图片")
        frames.append({**point,"role":"result","transform":{"kind":"ffmpeg_sample","source_sha256":artifact(source)["sha256"],"absolute_seconds":point["at"],"relative_seconds":point["relative_at"],"frame_width":policy.frame_width,"scale":"width:-2","encoding":"JPEG q:v=3","all_frames_checked":False},**artifact(file)})
    return frames,coverage
