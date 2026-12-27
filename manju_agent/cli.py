from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path

import httpx

from .aliyun import AliyunClient
from .comfy import ComfyClient
from .demo import demo_plan, image_provider, tts_provider
from .engine import Production
from .generation import Generation, require_local_project
from .media import Media, artifact
from .models import DEFAULT_PLANNING_MAX_TOKENS, Plan, Settings
from .store import Store
from .util import AgentError, UnknownSubmission, WorkspaceLock, digest, read_json, safe_error, write_json
from .workflows import Workflow, extract_local_workflows

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PNG = Path("workflow.png")


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise argparse.ArgumentTypeError("项目/镜头/台词 ID 只能包含英文字母、数字、下划线和短横线")
    return value


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


def director_status(store,project):
    from .director import status
    return status(store,project)


def init(root: Path, import_local: bool):
    root.mkdir(parents=True, exist_ok=True)
    for filename, source in (("config.json", "config.example.json"), (".env", ".env.example")):
        target = root / filename
        if not target.exists():
            shutil.copyfile(DEFAULT_ROOT / source, target)
    example = root / "examples/story.txt"
    source = DEFAULT_ROOT / "examples/story.txt"
    if source.exists() and not example.exists():
        example.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, example)
    if import_local and not (root / "workflows/local-image.json").exists():
        emit(extract_local_workflows(root / DEFAULT_PNG, root / "workflows"))
    emit({"root": str(root), "config": str(root / "config.json"), "credentials": "API 地址、模型、密钥和音色留空，由用户填写"})


def doctor(root, settings, *, for_production=False, plan=None, static_only=False, strategy=None):
    if plan:
        require_local_project(root, plan.project_id)
    report = {"workspace": str(root), "aliyun": {"api_key_present": bool(os.environ.get(settings.aliyun.api_key_env)), "base_url_configured": bool(settings.aliyun.base_url), "llm_model_configured": bool(settings.aliyun.llm_model), "tts_model_configured": bool(settings.aliyun.tts_model), "voices_configured": bool(settings.aliyun.voices)}, "workflows": {}, "comfyui": {}}
    errors = []
    client = AliyunClient(settings.aliyun)
    planning=for_production and plan is None
    strategy=strategy or (plan.production_strategy if plan else settings.autonomy.default_strategy)
    if plan and plan.production_strategy!=strategy:
        plan=plan.model_copy(update={"production_strategy":strategy})
    keyframes_only=bool(plan and plan.character_lock_enabled and strategy=="manual")
    dynamic=plan and not static_only and not keyframes_only and any(s.workflow_kind!="text_to_image" for s in plan.shots)
    tasks=[]
    if not for_production or planning or strategy!="manual" or dynamic:tasks.append("story")
    if not for_production or (plan and plan.dialogue and not keyframes_only):tasks.append("tts")
    if for_production and (strategy!="manual" or (plan and (settings.quality.enabled or settings.quality.video_enabled))):
        tasks.append("quality")
    report["scope"]="planning" if planning else "active_routes" if for_production else "full"
    report["required_services"]=tasks
    for task in tasks:
        try:
            if task=="quality":
                if not settings.quality.vision_model:raise AgentError("当前制作路线缺少视觉模型")
                client.ready(task,settings.quality.vision_model)
            else:
                client.ready(task)
            if task=="tts" and plan:
                from .tts import voice_for
                if any(not voice_for(settings,plan,line) for line in plan.dialogue):
                    raise AgentError("有对白角色尚未配置音色")
        except Exception as exc:
            errors.append(safe_error(exc))
    report["aliyun"]["configuration_valid"] = not errors
    report["aliyun"]["errors"] = list(dict.fromkeys(errors))
    report["aliyun"]["api_access_check"] = "not_performed_by_doctor"
    if planning:
        # The plan determines voice, image, video and finishing requirements.
        # Production validates these again before casting or rendering.
        emit(report)
        return 2 if errors else 0
    comfy = ComfyClient(settings.comfyui, None)
    from .routes import status as route_status, required
    wanted=required(plan,settings,static_only=static_only,keyframes_only=keyframes_only) if for_production else None
    report["routes"]=route_status(root,settings,comfy,required_routes=wanted)
    report["upscale"]={"enabled":settings.upscale.enabled, **report["routes"]["upscale"], "multiplier":settings.upscale.multiplier}
    for name, filename in (("image", settings.comfyui.image_workflow), ("video", settings.comfyui.video_workflow)):
        if wanted is not None and ("text" if name=="image" else "first_frame") not in wanted:continue
        try:
            workflow = Workflow(settings.local_path(root, filename))
            report["workflows"][name] = {"registered": True, "nodes": len(workflow.graph), "hash": workflow.hash}
            comfy.preflight(workflow)
            workflow.build({"aspect_ratio": settings.comfyui.aspect_ratio})
            report["workflows"][name]["compatible"] = True
        except Exception as exc:
            report["workflows"].setdefault(name, {"registered": False})
            report["workflows"][name].update(compatible=False, error=safe_error(exc))
    if wanted is not None:
        report["required_routes"]=sorted(wanted)
        for route in wanted-{"text","first_frame"}:
            info=report["routes"][route]
            report["workflows"][route]={**info,"compatible":info["available"]}
    comfy.close()
    try:
        response = httpx.get(settings.comfyui.base_url.rstrip("/") + "/system_stats", timeout=3)
        response.raise_for_status()
        report["comfyui"] = {"reachable": True}
    except Exception as exc:
        report["comfyui"] = {"reachable": False, "error": safe_error(exc)}
    report["media"] = Media(settings.media).doctor()
    report["dashscope_version"] = importlib.metadata.version("dashscope")
    emit(report)
    aliyun_ok = all(report["aliyun"].get(k) for k in ("api_key_present", "base_url_configured", "llm_model_configured", "tts_model_configured", "voices_configured", "configuration_valid"))
    if for_production:aliyun_ok=not errors
    return 0 if report["comfyui"].get("reachable") and aliyun_ok and all(w.get("compatible") for w in report["workflows"].values()) and all(report["media"].get(k) for k in ("subtitle_filter", "h264_encoder", "font_file_exists")) else 2


