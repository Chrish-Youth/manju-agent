from __future__ import annotations

import math
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer

from .util import AgentError, load_env, read_json
from .story import StoryFacts, Continuity, SemanticReview

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class Outfit(BaseModel):
    outfit_id: Identifier
    description: str = Field(min_length=1)
    state: str = Field(default="", max_length=1000)
    reference_lock: ReferenceLock | None = None


class ShotCharacter(BaseModel):
    character_id: Identifier
    outfit_id: Identifier | None = None
    pose: str = ""


class Character(BaseModel):
    character_id: Identifier
    name: str
    appearance: str
    voice_id: str | None = None
    outfits: list[Outfit] = Field(default_factory=list)
    visual_identity_id: Identifier | None = None
    shared_identity_confirmed: bool = False
    shared_identity_actor: Literal["user", "agent"] = "user"
    shared_identity_evidence: dict = Field(default_factory=dict)


class Scene(BaseModel):
    scene_id: Identifier
    description: str


class Dialogue(BaseModel):
    line_id: Identifier
    speaker_id: Identifier
    text: str = Field(min_length=1, max_length=600)
    emotion: str = "自然地说话"
    generation: int = Field(default=0, ge=0)
    delivery: Literal["on_screen", "off_screen", "voiceover", "narration"] = "on_screen"
    pause_before_seconds: float | None = Field(default=None, ge=0, strict=True, allow_inf_nan=False)

    @model_serializer(mode="wrap")
    def compatible_dump(self, handler):
        data = handler(self)
        if self.pause_before_seconds is None:
            data.pop("pause_before_seconds", None)
        return data


class AssetRef(BaseModel):
    asset_id: Identifier
    version: int = Field(ge=1)
    purpose: Literal["character", "outfit", "scene", "prop", "composition", "motion", "end_frame", "ambience", "music"]
    target_id: str = Field(default="", max_length=128)


class ReferenceLock(BaseModel):
    reference: AssetRef
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirmed_at: float = Field(gt=0)
    actor: Literal["user", "agent"] = "user"
    evidence: dict = Field(default_factory=dict)
    policy: str = "manual-v1"


class VisualIdentity(BaseModel):
    visual_identity_id: Identifier
    name: str = Field(min_length=1, max_length=100)
    reference_lock: ReferenceLock | None = None
    supplemental: list[ReferenceLock] = Field(default_factory=list, max_length=2)


class Prop(BaseModel):
    prop_id: Identifier
    description: str


class Shot(BaseModel):
    shot_id: Identifier
    scene_id: Identifier
    characters: list[ShotCharacter] = Field(default_factory=list)
    framing: str = ""
    action: str = ""
    camera: str = "固定机位"
    estimated_duration_seconds: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)
    workflow_kind: Literal["text_to_image", "text_to_video", "image_to_video"] = "text_to_image"
    positive_prompt: str = Field(min_length=1)
    video_prompt: str = Field(default="", max_length=12000)
    image_route: Literal["text", "reference"] = "text"
    image_references: list[AssetRef] = Field(default_factory=list, max_length=3)
    video_mode: Literal["first_frame", "first_last", "ref2va"] = "first_frame"
    video_references: list[AssetRef] = Field(default_factory=list, max_length=8)
    end_frame: AssetRef | None = None
    end_frame_prompt: str = Field(default="", max_length=6000)
    clip_crop_decision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rework_decision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    tail_generation: int = Field(default=0, ge=0)
    video_generation: int = Field(default=0, ge=0)
    upscale_generation: int = Field(default=0, ge=0)
    native_audio: Literal["mute", "keep", "duck"] = "mute"
    allow_native_dialogue: bool = False
    soundscape: str = Field(default="", max_length=2000)
    music_prompt: str = Field(default="", max_length=2000)
    prop_ids: list[Identifier] = Field(default_factory=list)
    seed: int = Field(default=1, ge=0, le=2**63 - 1)
    dialogue_ids: list[Identifier] = Field(default_factory=list)
    generation: int = Field(default=0, ge=0)
    continuity: Continuity | None = None
    # Omit the empty extension so legacy generation/cache identities stay exact.
    text_requirements: list[dict] = Field(default_factory=list,max_length=20)

    @model_validator(mode="after")
    def validate_text_requirements(self):
        from .text_contracts import TextRequirement
        self.text_requirements=[TextRequirement.model_validate(r).model_dump() for r in self.text_requirements]
        return self

    @model_serializer(mode="wrap")
    def compatible_dump(self, handler):
        result=handler(self)
        if not self.text_requirements:result.pop("text_requirements",None)
        if not self.tail_generation:result.pop("tail_generation",None)
        if not self.clip_crop_decision:result.pop("clip_crop_decision",None)
        if not self.rework_decision:result.pop("rework_decision",None)
        return result


