from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .media import artifact
from .models import Plan


def demo_plan():
    return Plan.model_validate({"project_id": "offline-demo", "title": "离线链路验收", "target_duration_seconds": 6, "characters": [{"character_id": "C001", "name": "测试角色", "appearance": "测试占位图"}], "scenes": [{"scene_id": "SC01", "description": "离线测试"}], "dialogue": [{"line_id": "L001", "speaker_id": "C001", "text": "按实际音频时长显示字幕。", "emotion": "测试"}], "shots": [{"shot_id": "S001", "scene_id": "SC01", "positive_prompt": "第一张测试卡", "camera": "缓慢推近", "estimated_duration_seconds": 2}, {"shot_id": "S002", "scene_id": "SC01", "positive_prompt": "第二张测试卡", "camera": "缓慢推近", "estimated_duration_seconds": 2, "dialogue_ids": ["L001"]}, {"shot_id": "S003", "scene_id": "SC01", "positive_prompt": "第三张测试卡", "estimated_duration_seconds": 2}]})


def image_provider(shot, directory: Path):
    colors = {"S001": "#233343", "S002": "#334338", "S003": "#483341"}
    image = Image.new("RGB", (360, 640), colors.get(shot.shot_id, "#253343"))
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 25)
    small = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 16)
    draw.rounded_rectangle((35, 190, 325, 390), radius=16, fill="#18222B", outline="#8DA5B3", width=2)
    draw.text((58, 220), "MANJU / 离线测试", font=font, fill="#ECDEC7")
    draw.text((60, 275), shot.shot_id + " · 第 " + shot.shot_id[-1] + " 镜", font=font, fill="white")
    draw.text((58, 335), "测试画面，不代表模型效果", font=small, fill="#A3B8BE")
    path = directory / "image.png"
    image.save(path)
    return {"path": str(path), "simulated": True, "files": [artifact(path)]}


def tts_provider(line, directory: Path):
    path = directory / "voice.wav"
    rate, duration = 48000, 1.25
    frames = bytearray()
    for i in range(round(rate * duration)):
        envelope = min(1, i / (rate * 0.05), (rate * duration - i) / (rate * 0.05))
        frames.extend(struct.pack("<h", round(3000 * envelope * math.sin(2 * math.pi * 440 * i / rate))))
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(frames)
    return {"path": str(path), "duration": duration, "simulated": True, "files": [artifact(path)]}