def planning_payload(settings,client,project,story,seconds,aspect,strategy):
    payload = {"story_hash": digest(story), "project_id": project, "seconds": seconds, "aspect": aspect, "model": settings.aliyun.llm_model, "host": settings.aliyun.base_url, "max_shots": settings.limits.max_shots, "schema_hash": digest([Plan.model_json_schema(), client.plan_response_format()]), "prompt_version": 9,"strategy":strategy}
    if settings.aliyun.shot_plan_max_tokens != DEFAULT_PLANNING_MAX_TOKENS:
        payload["shot_plan_max_tokens"] = settings.aliyun.shot_plan_max_tokens
    return payload


def _cloud_project(root, settings, args, pid):
    from .cloud_preflight import blocked, require_scope, saved_project
    project = saved_project(root, pid)
    if (getattr(args, "strategy", None) not in (None, project.production_strategy)
            or any(getattr(args, k, False) for k in ("retry_unknown", "hd", "validation_budget", "validation_campaign"))
            or getattr(args, "static_only", False) and not getattr(args, "keyframes_only", False)):
        raise blocked("该命令与项目规格不符，或请求了不支持的重试。")
    if args.command == "plan":
        if (Path(args.story).resolve() != Path(project.story_file).resolve() or args.seconds != project.seconds
                or args.aspect != project.aspect or project.plan_path):
            raise blocked("请按原始剧本、时长和画幅规划，已有分镜请使用续跑。")
    elif not project.plan_path or (args.command == "render" and
                                   Path(args.plan).resolve() != Path(project.plan_path).resolve()):
        raise blocked("必须使用当前项目已保存的分镜。")
    if getattr(args, "hd_only", False):
        if (args.command not in ("render", "resume") or args.confirm_cloud or args.accept_unverified
                or args.no_voice or args.keyframes_only or not project.output_path
                or project.production_strategy not in {"autonomous", "casting_confirm"}):
            raise blocked("本地放大只接受已交付的原版，不接受云端制作参数。")
        return project
    require_scope(root, settings, pid, args.confirm_cloud, probe=args.command == "plan",
                  accept_unverified=args.accept_unverified)
    return project


def _publish_cloud_plan(root, project, path, *, output="", stage="分镜就绪"):
    # DesktopWorker publishes its own snapshot and protects concurrent edits.
    if project and os.environ.get("MANJU_DESKTOP_KEEP_CANCEL") != "1":
        from .desktop import DesktopWorkspace
        from .cloud_preflight import saved_project
        if saved_project(root, project.project_id).plan_path != project.plan_path:
            return
        project.plan_path, project.generation_started = str(path), True
        project.stage, project.output_path = stage, output
        DesktopWorkspace(root).save(project)