class Plan(BaseModel):
    schema_version: str = "0.1"
    project_id: Identifier
    title: str = Field(min_length=1)
    source_revision: int = Field(default=1, ge=1)
    aspect_ratio: Literal["9:16", "16:9", "1:1"] = "9:16"
    target_duration_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    style: dict[str, str | int] = Field(default_factory=dict)
    characters: list[Character]
    character_lock_enabled: bool = False
    visual_identities: list[VisualIdentity] = Field(default_factory=list)
    scenes: list[Scene]
    props: list[Prop] = Field(default_factory=list)
    audio_tracks: list[AssetRef] = Field(default_factory=list, max_length=16)
    dialogue: list[Dialogue]
    shots: list[Shot] = Field(min_length=1)
    story_facts: StoryFacts | None = None
    semantic_review: SemanticReview | None = None
    production_strategy: Literal["manual", "casting_confirm", "autonomous"] = "manual"

    @model_validator(mode="after")
    def references(self):
        def unique(items, key):
            ids = [getattr(i, key) for i in items]
            if len(set(ids)) != len(ids):
                raise ValueError(f"{key} 重复")
            return set(ids)

        chars = unique(self.characters, "character_id")
        identities = unique(self.visual_identities, "visual_identity_id")
        if any(c.visual_identity_id and c.visual_identity_id not in identities for c in self.characters):
            raise ValueError("角色绑定的视觉身份不存在")
        scenes = unique(self.scenes, "scene_id")
        lines = unique(self.dialogue, "line_id")
        unique(self.shots, "shot_id")
        props = unique(self.props, "prop_id")
        used = []
        outfits = {c.character_id: unique(c.outfits, "outfit_id") for c in self.characters}
        targets={"character":chars,"outfit":set().union(*outfits.values()),"scene":scenes,"prop":props,"end_frame":{s.shot_id for s in self.shots}}
        for line in self.dialogue:
            if line.speaker_id not in chars or not line.text.strip():
                raise ValueError(f"台词 {line.line_id} 角色不存在或正文为空")
        for shot in self.shots:
            if shot.scene_id not in scenes or not shot.positive_prompt.strip():
                raise ValueError(f"镜头 {shot.shot_id} 场景不存在或提示词为空")
            for ref in shot.characters:
                cid = ref.character_id
                if cid not in chars:
                    raise ValueError(f"镜头 {shot.shot_id} 角色不存在")
                if ref.outfit_id and ref.outfit_id not in outfits[cid]:
                    raise ValueError(f"镜头 {shot.shot_id} 服装不存在")
            if not set(shot.dialogue_ids) <= lines:
                raise ValueError(f"镜头 {shot.shot_id} 引用了不存在的台词")
            if not set(shot.prop_ids) <= props:
                raise ValueError(f"镜头 {shot.shot_id} 引用了不存在的道具")
            for refs in (shot.image_references, shot.video_references):
                if len({r.asset_id for r in refs}) != len(refs):
                    raise ValueError("同一路线不能重复引用一份素材，请合并用途说明")
                for ref in refs:
                    if ref.target_id and ref.purpose in targets and ref.target_id not in targets[ref.purpose]:
                        raise ValueError(f"参考 {ref.asset_id} 绑定的 {ref.purpose} ID 不存在")
                    if ref.purpose in {"ambience","music"}:
                        raise ValueError("音频参考尚未接入视频生成，请在配音页选择独立音轨")
            if shot.end_frame and shot.end_frame.target_id and shot.end_frame.target_id not in targets["end_frame"]:
                raise ValueError("尾帧绑定的镜头 ID 不存在")
            used.extend(shot.dialogue_ids)
        if len({r.asset_id for r in self.audio_tracks})!=len(self.audio_tracks) or any(r.purpose not in {"ambience","music"} for r in self.audio_tracks):
            raise ValueError("独立音轨用途不正确或重复")
        if len(used) != len(set(used)) or set(used) != lines:
            raise ValueError("首版要求每句台词归属一个镜头；音频可在该镜头内延长时间线")
        return self


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


