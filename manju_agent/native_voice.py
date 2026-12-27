"""Project-bound voice samples and estimated subtitle cues for Wan native audio."""
import base64
import hashlib
import io
import math
import re
import tempfile
import wave
from pathlib import Path

from .util import AgentError

MODE = "native_locked"
LIMIT = 5 * 1024 * 1024


def sample_path(root, pid, sha):
    if not re.fullmatch("[A-Za-z0-9_-]{1,64}", pid) or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
        raise AgentError("请重新绑定角色样音。")
    folder = root / "projects" / pid / "voice-samples"
    path = folder / (sha + ".wav")
    if path.resolve() != path.absolute() or not path.resolve().is_relative_to(root.resolve() / "projects"):
        raise AgentError("样音路径无效。")
    return path


def duration(data):
    try:
        with wave.open(io.BytesIO(data)) as w:
            frames = w.getnframes()
            seconds = frames / w.getframerate()
            if (2 <= seconds <= 8 and w.getnchannels() == 1 and w.getsampwidth() == 2
                    and len(w.readframes(frames)) == frames * 2):
                return seconds
    except (wave.Error, EOFError, ZeroDivisionError):
        pass
    raise AgentError("请选用 2–8 秒的有效单人样音。")


def import_sample(root, pid, encoded, media):
    if not isinstance(encoded, str) or len(encoded) > 7_000_000:
        raise AgentError("请选择不超过 5 MB 的 WAV 或 MP3。")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise AgentError("无法读取样音。") from None
    if not data or len(data) > LIMIT:
        raise AgentError("样音无效或超过 5 MB。")
    # Force a single audio demuxer. Never follow a playlist or embedded URL.
    with tempfile.TemporaryDirectory() as tmp:
        src, out = Path(tmp) / "input", Path(tmp) / "sample.wav"
        src.write_bytes(data)
        fmt = "wav" if data.startswith(b"RIFF") else "mp3"
        media.run(["-v","error","-protocol_whitelist","file","-f",fmt,"-i",src,
                   "-vn","-map_metadata","-1","-t","8.1","-ac","1","-ar","24000","-c:a","pcm_s16le",out])
        data = out.read_bytes()
    duration(data)
    sha = hashlib.sha256(data).hexdigest()
    path = sample_path(root, pid, sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_bytes() != data:
        path.write_bytes(data)
    return sha


def read_sample(root, pid, sha):
    path = sample_path(root, pid, sha)
    try:
        with path.open("rb") as f:
            data = f.read(LIMIT + 1)
    except OSError:
        raise AgentError("角色样音不存在，请重新绑定。") from None
    if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != sha:
        raise AgentError("样音内容已改变，请重新绑定后检查费用。")
    return data


def validate_samples(root, plan, samples):
    if not isinstance(samples, dict):
        raise AgentError("项目样音记录异常，请重新绑定。")
    names = {c.character_id: c.name for c in plan.characters}
    speakers = {d.line_id: d.speaker_id for d in plan.dialogue}
    lengths = {}
    for shot in plan.shots:
        ids = set(speakers[lid] for lid in shot.dialogue_ids)
        for cid in ids:
            if cid not in samples:
                raise AgentError(f"请在角色页为「{names[cid]}」绑定样音，再检查云端环境。")
            if cid not in lengths:
                lengths[cid] = duration(read_sample(root, plan.project_id, samples[cid]))
        if len(ids) > 5 or sum(lengths[c] for c in ids) > 15:
            raise AgentError(f"{shot.shot_id} 样音合计超过 5 段或 15 秒，请缩短样音或拆镜。")


def timing(shot, by_id):
    cues = []
    end = 0
    for lid in shot.dialogue_ids:
        line = by_id[lid]
        gap = line.pause_before_seconds
        start = end + (gap if gap is not None else (0.35 if cues else 0.5))
        rate = 3.2 if re.search("慢|低沉|哽咽|犹豫|停顿", line.emotion) else 3.8
        words = re.findall(r"[A-Za-z0-9]+|[^\W_]", line.text)
        units = sum(1.2 if w.isascii() else 1 for w in words)
        pause = sum(0.25 if c in "，、；,;" else 0.4 for c in re.findall(r"[，、；,;。！？…!.?]",line.text))
        end = start + max(1.2, units / rate + pause)
        cues.append(dict(line_id=lid, speaker_id=line.speaker_id, text=line.text, start=start,
                         end=end, timing="estimated_native", shot_id=shot.shot_id))
    seconds = max(2, math.ceil(max(shot.estimated_duration_seconds, end + 0.6)))
    # Native performances can start late (SH3 started around 3s in a 5s shot).
    # Until ASR alignment, keep a single caption visible across the entire shot.
    if len(cues) == 1:
        cues[0].update(start=0.0, end=float(seconds))
    return seconds, cues


def durations(plan):
    lines = {d.line_id:d for d in plan.dialogue}
    return {s.shot_id:timing(s, lines)[0] for s in plan.shots}


def fallback_audio(p, sid, payload, deps):
    """Use the latest decodable, non-silent take from this render only."""
    for jid in reversed(p.native_donors.get(sid, ())):
        job = p.store.verified_job(jid, invalidate=False)
        if not job:
            continue
        source = Path(job["result"]["path"])
        try:
            if not p.media.has_audio(source):
                continue
            probe = p.media.run(["-xerror","-i",source,"-map","0:a:0","-t",str(payload["duration"]),
                                 "-af","volumedetect","-f","null","-"])
            peak = re.search(r"max_volume: ([-.0-9]+) dB",probe.stderr)
            if not peak or float(peak[1]) <= -70:
                continue
        except (AgentError, OSError, TimeoutError):
            continue
        payload.update(native_audio="wan_native", audio_donor_job=jid,
                       audio_donor_sha256=job["result"]["files"][0]["sha256"])
        deps.append(jid)
        return {"audio_source_path":source}
    return {}