def story_plan(root, settings, args, *, planning_client=None):
    project = None
    if getattr(args, "production_mode", None) == "cloud":
        project = _cloud_project(root, settings, args, args.project)
        settings = project.production_settings(settings)
        project.width, project.height = settings.media.width, settings.media.height
        args.strategy = project.production_strategy
        if not project.generation_started:
            from .desktop import DesktopWorkspace
            project.generation_started = True
            DesktopWorkspace(root).save(project)
    elif planning_client is None:
        require_local_project(root, args.project)
    else:
        from .generation import CloudOptions, project_generation, project_settings
        spec = project_generation(root, args.project)
        if spec.production_mode == "cloud":
            if not callable(getattr(planning_client, "_call", None)):
                spec.require_local()
            spec.validate_cloud(CloudOptions.load(root))
            settings = project_settings(root, args.project, settings)
    if not math.isfinite(args.seconds) or args.seconds <= 0 or args.seconds > settings.limits.max_project_seconds:
        raise AgentError("目标时长必须在项目预算范围内")
    story = Path(args.story).read_text(encoding="utf-8-sig")
    if not story.strip() or len(story) > 50000:
        raise AgentError("故事不能为空，首版最多接受 5 万字符")
    client = planning_client if planning_client is not None else AliyunClient(settings.aliyun)
    if project:
        client.cloud_mode = True
    client.ready("story")
    strategy=getattr(args,"strategy",None) or settings.autonomy.default_strategy
    if strategy!="manual":
        if not settings.quality.vision_model:
            from .diagnostics import fail
            fail("autonomy_vision_missing","自主制作缺少视觉模型；请先在设置中配置",actions=["configure_vision"])
        client.ready("quality",settings.quality.vision_model)
    payload = planning_payload(settings,client,args.project,story,args.seconds,args.aspect,strategy)
    revision = "draft-" + digest(payload)[:20]
    directory = root / "projects" / args.project / "drafts" / revision
    target = directory / "plan.json"
    store = Store(root / "data/state.db")
    try:
        jid = store.ensure(args.project, revision, "story", "plan", payload)
        active = store.db.execute("SELECT revision,path FROM revisions WHERE project_id=?", (args.project,)).fetchone()
        if (active and active["revision"]!=revision and Path(active["path"]).is_file()
                and store.get(jid)["state"] in {"failed","unknown","submitting"}):
            raise AgentError("项目已有后续分镜，不能用历史失败回执覆盖当前版本",code="planning_draft_superseded")
        store.revision(args.project, revision, target)
        with store.lock:
            previous=store.db.execute("SELECT r.revision,j.payload FROM revision_jobs r JOIN jobs j ON j.job_id=r.job_id WHERE r.project_id=? AND j.kind='story' AND r.revision!=? ORDER BY j.updated DESC",(args.project,revision)).fetchall()
        match_keys=("story_hash","project_id","seconds","aspect","model","host","max_shots","schema_hash")
        client.planning_receipt_sources=[root/"projects"/args.project/"drafts"/r["revision"] for r in previous
            if all(json.loads(r["payload"]).get(k)==payload.get(k) for k in match_keys)
            and r["revision"].startswith("draft-") and "/" not in r["revision"] and "\\" not in r["revision"]]
        if store.reusable(jid):
            _publish_cloud_plan(root, project, store.get(jid)["result"]["path"])
            emit({"reused": True, "plan": store.get(jid)["result"]["path"]})
            return
        job = store.get(jid)
        has_receipts = any(directory.glob("*-response.json"))
        if job["state"]!="planned":
            if job["state"]=="failed" and not args.retry_failed and not has_receipts:
                raise AgentError("规划失败，核对失败原因后再重试")
            if job["state"] in ("unknown","submitting","queued","running","validating") and not args.retry_unknown:
                from .reconciliation import local_receipt
                if not local_receipt(root,store,job):
                    raise UnknownSubmission("上次分镜请求尚未对账，未重发")
        from .planning_recovery import verify_selection
        from .planning_dispatch import install
        verify_selection(store,jid,directory/"reference-selection.json")
        install(client,store,settings,job,directory,strategy,retry_failed=args.retry_failed)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "story.txt").write_text(story, encoding="utf-8")
        print("正在生成剧本和分镜……", flush=True)
        try:
            plan = client.plan(story, args.project, args.seconds, args.aspect, settings.limits.max_shots, directory, retry_unknown=args.retry_unknown,allow_repair=strategy!="manual",allow_semantic_repair=strategy!="manual")
            from .character_lock import enable
            plan = enable(plan)
            plan.production_strategy=strategy
            settings.validate_plan(plan)
            write_json(target, plan.model_dump())
            store.update(jid, "succeeded", result={"path": str(target), "files": [artifact(target), artifact(directory / "usage.json")]})
            _publish_cloud_plan(root, project, target)
            emit({"plan": str(target), "shots": len(plan.shots), "dialogue": len(plan.dialogue)})
        except Exception as exc:
            if isinstance(exc, AgentError) and exc.problem["code"] == "director_stopped":
                # The planning guard already preserved any completed stages.
                raise
            from .diagnostics import from_exception
            problem = from_exception(exc, stage="story_planning", jid=jid)
            state = "unknown" if isinstance(exc, UnknownSubmission) else "failed"
            latest = store.get(jid)
            prior = store.db.execute("SELECT detail FROM problems WHERE job_id=? ORDER BY problem_id DESC LIMIT 1",(jid,)).fetchone()
            if (latest["state"]!=state or latest["attempts"]!=job["attempts"]
                    or not prior or json.loads(prior[0])!=problem or not (directory/"problem.json").is_file()):
                store.update(jid,state,error=safe_error(exc))
                store.put_problem(problem,jid)
                write_json(directory/"problem.json",problem)
            raise
    finally:
        store.close()


