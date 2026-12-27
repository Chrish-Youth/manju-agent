"""Project generation choices. Keep catalogues and rates outside Settings/Plan hashes."""
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .util import AgentError, read_json

Resolution = Literal["480P", "720P", "1080P"]
Rate = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
ModelId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")]


class VideoOption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: ModelId
    api: str = ""
    label: str = Field(min_length=1, max_length=100)
    audio_mode: Literal["separate", "driving"]
    help: str = Field(default="", max_length=300)
    # An absent key means unsupported. A null value means unverified.
    resolutions: dict[Resolution, Rate | None] = Field(min_length=1)


class CloudOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_model: ModelId
    image_api: str = ""
    image_yuan_per_output: Rate | None = None
    video_model: ModelId
    video_resolution: Resolution
    video_models: list[VideoOption]

    def video(self, model_id, resolution):
        for option in self.video_models:
            if option.id == model_id and resolution in option.resolutions:
                return option
        raise AgentError("请重新选择支持当前清晰度的视频模型。")

    @model_validator(mode="after")
    def valid_defaults(self):
        if len({v.id for v in self.video_models}) != len(self.video_models):
            raise ValueError("视频模型编号重复")
        self.video(self.video_model, self.video_resolution)
        return self

    @classmethod
    def load(cls, root):
        path = root / "cloud_models.json"
        if not path.exists():
            path = Path(__file__).with_name("cloud_models.json")
        try:
            return cls.model_validate(read_json(path))
        except (OSError, ValueError, AgentError) as exc:
            raise AgentError("云端配置无法使用，请核对 cloud_models.json 中的模型、默认规格和单价。") from exc


class Generation(BaseModel):
    """The only fields copied from forms to project identity. Never copy a price."""
    model_config = ConfigDict(from_attributes=True, frozen=True)
    production_mode: Literal["local", "cloud"] = "local"
    image_model: str = ""
    video_model: str = ""
    video_resolution: str = ""
    audio_mode: str = ""

    @classmethod
    def read(cls, source):
        try:
            spec = cls.model_validate(source)
        except ValidationError as exc:
            raise AgentError("制作模式或生成规格无效，请核对项目。") from exc
        if spec.production_mode == "local" and spec != cls():
            raise AgentError("本地项目不能使用云端生成规格。")
        return spec

    @property
    def native(self):
        return self.production_mode == "cloud" and self.audio_mode == "native_locked"

    def validate_cloud(self, options):
        if self.image_model != options.image_model:
            raise AgentError("项目图片模型与当前配置不符，请恢复配置或复制剧本新建。")
        video = options.video(self.video_model, self.video_resolution)
        if self.native:
            if (video.id, video.api, video.audio_mode) != ("wan3.0-video", "wan-video-3.0", "separate"):
                raise AgentError("原生有声仅支持万相 3.0 标准版。")
        elif self.audio_mode != video.audio_mode:
            raise AgentError("项目音频模式与视频模型不符，请核对原规格。")
        return video

    def route(self, options):
        video = self.validate_cloud(options)
        return {"generation_spec": self.model_dump(), "image_api": options.image_api,
                "video_api": video.api}

    def require_local(self):
        if self.production_mode == "cloud":
            raise AgentError("全云端制作请先保存项目、检查百炼权限并明确确认本次制作。未提交任务或回退本地。",
                             code="cloud_generation_unavailable", category="input_constraint")


def project_generation(root, project_id):
    path = root / "data" / "gui" / "projects" / (project_id + ".json")
    if path.is_file():
        record = read_json(path)
        if not isinstance(record, dict) or record.get("project_id") != project_id:
            raise AgentError("制作模式所属项目不一致，请重新打开项目。")
        return Generation.read(record)
    return Generation()


def project_settings(root, project_id, settings):
    """Apply the saved policy before the first planning or director reservation."""
    if project_generation(root, project_id).production_mode == "local":
        return settings
    from .cloud_preflight import saved_project
    project = saved_project(root, project_id)
    if type(project.max_repairs_per_shot) is not int or project.max_repairs_per_shot not in (0, 1):
        raise AgentError("请核对云端项目的单镜返工上限。")
    return project.production_settings(settings)


def require_local_project(root, project_id):
    """Guard CLI and direct entry points before any provider or recovery calls."""
    project_generation(root, project_id).require_local()
