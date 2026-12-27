from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import wave
from pathlib import Path

from .models import MediaSettings
from .util import AgentError, file_hash, write_json, digest


def artifact(path: Path):
    return {"path": str(path.resolve()), "sha256": file_hash(path)}


class Media:
    def __init__(self, settings: MediaSettings):
        self.settings = settings
        self.ffmpeg = settings.ffmpeg or shutil.which("ffmpeg")
        if not self.ffmpeg:
            try:
                import imageio_ffmpeg
                self.ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception as exc:
                raise AgentError("找不到 FFmpeg；安装 requirements 或填写 media.ffmpeg") from exc
        self.ffprobe = settings.ffprobe or shutil.which("ffprobe")

    def run(self, args: list[str], cwd: Path | None = None, timeout=600):
        result = subprocess.run([str(self.ffmpeg), "-hide_banner", "-nostdin", "-y", *map(str, args)], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd, timeout=timeout)
        if result.returncode:
            raise AgentError("FFmpeg 失败：" + result.stderr[-1800:])
        return result

    def doctor(self):
        filters = self.run(["-filters"]).stdout
        encoders = self.run(["-encoders"]).stdout
        return {"ffmpeg": str(self.ffmpeg), "ffprobe": self.ffprobe, "subtitle_filter": " ass " in filters, "h264_encoder": "libx264" in encoders, "font_file_exists": Path(self.settings.font_file).is_file() if self.settings.font_file else False}

    def audio(self, source: Path, target: Path):
        target.parent.mkdir(parents=True, exist_ok=True)
        self.run(["-v", "error", "-i", str(source), "-vn", "-ac", "1", "-ar", str(self.settings.audio_sample_rate), "-c:a", "pcm_s16le", str(target)])
        return self.audio_duration(target)

    @staticmethod
    def audio_duration(path: Path):
        with wave.open(str(path), "rb") as f:
            duration = f.getnframes() / f.getframerate()
            if f.getnchannels() != 1 or f.getsampwidth() != 2 or duration <= 0:
                raise AgentError("配音为空或不是单声道 16-bit WAV")
        return duration

    def probe_video(self, path: Path):
        if self.ffprobe:
            result = subprocess.run([self.ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
            if result.returncode:
                raise AgentError("ffprobe 无法读取视频")
            data = json.loads(result.stdout)
            streams = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
            if not streams:
                raise AgentError("素材中没有视频流",code="video_stream_missing",category="generation_content")
            duration = float(streams[0].get("duration") or data["format"]["duration"])
            return {"duration": duration, "width": streams[0]["width"], "height": streams[0]["height"]}
        # Decode the stream when the bundled FFmpeg does not include ffprobe.
        result = self.run(["-v", "error", "-i", str(path), "-map", "0:v:0", "-an", "-progress", "pipe:1", "-nostats", "-f", "null", "-"])
        progress = {}
        for line in result.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                progress[key] = value
        frames = int(progress.get("frame", "0"))
        duration = int(progress.get("out_time_us", "0")) / 1_000_000
        if frames <= 0 or duration <= 0:
            raise AgentError("视频无法解码或时长为零")
        return {"duration": duration, "frames": frames, "decoded": True}

    def has_audio(self, path):
        result=subprocess.run([str(self.ffmpeg),"-hide_banner","-i",str(path)],capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=30)
        return bool(re.search(r"Stream #\d+:\d+.*Audio:",result.stderr))

    def video_metrics(self, path):
        """Measure native dimensions/rate and decode frame count without requiring ffprobe."""
        info = self.probe_video(path)
        head = self.run(["-v", "info", "-i", str(path), "-map", "0:v:0", "-an",
                         "-vf", "showinfo", "-frames:v", "1", "-f", "null", "-"])
        size = re.search(r"\bs:(\d+)x(\d+)\b", head.stderr)
        rate = re.search(r"frame_rate:\s*(\d+)/(\d+)", head.stderr)
        if not size or not rate or not int(rate[2]):
            raise AgentError("无法读取视频原始尺寸或帧率，请检查 SeedVR2 输入/输出")
        if "frames" not in info:
            decoded = self.run(["-v", "error", "-i", str(path), "-map", "0:v:0", "-an", "-progress", "pipe:1", "-f", "null", "-"])
            counts = re.findall(r"^frame=(\d+)\s*$", decoded.stdout, re.MULTILINE)
            if not counts:
                raise AgentError("视频解码没有返回帧数")
            info["frames"] = int(counts[-1])
        return {**info, "width": int(size[1]), "height": int(size[2]),
                "fps": int(rate[1]) / int(rate[2]), "audio_present": self.has_audio(path)}

    def validate_upscale(self, source, output, multiplier):
        before, after = self.video_metrics(source), self.video_metrics(output)
        if any(abs(after[axis] - round(before[axis] * multiplier)) > 2 for axis in ("width", "height")):
            raise AgentError("SeedVR2 输出尺寸与放大倍数不符，原视频保留，请检查放大工作流")
        if before["frames"] != after["frames"] or abs(before["fps"] - after["fps"]) > 0.01 or abs(before["duration"] - after["duration"]) > 1 / before["fps"]:
            raise AgentError("SeedVR2 改变了视频帧数、帧率或时长，请检查工作流")
        if before["audio_present"] and not after["audio_present"]:
            raise AgentError("SeedVR2 输出丢失原声音轨，请连接原视频的 audio 输入")
        return {"input": before, "output": after, "multiplier": multiplier,
                "scope": "dimensions_frames_fps_audio_presence; visual_quality_not_reviewed"}

    def extract_frames(self, source, directory, count=6):
        duration=self.probe_video(source)["duration"]
        directory.mkdir(parents=True,exist_ok=True)
        frames=[]
        for i in range(count):
            at=(duration-1/self.settings.fps)*i/max(1,count-1)
            path=directory/f"frame-{i:02d}.jpg"
            self.run(["-v","error","-ss",str(max(0,at)),"-i",str(source),"-frames:v","1","-vf","scale=512:-2","-q:v","3",str(path)])
            if not path.is_file():
                raise AgentError("视频抽帧失败")
            frames.append({"at":at,**artifact(path)})
        return frames

    def motion_reference(self, source, target):
        duration=self.probe_video(source)["duration"]
        if not 2<=duration<=15:
            raise AgentError("动作参考视频需为2–15秒，请先截取代表性动作")
        # Animated WebP preserves a bounded 24fps image batch without its soundtrack.
        self.run(["-v","error","-i",str(source),"-an","-vf","fps=24,scale=512:-2","-c:v","libwebp_anim","-lossless","0","-q:v","80","-loop","0",str(target)])
        return target

    def make_clip(self, source: Path, target: Path, duration: float, is_video: bool, camera: str, native_audio="mute", *, crop_position=None, audio_source_path=None):
        s = self.settings
        frames = max(1, math.ceil(duration * s.fps - 1e-8))
        target.parent.mkdir(parents=True, exist_ok=True)
        scale = f"scale={s.width}:{s.height}:force_original_aspect_ratio=increase,crop={s.width}:{s.height},setsar=1"
        if crop_position is not None:
            if (not is_video or len(crop_position) != 2
                    or not all(type(v) in (int,float) and 0 <= v <= 1 for v in crop_position)):
                raise AgentError("裁剪位置无效")
            x,y = crop_position
            scale = (f"scale={s.width}:{s.height}:force_original_aspect_ratio=increase,"
                     f"crop={s.width}:{s.height}:x=(iw-ow)*{x:.8f}:y=(ih-oh)*{y:.8f},setsar=1")
        if is_video:
            actual = self.probe_video(source)["duration"]
            if actual + 2 / s.fps < frames / s.fps:
                raise AgentError("视频短于所需镜头时长；重做视频或使用 --static-only",code="video_too_short",category="generation_content")
            args = ["-i", str(source)]
            vf = scale + f",fps={s.fps},tpad=stop_mode=clone:stop_duration={2 / s.fps},format=yuv420p"
        else:
            args = ["-loop", "1", "-framerate", str(s.fps), "-i", str(source)]
            push = "推" in camera or "push" in camera.lower()
            pull = "拉" in camera or "pull" in camera.lower()
            z = f"min(1.04,1+0.04*on/{max(1, frames - 1)})" if push else f"max(1,1.04-0.04*on/{max(1,frames-1)})" if pull else "1.04" if "平移" in camera else "1"
            x=f"(iw-iw/zoom)*on/{max(1,frames-1)}" if "右" in camera and "平移" in camera else f"(iw-iw/zoom)*(1-on/{max(1,frames-1)})" if "左" in camera and "平移" in camera else "iw/2-iw/zoom/2"
            vf = scale + f",scale={s.width * 2}:{s.height * 2},zoompan=z='{z}':d=1:x='{x}':y='ih/2-ih/zoom/2':s={s.width}x{s.height}:fps={s.fps},format=yuv420p"
        self.run(["-v", "error", *args, "-an", "-vf", vf, "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(target)])
        info = self.probe_video(target)
        if abs(info["duration"] - frames / s.fps) > 2 / s.fps:
            raise AgentError("规范化视频时长异常")
        result={"path": str(target.resolve()), "duration": frames / s.fps, "files": [artifact(target)]}
        audio_source = audio_source_path or (source if is_video else None)
        if audio_source and native_audio!="mute" and self.has_audio(audio_source):
            if audio_source_path:
                result["audio_origin"] = "fallback_video_native"
            native=target.parent/"native.wav"
            self.run(["-v","error","-i",str(audio_source),"-map","0:a:0","-vn","-af",f"apad,atrim=duration={frames/s.fps}","-ar",str(s.audio_sample_rate),"-ac","2","-c:a","pcm_s16le",str(native)])
            result.update(native_audio=str(native.resolve()),native_policy=native_audio)
            result["files"].append(artifact(native))
        return result

    def export(self, clips: list[dict], dialogues: list[dict], destination: Path, title: str, preview=False, simulated=False, quality=None, tracks=(), review=None, max_seconds=None):
        if max_seconds is not None:
            from .episode_limits import check_duration
            check_duration(max_seconds, clips)
        destination.mkdir(parents=True, exist_ok=True)
        s = self.settings
        total = sum(c["duration"] for c in clips)
        concat = destination / "clips.txt"
        def concat_quote(path):
            return Path(path).resolve().as_posix().replace("'", "'\\''")
        concat.write_text("\n".join("file '" + concat_quote(c["path"]) + "'" for c in clips) + "\n", encoding="utf-8")
        video = destination / "picture.mp4"
        self.run(["-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat), "-an", "-c:v", "copy", str(video)])
        audio = destination / "dialogue.wav"
        args = ["-v", "error", "-f", "lavfi", "-t", str(total), "-i", f"anullsrc=r={s.audio_sample_rate}:cl=mono"]
        filters, names = [], ["[0:a]"]
        external = [line for line in dialogues if line.get("timing") not in {"estimated_native","asr_aligned"}]
        for index, line in enumerate(external, 1):
            args.extend(["-i", line["audio_path"]])
            delay = round(line["start"] * 1000)
            filters.append(f"[{index}:a]adelay={delay}:all=1[a{index}]")
            names.append(f"[a{index}]")
        filters.append("".join(names) + f"amix=inputs={len(names)}:duration=first:normalize=0[mix]")
        self.run([*args, "-filter_complex", ";".join(filters), "-map", "[mix]", "-t", str(total), "-ar", str(s.audio_sample_rate), "-ac", "1", "-c:a", "pcm_s16le", str(audio)])
        self.audio_duration(audio)
        buses={"dialogue":str(audio.resolve()),"ambience":[],"music":[]}
        for clip in clips:
            if clip.get("native_audio"):
                buses["ambience"].append({"path":clip["native_audio"],"start":clip["start"],"gain":1.0 if clip.get("native_policy") == "wan_native" else s.native_audio_gain,"duck":clip.get("native_policy")=="duck","loop":False})
        for track in tracks:
            bus="music" if track["purpose"]=="music" else "ambience"
            buses[bus].append({"path":track["path"],"start":0,"gain":getattr(s,bus+"_gain"),"duck":True,"loop":True})
        # Keep editorial buses separate; native H3 audio is a joint mix, not stems.
        for bus in ("ambience","music"):
            bus_path=destination/(bus+".wav")
            a=["-v","error","-f","lavfi","-t",str(total),"-i",f"anullsrc=r={s.audio_sample_rate}:cl=stereo"]
            fs=[]; ns=["[0:a]"]
            for index,t in enumerate(buses[bus],1):
                if t["loop"]: a.extend(["-stream_loop","-1"])
                a.extend(["-i",t["path"]])
                # Deterministic ducking only during known external-dialogue intervals.
                intervals="+".join(f"between(t,{max(0,d['start']-t['start']):.3f},{max(0,d['end']-t['start']):.3f})" for d in dialogues if d["end"]>t["start"])
                gain=f"{t['gain']}*if(gt({intervals},0),0.25,1)" if t["duck"] and intervals else str(t["gain"])
                fs.append(f"[{index}:a]volume='{gain}':eval=frame,adelay={round(t['start']*1000)}:all=1[b{index}]");ns.append(f"[b{index}]")
            fs.append("".join(ns)+f"amix=inputs={len(ns)}:duration=first:normalize=0[out]")
            self.run([*a,"-filter_complex",";".join(fs),"-map","[out]","-t",str(total),"-ar",str(s.audio_sample_rate),"-ac","2","-c:a","pcm_s16le",str(bus_path)])
            buses[bus]=str(bus_path.resolve())
        mix=destination/"mix.wav"
        self.run(["-v","error","-i",str(audio),"-i",buses["ambience"],"-i",buses["music"],"-filter_complex","[0:a][1:a][2:a]amix=inputs=3:duration=first:normalize=0,alimiter=limit=0.95:latency=1[out]","-map","[out]","-t",str(total),"-ar",str(s.audio_sample_rate),"-ac","2","-c:a","pcm_s16le",str(mix)])
        ass = destination / "subtitles.ass"
        self.write_ass(ass, dialogues, total, preview, simulated)
        if review:
            with ass.open("a", encoding="utf-8") as notices:
                for index, segment in enumerate(review["segments"], 1):
                    state = {"ready":"片段检查已完成", "pending_candidate":"候选待审", "placeholder":"画面待制作（占位）"}[segment["state"]]
                    label = f"审片预览 · 未正式采用\\N镜头 {index:02d} · {state}"
                    if simulated: label += "\\N离线模拟素材"
                    notices.write(f"Dialogue: 2,{ass_time(segment['start'])},{ass_time(segment['start']+segment['duration'])},Notice,,0,0,0,,{label}\n")
        srt = destination / "subtitles.srt"
        self.write_srt(srt, dialogues)
        output = destination / ("review.mp4" if review else "preview.mp4" if preview or simulated else "final.mp4")
        # Use a relative subtitle path to avoid Windows drive-colon escaping in filters.
        self.run(["-v", "error", "-i", str(video), "-i", str(mix), "-vf", "ass=subtitles.ass", "-map", "0:v:0", "-map", "1:a:0", "-t", str(total), "-c:v", "libx264", "-preset", "slow" if s.export_profile=="fine" else "veryfast", "-crf", "18" if s.export_profile=="fine" else "24", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output.name], cwd=destination)
        info = self.probe_video(output)
        if max_seconds is not None:
            check_duration(max_seconds, clips, measured=info["duration"])
        if abs(info["duration"] - total) > 2 / s.fps:
            raise AgentError("成片时长与时间线不一致")
        timeline = destination / "timeline.json"
        text_manifest=destination/"text-composition.json"
        write_json(text_manifest,{"version":"subtitle-composition-v1","source":"dialogue_timeline","dialogue":[{"line_id":line.get("line_id"),"text":line["text"],"start":line["start"],"end":line["end"],"source_sha256":digest(line)} for line in dialogues],"ass":artifact(ass),"srt":artifact(srt),"font_name":s.font_name,"font_file":artifact(Path(s.font_file)) if s.font_file and Path(s.font_file).is_file() else None,"output":artifact(output),"render":"FFmpeg ass filter, decoded result","text_recognition":"not_performed","watermark_detection":"not_performed"})
        write_json(timeline, {"title": title, "duration": total, "fps": s.fps, "width": s.width, "height": s.height, "preview": preview, "simulated": simulated, "clips": clips, "dialogue": dialogues,"audio_buses":buses,"mix":str(mix.resolve()),"profile":s.export_profile})
        qa = destination / "qa.json"
        write_json(qa, {"video_decodable": True, "duration": info["duration"], "audio_duration": self.audio_duration(audio), "keyframe_review": quality or {"enabled": False}, "visual_identity_review": "see_keyframe_report" if quality and quality.get("enabled") else "not_performed", "video_motion_review": quality.get("video_review",{"enabled":False}) if quality else {"enabled":False}, "speech_content_review": "not_performed", "lip_sync": "not_performed", "audio_reference":"native_unverified" if len(external)!=len(dialogues) else "not_implemented","native_audio":"joint_mix_not_separated_stems", "simulated": simulated, "silent_preview": preview and not any(c.get("native_audio") for c in clips) and not tracks})
        if review:
            write_json(qa, {"video_decodable": True, "duration": info["duration"], "review_only": True, "adopted": False, "quality_status":"needs_review", "speech_content_review":"not_performed", "lip_sync":"not_performed", "simulated":simulated})
            write_json(timeline, {"title":title, "duration":total, "clips":clips, "dialogue":dialogues, "review_only":True, "adopted":False})
        files = [output, audio, Path(buses["ambience"]),Path(buses["music"]),mix,ass, srt, timeline, qa,text_manifest]
        return {"path": str(output.resolve()), "duration": total, "encoded_duration": info["duration"], "preview": preview, "simulated": simulated, "files": [artifact(p) for p in files]}

    def write_ass(self, path, lines, total, preview, simulated):
        s = self.settings
        size = max(16, round(s.width * 0.047))
        margin = max(12, round(s.width * 0.06))
        header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {s.width}
PlayResY: {s.height}
WrapStyle: 0
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{s.font_name},{size},&H00FFFFFF,&H00FFFFFF,&H00202020,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,{margin},{margin},{max(24, round(s.height * 0.07))},1
Style: Notice,{s.font_name},{max(14, size - 4)},&H002AD7FF,&H00FFFFFF,&H00202020,&H80000000,0,0,0,0,100,100,0,0,1,2,0,8,{margin},{margin},20,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        def escape(text):
            return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\r", "").replace("\n", " ")
        width = max(10, int((s.width - 2 * margin) / size))
        closing = "，。！？；：、…）】》〉」』”’.,!?;:)]"
        opening = "（【《〈「『“‘(["
        def wrap(text):
            while len(text) > width:
                end = width
                while end > 1 and (text[end] in closing or text[end-1] in opening):
                    end -= 1
                # Prefer a pause without splitting a run of closing punctuation.
                end = next((i for i in range(end, width // 2, -1)
                            if text[i-1] in closing and text[i] not in closing), end)
                yield text[:end]
                text = text[end:]
            yield text
        body = []
        for line in lines:
            value = "\\N".join(wrap(escape(line["text"])))
            body.append(f"Dialogue: 0,{ass_time(line['start'])},{ass_time(line['end'])},Default,,0,0,0,,{value}")
        if preview or simulated:
            notice = "离线测试：模拟画面与音频" if simulated else "无配音预览"
            body.append(f"Dialogue: 1,0:00:00.00,{ass_time(total)},Notice,,0,0,0,,{notice}")
        path.write_text(header + "\n".join(body) + "\n", encoding="utf-8")

    @staticmethod
    def write_srt(path, lines):
        blocks = [f"{i}\n{srt_time(line['start'])} --> {srt_time(line['end'])}\n{line['text'].replace(chr(13), '')}\n" for i, line in enumerate(lines, 1)]
        path.write_text("\n".join(blocks), encoding="utf-8")


def ass_time(seconds):
    ticks = round(seconds * 100)
    return f"{ticks // 360000}:{ticks // 6000 % 60:02}:{ticks // 100 % 60:02}.{ticks % 100:02}"


def srt_time(seconds):
    ticks = round(seconds * 1000)
    return f"{ticks // 3600000:02}:{ticks // 60000 % 60:02}:{ticks // 1000 % 60:02},{ticks % 1000:03}"
