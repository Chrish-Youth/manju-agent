"""同一套制作前检查供工作台、命令行和真实派发入口使用。"""
import os
import re
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path

from . import cloud_auth
from .aliyun import AliyunClient
from .bailian import live_blocker, request_seconds
from .desktop import DesktopProject, PROJECT_ID
from .generation import CloudOptions, Generation
from .media import Media
from .models import Plan
from .production_cost import estimate
from .store import Store
from .story import require_valid
from .tts import voice_for
from .util import AgentError, digest, read_json, safe_error

UPLOADS = [
    "剧本、人物设定、分镜与导演指令",
    "定妆和画面提示词、选中的角色与服装参考图、视频首帧及按需尾帧",
    "审核用的参考图、候选画面及视频抽帧",
    "独立配音的台词、音色和情绪指令（不把配音传给视频模型）",
]


def blocked(reason):
    return AgentError("全云端制作未放行。" + reason, code="cloud_generation_unavailable",
                      category="input_constraint")


def saved_project(root, pid):
    if not isinstance(pid, str) or not PROJECT_ID.fullmatch(pid):
        raise blocked("请指定已保存的云端项目。")
    path = root / "data/gui/projects" / (pid + ".json")
    try:
        project = DesktopProject(**read_json(path))
    except (OSError, ValueError, TypeError, AgentError):
        raise blocked("请检查已保存的项目记录。") from None
    if project.project_id != pid or project.production_mode != "cloud":
        raise blocked("项目编号或制作模式不匹配。")
    return project


def _validate_project(root, settings, project, spec):
    pid = project.project_id
    story = root / "data/gui/inputs" / (pid + ".txt")
    if (Path(project.story_file).resolve() != story or story.resolve() != story
            or not 0 < project.seconds <= settings.limits.max_project_seconds):
        raise AgentError("请核对本项目的剧本路径及目标时长。")
    text = story.read_text(encoding="utf-8-sig").strip()
    if not text or project.fingerprint != digest([project.name, text, project.seconds, project.aspect, spec.model_dump()]):
        raise AgentError("已保存的剧本或规格发生变化，请重新保存并检查。")
    if (project.production_strategy not in {"autonomous", "casting_confirm"} or project.static_only
            or project.hd or project.aspect not in {"9:16", "16:9", "1:1"}):
        raise AgentError("请选择自主制作或定妆确认，关闭纯静态制作和本地高清精修。")
    if type(project.max_repairs_per_shot) is not int or project.max_repairs_per_shot not in (0, 1):
        raise AgentError("单个原镜头自动返工上限应为 0 或 1。")
    if not project.plan_path:
        return None
    path = Path(project.plan_path).resolve()
    if not path.is_relative_to(root / "projects" / pid):
        raise AgentError("分镜路径不属于此项目。")
    raw = read_json(path)
    Generation.read(raw).require_local()
    plan = Plan.model_validate(raw)
    if (plan.project_id != pid or plan.aspect_ratio != project.aspect or not plan.story_facts
            or plan.story_facts.source_text != text
            or plan.production_strategy != project.production_strategy):
        raise AgentError("分镜与项目、原剧本、画幅或策略不一致，或缺少故事事实。")
    require_valid(plan)
    settings.validate_plan(plan, check_dimensions=True)
    return plan


UNVERIFIED = "unverified-"


def confirm_permission(scope, accepted):
    if not isinstance(scope, str) or not scope or accepted is not scope.startswith(UNVERIFIED):
        raise blocked("权限状态与确认不符。若权限未核实，请单独确认风险（CLI 加 --accept-unverified）。")


def _access(settings, models):
    checks = cloud_auth.probe_access(settings, models)
    if not checks:
        raise AgentError("未收到百炼授权检查结果。")
    for item in checks:
        if item.get("unverified") or item.get("code") == "empty_authorized_list":
            item.update(status="warning", unverified=True,
                        message=item["message"] + " 模型权限未核实，继续可能部分扣费后失败。")
    return checks


