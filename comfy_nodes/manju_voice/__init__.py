"""Own-key CosyVoice bridge and CPU-only audio processing for ComfyUI.

This package uses Comfy's existing torch, and stdlib for the local HTTP client.
DashScope and credentials stay in the Agent's Python runtime/configuration.
"""
from __future__ import annotations

import array
import io
import json
import math
import os
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import wave


def bridge_config():
    path = Path(__file__).with_name("bridge.json")
    if not path.is_file():
        raise RuntimeError("缺少漫剧配音节点 bridge.json，请复制 bridge.example.json 并填写本机路径")
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    root = Path(cfg["root"]).resolve()
    python = Path(cfg["python"]).resolve()
    if not python.is_file() or not (root / "manju_agent/voice_bridge.py").is_file():
        raise RuntimeError("Agent 路径或 Python 环境不存在，请重新部署配音节点")
    return root, python, int(cfg.get("port", 8189))


def request(path, body=None, *, timeout=10, authenticated=True):
    root, _, port = bridge_config()
    headers = {"Content-Type": "application/json"}
    if authenticated:
        token = root / "data/voice-bridge/token"
        if not token.is_file():
            raise RuntimeError("本地配音服务尚未启动")
        headers["X-Manju-Token"] = token.read_text(encoding="ascii").strip()
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    try:
        with urlopen(Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers), timeout=timeout) as response:
            value = response.read(64 * 1024**2 + 1)
            if len(value) > 64 * 1024**2:
                raise RuntimeError("配音文件超过画布大小限制，请拆分台词")
            return value if response.headers.get_content_type() == "audio/wav" else json.loads(value)
    except HTTPError as exc:
        try:
            error = json.loads(exc.read(65536)).get("error", "本地配音服务请求失败")
        except (ValueError, UnicodeError):
            error = "本地配音服务请求失败"
        raise RuntimeError(error) from None


def ensure_service():
    root, python, port = bridge_config()
    def alive():
        result = request("/health", authenticated=False, timeout=2)
        if result.get("protocol") != "manju-voice-v1" or Path(result.get("root", "")).resolve() != root:
            raise RuntimeError("本地配音服务端口被其他程序占用，请检查 bridge.json")
        return True
    try:
        if alive():
            return
    except (URLError, TimeoutError, OSError):
        pass
    logs = root / "data/voice-bridge"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / "service.log").open("ab") as out:
        subprocess.Popen([str(python), "-m", "manju_agent.voice_bridge", "--root", str(root), "--port", str(port)],
                         cwd=root, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    for _ in range(50):
        try:
            if alive():
                return
        except (URLError, TimeoutError, OSError):
            time.sleep(0.1)
    raise RuntimeError("本地配音服务启动失败，请查看 Agent/data/voice-bridge/service.log")


def voice_choices():
    try:
        root, _, _ = bridge_config()
        cfg = json.loads((root / "config.json").read_text(encoding="utf-8-sig"))
        return list(cfg.get("aliyun", {}).get("voices", {})) or ["未配置音色"]
    except (OSError, ValueError, KeyError, RuntimeError):
        return ["female_young", "male_mature", "female_cool", "male_funny"]


def wav_audio(raw):
    import torch
    with wave.open(io.BytesIO(raw), "rb") as reader:
        if reader.getsampwidth() != 2 or reader.getnchannels() not in (1, 2) or reader.getnframes() <= 0:
            raise RuntimeError("配音服务未返回有效 16-bit WAV")
        channels, rate = reader.getnchannels(), reader.getframerate()
        values = array.array("h", reader.readframes(reader.getnframes()))
    if os.sys.byteorder != "little":
        values.byteswap()
    samples = torch.tensor(values, dtype=torch.float32).reshape(-1, channels).T.unsqueeze(0) / 32768.0
    return {"waveform": samples, "sample_rate": rate}


class ManjuCosyVoice:
    CATEGORY = "漫剧 Agent/配音"
    FUNCTION = "synthesize"
    RETURN_TYPES = ("AUDIO", "FLOAT", "BOOLEAN")
    RETURN_NAMES = ("对白音频", "对白实际秒数", "启用配音")
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "enabled": ("BOOLEAN", {"default": False}),
            "text": ("STRING", {"default": "今晚十二点，不要开门。", "multiline": True}),
            "voice": (voice_choices(),),
            "generation": ("INT", {"default": 0, "min": 0, "max": 1000000})},
            "optional": {"voice_id": ("STRING", {"default": ""}),
                         "instructions": ("STRING", {"default": "", "tooltip": "保留 Agent 配音任务参数；当前 CosyVoice 适配器不应用情绪指令"}),
                         "retry_failed": ("BOOLEAN", {"default": False}),
                         "retry_unknown": ("BOOLEAN", {"default": False, "tooltip": "仅在核对结果后开启；可能再次调用阿里 API"})}}

    @classmethod
    def IS_CHANGED(cls, **_):
        return float("nan")  # Recheck config/assets; the service reuses persisted jobs.

    def synthesize(self, enabled, text, voice, generation=0, voice_id="", instructions="", retry_failed=False, retry_unknown=False):
        if not enabled:
            import torch
            return ({"waveform": torch.zeros((1, 1, 2400)), "sample_rate": 48000}, 0.0, False)
        ensure_service()
        body = dict(text=text, voice=voice, voice_id=voice_id, instructions=instructions,
                    generation=generation, retry_failed=retry_failed, retry_unknown=retry_unknown)
        ticket = request("/jobs", body)["ticket"]
        deadline = time.monotonic() + 3900
        while time.monotonic() < deadline:
            import comfy.model_management
            comfy.model_management.throw_exception_if_processing_interrupted()
            status = request("/jobs/" + ticket)
            if status["state"] == "succeeded":
                return (wav_audio(request("/audio/" + ticket)), float(status["duration"]), True)
            if status["state"] in ("unknown", "failed"):
                suffix = "；核对后开启节点的 retry_unknown" if status["state"] == "unknown" else "；修复后开启 retry_failed"
                raise RuntimeError(status.get("error", "配音失败") + suffix)
            time.sleep(0.3)
        raise RuntimeError("等待配音超时；再次运行相同台词可查询原任务，不会直接重复合成")