def production_plan(path):
    raw = read_json(Path(path))
    # Plan ignores unrelated fields. Never silently drop an explicit cloud mode.
    Generation.read(raw).require_local()
    return Plan.model_validate(raw)


def render(root, settings, args, plan=None):
    project = None
    if getattr(args, "production_mode", None) == "cloud":
        from .cloud_preflight import blocked
        pid = production_plan(args.plan).project_id if args.command == "render" else args.project
        project = _cloud_project(root, settings, args, pid)
        plan = production_plan(project.plan_path)
        settings = project.production_settings(settings)
        width, height = ((project.width, project.height) if args.hd_only
                         else (settings.media.width, settings.media.height))
        if (plan.project_id != pid or args.width is not None and (args.width, args.height) != (width, height)):
            raise blocked("项目或输出尺寸不匹配。")
        settings.media.width, settings.media.height = width, height
        if args.hd_only:
            if plan.production_strategy != project.production_strategy or plan.aspect_ratio != project.aspect:
                raise blocked("原版与当前项目规格不一致。")
            # Only the local post-production path is allowed here. Never bind a cloud provider.
            from .director import Director
            from .upscale import enhance
            production = Production(root, settings)
            try:
                production.retry_failed = args.retry_failed
                result = asyncio.run(enhance(Director(production), plan, cloud_project=project))
                emit(result)
            finally:
                production.close()
            return
        project.width, project.height = width, height
    elif getattr(args, "project", None):
        require_local_project(root, args.project)
    if plan is None:
        if args.command == "render":
            plan = production_plan(args.plan)
        else:
            store = Store(root / "data/state.db")
            try:
                plan = production_plan(store.current(args.project)["path"])
            finally:
                store.close()
    if getattr(args, "project", None) and args.project != plan.project_id:
        raise AgentError("分镜不属于所选项目，请核对后再继续。")
    if not project:
        require_local_project(root, plan.project_id)
    if args.command == "regenerate-shot":
        shot = next((s for s in plan.shots if s.shot_id == args.shot), None)
        if not shot:
            raise AgentError("镜头 ID 不存在")
        shot.generation += 1
        shot.seed = (shot.seed + 1) % (2**63 - 1)
        plan.source_revision += 1
    elif args.command == "regenerate-line":
        if project and Generation.read(project).native:
            raise AgentError("原生对白随视频生成，请重做对应视频。")
        line = next((line for line in plan.dialogue if line.line_id == args.line), None)
        if not line:
            raise AgentError("台词 ID 不存在")
        line.generation += 1
        plan.source_revision += 1
    cloud_scope = args.confirm_cloud if project else None
    if project and args.command in ("regenerate-shot", "regenerate-line"):
        from .cloud_preflight import next_plan_scope
        from .desktop import DesktopWorkspace
        from .workbench_recovery import require_tails
        settings.validate_plan(plan, check_dimensions=True)
        store = Store(root / "data/state.db")
        try:
            require_tails(root, store, project, plan)
        finally:
            store.close()
        updated_path = root / "projects" / plan.project_id / "ui" / ("plan-" + digest(plan.model_dump())[:20] + ".json")
        write_json(updated_path, plan.model_dump())
        project.plan_path, project.output_path, project.generation_started = str(updated_path), "", True
        project.stage = "修改待制作"
        DesktopWorkspace(root).save(project)
        cloud_scope = next_plan_scope(root, settings, project.project_id, args.confirm_cloud, plan)
    validation_budget=None
    if getattr(args,"validation_budget",None):
        from .validation_budget import ValidationBudget,ValidationLimits
        isolated=(DEFAULT_ROOT/"data/production-validation").resolve()
        if not root.is_relative_to(isolated) or not plan.project_id.startswith("validation-"):
            raise AgentError("真实隔离验证只允许 data/production-validation 下的独立工作区和 validation- 项目；不覆盖正式项目")
        if not args.validation_campaign:raise AgentError("隔离验证需指定固定的 --validation-campaign；重启沿用同一标识")
        validation_budget=ValidationBudget(isolated/"campaign-budget.db",args.validation_campaign,ValidationLimits.model_validate(read_json(args.validation_budget)))
    elif getattr(args,"validation_campaign",None):raise AgentError("验收轮次需同时指定预算文件")
    production = Production(root, settings, validation_budget=validation_budget,
                            **({"cloud_scope": cloud_scope, "accept_unverified": args.accept_unverified} if project else {}))
    started = time.time()
    try:
        if getattr(args,"strategy",None):plan.production_strategy=args.strategy
        if plan.production_strategy!="manual":
            from .director import Director
            if os.environ.get("MANJU_DESKTOP_KEEP_CANCEL")!="1":(root/"projects"/plan.project_id/"cancel.request").unlink(missing_ok=True)
            async def produce():
                from .upscale import enhance
                director=Director(production)
                if args.hd_only:
                    return await enhance(director,plan)
                result=await director.run(plan,no_voice=args.no_voice,static_only=args.static_only,
                    keyframes_only=args.keyframes_only,retry_failed=args.retry_failed,retry_unknown=args.retry_unknown)
                if args.hd and result.get("result_state") in {"delivered","delivered_with_defects"}:
                    try:
                        return await enhance(director,director.plan)
                    except Exception as exc:
                        result["hd_warnings"]={"film":safe_error(exc)}
                return result
            result=asyncio.run(produce())
        else:
            if args.hd_only or args.hd:raise AgentError("独立高清精修适用于自主制作的直出版")
            result = asyncio.run(production.render(plan, no_voice=args.no_voice, static_only=args.static_only, retry_failed=args.retry_failed, retry_unknown=args.retry_unknown,keyframes_only=getattr(args,"keyframes_only",False)))
        if project:
            stage = "制作完成" if result.get("result_state") in {"delivered", "delivered_with_defects"} else "待继续制作"
            _publish_cloud_plan(root, project, result.get("plan") or project.plan_path,
                                output=result.get("path", "") if stage == "制作完成" else "", stage=stage)
        emit(result)
    except Exception:
        if project:
            from .director import status
            report = status(production.store, project.project_id) or {}
            if report.get("updated", 0) >= started and report.get("snapshot_path"):
                _publish_cloud_plan(root, project, report["snapshot_path"], stage="待继续制作")
        raise
    finally:
        production.close()
        if validation_budget:validation_budget.close()