DEFAULT_PLANNING_MAX_TOKENS = 12000


class AliyunSettings(SettingsModel):
    base_url: str = ""
    tts_ws_url: str = ""
    api_key_env: str = "DASHSCOPE_API_KEY"
    llm_model: str = ""
    llm_output_mode: Literal["auto", "json_schema", "json_object"] = "auto"
    shot_plan_max_tokens: int = Field(default=DEFAULT_PLANNING_MAX_TOKENS, gt=0)
    tts_model: str = ""
    voices: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=120, gt=0, le=3600)
    api_concurrency: int = Field(default=2, ge=1, le=8)
    max_tts_characters_per_run: int = Field(default=10000, ge=1)


class ComfySettings(SettingsModel):
    base_url: str = "http://127.0.0.1:8188"
    poll_seconds: float = Field(default=2, ge=0.05)
    job_timeout_seconds: float = Field(default=3600, gt=0)
    image_workflow: str = "workflows/local-image.json"
    video_workflow: str = "workflows/local-video.json"
    reference_image_workflow: str = "workflows/reference-image.json"
    first_last_workflow: str = "workflows/h3-first-last.json"
    ref2va_workflow: str = "workflows/h3-ref2va.json"
    fine_video_workflow: str = "workflows/h3-fine.json"
    fine_first_last_workflow: str = "workflows/h3-first-last-fine.json"
    fine_ref2va_workflow: str = "workflows/h3-ref2va-fine.json"
    max_video_seconds: float = Field(default=8, ge=4, le=15)
    aspect_ratio: Literal["9:16", "16:9", "1:1"] = "9:16"
    megapixels: float = Field(default=0.5, ge=0.1, le=4)
    models_path: str = "models"


class MediaSettings(SettingsModel):
    ffmpeg: str = ""
    ffprobe: str = ""
    font_file: str = "C:/Windows/Fonts/msyh.ttc"
    font_name: str = "Microsoft YaHei"
    width: int = Field(default=720, ge=128, le=4096, multiple_of=2)
    height: int = Field(default=1280, ge=128, le=4096, multiple_of=2)
    fps: int = Field(default=24, ge=1, le=60)
    audio_sample_rate: int = 48000
    dialogue_lead_seconds: float = Field(default=0.25, ge=0, le=5)
    dialogue_gap_seconds: float = Field(default=0.15, ge=0, le=5)
    dialogue_tail_seconds: float = Field(default=0.3, ge=0, le=5)
    export_profile: Literal["preview", "fine"] = "preview"
    native_audio_gain: float = Field(default=0.35, ge=0, le=2)
    ambience_gain: float = Field(default=0.35, ge=0, le=2)
    music_gain: float = Field(default=0.18, ge=0, le=2)


class UpscaleSettings(SettingsModel):
    enabled: bool = False
    workflow: str = "workflows/seedvr2-upscale.json"
    multiplier: float = Field(default=2, gt=1, le=4, allow_inf_nan=False)
    split_latent: bool = True


class Limits(SettingsModel):
    max_shots: int = Field(default=30, ge=1, le=200)
    max_jobs: int = Field(default=150, ge=1)
    max_retries: int = Field(default=2, ge=0, le=5)
    max_project_seconds: float = Field(default=600, gt=0)


class VideoSamplingSettings(SettingsModel):
    base_frames: int = Field(default=8, ge=2, le=32)
    max_frames: int = Field(default=20, ge=2, le=64)
    interval_frames: int = Field(default=5, ge=3, le=12)
    risk_window_seconds: float = Field(default=1.0, gt=0, le=5)
    max_extra_reviews: int = Field(default=1, ge=0, le=3)
    frame_width: int = Field(default=512, ge=128, le=1024)

    @model_validator(mode="after")
    def capacity(self):
        if self.max_frames < self.base_frames:
            raise ValueError("视频采样容量不能小于基础帧数")
        return self