def cloud_check(root, settings, pid, *, probe=True, options=None):
    """Only the explicit probe sends GETs. Never create a database, job or project here."""
    checks = []
    report = dict(ok=False, checks=checks, scope="", models=[], uploads=UPLOADS.copy(),
                  max_repairs_per_shot=None, estimate=None)
    name = "项目与规格"
    try:
        root = root.resolve()
        project = saved_project(root, pid)
        spec = Generation.read(project)
        settings = project.production_settings(settings)
        plan = _validate_project(root, settings, project, spec)
        options = options or CloudOptions.load(root)
        video = spec.validate_cloud(options)
        samples = {}
        if spec.native:
            report["uploads"][-1] = "角色参考样音（百炼临时存储）、完整台词与情绪指令；原生有声，不逐句配音"
            if plan:
                from .native_voice import validate_samples
                samples = project.voice_samples or {}
                validate_samples(root, plan, samples)
            report["voice_samples"] = samples
        reason = live_blocker(options, video)
        if reason:
            raise AgentError(reason)
        request_seconds(spec, options, 2)
        db = root / "data/state.db"
        requests = {}
        with closing(Store(db, read_only=True)) if db.is_file() else nullcontext() as store:
            if store and store.db.execute(
                    "SELECT 1 FROM jobs WHERE project_id=? AND json_extract(payload,'$.simulated')=1 LIMIT 1",
                    (pid,)).fetchone():
                raise AgentError("本项目已有模拟任务，请复制剧本新建独立云端项目。")
            if plan:
                from .cloud_generation import check_shots
                requests = check_shots(plan, spec, options, supports_last_frame=True, settings=settings, store=store)
        image_rate, video_rate = options.image_yuan_per_output, video.resolutions[spec.video_resolution]
        if not image_rate or not video_rate:
            raise AgentError("请先核对并填写所选模型的图片和视频单价。")
        quote = estimate(plan, project.seconds, False, request_seconds=requests,
                         image_yuan_per_output=image_rate, video_yuan_per_second=video_rate)
        report.update(estimate=quote, max_repairs_per_shot=project.max_repairs_per_shot)
        audio_label = "原生有声 · 字幕时间估算" if spec.native else "独立配音"
        q = settings.quality
        align = spec.native and q.asr_model and q.asr_max_calls
        if align:
            audio_label = "原生有声 · 逐镜识别对齐"
            report["uploads"].append("对白镜头的原声音轨（语音识别）")
            checks.append(dict(name="台词核查", status="warning",
                               message=f"每个对白镜头识别一次，项目共用上限 {q.asr_max_calls} 次。识别费用另计，失败时估算字幕。"))
        checks.append(dict(name=name, status="ok", message=f"{video.label} · {spec.video_resolution} · {audio_label} · 本地合成"))
        if not plan:
            checks.append(dict(name="估算范围", status="warning", message="尚无分镜，当前仅按目标时长估算视频，规划后按镜头申请秒数和图片数重算。"))
        elif spec.native:
            checks.append(dict(name="估算范围", status="ok", message="按台词与停顿估算并逐镜向上取整，样音已校验。"))
        elif plan.dialogue:
            checks.append(dict(name="估算范围", status="ok", message="按可复用配音时长校正，待配音镜头的申请秒数可能增加。"))
        name = "百炼配置"
        if os.environ.get("DASHSCOPE_LOGGING_LEVEL") == "debug":
            raise AgentError("请关闭 DashScope 调试日志再制作，避免记录原始请求与素材。")
        cloud_auth.validate_credentials(settings)
        models = [settings.aliyun.llm_model, settings.quality.vision_model]
        if align:
            models.append(q.asr_model)
        if not spec.native:
            models.append(settings.aliyun.tts_model)
        models = list(dict.fromkeys([*models, spec.image_model, spec.video_model]))
        if any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", m) or m.startswith("sk-") for m in models):
            raise AgentError("请填写有效的编剧、审核、配音、图片和视频模型编号。")
        report["models"] = models
        client = AliyunClient(settings.aliyun)
        client.ready("story")
        client.ready("quality", settings.quality.vision_model)
        if not spec.native:
            client.ready("tts")
            if (not plan and not any(v.strip() for v in settings.aliyun.voices.values())
                    or plan and any(not voice_for(settings, plan, line).strip() for line in plan.dialogue)):
                raise AgentError("请先配置所需角色的配音音色。")
        checks.append(dict(name=name, status="ok", message="北京地域、密钥格式、模型及音色配置已检查。"))
        name = "成片环境"
        media = Media(settings.media).doctor()
        if not all(media.get(k) for k in ("subtitle_filter", "h264_encoder", "font_file_exists")):
            raise AgentError("请检查 FFmpeg 的字幕、H.264 编码和中文字体。")
        checks.append(dict(name=name, status="ok", message="FFmpeg 编码、字幕滤镜和字体可用。"))
        # The worker may advance only the plan part after it produces the first plan.
        base = digest([pid, project.fingerprint, project.production_strategy, spec.route(options),
                       image_rate, video_rate, settings.model_dump()])
        if align:
            base = digest([base, "native-shot-asr-v1"])
        if samples:
            base = digest([base, samples])
        scope = base + "." + digest(plan.model_dump() if plan else None)
        if probe:
            name = "百炼授权"
            access = _access(settings, models)
            checks.extend(access)
            if any(c.get("unverified") for c in access):
                report["permission_unverified"] = True
                scope = UNVERIFIED + scope
        if not any(c["status"] == "error" for c in checks):
            report.update(ok=True, scope=scope)
    except AgentError as exc:
        checks.append(dict(name=name, status="error", message=safe_error(exc)))
    except (ValueError, TypeError, OSError, sqlite3.Error, AttributeError, KeyError):
        checks.append(dict(name=name, status="error", message="无法核验，请检查项目文件、配置与运行环境。"))
    return report


def require_scope(root, settings, pid, scope, *, probe=False, options=None, accept_unverified=False):
    if not scope or not isinstance(scope, str):
        raise blocked("请先进行云端检查并确认本次费用与上传范围。")
    report = cloud_check(root, settings, pid, probe=False, options=options)
    if not report["ok"]:
        raise blocked(next(c["message"] for c in report["checks"] if c["status"] == "error"))
    if scope.removeprefix(UNVERIFIED) != report["scope"]:
        raise blocked("项目、分镜、模型配置或单价已改变，请重新检查并确认。")
    if probe:
        confirm_permission(scope, accept_unverified)
        for item in _access(settings, report["models"]):
            if item["status"] == "error" or item.get("unverified") and not accept_unverified:
                raise blocked(item["message"])
    report["scope"] = scope
    return report


def next_plan_scope(root, settings, pid, previous, plan):
    """Carry the same consent across a plan produced by this action, never across input changes."""
    scope = previous.split(".", 1)[0] + "." + digest(plan.model_dump())
    require_scope(root, settings, pid, scope)
    return scope