def export_existing(root, settings, args):
    store = Store(root / "data/state.db")
    try:
        revision = store.current(args.project)
        plan=Plan.model_validate(read_json(Path(revision["path"])))
        if plan.project_id!=args.project:
            raise AgentError("导出版本和项目不匹配")
        if plan.production_strategy!="manual":
            from .character_lock import bind
            from .delivery_audit import approved_export
            from .director import status
            report=status(store,args.project)
            if report and report.get("generation_spec", {}).get("production_mode") == "cloud":
                from .cloud_preflight import saved_project
                settings = saved_project(root, args.project).production_settings(settings)
            # Both editions belong to the original production snapshot.
            direct_id = report.get("delivery_job") if report else None
            if getattr(args,"hd",False):
                if not report or not report.get("hd_job"):raise AgentError("尚无可导出的高清版")
                report={**report,"delivery_job":report["hd_job"],"delivery":report["hd"]}
            if direct_id:
                media=store.get(direct_id)["payload"].get("media",{})
                if media.get("width") and media.get("height"):
                    settings=settings.model_copy(deep=True)
                    settings.media.width,settings.media.height=media["width"],media["height"]
            export=approved_export(store,settings,plan,report)
            if not export:
                raise AgentError("当前版本未通过交付校验，请先恢复制作并核对原有问题",
                                 code="delivery_evidence_invalid",actions=["resume"])
            bind(root,store,plan,strict=True)
            # Re-encoding an adopted film could change its audio or pixels.
            # Copy the exact verified export, including the original mix and sidecars.
            destination=root/"projects"/args.project/"exports"/str(time.time_ns())
            destination.mkdir(parents=True)
            files=[]
            for saved in export["result"]["files"]:
                source=Path(saved["path"])
                path=destination/source.name
                shutil.copyfile(source,path)
                copied=artifact(path)
                if copied["sha256"]!=saved["sha256"]:
                    raise AgentError("导出时素材发生变化，请重新核对",code="delivery_evidence_invalid")
                files.append(copied)
            emit({**export["result"],"path":files[0]["path"],"files":files,"source_job":export["job_id"],
                  "result_state":report["result_state"],"speech_audit":report.get("speech_audit",{"status":"not_checked"})})
            return
    finally:
        store.close()
    delivery = read_json(Path(revision["path"]).parent / "delivery.json")
    result = delivery["result"]
    timeline_file = next((f["path"] for f in result["files"] if Path(f["path"]).name == "timeline.json"), None)
    if not timeline_file:
        raise AgentError("尚未完成可导出的时间线；先 render 或 resume")
    timeline = read_json(Path(timeline_file))
    s = settings.media
    if (timeline["width"], timeline["height"], timeline["fps"]) != (s.width, s.height, s.fps):
        raise AgentError("尺寸或帧率改变，需要 render 重建规范化镜头")
    destination = root / "projects" / args.project / "exports" / str(time.time_ns())
    emit(Media(s).export(timeline["clips"], timeline["dialogue"], destination, timeline["title"], preview=timeline["preview"], simulated=timeline["simulated"], max_seconds=settings.limits.max_project_seconds))