class QualitySettings(SettingsModel):
    enabled: bool = False
    vision_model: str = Field(default="", max_length=200)
    auto_repair: bool = True
    max_review_calls: int = Field(default=60, ge=1, le=1000)
    max_project_repairs: int = Field(default=8, ge=0, le=200)
    video_enabled: bool = False
    video_auto_repair: bool = False
    max_video_review_calls: int = Field(default=20, ge=1, le=200)
    max_video_repairs: int = Field(default=3, ge=0, le=30)
    video_sampling: VideoSamplingSettings = Field(default_factory=VideoSamplingSettings)
    black_min_seconds: float = Field(default=.5, gt=0, le=5)
    asr_model: str = Field(default="", max_length=200)
    asr_max_calls: int = Field(default=0, ge=0, le=200)

    @model_validator(mode="after")
    def configured(self):
        self.vision_model = self.vision_model.strip()
        if (self.enabled or self.video_enabled) and not self.vision_model:
            raise ValueError("启用画面质检前，请填写支持图片输入的视觉模型")
        return self


class AutonomySettings(SettingsModel):
    default_strategy: Literal["manual", "casting_confirm", "autonomous"] = "autonomous"
    max_model_calls: int = Field(default=120, ge=1, le=2000)
    max_gpu_tasks: int = Field(default=60, ge=1, le=500)
    max_repairs_per_problem: int = Field(default=2, ge=0, le=10)
    max_repairs_per_shot: int = Field(default=2, ge=0, le=20)
    max_episode_repairs: int = Field(default=20, ge=0, le=200)
    max_runtime_seconds: int | None = None  # Read legacy project settings only. No wall-clock cutoff.
    max_cast_candidates: int = Field(default=2, ge=1, le=4)
    max_evidence_reviews: int = Field(default=1, ge=0, le=3)
    shot_concurrency: int = Field(default=2, ge=1, le=4)
    allow_original_on_upscale_failure: bool = True
    allow_defective_delivery: bool = False
    estimated_model_call_cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_strategy_random_retries: int = Field(default=0,ge=0,le=3)
    strategy_random_retry_codes: list[Literal["distortion","wrong_scene_prop","missing_subject"]] = Field(default_factory=list)
    strategy_random_retry_reason: str = Field(default="",max_length=1000)

    @model_validator(mode="after")
    def bounded_random_policy(self):
        if self.max_strategy_random_retries and (not self.strategy_random_retry_codes or not self.strategy_random_retry_reason.strip()):
            raise ValueError("随机返工必须明确适用问题和限次原因")
        return self

    @model_serializer(mode="wrap")
    def legacy_policy_dump(self,handler):
        value=handler(self)
        if not self.max_strategy_random_retries:
            for key in ("max_strategy_random_retries","strategy_random_retry_codes","strategy_random_retry_reason"):value.pop(key,None)
        return value


class Settings(SettingsModel):
    schema_version: str = "0.1"
    aliyun: AliyunSettings = Field(default_factory=AliyunSettings)
    comfyui: ComfySettings = Field(default_factory=ComfySettings)
    media: MediaSettings = Field(default_factory=MediaSettings)
    limits: Limits = Field(default_factory=Limits)
    quality: QualitySettings = Field(default_factory=QualitySettings)
    upscale: UpscaleSettings = Field(default_factory=UpscaleSettings)
    autonomy: AutonomySettings = Field(default_factory=lambda: AutonomySettings())

    @classmethod
    def load(cls, root: Path):
        load_env(root / ".env")
        path = root / "config.json"
        if not path.exists():
            raise AgentError("缺少 config.json；请先运行 init，再填写 API 配置")
        return cls.model_validate(read_json(path))

    def validate_plan(self, plan: Plan, *, check_dimensions=False):
        seconds = sum(s.estimated_duration_seconds for s in plan.shots)
        if len(plan.shots) > self.limits.max_shots or seconds > self.limits.max_project_seconds:
            raise AgentError("分镜超过配置的镜头数或时长预算")
        if not math.isfinite(seconds):
            raise AgentError("分镜时长不合法")
        ratio = {"9:16": 9 / 16, "16:9": 16 / 9, "1:1": 1}[plan.aspect_ratio]
        if check_dimensions and abs(self.media.width / self.media.height - ratio) > 0.01:
            raise AgentError("分镜画幅与导出尺寸不一致；请调整 media.width/height")

    def local_path(self, root: Path, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else root / path