class ManjuShotDuration:
    CATEGORY = "漫剧 Agent/配音"
    FUNCTION = "calculate"
    RETURN_TYPES = ("FLOAT",)
    RETURN_NAMES = ("H3 镜头秒数",)
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "planned_seconds": ("FLOAT", {"default": 5.0, "min": 0.1, "max": 15}),
            "voice_seconds": ("FLOAT", {"forceInput": True}),
            "enabled": ("BOOLEAN", {"forceInput": True}),
            "lead": ("FLOAT", {"default": 0.25, "min": 0, "max": 5}),
            "tail": ("FLOAT", {"default": 0.3, "min": 0, "max": 5}),
            "max_seconds": ("FLOAT", {"default": 8.0, "min": 0.1, "max": 15})}}

    def calculate(self, planned_seconds, voice_seconds, enabled, lead=0.25, tail=0.3, max_seconds=8):
        if not all(math.isfinite(v) and v >= 0 for v in (planned_seconds, voice_seconds, lead, tail, max_seconds)) or max_seconds == 0:
            raise RuntimeError("镜头或配音时长不合法")
        seconds = max(planned_seconds, lead + voice_seconds + tail) if enabled else planned_seconds
        if seconds > max_seconds:
            raise RuntimeError(f"台词需要 {seconds:.2f} 秒，超过当前路线 {max_seconds:g} 秒上限，请拆分镜头或缩短台词")
        return (seconds,)


def prepare_track(audio, rate, channels):
    import torch
    import torch.nn.functional as F
    if audio is None:
        return None
    waveform = audio["waveform"].detach().to(device="cpu", dtype=torch.float32)
    source_rate = audio["sample_rate"]
    if waveform.ndim != 3 or waveform.shape[0] != 1 or waveform.shape[1] not in (1, 2) or source_rate <= 0 or not torch.isfinite(waveform).all():
        raise RuntimeError("音频格式不合法，只支持单段单声道或立体声音频")
    if source_rate != rate:
        waveform = F.interpolate(waveform, size=max(1, round(waveform.shape[-1] * rate / source_rate)), mode="linear", align_corners=False)
    if channels == 2 and waveform.shape[1] == 1:
        waveform = waveform.repeat(1, 2, 1)
    return waveform