def parser():
    p = argparse.ArgumentParser(description="漫剧 Agent：阿里百炼 + 本地 ComfyUI")
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="项目工作区，默认代码目录")
    sub = p.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("init", help="创建空 API 配置，不覆盖已有配置")
    cmd.add_argument("--import-local", action="store_true", help="从已核对的本机 PNG 导入工作流")
    cmd=sub.add_parser("doctor", help="只读诊断；不调用付费模型")
    cmd.add_argument("--confirm-cloud", help=argparse.SUPPRESS)
    cmd.add_argument("--accept-unverified", action="store_true", help=argparse.SUPPRESS)
    cmd.add_argument("--project", type=identifier)
    cmd.add_argument("--production-mode", choices=("local", "cloud"))
    cmd.add_argument("--for-production",action="store_true",help="按制作阶段检查实际使用的路线")
    cmd.add_argument("--plan",type=Path)
    cmd.add_argument("--static-only",action="store_true")
    cmd.add_argument("--strategy",choices=("manual","casting_confirm","autonomous"))
    cmd = sub.add_parser("cloud-prepare", help="仅新建全云端草稿，不上传或制作")
    cmd.add_argument("--video-model", help="配置中的视频模型编号，省略时使用默认模型")
    cmd.add_argument("--video-resolution", help="配置中该模型支持的清晰度，省略时使用默认清晰度")
    cmd.add_argument("--name", required=True)
    cmd.add_argument("--story", required=True, type=Path)
    cmd.add_argument("--seconds", required=True, type=float)
    cmd.add_argument("--aspect", required=True, choices=("9:16", "16:9", "1:1"))
    cmd.add_argument("--strategy", choices=("autonomous", "casting_confirm"), default="autonomous")
    cmd = sub.add_parser("cloud-make", help="确认上传和费用后，按项目规格制作或续跑")
    cmd.add_argument("--project", required=True, type=identifier)
    cmd.add_argument("--confirm-cloud", required=True, metavar="SCOPE")
    cmd.add_argument("--accept-unverified", action="store_true", help="明确接受权限未核实的风险")
    cmd.add_argument("--retry-failed", action="store_true")
    sub.add_parser("gui", help="打开中文桌面制作窗口")
    cmd = sub.add_parser("import-workflow", help="从已展开的 PNG 元数据登记工作流")
    cmd.add_argument("--png", type=Path, default=DEFAULT_PNG)
    cmd = sub.add_parser("plan", help="故事文本生成结构化分镜，会调用填写的 API")
    cmd.add_argument("--accept-unverified", action="store_true", help="明确接受权限未核实的风险")
    cmd.add_argument("--confirm-cloud", metavar="SCOPE")
    cmd.add_argument("--production-mode", choices=("local", "cloud"))
    cmd.add_argument("--story", required=True)
    cmd.add_argument("--project", required=True, type=identifier)
    cmd.add_argument("--seconds", type=float, default=30)
    cmd.add_argument("--aspect", choices=("9:16", "16:9", "1:1"), default="9:16")
    cmd.add_argument("--retry-failed", action="store_true")
    cmd.add_argument("--retry-unknown", action="store_true", help="结果未知时显式重试，可能额外计费")
    cmd.add_argument("--strategy",choices=("manual","casting_confirm","autonomous"),help="新项目默认自主，旧计划默认手动")
    for name in ("render", "resume", "regenerate-shot", "regenerate-line"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--accept-unverified", action="store_true", help="明确接受权限未核实的风险")
        cmd.add_argument("--production-mode", choices=("local", "cloud"))
        cmd.add_argument("--confirm-cloud", metavar="SCOPE")
        if name == "render":
            cmd.add_argument("--plan", required=True)
        else:
            cmd.add_argument("--project", required=True, type=identifier)
        if name == "regenerate-shot":
            cmd.add_argument("--shot", required=True, type=identifier)
        if name == "regenerate-line":
            cmd.add_argument("--line", required=True, type=identifier)
        cmd.add_argument("--no-voice", action="store_true", help="只导出带标识的无配音预览")
        cmd.add_argument("--static-only", action="store_true", help="使用漫画图运镜，跳过动态生成")
        hd=cmd.add_mutually_exclusive_group()
        hd.add_argument("--hd",action="store_true",help="直出完成后另存 SeedVR2 高清版")
        if name in ("render","resume"):
            hd.add_argument("--hd-only",action="store_true",help="仅增强本项目已交付的直出版")
        else:
            cmd.set_defaults(hd_only=False)
        cmd.add_argument("--strategy",choices=("manual","casting_confirm","autonomous"),help="显式切换本次制作策略")
        cmd.add_argument("--keyframes-only",action="store_true",help="只生成整集关键帧，供集中检查后继续制作")
        cmd.add_argument("--retry-failed", action="store_true")
        cmd.add_argument("--retry-unknown", action="store_true", help="无法对账的外部任务显式重试，可能重复生成/计费")
        cmd.add_argument("--width", type=int, help="本次导出宽度，与 --height 一起使用")
        cmd.add_argument("--height", type=int, help="本次导出高度，不修改 config.json")
        cmd.add_argument("--validation-budget",type=Path,help="独立验收冻结预算JSON；仅用于隔离 validation- 项目")
        cmd.add_argument("--validation-campaign",type=identifier,help="固定验收轮次；包含失败、未知和返工，重启不清零")
    for name in ("status", "cancel", "export"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--project", required=True, type=identifier)
        if name=="export":cmd.add_argument("--hd",action="store_true",help="复制已完成的高清版")
    sub.add_parser("demo", help="完整离线链路，模拟画面与音频，不调用 API 或 ComfyUI")
    cmd=sub.add_parser("check-plan",help="离线检查故事事实和连续性，不调用模型")
    cmd.add_argument("--plan",required=True,type=Path)
    cmd=sub.add_parser("migrate-facts",help="将已审核的故事事实附加到旧计划的新副本，不覆盖旧文件")
    cmd.add_argument("--plan",required=True,type=Path)
    cmd.add_argument("--facts",required=True,type=Path)
    cmd.add_argument("--output",required=True,type=Path)
    cmd=sub.add_parser("accept-plan",help="显式记录人工语义检查；确定性错误不能绕过")
    cmd.add_argument("--plan",required=True,type=Path)
    cmd.add_argument("--output",required=True,type=Path)
    cmd.add_argument("--note",required=True)
    cmd=sub.add_parser("accept-artifact",help="查看素材后显式采用当前检查 token，不执行生成")
    cmd.add_argument("--token",required=True)
    sub.add_parser("capabilities",help="查看登记的分层能力证据；不生成或调用模型")
    cmd=sub.add_parser("confirm-capability",help="将独立人工内容标注绑定到完整真实执行记录")
    cmd.add_argument("--id",required=True)
    cmd.add_argument("--annotation",required=True,type=Path)
    cmd.add_argument("--note",required=True)
    return p


def _cloud_cli(root, settings, args):
    from .desktop import DesktopWorkspace, DesktopWorker, read_script
    from .cloud_preflight import require_scope, saved_project
    from .generation import CloudOptions
    workspace = DesktopWorkspace(root)
    if args.command == "cloud-prepare":
        options = CloudOptions.load(root)
        from .bailian import live_blocker
        resolution = options.video_resolution if args.video_resolution is None else args.video_resolution
        video = options.video(options.video_model if args.video_model is None else args.video_model, resolution)
        spec = Generation(production_mode="cloud", image_model=options.image_model, video_model=video.id,
                          video_resolution=resolution, audio_mode=video.audio_mode)
        with WorkspaceLock(root / "data/worker.lock"):
            project = workspace.prepare(args.name, read_script(args.story), args.seconds, args.aspect,
                                        False, settings, generation=spec, draft=True)
            project.production_strategy = args.strategy
            workspace.save(project)
        emit({"project_id": project.project_id, "story_file": project.story_file, **spec.model_dump(),
              "live_blocker": live_blocker(options, video), "image_yuan_per_output": options.image_yuan_per_output,
              "video_yuan_per_second": video.resolutions[resolution]})
        return 0
    project = saved_project(root, args.project)
    require_scope(root, settings, args.project, args.confirm_cloud)
    events = {}
    DesktopWorker(workspace, project, "make", lambda kind, value: events.update({kind: value}),
                  retry_failed=args.retry_failed, cloud_scope=args.confirm_cloud, accept_unverified=args.accept_unverified).run()
    if "complete" not in events:
        raise AgentError(events.get("failed") or "制作已停止，原任务已保留。")
    emit(events["complete"])
    return 0


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "gui":
            from .gui import launch
            return launch(root)
        if args.command == "init":
            with WorkspaceLock(root / "data/worker.lock"):
                init(root, args.import_local)
            return 0
        if args.command == "import-workflow":
            with WorkspaceLock(root / "data/worker.lock"):
                emit(extract_local_workflows(args.png, root / "workflows"))
            return 0
        cloud = getattr(args, "production_mode", None) == "cloud"
        if getattr(args, "confirm_cloud", None) or getattr(args, "accept_unverified", False):
            from .cloud_preflight import confirm_permission
            confirm_permission(args.confirm_cloud, args.accept_unverified)
        if args.command != "cloud-make" and (
                cloud and not (args.project if args.command == "doctor" else args.confirm_cloud or getattr(args, "hd_only", False))
                or not cloud and getattr(args, "confirm_cloud", None)):
            Generation(production_mode="cloud").require_local()
        settings = Settings.load(root)
        if args.command in {"cloud-prepare", "cloud-make"}:
            return _cloud_cli(root, settings, args)
        if args.command=="capabilities":
            from .capabilities import Catalog
            emit(Catalog(root).records());return 0
        if args.command == "check-plan":
            from .story import issues_for
            plan=Plan.model_validate(read_json(args.plan))
            issues=issues_for(plan)
            emit({"project":plan.project_id,"mode":"facts" if plan.story_facts else "legacy_not_analyzed","issues":issues,"ready":not issues})
            return 2 if issues else 0
        if args.command in ("render", "resume", "regenerate-shot", "regenerate-line"):
            if (args.width is None) != (args.height is None):
                raise AgentError("导出宽高需一起指定")
            if args.width is not None and not cloud:
                settings.media = type(settings.media).model_validate(settings.media.model_dump() | {"width": args.width, "height": args.height})
        if args.command == "doctor":
            if cloud:
                from .cloud_preflight import blocked, cloud_check, saved_project
                project = saved_project(root, args.project)
                if (args.static_only or args.strategy not in (None, project.production_strategy)
                        or args.plan and args.plan.resolve() != Path(project.plan_path).resolve()):
                    raise blocked("诊断参数必须与已保存的云端项目一致。")
                if args.for_production and args.confirm_cloud:
                    from .cloud_preflight import require_scope
                    report = require_scope(root, settings, args.project, args.confirm_cloud)
                    report["checks"].append(dict(name="百炼授权", status="warning",
                        message="本步仅复核本地配置和已确认规格，派发前再查询权限。"))
                else:
                    report = cloud_check(root, settings, args.project)
                emit(report)
                return 0 if report["ok"] else 1
            if args.project:
                require_local_project(root, args.project)
            return doctor(root,settings,for_production=args.for_production,
                          plan=production_plan(args.plan) if args.plan else None,
                          static_only=args.static_only,strategy=args.strategy)
        if args.command in ("status", "cancel"):
            store = Store(root / "data/state.db")
            try:
                revision = store.current(args.project)
                if args.command == "status":
                    emit({"project": args.project, "revision": revision["revision"], "jobs": store.listing(args.project),
                          "problems":store.problem_records(args.project), "pending_assessments":store.pending_assessments(args.project),"director":director_status(store,args.project)})
                else:
                    cancel_file = root / "projects" / args.project / "cancel.request"
                    cancel_file.parent.mkdir(parents=True, exist_ok=True)
                    cancel_file.write_text("stop dispatching", encoding="utf-8")
                    emit({"cancel_requested": True, "active_task": "已发出的任务等待完成，不中断共享 ComfyUI 的其他任务"})
            finally:
                store.close()
            return 0
        with WorkspaceLock(root / "data/worker.lock"):
            if args.command=="confirm-capability":
                from .capabilities import Catalog
                emit(Catalog(root).confirm(args.id,annotation_path=args.annotation,note=args.note))
            elif args.command in ("migrate-facts","accept-plan"):
                from .correctness import migrate, review_manually
                emit(migrate(args.plan,args.facts,args.output) if args.command=="migrate-facts" else review_manually(args.plan,args.output,args.note))
            elif args.command=="accept-artifact":
                from .acceptance import adopt_token
                store=Store(root/"data/state.db")
                try: emit(adopt_token(store,args.token))
                finally: store.close()
            elif args.command == "plan":
                if os.environ.get("MANJU_DESKTOP_KEEP_CANCEL") != "1":
                    (root / "projects" / args.project / "cancel.request").unlink(missing_ok=True)
                story_plan(root, settings, args)
            elif args.command == "export":
                export_existing(root, settings, args)
            elif args.command == "demo":
                demo_settings = settings.model_copy(deep=True)
                demo_settings.media.width, demo_settings.media.height, demo_settings.media.fps = 360, 640, 12
                production = Production(root, demo_settings, simulated=True, image_provider=image_provider, tts_provider=tts_provider)
                try:
                    emit(asyncio.run(production.render(demo_plan(), static_only=True, retry_failed=True)))
                finally:
                    production.close()
            else:
                render(root, settings, args)
        return 0
    except KeyboardInterrupt:
        print("制作已中断；已保存任务状态，可用 resume 恢复。", file=sys.stderr)
        return 130
    except Exception as exc:
        print("错误：" + safe_error(exc), file=sys.stderr)
        from .diagnostics import from_exception
        print(json.dumps({"problem":from_exception(exc,stage=args.command)}, ensure_ascii=False), file=sys.stderr)
        return 1