class ManjuMixAudio:
    CATEGORY = "漫剧 Agent/配音"
    FUNCTION = "mix"
    RETURN_TYPES = ("AUDIO",)
    RETURN_NAMES = ("成片混音",)
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "images": ("IMAGE",), "fps": ("FLOAT", {"forceInput": True}),
            "enabled": ("BOOLEAN", {"forceInput": True}),
            "lead": ("FLOAT", {"forceInput": True}),
            "native_mode": (["静音", "保留", "对白时降低"],),
            "dialogue_gain": ("FLOAT", {"default": 1.0, "min": 0, "max": 2}),
            "native_gain": ("FLOAT", {"default": 0.35, "min": 0, "max": 2}),
            "ambience_gain": ("FLOAT", {"default": 0.35, "min": 0, "max": 2}),
            "music_gain": ("FLOAT", {"default": 0.18, "min": 0, "max": 2})},
            "optional": {"dialogue": ("AUDIO",), "native_audio": ("AUDIO",),
                         "ambience": ("AUDIO",), "music": ("AUDIO",),
                         "allow_native_dialogue": ("BOOLEAN", {"default": False})}}

    def mix(self, images, fps, enabled, lead=0.25, native_mode="静音", dialogue_gain=1,
            native_gain=0.35, ambience_gain=0.35, music_gain=0.18, dialogue=None,
            native_audio=None, ambience=None, music=None, allow_native_dialogue=False):
        import torch
        if not math.isfinite(fps) or fps <= 0 or len(images) == 0:
            raise RuntimeError("视频帧数或帧率不合法")
        if enabled and native_audio is not None and native_mode != "静音" and not allow_native_dialogue:
            raise RuntimeError("H3 原声可能含重复对白；请静音，或明确开启 allow_native_dialogue 后混用")
        rate, channels = 48000, 2
        length = max(1, round(len(images) / fps * rate))
        output = torch.zeros((1, channels, length))
        start = round(lead * rate)
        voice = prepare_track(dialogue, rate, channels) if enabled else None
        if enabled and voice is None:
            raise RuntimeError("启用配音时缺少对白音频")
        if voice is not None and start + voice.shape[-1] > length:
            raise RuntimeError("配音比实际视频长，请按配音时长重做 H3，不能直接截断对白")
        end = start + voice.shape[-1] if voice is not None else start
        if voice is not None:
            count = min(voice.shape[-1], max(0, length - start))
            output[:, :, start:start + count] += voice[:, :, :count] * dialogue_gain
        for name, audio, gain in (("native", native_audio, native_gain), ("ambience", ambience, ambience_gain), ("music", music, music_gain)):
            if name == "native" and enabled and native_mode == "静音":
                continue
            track = prepare_track(audio, rate, channels)
            if track is None or track.shape[-1] == 0:
                continue
            # Music/ambience loop; H3 native track only pads/trims to video frames.
            if name != "native" and track.shape[-1] < length:
                track = track.repeat(1, 1, math.ceil(length / track.shape[-1]))
            count = min(length, track.shape[-1])
            if name == "native" and voice is not None and native_mode == "对白时降低":
                envelope = torch.ones(count)
                envelope[min(start, count):min(end, count)] = 0.15
                track = track[:, :, :count] * envelope
            output[:, :, :count] += track[:, :, :count] * gain
        peak = output.abs().max().item()
        if peak > 0.98:
            output *= 0.98 / peak
        return ({"waveform": output, "sample_rate": rate},)


NODE_CLASS_MAPPINGS = {"ManjuCosyVoice": ManjuCosyVoice, "ManjuShotDuration": ManjuShotDuration, "ManjuMixAudio": ManjuMixAudio}
NODE_DISPLAY_NAME_MAPPINGS = {"ManjuCosyVoice": "漫剧 · CosyVoice（自己的阿里 API）",
                            "ManjuShotDuration": "漫剧 · 配音与镜头时长", "ManjuMixAudio": "漫剧 · 对白 / 原声 / 配乐混音"}
