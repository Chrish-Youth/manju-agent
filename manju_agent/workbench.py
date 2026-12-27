"""Local UI state; production stays in the existing asynchronous CLI worker."""
from __future__ import annotations
import base64
from contextlib import closing
from functools import cache
import hashlib
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
import httpx
from .desktop import DesktopProject, DesktopWorker, DesktopWorkspace, frame_dimensions, read_script
from .generation import CloudOptions, Generation, require_local_project
from .production_cost import estimate, production_cost
from .models import Plan, Settings
from .references import import_asset,resolve,fingerprint,review_references
from .routes import status as route_status
from .comfy import ComfyClient
from .media import artifact
from .quality import ACCEPTED, context_for, run_id_for, technical_review
from .video_quality import context_for as video_context, run_id_for as video_run_id
from .upscale import policy as upscale_policy
from .workflows import Workflow
from .store import Store
from .character_lock import (enable as enable_cast, bind as bind_cast, make_lock, same_lock, look_request, cast_target,
                             shot_context, image_payload, input_map, release_failed_cast)
from .keyframe_edit import report_for, adopt
from .util import AgentError, digest, file_hash, read_json, safe_error, write_json


class Workbench:
    def __init__(self, root: Path, *, worker_factory=DesktopWorker, cloud_transport=None):
        self.root = root.resolve()
        self.cloud_transport = cloud_transport
        self.cloud_confirmation = None
        self.workspace = DesktopWorkspace(self.root)
        self.worker_factory = worker_factory
        self.lock = self.workspace.lock
        self.worker = self.thread = None
        self.busy = False
        self.budget_confirmation = self.resume_confirmation = None
        self._config_hash = file_hash(self.root/"config.json") if (self.root/"config.json").is_file() else None
        self.logs, self.media = [], {}
        self.error, self.phase, self.comfy = "", "等待剧本", "checking"
        self.report, self.project, self.selected = None, None, 0
        self.settings = Settings()
        self.routes = {}
        try:
            self.settings = Settings.load(self.root)
        except Exception as exc:
            self.error = safe_error(exc)
        self.routes=route_status(self.root,self.settings)
        self.form = self.empty_form()
        self.form["strategy"]=self.settings.autonomy.default_strategy
        self._import_existing()
        projects = self.workspace.history()
        draft = {}
        try:
            draft = read_json(self.workspace.directory / "draft.json")
            if not isinstance(draft, dict):
                draft = {}
            self.form.update({k: draft[k] for k in self.form if k in draft})
            self.form["aspect"] = {"竖屏 9:16": "9:16", "横屏 16:9": "16:9", "方形 1:1": "1:1"}.get(self.form["aspect"], self.form["aspect"])
            self.project = next((p for p in projects if p.project_id == draft.get("project_id")), None)
        except (OSError, ValueError, TypeError):
            pass
        if not self.project and not self.form["story"] and projects and "production_mode" not in draft:
            self._select(next((p for p in projects if p.output_path), projects[0]))
        elif self.project:
            self.phase = self.project.stage
            if "strategy" not in draft:self.form["strategy"]=self.project.production_strategy
            if self.project.generation_locked or "production_mode" not in draft:
                self.form.update(Generation.read(self.project).model_dump())

    @staticmethod
    def empty_form():
        return {"name": "我的漫剧", "story": "", "seconds": 30, "aspect": "9:16", "static_only": False,
                "hd":False, "strategy":"autonomous", **Generation().model_dump()}

    def _rows(self, sql, args=()):
        path = self.root / "data/state.db"
        if not path.is_file():
            return []
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
                db.row_factory = sqlite3.Row
                return [dict(row) for row in db.execute(sql, args)]
        except sqlite3.Error:
            return []

    def _owned(self, path):
        file = Path(path).resolve()
        if not file.is_relative_to((self.root / "projects").resolve()):
            raise AgentError("文件不属于当前工作区")
        return file

    def _import_existing(self):
        known = {p.project_id for p in self.workspace.history()}
        for row in self._rows("SELECT * FROM revisions"):
            if row["project_id"] in known or (self.workspace.directory / "projects" / (row["project_id"] + ".json")).exists():
                continue
            try:
                path = self._owned(row["path"])
                raw = read_json(path)
                Generation.read(raw).require_local()
                plan = Plan.model_validate(raw)
                if plan.project_id != row["project_id"]:
                    continue
                source_story = path.parent / "story.txt"
                text = source_story.read_text(encoding="utf-8") if source_story.is_file() else "\n".join([plan.title, *[s.description for s in plan.scenes], *[s.action for s in plan.shots], *[d.text for d in plan.dialogue]])
                source = self.workspace.directory / "inputs" / (plan.project_id + ".txt")
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(text, encoding="utf-8")
                output = ""
                delivery_path = path.parent / "delivery.json"
                if delivery_path.is_file():
                    candidate = self._owned(read_json(delivery_path)["result"]["path"])
                    if candidate.is_file():
                        output = str(candidate)
                seconds = plan.target_duration_seconds
                width, height = frame_dimensions(plan.aspect_ratio, self.settings)
                project = DesktopProject(plan.project_id, plan.title, digest([plan.title, text.strip(), seconds, plan.aspect_ratio]), str(source), seconds, plan.aspect_ratio, True, width, height, path.stat().st_mtime, path.stat().st_mtime, str(path), output, "制作完成" if output else "分镜就绪")
                project.production_strategy=plan.production_strategy
                if plan.production_strategy!="manual":project.static_only=all(s.workflow_kind=="text_to_image" for s in plan.shots)
                self.workspace.save(project)
            except (OSError, ValueError, KeyError, AgentError):
                continue

    def _select(self, project):
        self.project = project
        self.form = {"name": project.name, "story": Path(project.story_file).read_text(encoding="utf-8"), "seconds": project.seconds, "aspect": project.aspect, "static_only": project.static_only,"hd":project.hd,"strategy":project.production_strategy}
        self.form.update(Generation.read(project).model_dump())
        self.selected = 0
        self.phase, self.error, self.logs = project.stage, project.last_error, []

    def save_draft(self):
        write_json(self.workspace.directory / "draft.json", {**self.form, "project_id": self.project.project_id if self.project else ""})

    def _keep_script_draft(self):
        # draft.json is the startup form. Preserve unfiled work before replacing it.
        if not self.form["story"] or self._current_form(self.form):
            return
        path = self.workspace.directory / "script-drafts" / (digest(self.form) + ".json")
        write_json(path, self.form)

    def _script_drafts(self):
        rows = []
        for path in (self.workspace.directory / "script-drafts").glob("*.json"):
            try:
                form = read_json(path)
                if digest(form) == path.stem:
                    rows.append(dict(id=path.stem, name=form["name"], preview=form["story"][:90],
                                     saved=path.stat().st_mtime))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return sorted(rows, key=lambda row: row["saved"], reverse=True)

    def _plan(self, report=...):
        if self.project and self.project.plan_path:
            if isinstance(self.worker,DesktopWorker) and self.busy and self.project.production_strategy!="manual" and self.project.plan_path==self.worker.published_plan_path:
                if report is ...:
                    from .director import status
                    with closing(Store(self.root/"data/state.db")) as store:report=status(store,self.project.project_id)
                if report and report.get("updated",0)>=self.worker.started_at and report.get("snapshot_path"):
                    return Plan.model_validate(read_json(self._owned(report["snapshot_path"])))
            return Plan.model_validate(read_json(self._owned(self.project.plan_path)))
        return None

    def _meta(self):
        path = self.root / "projects" / self.project.project_id / "ui/director.json"
        try:
            value = read_json(path) if path.is_file() else {}
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_plan(self, plan):
        from .character_lock import validate_identity_groups
        validate_identity_groups(plan)
        self.settings.validate_plan(plan)
        path = self.root / "projects" / plan.project_id / "ui" / ("plan-" + digest(plan.model_dump())[:20] + ".json")
        write_json(path, plan.model_dump())
        self.cloud_confirmation = None
        self.project.plan_path, self.project.output_path = str(path), ""
        self.project.stage = "新版本待制作" if self.busy else "修改待制作"
        if not self.busy:self.phase=self.project.stage
        self.workspace.save(self.project)

    def _asset(self, path, *, library_hash=None):
        if not path:
            return ""
        try:
            if library_hash is None:
                file = self._owned(path)
            else:
                file = Path(path).resolve()
                if not file.is_relative_to((self.root / "library").resolve()) or not file.is_file() or file_hash(file) != library_hash:
                    self.media.pop(digest(str(file))[:32],None)
                    return ""
            if file.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".wav", ".mp3", ".mp4") or not file.is_file():
                return ""
            key = digest(str(file))[:32]
            self.media[key] = file
            return "/media/" + key
        except (OSError, AgentError):
            return ""

    def _current_form(self,form):
        project=self.project
        if not project or not isinstance(form,dict):
            return False
        try:
            return (form["name"].strip()==project.name.strip()
                    and form["story"].strip()==Path(project.story_file).read_text(encoding="utf-8-sig").strip()
                    and float(form["seconds"])==project.seconds and form["aspect"]==project.aspect
                    and form.get("strategy",project.production_strategy)==project.production_strategy
                    and (project.production_mode != "cloud" or form.get("hd") == project.hd)
                    and Generation.read(form)==Generation.read(project)
                    and form["static_only"]==project.static_only)
        except (OSError,KeyError,TypeError,ValueError,AttributeError,AgentError):
            return False

    def _generation_state(self, data, store, plan):
        project = self.project
        data.update(project=None, generation_locked=False, generation_error="", cloud_options=None,
                    cloud_available=self.cloud_transport is None,
                    production_cost=None, cost_estimate=None)
        if project:
            data["project"] = {"project_id": project.project_id, **Generation.read(project).model_dump()}
            data["generation_locked"] = project.generation_locked
            if project.production_mode == "cloud":
                # Receipts retain their own prices, even if the model is removed later.
                data["production_cost"] = production_cost(store, project.project_id)
        try:
            from .bailian import live_blocker
            options = CloudOptions.load(self.root)
            data["cloud_options"] = options.model_dump()
            for item, video in zip(data["cloud_options"]["video_models"], options.video_models):
                item["live_blocker"] = live_blocker(options, video)
            spec = Generation.read(self.form)
            if spec.production_mode == "cloud":
                model = spec.validate_cloud(options)
                seconds = self.form["seconds"]
                if type(seconds) in (int, float) and 0 < seconds <= self.settings.limits.max_project_seconds:
                    requests = {}
                    if plan and data["current_form"] and not self.form["static_only"] and model.api and options.image_api:
                        from .cloud_generation import planned_requests
                        requests = planned_requests(plan, spec, options, project.production_settings(self.settings),
                                                    store, simulated=self.cloud_transport is not None)
                    data["cost_estimate"] = estimate(
                        plan if data["current_form"] else None, seconds, self.form["static_only"],
                        request_seconds=requests,
                        image_yuan_per_output=options.image_yuan_per_output,
                        video_yuan_per_second=model.resolutions[spec.video_resolution])
                    if live_blocker(options, model):
                        quote = data["cost_estimate"]
                        quote["reference_total"], quote["total"] = quote["total"], None
        except AgentError as exc:
            data["generation_error"] = str(exc)

    def _prepare_project(self, form, *, draft=False):
        candidate = {k: form.get(k, v) for k, v in self.form.items()}
        strategy = candidate["strategy"]
        if strategy not in {"manual", "casting_confirm", "autonomous"}:
            raise AgentError("制作策略无效")
        project = self.workspace.prepare(
            candidate["name"], candidate["story"], float(candidate["seconds"]), candidate["aspect"],
            bool(candidate["static_only"]), self.settings, self.project, generation=candidate, draft=draft)
        project.production_strategy = strategy
        project.hd = bool(candidate["hd"])
        self.workspace.save(project)
        self.project, self.form = project, candidate

    def _require_local(self, form=None):
        if self.project:
            Generation.read(self.project).require_local()
            require_local_project(self.root, self.project.project_id)
        # A full form can arrive before its debounced draft save.
        Generation.read(self.form if form is None else {**self.form, **form}).require_local()

    def _refresh_config(self):
        path=self.root/"config.json"
        current=file_hash(path) if path.is_file() else None
        if current!=self._config_hash:
            self.settings=Settings.load(self.root)
            self.routes=route_status(self.root,self.settings)
            self._config_hash=current

    def _visible_library(self,store,plan,include_library):
        # Keep pinned versions available to the inspector and shot editor. The
        # unscoped character catalogue is loaded only inside the library view.
        scoped=plan and plan.character_lock_enabled and not include_library
        pinned=set()
        if scoped:
            locks=[lock for i in plan.visual_identities for lock in [i.reference_lock,*i.supplemental]]
            locks.extend(o.reference_lock for c in plan.characters for o in c.outfits)
            pinned.update((l.reference.asset_id,l.reference.version) for l in locks if l)
            for shot in plan.shots:
                pinned.update((r.asset_id,r.version) for r in [*shot.image_references,*shot.video_references,shot.end_frame] if r)
        for item in store.library():
            if scoped and item["kind"] in {"character","outfit"} and (item["asset_id"],item["version"]) not in pinned:
                origin=item.get("casting_origin") or {}
                if not item.get("source_job") or origin.get("project_id")!=plan.project_id:
                    continue
                try:
                    job=store.get(item["source_job"])
                    if job["project_id"]!=plan.project_id or job["state"]!="succeeded":
                        continue
                except AgentError:
                    continue
            yield {**item,"url":self._asset(item["path"],library_hash=item["sha256"])}

    def _review_settings(self, settings):
        """Display and submission must check the same frozen production inputs."""
        frozen = self.project.production_settings(settings)
        if frozen is settings:
            frozen = settings.model_copy(deep=True)
        frozen.media.width, frozen.media.height = self.project.width, self.project.height
        return frozen

    def snapshot(self, *, include_library=False):
        with self.lock:
            if not self.busy:self._refresh_config()
            with closing(Store(self.root/"data/state.db",preview=True)) as store:
                from .director import status as director_status
                director=director_status(store,self.project.project_id) if self.project else None
                try:
                    plan=self._plan(director)
                except (OSError, ValueError, AgentError) as exc:
                    plan=None
                    self.error="保存的分镜无法读取：" + safe_error(exc)
                    self.phase="需要处理"
                workflow=cache(Workflow)
                data,review_refs=self._snapshot(store,plan,workflow)
                data["current_form"]=self._current_form(self.form)
                self._generation_state(data, store, plan)
                # Use one consistent report for the queue, preview and task statistics.
                if director and plan and not self.busy:
                    from .casting_queue import current_casting_report
                    director=current_casting_report(self.root,store,plan,director)
                    if director.get("shot_warnings") and not director.get("run_id"):
                        from .director_repair import visible_problems
                        director={**director,"remaining_problems":visible_problems(director)}
                data["director"]=director
                data["review_preview"]=None
                data["director_current"]=False
                data["human_reviews"]=[]
                if self.project and not plan and not self.busy:
                    from .planning_recovery import reference_task
                    try:
                        data["planning_review"]=reference_task(self.root,store,self.settings,self.project)
                    except (AgentError,OSError,ValueError,TypeError,KeyError):
                        data["planning_review_error"]="分镜裁决依据已改变或无法核实，请检查原文、草稿和模型设置。"
                if plan and plan.production_strategy!="manual":
                    data["output"]=""
                if director and plan:
                    frozen = self._review_settings(self.settings)
                    if not self.busy:
                        from .director_budget import Budget
                        ledger=Budget(store,plan.project_id,frozen.autonomy,preview=True)
                        if ledger.started is not None:director["budget"]=ledger.snapshot()
                    # Count explicit per-shot decisions, including those not yet replayed by production.
                    manual=store.db.execute(
                        "SELECT json_extract(e.detail,'$.decision'),count(*) FROM events e "
                        "JOIN jobs j ON e.job_id=j.job_id WHERE j.project_id=? "
                        "AND json_extract(e.detail,'$.type')='human_review' GROUP BY 1",
                        (plan.project_id,)).fetchall()
                    director["manual_decisions"]=dict(manual)
                    from .review_scope import ReviewInputs, review_block
                    from .casting_queue import batch_blocker, candidates
                    inputs=ReviewInputs(self.root,frozen,workflow=workflow)
                    data["casting_tasks"]=candidates(self.root,store,frozen,plan,director,inputs=inputs)
                    for task in data["casting_tasks"]:
                        for option in task.get("alternatives",[]):
                            option["media"]=self._asset(option.pop("path"))
                        task["media"]=self._asset(task.pop("path",""))
                        if not task["media"]:task["can_confirm"]=False
                    data["casting_blocker"]=batch_blocker(director,data["casting_tasks"]) if data["casting_tasks"] else ""
                    from .human_review import active_batch, review_queue
                    def url_for(f):
                        path=Path(f['path']).resolve()
                        return self._asset(path,library_hash=f['sha256']) if path.is_relative_to((self.root/'library').resolve()) else self._asset(path)
                    for item in review_queue(self.root,store,frozen,plan,director,inputs=inputs):
                        item['media']=url_for({"path":item['path'],"sha256":item['payload']['source_sha256']}) if item.get('path') else ''
                        item['frames']=[{**f,"url":url_for(f)} for f in item.get('frames',[])]
                        item['references']=[{**f,"url":url_for(f)} for f in item.get('references',[])]
                        if item.get("crop_source"):
                            item["crop_media"] = url_for(item.pop("crop_source"))
                        data['human_reviews'].append({k:v for k,v in item.items() if k not in {'payload','files','scope_key','path'}})
                    if not self.busy and director.get("repair_batch"):
                        from .director_repair import pending_export
                        batch=pending_export(director,data["human_reviews"])
                        if batch:
                            limit=ledger.job_limit(frozen)
                            data["repair_batch"]={**batch,"max_jobs":limit,"shortfall":max(0,batch["estimated_jobs"]-limit)}
                    if director.get("remaining_problems") and not data["human_reviews"]:
                        data["review_stale_reason"]=review_block(self.root,store,frozen,plan,active_batch(director),inputs=inputs)
                    from .delivery_audit import delivery_status
                    data["director_current"],approved=delivery_status(store,frozen,plan,director,inputs=inputs)
                    if not data["director_current"]:
                        data["human_reviews"]=[r for r in data["human_reviews"] if r.get("blocking",True)]
                    if data["director_current"]:
                        preview=director.get("review_preview")
                        if director.get("result_state")=="needs_review":
                            data["output"]=""
                        if preview and preview.get("snapshot_hash")==digest(plan.model_dump()) and store.reusable(preview["job_id"]):
                            path=Path(preview["path"])
                            if path.is_file() and store.asset_hash(path)==preview["sha256"]:
                                data["review_preview"]={"url":self._asset(path),"ready":preview["ready"],"total":preview["total"],"review_only":True,"adopted":False}
                        from .acceptance import current
                        from .contracts import requirements
                        for shot,view in zip(plan.shots,data["shots"]):
                            if view["reference_error"]:
                                view.update(clip="",clip_duration=None)
                                continue
                            saved=director.get("stage_results",{}).get(shot.shot_id,{}).get("image",{})
                            checked=store.assessment(saved.get("assessment",""))
                            if checked and checked["status"]=="accepted_manual" and checked.get("evidence",{}).get("human_review") and checked["binding"]["job_id"]==saved.get("job_id") and current(store,checked):
                                selected=store.get(saved['job_id'])
                                view.update(image=self._asset(selected['result']['path']),stale=False,director_assessment={'status':'accepted_manual','actor':'user','token':checked['token'],'verdict':{'summary':'人工审核通过；模型原结论保留。','issues':[]}},reference_input_map=selected['payload'].get('reference_input_map',[]))
                            if checked and checked["status"]=="accepted_defective" and current(store,checked) and checked["binding"]["job_id"]==saved.get("job_id"):
                                selected=store.get(saved["job_id"])
                                view.update(image=self._asset(selected["result"]["path"]),stale=False,
                                            director_assessment={"status":checked["status"],"actor":"agent","token":checked["token"],
                                                "verdict":checked["evidence"].get("verdict",{"summary":"待人工复看","issues":[]})})
                            view["warnings"]=director.get("shot_warnings",{}).get(shot.shot_id,{})
                            if checked and checked["status"] =="accepted_agent" and current(store,checked) and checked["binding"]["job_id"]==saved.get("job_id"):
                                review_job=store.get(checked["evidence"]["review_job"])
                                context=review_job["payload"]["context"]
                                refs=review_refs[shot.shot_id]
                                ids={c.character_id for c in shot.characters}
                                refs={k:v for k,v in refs.items() if k in ids or any(k.startswith("outfit:"+cid+"/") for cid in ids)}
                                expected_refs={k:{x:v.get(x) for x in ("asset_id","version","sha256","purpose","description")} for k,v in refs.items()}
                                if store.reusable(review_job["job_id"]) and context["requirements"]==requirements(plan,shot,"image") and context["style"]==plan.style and context["references"]==expected_refs:
                                    selected=store.get(saved["job_id"])
                                    view.update(image=self._asset(selected["result"]["path"]),stale=False,director_assessment={"status":checked["status"],"actor":checked["actor"],"token":checked["token"],"verdict":checked["evidence"]["verdict"]},reference_input_map=selected["payload"].get("reference_input_map",[]))
                            clip=director.get("shot_results",{}).get(shot.shot_id,{})
                            selected=store.verified_job(clip["clip_job"],invalidate=False) if clip else None
                            if selected and selected["result"]["files"][0]["sha256"]==clip["clip_sha256"]:
                                if selected["result"].get("native_policy") == "wan_native" and selected["result"].get("native_audio"):
                                    view["native_audio"] = self._asset(selected["result"]["native_audio"])
                                view.update(clip=self._asset(selected["result"]["path"]),clip_duration=selected["result"]["duration"])
                        data["image_count"]=sum(bool(v["image"] and not v["stale"]) for v in data["shots"])
                    from .speech_audit import listening_current
                    data["listening_available"]=listening_current(
                        self.root,store,frozen,plan,director,data["director_current"])
                if data["director_current"] and director.get("result_state") in {"delivered","delivered_with_defects"}:
                    # Playback depends on the verified export, not the inputs for another render.
                    if approved:
                        data["output"]=self._asset(approved["result"]["path"])
                        if self.project.production_mode == "cloud":
                            media = approved["payload"]["media"]
                            data["direct_size"] = [media["width"], media["height"]]
                        if director.get("hd_job") and director.get("hd"):
                            from .delivery_audit import approved_export
                            enhanced=approved_export(store,frozen,plan,{**director,"delivery_job":director["hd_job"],"delivery":director["hd"]})
                            if enhanced and enhanced["payload"].get("edition")=="hd":
                                data["hd_output"]=self._asset(enhanced["result"]["path"])
                                if self.project.production_mode == "cloud":
                                    media = enhanced["payload"]["media"]
                                    data["hd_size"] = [media["width"], media["height"]]
                    if not data["output"]:
                        director["result_state"]="blocked"
                        director["last_problem"]={"code":"delivery_evidence_invalid",
                            "message":"当前成片缺少可核验的交付依据，请继续制作并重新核对",
                            "actions":["resume"],"objects":[plan.project_id]}
                data["library"]=list(self._visible_library(store,plan,include_library))
                if plan and (plan.character_lock_enabled or self.project.production_mode == "cloud"):
                    data["casting_scope"]=digest(plan.model_dump())
                data["routes"]=self.routes
                data["settings"]["generation"]=self.settings.comfyui.model_dump()
                data["settings"]["media"]=self.settings.media.model_dump()
                data["settings"]["upscale"]=self.settings.upscale.model_dump()
                data["audio_tracks"]=[r.model_dump() for r in plan.audio_tracks] if plan else []
                data["character_lock_enabled"] = bool(plan and plan.character_lock_enabled)
                data["production_strategy"]=self.project.production_strategy if self.project else self.form["strategy"]
                data["execution_plan_path"]=getattr(getattr(self.worker,"project",None),"plan_path","")
                data["newer_draft_pending"]=bool(self.worker and self.project and self.project.plan_path!=getattr(self.worker,"published_plan_path",self.project.plan_path))
                data["settings"]["autonomy"]=self.settings.autonomy.model_dump()
                data["problems"] = store.problem_records(plan.project_id if plan else self.project.project_id) if (plan or self.project) else []
                data["pending_assessments"] = store.pending_assessments(plan.project_id) if plan else []
                from .workbench_recovery import next_action, tasks
                data["recovery_tasks"]=tasks(self.root,store,self.project,plan,data)
                data["next_action"]=next_action(data)
                if data["next_action"]=="resume-original":
                    scopes=[r["scope"] for r in data["recovery_tasks"] if r["action"]=="resume-original"]
                    data["receipt_scope"]=digest([data["project_id"],plan.model_dump() if plan else None,scopes])
            from .story import issues_for, identity_proposals
            try: data["planning_issues"] = issues_for(plan) if plan else []
            except AgentError as exc: data["planning_issues"] = [exc.problem]
            if plan and not self.busy:
                review = self._edited_review(plan, data["planning_issues"])
                if review:
                    data["edit_review"] = review
                    data["recovery_tasks"].insert(0, dict(kind="planning", action="confirm-edits",
                        message="分镜内容已修改，请核对新版动作和台词。人工确认不调用模型。"))
                    if data["next_action"] != "reconcile-job":
                        data["next_action"] = "confirm-edits"
            data["story_analysis"] = {"mode":"facts" if plan and plan.story_facts else "legacy_not_analyzed", "review":plan.semantic_review.model_dump() if plan and plan.semantic_review else None}
            data["identity_proposals"] = identity_proposals(plan.story_facts) if plan and plan.story_facts else []
            data["casting_ready"] = data["character_lock_enabled"] and not data["casting_errors"]
            data["reference_targets"]={"character":[[c.character_id,c.name] for c in plan.characters],"outfit":[[o.outfit_id,c.name+" · "+o.description] for c in plan.characters for o in c.outfits],"scene":[[s.scene_id,s.description] for s in plan.scenes],"prop":[[p.prop_id,p.description] for p in plan.props]} if plan else {}
            return data

    def _active_phase(self, plan, rows):
        if not self.busy or not isinstance(self.worker, DesktopWorker) or self.worker.cancelled.is_set():
            return self.phase
        active = [j for j in rows if j["updated"] >= self.worker.started_at
                  and j["state"] in {"running", "queued", "submitting", "validating"}]
        if not active:
            return self.phase
        labels = {"image":"生成关键帧", "image_candidate":"重画关键帧", "end_frame":"生成尾帧",
                  "look_candidate":"角色定妆", "video_prompt":"编写视频提示词", "video":"生成动态视频",
                  "video_candidate":"重做视频", "upscale":"高清放大", "clip":"剪辑", "export":"合成成片",
                  "tts":"配音", "image_review":"检查关键帧", "video_review":"检查视频"}
        numbers = {s.shot_id: i for i,s in enumerate(plan.shots,1)}
        lines = {lid:s.shot_id for s in plan.shots for lid in s.dialogue_ids}
        tasks = []
        for job in sorted(active, key=lambda j: j["kind"] in {"director_review","tts","video_prompt"}):
            kind, target = job["kind"], job["logical_id"]
            action = labels.get(kind,kind)
            if kind=="director_review":
                target,_,stage = target.rpartition("_")
                action = {"image":"检查关键帧","tail":"检查尾帧","video":"检查视频",
                          "identity":"检查角色定妆","outfit":"检查服装定妆"}.get(stage,"视觉检查")
            elif kind=="tts":
                target = lines.get(target,target)
            elif kind=="image_candidate" and target.startswith("look_"):
                action = "重画定妆照"
            prefix = f"第 {numbers[target]} 镜 " if target in numbers else ""
            suffix = {"queued":"（排队中）","validating":"（读取结果）"}.get(job["state"],"")
            tasks.append(prefix + action + suffix)
        return " · ".join(tasks)

    def _snapshot(self, store, plan, workflow):
        shots, jobs, characters = [], [], []
        visual_identities, casting_errors = [], []
        review_refs = {}
        export, image_count, voice_count = "", 0, 0
        quality_gate = True
        production_gate = True
        if plan:
            dimensions = frame_dimensions(plan.aspect_ratio, self.settings, self.project.video_resolution)
            production_gate = (self.project.width, self.project.height) == dimensions
            upscale_hash = ""
            cloud = self.project.production_mode == "cloud"
            if self.settings.upscale.enabled and not cloud:
                try:
                    upscale_hash = workflow(self.settings.local_path(self.root, self.settings.upscale.workflow)).hash
                except (AgentError, OSError, ValueError, KeyError, TypeError):
                    pass
            revision = digest(plan.model_dump())[:20]
            rows = [dict(r) for r in store.db.execute("SELECT * FROM jobs WHERE project_id=? ORDER BY updated DESC", (plan.project_id,))]
            by_id = {r["job_id"]:r for r in rows}
            def result_for(jid):
                result = by_id.get(jid,{}).get("result")
                return json.loads(result) if isinstance(result,str) else result or {}
            latest = {}
            for job in rows:
                key = (job["kind"], job["logical_id"])
                if key not in latest:
                    job["payload"] = json.loads(job["payload"])
                    job["result"] = json.loads(job["result"]) if job["result"] else {}
                    latest[key] = job
            current = store.db.execute("SELECT revision,path FROM revisions WHERE project_id=?", (plan.project_id,)).fetchone()
            bound_jobs={r["job_id"] for r in store.db.execute("SELECT job_id FROM revision_jobs WHERE project_id=? AND revision=?",(plan.project_id,current["revision"]))} if current else set()
            matches = bool(current and current["revision"] == revision)
            # Older saved plans may omit fields added with defaults; compare normalized
            # contents too so schema evolution does not hide an unchanged delivery.
            if current and not matches:
                try:
                    matches = Plan.model_validate(read_json(self._owned(current["path"]))).model_dump() == plan.model_dump()
                except (OSError, ValueError, AgentError):
                    pass
            dialogue = {d.line_id: d for d in plan.dialogue}
            meta = self._meta()
            quality_references = store.references(plan.project_id)
            video_reports=store.video_quality(plan.project_id,revision)
            quality_rows = store.db.execute("SELECT q.shot_id,q.report FROM quality_runs q JOIN quality_bindings b ON b.run_id=q.run_id WHERE b.project_id=? AND b.revision=?", (plan.project_id, revision))
            quality_reports = {r["shot_id"]: json.loads(r["report"]) for r in quality_rows}
            for index, shot in enumerate(plan.shots):
                reference_error=""
                job = latest.get(("image", shot.shot_id), {})
                expected_payload = None
                try:
                    references=review_references(self.root,store,plan,shot)
                    items=resolve(self.root,store,shot.image_references,media_type="image") if shot.image_route=="reference" else []
                    generation_refs=fingerprint(items)
                    review_refs[shot.shot_id]=references
                except AgentError as exc:
                    reference_error=safe_error(exc)
                    generation_refs=[]
                if plan.character_lock_enabled and not reference_error:
                    try:
                        simulated = job.get("payload", {}).get("simulated", False)
                        w = None if simulated or cloud else workflow(self.settings.local_path(self.root, self.settings.comfyui.reference_image_workflow if shot.image_route == "reference" else self.settings.comfyui.image_workflow))
                        expected_payload = image_payload(self.settings, plan, shot, w, items, simulated)
                        if cloud:
                            from .cloud_generation import BailianClient, cloud_payload
                            route = Generation.read(self.project).route(CloudOptions.load(self.root))
                            from .cloud_auth import service_url
                            service = BailianClient.service if simulated else service_url(self.settings)
                            expected_payload = cloud_payload(expected_payload, route, service, simulated)
                        expected_id = digest([plan.project_id, "image", shot.shot_id, digest(expected_payload)])[:32]
                        if expected_id in by_id:
                            job = store.get(expected_id)
                    except (AgentError, OSError, ValueError, KeyError, TypeError) as exc:
                        reference_error="关键帧工作流或参考输入无法核实。"+safe_error(exc)
                payload = job.get("payload", {})
                image_url = self._asset(job.get("result", {}).get("path")) if job.get("state") == "succeeded" else ""
                fresh_image = bool(image_url and payload.get("prompt") == shot.positive_prompt and payload.get("seed") == shot.seed and payload.get("generation") == shot.generation and payload.get("aspect_ratio") == plan.aspect_ratio)
                fresh_image = fresh_image and not reference_error and payload.get("references",[])==generation_refs
                if plan.character_lock_enabled:
                    fresh_image = fresh_image and payload == expected_payload
                quality = quality_reports.get(shot.shot_id) if self.settings.quality.enabled and not reference_error else None
                if quality:
                    source_hash = ((job.get("result") or {}).get("files") or [{}])[0].get("sha256")
                    expected_run = run_id_for(plan.project_id, shot.shot_id, job.get("job_id"), context_for(plan, shot, references), self.settings.quality, self.settings.aliyun.base_url, source_hash)
                    if not fresh_image or quality["run_id"] != expected_run:
                        quality = None
                    elif quality["status"] in ACCEPTED:
                        selected = store.get(quality["selected_job"])
                        if (not store.reusable(job["job_id"]) or not store.reusable(selected["job_id"])
                                or quality.get("selected_sha256") != selected["result"]["files"][0]["sha256"]):
                            quality = None
                quality_view = None
                if quality:
                    quality_view = {k: quality.get(k) for k in ("run_id", "status", "model", "note", "identity_checked", "selected_job")}
                    quality_view["candidates"] = []
                    for candidate in quality["candidates"]:
                        candidate_job = by_id.get(candidate["job_id"],{})
                        result = result_for(candidate["job_id"])
                        candidate_url = self._asset(result.get("path")) if candidate_job.get("state") == "succeeded" else ""
                        quality_view["candidates"].append({**candidate, "image": candidate_url})
                        if candidate["job_id"] == quality["selected_job"] and candidate_url and quality["status"] in ACCEPTED:
                            image_url = candidate_url
                    if quality["status"] not in ACCEPTED:
                        quality_gate = False
                elif self.settings.quality.enabled:
                    quality_gate = False
                editorial = None
                if plan.character_lock_enabled and fresh_image:
                    if store.reusable(job["job_id"]):
                        editorial = report_for(self.root, store, self.settings, plan, shot, job["job_id"],
                                               quality.get("selected_job") if quality else None, quality, persist=False)
                        editorial = {**editorial, "candidates": [{**c, "image": self._asset(store.get(c["job_id"])["result"]["path"]) if store.reusable(c["job_id"]) else ""} for c in editorial["candidates"]]}
                        if editorial["status"] in {"accepted_manual","accepted_agent"}:
                            image_url = self._asset(store.get(editorial["selected_job"])["result"]["path"])
                if plan.character_lock_enabled and (not editorial or editorial["status"] not in {"accepted_manual","accepted_agent"}):
                    quality_gate = False
                image_count += int(fresh_image)
                lines = []
                for lid in shot.dialogue_ids:
                    line = dialogue[lid]
                    job = latest.get(("tts", lid), {})
                    audio_url = self._asset(job.get("result", {}).get("path")) if job.get("state") == "succeeded" else ""
                    p = job.get("payload", {})
                    fresh_voice = bool(audio_url and p.get("text") == line.text and p.get("generation") == line.generation and p.get("instructions") == line.emotion)
                    voice_count += int(fresh_voice)
                    lines.append({**line.model_dump(), "audio": audio_url if fresh_voice else "", "speaker": next(c.name for c in plan.characters if c.character_id == line.speaker_id)})
                clip_job = latest.get(("clip", shot.shot_id), {})
                clip = self._asset(clip_job.get("result", {}).get("path")) if matches and clip_job.get("job_id") in bound_jobs and clip_job.get("state") == "succeeded" else ""
                clip_payload = clip_job.get("payload", {})
                clip_media = clip_payload.get("media", {})
                clip_current = not clip_media or (clip_media.get("width"), clip_media.get("height")) == dimensions
                if clip_payload.get("is_video"):
                    previous_policy = clip_payload.get("upscale", {"enabled": False})
                    clip_current = clip_current and previous_policy == ({"enabled": False} if cloud else upscale_policy(self.settings)) and clip_payload.get("upscale_generation", 0) == shot.upscale_generation
                if not clip_current:
                    production_gate = False
                    clip = ""
                clip_duration = clip_job.get("result", {}).get("duration") if clip else None
                if self.settings.quality.enabled:
                    approved = quality and quality["status"] in ACCEPTED
                    if approved and clip:
                        chosen = result_for(quality["selected_job"])
                        chosen_hash = chosen.get("files", [{}])[0].get("sha256")
                        clip_payload = clip_job.get("payload", {})
                        source_hash = clip_payload.get("source_sha256")
                        if clip_payload.get("is_video"):
                            video = latest.get(("video", shot.shot_id), {})
                            source_hash = video.get("payload", {}).get("keyframe_sha256") or video.get("payload", {}).get("first_frame_sha256")
                        approved = bool(chosen_hash and source_hash == chosen_hash)
                    if not approved:
                        clip, clip_duration = "", None
                vqa=video_reports.get(shot.shot_id) if self.settings.quality.video_enabled else None
                if vqa:
                    try:
                        original=store.get(vqa["source_job"])
                        expected=video_run_id(original["job_id"],video_context(plan,shot,original["payload"]),self.settings.quality,self.settings.aliyun.base_url,original["result"]["files"][0]["sha256"])
                        if reference_error or expected!=vqa["run_id"] or not store.reusable(original["job_id"]) or vqa["status"] in ACCEPTED and (not store.reusable(vqa["selected_job"]) or vqa.get("selected_sha256")!=store.get(vqa["selected_job"])["result"]["files"][0]["sha256"]): vqa=None
                    except (AgentError,KeyError): vqa=None
                if self.settings.quality.video_enabled and shot.workflow_kind!="text_to_image" and not self.project.static_only:
                    if not vqa or vqa["status"] not in ACCEPTED:
                        quality_gate=False;clip="";clip_duration=None
                if vqa:
                    vqa={**vqa,"candidates":[{**c,"video":self._asset(result_for(c["job_id"]).get("path"))} for c in vqa["candidates"]]}
                upscale_job = latest.get(("upscale", shot.shot_id), {})
                up_payload = upscale_job.get("payload", {})
                selected_video = (vqa or {}).get("selected_job") or latest.get(("video", shot.shot_id), {}).get("job_id")
                up_current = bool(self.settings.upscale.enabled and up_payload.get("source_job") == selected_video and up_payload.get("multiplier") == self.settings.upscale.multiplier and up_payload.get("split_latent") == self.settings.upscale.split_latent and up_payload.get("generation") == shot.upscale_generation and up_payload.get("workflow_hash") == upscale_hash and matches and upscale_job.get("job_id") in bound_jobs)
                upscale_view = {"state": upscale_job.get("state", "pending") if up_current else "pending", "current": up_current, "metrics": upscale_job.get("result", {}).get("upscale") if up_current else None}
                if not cloud and clip_payload.get("is_video") and self.settings.upscale.enabled and (not up_current or upscale_job.get("state") != "succeeded" or clip_payload.get("source_job") != upscale_job.get("job_id")):
                    production_gate = False
                    clip, clip_duration = "", None
                prompt_job=latest.get(("video_prompt",shot.shot_id),{})
                compiled=prompt_job.get("result",{}).get("prompt","") if matches else ""
                if cloud and matches:
                    compiled = latest.get(("video", shot.shot_id), {}).get("payload", {}).get("prompt", "")
                shots.append({**shot.model_dump(), "upscale": upscale_view, "index": index + 1, "image": image_url, "stale": bool(image_url and not fresh_image), "clip": clip, "clip_duration": clip_duration, "quality": quality_view,"video_quality":vqa,"compiled_video_prompt":compiled,"reference_error":reference_error,"scene_description":next(s.description for s in plan.scenes if s.scene_id==shot.scene_id),"prop_descriptions":[p.description for p in plan.props if p.prop_id in shot.prop_ids], "lines": lines, "lighting": meta.get(shot.shot_id, {}).get("lighting", ""), "mood": meta.get(shot.shot_id, {}).get("mood", "")})
                shots[-1]["editorial"] = editorial
                shots[-1]["reference_input_map"] = payload.get("reference_input_map", []) if fresh_image else []
            if matches and quality_gate and production_gate and self.project.output_path:
                export = self._asset(self.project.output_path)
            # Keep the original plan intact for historical shot and delivery lookups.
            cast_plan, casting_errors = bind_cast(self.root, store, plan, strict=False)
            visual_identities = [i.model_dump() for i in cast_plan.visual_identities]
            characters = [c.model_dump() for c in cast_plan.characters]
            from .character_lock import forbidden_identities
            for entry,role in zip(characters,cast_plan.characters):
                entry["forbidden_identities"]=sorted(forbidden_identities(cast_plan,role))
            for character in characters:
                if Generation.read(self.project).native:
                    from .native_voice import sample_path
                    cid = character["character_id"]
                    character["needs_sample"] = any(line.speaker_id == cid for line in plan.dialogue)
                    sha = (self.project.voice_samples or {}).get(cid)
                    if sha:
                        character["voice_sample"] = self._asset(sample_path(self.root, plan.project_id, sha))
                character["reference"] = self._asset(quality_references.get(character["character_id"], {}).get("path"))
            for job in latest.values():
                jobs.append({"kind": job["kind"], "id": job["logical_id"], "state": job["state"], "attempts": job["attempts"], "error": safe_error(RuntimeError(job["error"] or "")), "previous": not matches})
        elif self.project and not self.project.plan_path:
            # Planning can fail before a plan exists. Show only the active draft's
            # task so the explicit retry control stays beside Continue.
            for job in store.listing(self.project.project_id):
                if job["kind"] == "story":
                    jobs.append({"kind": "plan", "id": job["logical_id"], "state": job["state"],
                                 "attempts": job["attempts"], "error": safe_error(RuntimeError(job["error"] or "")),
                                 "previous": False})
        projects = [{"id": p.project_id, "name": p.name, "stage": p.stage, "seconds": p.seconds, "aspect": p.aspect,
                     "production_mode": p.production_mode, "video_resolution": p.video_resolution,
                     "video_model": p.video_model} for p in self.workspace.history()]
        phase = self._active_phase(plan, rows) if plan else self.phase
        if shots and plan.production_strategy=="manual" and self.settings.quality.enabled and not quality_gate and not self.busy and phase=="制作完成":
            phase = "画面质检待确认"
        data = {"form": self.form.copy(), "plan_aspect": plan.aspect_ratio if plan else self.form["aspect"], "project_id": self.project.project_id if self.project else "", "busy": self.busy, "phase": phase, "error": self.error, "comfy": self.comfy, "shots": shots, "characters": characters, "selected": min(self.selected, max(0, len(shots)-1)), "output": export, "image_count": image_count, "voice_count": voice_count, "voice_total": len(plan.dialogue) if plan else 0, "projects": projects, "jobs": jobs, "logs": self.logs[-120:], "report": self.report, "settings": {"base_url": self.settings.aliyun.base_url, "tts_ws_url": self.settings.aliyun.tts_ws_url, "llm_model": self.settings.aliyun.llm_model, "tts_model": self.settings.aliyun.tts_model, "voices": self.settings.aliyun.voices.copy(), "quality": self.settings.quality.model_dump(), "comfy_url": self.settings.comfyui.base_url, "image_workflow": self.settings.comfyui.image_workflow, "video_workflow": self.settings.comfyui.video_workflow, "key_present": bool(os.environ.get(self.settings.aliyun.api_key_env)), "max_seconds": self.settings.limits.max_project_seconds}}
        data.update(visual_identities=visual_identities, casting_errors=casting_errors)
        return data, review_refs

    def save_settings(self, data):
        """Edit only the exposed fields; preserve workflows, budgets and other configuration."""
        allowed = {"base_url", "tts_ws_url", "llm_model", "tts_model", "voices", "comfy_url", "api_key", "quality","generation","media","upscale","autonomy"}
        if set(data) - allowed:
            raise AgentError("设置包含不支持的字段")
        path = self.root / "config.json"
        candidate = read_json(path) if path.is_file() else Settings().model_dump()
        previous = path.read_bytes() if path.is_file() else None
        candidate.setdefault("aliyun", {})
        candidate.setdefault("comfyui", {})
        for field in ("base_url", "tts_ws_url", "llm_model", "tts_model", "comfy_url"):
            if field not in data:
                continue
            value = data[field]
            if not isinstance(value, str) or len(value) > 2000 or any(c in value for c in "\r\n\x00"):
                raise AgentError("模型或连接地址格式不正确")
            value = value.strip()
            if field in ("base_url", "tts_ws_url", "comfy_url"):
                if field == "comfy_url" and not value:
                    raise AgentError("请填写 ComfyUI 服务地址")
                if value:
                    try:
                        url = urlsplit(value)
                        schemes = ("ws", "wss") if field == "tts_ws_url" else ("http", "https")
                        valid = url.scheme in schemes and url.hostname and not (url.username or url.password or url.query or url.fragment)
                        url.port
                    except ValueError:
                        valid = False
                    if not valid:
                        raise AgentError("连接地址需要包含正确的协议与主机；密钥请填写在密钥栏")
            target = candidate["comfyui"] if field == "comfy_url" else candidate["aliyun"]
            target["base_url" if field == "comfy_url" else field] = value
        if "voices" in data:
            voices = data["voices"]
            if not isinstance(voices, dict) or len(voices) > 200 or any(not isinstance(k, str) or not isinstance(v, str) or not k.strip() or not v.strip() or len(k) > 200 or len(v) > 200 for k, v in voices.items()):
                raise AgentError("音色映射需要由非空的角色名与音色 ID 组成")
            candidate["aliyun"]["voices"] = voices
        if "quality" in data:
            if not isinstance(data["quality"], dict):
                raise AgentError("画面质检设置格式不正确")
            from .models import QualitySettings
            QualitySettings.model_validate(data["quality"])
            candidate["quality"] = {**candidate.get("quality",{}),**data["quality"]}
        if "autonomy" in data:
            from .models import AutonomySettings
            if not isinstance(data["autonomy"],dict) or set(data["autonomy"])-set(AutonomySettings.model_fields):raise AgentError("自主预算含有不支持的字段")
            candidate["autonomy"]={**candidate.get("autonomy",{}),**data["autonomy"]}
            AutonomySettings.model_validate(candidate["autonomy"])
        for group,fields in (("generation",{"image_workflow","video_workflow","reference_image_workflow","first_last_workflow","ref2va_workflow","fine_video_workflow","fine_first_last_workflow","fine_ref2va_workflow","max_video_seconds","megapixels"}),("media",{"width","height","export_profile","native_audio_gain","ambience_gain","music_gain"}),("upscale",{"enabled","workflow","multiplier","split_latent"})):
            if group in data:
                value=data[group]
                if not isinstance(value,dict) or set(value)-fields:
                    raise AgentError("生成路线或混音设置含有不支持的字段")
                if group == "media" and ("width" in value) != ("height" in value):
                    raise AgentError("请同时设置成片宽度和高度")
                target="comfyui" if group=="generation" else group
                candidate[target]={**candidate.get(target,{}),**value}
        updated = Settings.model_validate(candidate)
        key = data.get("api_key", "")
        if not isinstance(key, str) or (key and not re.fullmatch(r"[A-Za-z0-9_.-]{8,512}", key)):
            raise AgentError("API 密钥格式不正确，请只粘贴密钥内容")
        env_path = self.root / ".env"
        env_content = None
        if key:
            name = updated.aliyun.api_key_env
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise AgentError("密钥变量名不正确，请修复本机配置")
            lines = env_path.read_text(encoding="utf-8-sig").splitlines() if env_path.is_file() else []
            lines = [line for line in lines if line.strip().split("=", 1)[0].strip() != name]
            env_content = "\n".join([*lines, f"{name}={key}", ""])
        write_json(path, candidate)
        try:
            if env_content is not None:
                temporary = env_path.with_suffix(".env.tmp")
                try:
                    temporary.write_text(env_content, encoding="utf-8")
                    os.replace(temporary, env_path)
                finally:
                    temporary.unlink(missing_ok=True)
                os.environ[updated.aliyun.api_key_env] = key
        except OSError:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(previous)
            raise AgentError("密钥未能保存，请检查本机文件权限；设置未更新") from None
        self.settings = updated
        self.report = None
        self.comfy = "checking"
        threading.Thread(target=self.check_connection, name="comfy-settings-check", daemon=True).start()

    def _emit(self, kind, value):
        with self.lock:
            if kind == "phase":
                self.phase = value
            elif kind == "log":
                self.logs.append(value)
            elif kind == "checked":
                self.report = value
                report = value.get("report") or {}
                if "reachable" in report.get("comfyui", {}):
                    self.comfy = "connected" if report["comfyui"]["reachable"] else "disconnected"
                if report.get("routes"): self.routes=report["routes"]
                if self.worker and self.worker.action == "doctor":
                    self.phase = "环境检查通过" if value.get("ok") else "环境需要处理"
            elif kind == "complete":
                self.phase = "角色定妆待确认" if value.get("character_confirmation") else "整集关键帧待确认" if value.get("awaiting_keyframe_confirmation") else "分镜就绪" if value.get("plan_only") else "整集关键帧就绪" if value.get("keyframes_only") else "制作完成"
                if value.get("result_state")=="needs_review":self.phase="审片预览就绪 · 有镜头待处理" if value.get("review_preview") else "独立工作已保存 · 有镜头待处理"
                if value.get("newer_draft_pending"):self.phase="执行快照已完成 · 新版本待制作"
                self.error = ""
            elif kind in ("failed", "stopped", "paused"):
                self.phase = "已暂停" if kind=="paused" else "已停止" if kind == "stopped" else "需要处理"
                self.error = (value or "") if kind=="failed" else ""
            elif kind == "finished":
                self.busy = False
                self.worker = None
                self.save_draft()

    def check_connection(self):
        if self.form.get("production_mode") == "cloud":
            self.comfy = "unchecked"
            return
        try:
            response = httpx.get(self.settings.comfyui.base_url.rstrip("/") + "/system_stats", timeout=3, trust_env=False)
            connected = response.status_code == 200 and isinstance(response.json(), dict)
        except Exception:
            connected = False
        with self.lock:
            self.comfy = "connected" if connected else "disconnected"
        client=ComfyClient(self.settings.comfyui,None) if connected else None
        try:
            routes=route_status(self.root,self.settings,client)
            with self.lock: self.routes=routes
        finally:
            if client: client.close()

    def _upscale_snapshot(self):
        path = self.root / "config.json"
        if not path.is_file():
            return None, None
        raw = path.read_bytes()
        return Settings.model_validate(json.loads(raw.decode("utf-8-sig"))), hashlib.sha256(raw).hexdigest()

    def _check_upscale(self, settings, config_hash):
        """Inspect the saved local route outside the workbench lock, with no side effects."""
        from .upscale import prepare
        try:
            if settings is None:
                raise FileNotFoundError(self.root / "config.json")
            with closing(ComfyClient(settings.comfyui, None)) as client:
                client.http.timeout = 5
                prepare(SimpleNamespace(root=self.root, settings=settings, comfy=client))
            with self.lock:
                if self.busy:
                    return {"ok": False, "message": "制作任务已开始，请等待完成后重新检查本地放大环境。"}
                path = self.root / "config.json"
                current_hash = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            if current_hash != config_hash:
                return {"ok": False, "message": "设置已更新，请重新检查本地放大环境。"}
            return {"ok": True, "message": "SeedVR2 工作流与 ComfyUI 节点预检通过，未运行放大。"}
        except AgentError as exc:
            message = safe_error(exc)
        except (httpx.HTTPError, httpx.InvalidURL):
            message = "无法读取 ComfyUI 节点信息，请确认服务已启动并核对已保存的地址。"
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
            message = "无法核验本地放大环境，请检查已保存的设置、放大工作流及配套的执行图。"
        return {"ok": False, "message": message}

    def edit_shot(self, data):
        plan = self._plan()
        if not plan:
            raise AgentError("请先生成分镜")
        shot = next((s for s in plan.shots if s.shot_id == data.get("shot_id")), None)
        if not shot:
            raise AgentError("镜头不存在")
        before = plan.model_dump()
        original_framing = shot.framing
        meta = self._meta()
        previous = meta.get(shot.shot_id, {})
        base = previous.get("base_prompt", shot.positive_prompt)
        for field in ("framing", "camera", "action", "positive_prompt"):
            if field in data:
                value = str(data[field]).strip()
                if len(value) > 6000:
                    raise AgentError("镜头描述过长")
                setattr(shot, field, value)
                if field == "positive_prompt":
                    base = value
        editable={"characters","video_prompt","image_route","image_references","workflow_kind","video_mode","video_references","end_frame","end_frame_prompt","native_audio","allow_native_dialogue","soundscape","music_prompt","prop_ids"}
        update={k:data[k] for k in editable if k in data}
        if update:
            from .models import Shot, ShotCharacter
            updated=Shot.model_validate({**shot.model_dump(),**update})
            for key in update: setattr(shot,key,getattr(updated,key))
            with closing(Store(self.root/"data/state.db")) as store:
                resolve(self.root,store,shot.image_references,media_type="image")
                resolve(self.root,store,shot.video_references)
                if shot.end_frame:
                    from .human_review import check_tail_source
                    bound = resolve(self.root,store,[shot.end_frame],media_type="image")[0]
                    if "end_frame" in update and shot.video_mode == "first_last":
                        check_tail_source(store, plan.project_id, shot.shot_id, bound["sha256"])
        if "duration" in data:
            shot.estimated_duration_seconds = float(data["duration"])
        lighting = str(data.get("lighting", previous.get("lighting", ""))).strip()[:100]
        mood = str(data.get("mood", previous.get("mood", ""))).strip()[:100]
        if shot.framing != original_framing or lighting != previous.get("lighting", "") or mood != previous.get("mood", "") or "positive_prompt" in data:
            notes = (["景别：" + shot.framing] if shot.framing else []) + (["光线：" + lighting] if lighting else []) + (["情绪：" + mood] if mood else [])
            shot.positive_prompt = base + ("\n导演设定：" + "；".join(notes) if notes else "")
        edited = {line["line_id"]: line for line in data.get("lines", [])}
        for line in plan.dialogue:
            if line.line_id in shot.dialogue_ids and line.line_id in edited:
                line.text = str(edited[line.line_id].get("text", line.text)).strip()
        plan = Plan.model_validate(plan.model_dump())
        with closing(Store(self.root/"data/state.db")) as store:
            plan, _ = bind_cast(self.root, store, plan, strict=False)
        self.settings.validate_plan(plan)
        if plan.model_dump() != before:
            prior=next(s for s in before["shots"] if s["shot_id"]==shot.shot_id)
            if shot.workflow_kind!="text_to_image" and (prior["workflow_kind"]=="text_to_image" or prior.get("video_mode","first_frame")!=shot.video_mode):
                self.project.static_only=self.form["static_only"]=False
            plan.source_revision += 1
            self._save_plan(plan)
        meta[shot.shot_id] = {"base_prompt": base, "lighting": lighting, "mood": mood}
        write_json(self.root / "projects" / plan.project_id / "ui/director.json", meta)

    @staticmethod
    def _edited_review(plan, issues):
        # Only a previously reviewed plan whose semantic inputs changed is eligible.
        if not plan.semantic_review or plan.semantic_review.decision != "pass":
            return None
        codes = {item["code"] for item in issues}
        if "semantic_review_stale" not in codes or codes - {"semantic_review_stale", "dialogue_fact_mismatch"}:
            return None
        facts = {line.line_id: line for line in plan.story_facts.dialogue}
        changes = {}
        for line in plan.dialogue:
            fact = facts.get(line.line_id)
            if not fact or (fact.speaker_id, fact.delivery) != (line.speaker_id, line.delivery):
                return None
            if fact.text != line.text:
                changes[line.line_id] = fact.text
        return {"scope": digest(plan.model_dump()), "previous_lines": changes,
                "source": plan.story_facts.source_text}

    def _confirm_edits(self, data):
        from .correctness import confirm_semantics
        from .story import Claim, issues_for
        from .util import WorkspaceLock
        with WorkspaceLock(self.root / "data/worker.lock"):
            plan = self._plan()
            review = self._edited_review(plan, issues_for(plan)) if plan else None
            if (not review or plan.project_id != self.project.project_id
                    or self.workspace.load(plan.project_id) != self.project
                    or data.get("project_id") != plan.project_id or data.get("scope") != review["scope"]
                    or data.get("confirm") is not True):
                raise AgentError("分镜版本已变化或尚未确认，请重新打开当前项目核对。")
            # Text changes become explicit user edits, never quotes from the source.
            lines = {line.line_id: line.text for line in plan.dialogue}
            for fact in plan.story_facts.dialogue:
                if fact.line_id in review["previous_lines"]:
                    fact.text = lines[fact.line_id]
                    fact.provenance = Claim(basis="creative", note="用户在工作台修改并确认的台词")
            confirm_semantics(plan, "用户已对照原剧本核对当前分镜和台词")
            plan.source_revision += 1
            self._save_plan(plan)
            self.error = ""

    def human_review_action(self,data):
        from .human_review import decide_many, queue_rejections, rejection_route
        from .director import status
        plan=self._plan()
        if not plan:raise AgentError("请先打开项目分镜")
        settings=self._review_settings(self.settings)
        if 'reviews' in data:
            if data.get('decision')!='reject' or 'review_id' in data:
                raise AgentError("批量操作只允许将选中的镜头排入重做")
            reviews=data['reviews']
        else:
            reviews=[{'review_id':data.get('review_id'),'note':data.get('note',''),'reason':data.get('reason')}]
        from .util import WorkspaceLock
        with WorkspaceLock(self.root/"data/worker.lock"), closing(Store(self.root/'data/state.db')) as store:
            report=status(store,plan.project_id)
            settings.validate_plan(plan,check_dimensions=True)
            decisions=decide_many(self.root,store,settings,plan,report,data.get('decision'),reviews)
            # Passing an item changes the review decisions without revising the plan.
            self.cloud_confirmation = None
        if data['decision']=='reject':
            queue_rejections(plan,{item['shot_id']:rejection_route(item, decision) for decision,item in decisions})
            self._save_plan(plan)
            replace = any(item["redo_stage"] == "replace_tail" for _,item in decisions)
            self.phase = '人工不通过 · 请更换已退回的尾帧' if replace else '人工不通过 · 已排入重做'
        else:self.phase='人工通过已保存 · 待继续制作'
        self.project.stage=self.phase;self.project.last_error=self.error='';self.project.output_path=''
        self.workspace.save(self.project)

    def quality_action(self, action, data):
        plan = self._plan()
        if not plan:
            raise AgentError("请先生成分镜")
        revision = digest(plan.model_dump())[:20]
        with closing(Store(self.root / "data/state.db")) as store:
            if action in ("set-reference", "clear-reference"):
                cid = data.get("character_id")
                if cid not in {c.character_id for c in plan.characters}:
                    raise AgentError("角色不存在")
                if action == "clear-reference":
                    store.set_reference(plan.project_id, cid)
                else:
                    shot = next((s for s in self.snapshot()["shots"] if s["shot_id"] == data.get("shot_id") and any(c["character_id"] == cid for c in s["characters"])), None)
                    if not shot or not shot["image"] or shot["stale"]:
                        raise AgentError("请选择该角色当前版本的已生成画面")
                    path = self.media[shot["image"].split("/")[-1]]
                    if technical_review(path, plan.aspect_ratio):
                        raise AgentError("该画面未通过图片技术检查，不能作为角色参考")
                    store.set_reference(plan.project_id, cid, artifact(path))
                self.phase = "角色参考已更新 · 待重新检查"
            else:
                shot = next((s for s in self.snapshot()["shots"] if s["shot_id"] == data.get("shot_id")), None)
                quality = shot.get("quality") if shot else None
                if not quality or quality["run_id"] != data.get("run_id") or quality["status"] == "checking":
                    raise AgentError("质检记录已改变，请刷新后重新确认")
                report = store.quality_run(quality["run_id"])
                jid = data.get("job_id")
                if jid not in {c["job_id"] for c in report["candidates"]} or not store.reusable(jid):
                    raise AgentError("候选素材不可用，请重新制作")
                result = store.get(jid)["result"]
                path = self._owned(result["path"])
                if not path.is_relative_to(self.root / "projects" / plan.project_id) or technical_review(path, plan.aspect_ratio):
                    raise AgentError("该候选未通过图片技术检查，不能采用")
                candidate = next(c for c in report["candidates"] if c["job_id"] == jid)
                if candidate.get("sha256") != result["files"][0]["sha256"]:
                    raise AgentError("检查候选内容已改变，请重新检查", code="adoption_stale", category="review_inconclusive")
                report.update(status="accepted_manual", selected_job=jid, identity_checked=candidate.get("identity_checked", False), selected_sha256=result["files"][0]["sha256"])
                from .acceptance import record
                report["assessment"] = record(store,jid,{"run_id":report["run_id"]},self.settings.quality.model_dump(),scope="keyframe_visual",status="accepted_manual",actor="user")
                report.setdefault("decisions", []).append({"job_id": jid, "actor": "user", "at": time.time()})
                store.put_quality(plan.project_id, revision, shot["shot_id"], report)
                write_json(self.root / "projects" / plan.project_id / "quality" / (report["run_id"] + ".json"), report)
                self.phase = "质检已确认 · 待继续制作"
        self.cloud_confirmation = None
        self.project.output_path = ""
        self.project.stage, self.project.last_error, self.error = self.phase, "", ""
        self.workspace.save(self.project)

    def _offline_cloud(self):
        if self.project and self.project.production_mode == "cloud" and self.cloud_transport is not None:
            import httpx
            if type(self.cloud_transport) is not httpx.MockTransport:
                raise AgentError("全云端制作当前仅允许隔离模拟。")
            from .generation import project_generation
            spec = project_generation(self.root, self.project.project_id)
            if spec != Generation.read(self.project):
                raise AgentError("制作模式或规格已改变，请重新打开原项目。")
            return spec
        self._require_local()

    def recovery_action(self,action,data, *, cloud_scope=None):
        cloud = None
        if self.project and self.project.production_mode == "cloud" and self.cloud_transport is None:
            if action == "confirm-resume" and not cloud_scope:
                self._require_local()
            from .generation import project_generation
            cloud = project_generation(self.root, self.project.project_id)
            if cloud != Generation.read(self.project):
                raise AgentError("全云端制作项目规格已改变，请重新打开。")
        elif action == "reconcile-job":
            cloud = self._offline_cloud()
        else:
            self._require_local()
        from .director import status
        from .reconciliation import reconcile
        from .workbench_recovery import resume_preview
        from .util import WorkspaceLock
        if not self.project or data.get("project_id")!=self.project.project_id:
            raise AgentError("当前项目已改变，请刷新后再操作。")
        with WorkspaceLock(self.root/"data/worker.lock"), closing(Store(self.root/"data/state.db")) as store:
            settings=Settings.model_validate(read_json(self.root/"config.json"))
            settings=self.project.production_settings(settings)
            settings.media.width,settings.media.height=self.project.width,self.project.height
            if action=="reconcile-job":
                if cloud:
                    from .bailian import BailianClient
                    from .cloud_auth import create_client
                    options = CloudOptions.load(self.root)
                    provider = (BailianClient(cloud, options, transport=self.cloud_transport) if self.cloud_transport
                                else create_client(settings, cloud, options))
                    with closing(provider):
                        return reconcile(self.root,store,settings,self.project.project_id,data,cloud_provider=provider)
                return reconcile(self.root,store,settings,self.project.project_id,data)
            confirmation,self.resume_confirmation=self.resume_confirmation,None
            if not self._current_form(self.form):
                raise AgentError("剧本草稿、制作策略或画幅已改变，请先从项目页重新打开原版本。")
            preview=resume_preview(self.root,store,self.project,self._plan(),settings,status(store,self.project.project_id))
            if action=="resume-preview":
                if set(data)!={"project_id"}:raise AgentError("继续制作预览不接受额外请求参数。")
                if not preview["blockers"]:
                    self.resume_confirmation=(secrets.token_urlsafe(24),preview["scope"])
                    preview["confirmation_id"]=self.resume_confirmation[0]
                return preview
            if (not confirmation or set(data)!={"project_id","confirmation_id","confirmed"}
                    or data.get("confirmed") is not True or preview["blockers"]
                    or confirmation!=(data.get("confirmation_id"),preview["scope"])):
                raise AgentError("请重新预览当前项目、审核队列与剩余额度，确认后再继续。")

    def project_budget(self, action, data):
        from . import project_budget
        from .util import WorkspaceLock
        if not self.project or self.project.production_strategy=="manual":
            raise AgentError("请先打开自主制作或定妆确认项目")
        with WorkspaceLock(self.root/"data/worker.lock"), closing(Store(self.root/"data/state.db")) as store:
            plan=self._plan()
            if not plan or plan.project_id!=self.project.project_id:
                raise AgentError("请先生成并打开本项目的分镜")
            settings=self.project.production_settings(Settings.model_validate(read_json(self.root/"config.json")))
            settings.media.width,settings.media.height=self.project.width,self.project.height
            static=self.project.static_only
            if action=="confirm-budget-increase":
                confirmation,self.budget_confirmation=self.budget_confirmation,None
                if (set(data)!={"confirmation_id","confirmed"} or data["confirmed"] is not True
                        or not confirmation or data["confirmation_id"]!=confirmation[0]):
                    raise AgentError("请先预览并明确确认本次额度变动")
                return project_budget.authorize(store,settings,plan,static,confirmation[1],secrets.token_hex(16))
            self.budget_confirmation=None
            report=project_budget.quote(store,settings,plan,static_only=static)
            if action=="episode-budget":
                return report
            if set(data)!={"scope","targets"} or data["scope"]!=report["scope"]:
                raise AgentError("项目或额度已变化，请刷新预算")
            request=project_budget.propose(report,data["targets"])
            self.budget_confirmation=(secrets.token_urlsafe(24),request)
            return {**request,"confirmation_id":self.budget_confirmation[0]}

    def listening_review(self):
        from .director import status, matches_snapshot
        from .speech_audit import listening_current, recognition_attempts, verified_receipt
        plan=self._plan()
        if not plan or plan.project_id!=self.project.project_id:raise AgentError("请先打开项目")
        with closing(Store(self.root/"data/state.db")) as store:
            director=status(store,plan.project_id)
            settings=self._review_settings(Settings.model_validate(read_json(self.root/"config.json")))
            speech=(director or {}).get("speech_audit",{})
            if not listening_current(self.root,store,settings,plan,director,matches_snapshot(store,settings,plan,director)):
                raise AgentError("听审依据已变化，请先重新检查当前版本")
            job=store.get(speech["source_job"])
            if (job["project_id"]!=plan.project_id or job["kind"]!="export"
                    or job["payload"].get("snapshot_hash")!=director["snapshot_hash"]
                    or digest(job["payload"])!=job["input_hash"]
                    or not store.reusable(job["job_id"],invalidate=False)
                    or file_hash(Path(job["result"]["path"]))!=speech["source_sha256"]
                    or (not speech.get("reason") and not verified_receipt(store,job,speech))):
                raise AgentError("成片或依赖已变化，请重新合成后听审")
            url=self._asset(job["result"]["path"])
            if not url:raise AgentError("无法打开本版听审素材")
            return {"media":url,"speech":speech,"project":plan.project_id,
                    "remaining":max(0,settings.quality.asr_max_calls-recognition_attempts(
                        SimpleNamespace(store=store,root=self.root),plan.project_id))}

    def _check_cloud_form(self, data):
        from .cloud_preflight import blocked, saved_project
        form = {**self.form, **data.get("form", {})}
        if (not self.project or self.project.production_mode != "cloud" or not self._current_form(form)
                or not self._current_form(self.form)
                or self.project != saved_project(self.root, self.project.project_id)):
            raise blocked("请先保存当前设置或重新打开已保存的云端项目。")

    def command(self, action, data):
        if action == "upscale-check":
            with self.lock:
                if self.busy:
                    raise AgentError("任务正在进行，请等待完成或停止后再修改")
                if data.get("retry_unknown"):
                    raise AgentError("请按任务和尝试次数核对未知请求，不能整集重发。")
                if data:
                    raise AgentError("本地放大检查只读取已保存的设置。")
                try:
                    settings, config_hash = self._upscale_snapshot()
                except (OSError, ValueError, TypeError, AgentError):
                    return {"ok": False, "message": "无法核验本地放大环境，请检查已保存的设置、放大工作流及配套的执行图。"}
            return self._check_upscale(settings, config_hash)
        with self.lock:
            if action in {"stop","pause"}:
                if self.worker:
                    if isinstance(self.worker,DesktopWorker):self.worker.cancel(pause=action=="pause")
                    else:self.worker.cancel()
                    self.phase = "正在暂停后续任务" if action=="pause" else "正在停止后续任务"
                    if action=="pause":(self.root/"projects"/self.project.project_id/"cancel.request").write_text("pause",encoding="utf-8")
                elif self.busy and self.project:
                    path = self.root/"projects"/self.project.project_id/"cancel.request"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("pause" if action=="pause" else "stop dispatching", encoding="utf-8")
                    self.phase = "正在暂停后续任务" if action=="pause" else "正在停止后续任务"
                return
            if action == "select-shot":
                self.selected = max(0, int(data.get("index", 0)))
                return
            if self.busy and action=="edit" and isinstance(self.worker,DesktopWorker) and self.project and self.project.production_strategy!="manual":
                self.edit_shot(data)
                return
            if self.busy:
                raise AgentError("任务正在进行，请等待完成或停止后再修改")
            if data.get("retry_unknown"):
                raise AgentError("请按任务和尝试次数核对未知请求，不能整集重发。")
            cloud_scope = None
            accept_unverified = False
            cloud = self.project and self.project.production_mode == "cloud"
            if action == "bind-voice":
                from .native_voice import import_sample
                from .media import Media
                from .util import WorkspaceLock
                with WorkspaceLock(self.root / "data/worker.lock"):
                    self._check_cloud_form(data)
                    plan = self._plan()
                    cid = data.get("character_id")
                    if (not plan or not Generation.read(self.project).native
                            or data.get("project_id") != plan.project_id or plan.project_id != self.project.project_id
                            or not any(line.speaker_id == cid for line in plan.dialogue)):
                        raise AgentError("请选择当前原生有声项目中有台词的角色。")
                    sha = import_sample(self.root, plan.project_id, data.get("content"), Media(self.settings.media))
                    samples = self.project.voice_samples or {}
                    if samples.get(cid) != sha:
                        self.project.voice_samples = {**samples, cid:sha}
                        plan.source_revision += 1
                        self._save_plan(plan)
                    self.cloud_confirmation = None
                return
            if cloud and Generation.read(self.project).native and action == "regenerate-voice":
                raise AgentError("原生对白随视频生成，请重做对应镜头的视频。")
            if action == "cloud-check":
                from .cloud_preflight import blocked, cloud_check
                self.cloud_confirmation = None
                if (self.cloud_transport is not None or not cloud or data != {"project_id": self.project.project_id}):
                    raise blocked("请检查当前项目。")
                self._check_cloud_form(data)
                self.settings = Settings.load(self.root)
                report = cloud_check(self.root, self.settings, self.project.project_id)
                if report["ok"]:
                    self.cloud_confirmation = report["scope"]
                return report
            if action in {"new", "project", "copy_script", "save_project", "settings", "edit",
                          "approve-quality", "set-reference", "clear-reference", "approve-video",
                          "approve-keyframe", "approve-episode"}:
                self.cloud_confirmation = None
            paid = {"make", "plan", "render", "regenerate", "regenerate-voice", "keyframes",
                    "regenerate-video", "resume-original", "resolve-references", "retry-plan",
                    "generate-look", "confirm-resume"}
            if cloud and self.cloud_transport is None and action in paid | {"resume-preview", "reconcile-job"}:
                self._check_cloud_form(data)
                if action in paid:
                    from .cloud_preflight import blocked, confirm_permission, require_scope
                    data = dict(data)
                    cloud_scope = data.pop("cloud_scope", None)
                    if not cloud_scope or cloud_scope != self.cloud_confirmation:
                        raise blocked("请重新检查并确认上传和费用。")
                    accept_unverified = data.pop("accept_unverified", False)
                    confirm_permission(cloud_scope, accept_unverified)
                    self.cloud_confirmation = None
                    self.settings = Settings.load(self.root)
                    require_scope(self.root, self.settings, self.project.project_id, cloud_scope)
            elif cloud and action == "enhance":
                from .cloud_preflight import blocked
                self._check_cloud_form(data)
                if (set(data) != {"project_id", "output"} or data["project_id"] != self.project.project_id
                        or not self.project.output_path or not data["output"]
                        or data["output"] != self.snapshot().get("output")):
                    raise blocked("请打开当前已交付的原版，再选择本地放大。")
            elif action in paid | {"enhance", "doctor", "regenerate-upscale"} and not (
                    cloud and self.cloud_transport is not None and action == "generate-look"):
                self._require_local(data.get("form"))
            if action=="resume-original":
                # The desk may have been left open across a changed receipt or a new pending attempt.
                from .util import WorkspaceLock
                with WorkspaceLock(self.root/"data/worker.lock"):
                    current=self.snapshot()
                    if (set(data)!={"project_id","scope","retry_failed"} or type(data["retry_failed"]) is not bool
                            or not current["current_form"] or current["next_action"]!="resume-original"
                            or data["project_id"]!=current["project_id"] or data["scope"]!=current["receipt_scope"]):
                        raise AgentError("项目、分镜或回执已改变，请重新核对后继续。")
                action,data="make",{"retry_failed":data["retry_failed"]}
            if action in {"human-review","resolve-references","retry-plan","confirm-casting-batch","resume-preview","confirm-resume","reconcile-job"}:
                self._refresh_config()
            if action in {"resume-preview","confirm-resume","reconcile-job"}:
                result=self.recovery_action(action,data,cloud_scope=cloud_scope)
                if action!="confirm-resume":
                    return result
                action,data="make",{}
            if action=="confirm-casting-batch":
                from .casting_queue import candidates
                from .director import status
                from .util import WorkspaceLock
                with WorkspaceLock(self.root/"data/worker.lock"), closing(Store(self.root/"data/state.db")) as store:
                    plan=self._plan()
                    if not plan:raise AgentError("请先打开定妆项目。")
                    settings=self._review_settings(Settings.load(self.root))
                    updated=candidates(self.root,store,settings,plan,status(store,plan.project_id) or {},decision=data)
                    self._save_plan(updated)
                    self.phase=self.project.stage="本批定妆已确认 · 待继续制作"
                    self.workspace.save(self.project)
                return
            if action in {"resolve-references","retry-plan"}:
                if not self._current_form(self.form):
                    raise AgentError("当前草稿已改变，不能对原版本提交引用选择。")
                from .planning_recovery import reference_task
                from .util import WorkspaceLock
                with WorkspaceLock(self.root/"data/worker.lock"), closing(Store(self.root/"data/state.db")) as store:
                    self.settings=Settings.load(self.root)
                    task=reference_task(self.root,store,self.settings,self.project,decision=data if action=="resolve-references" else None)
                    if (not task or action=="retry-plan" and (not task.get("submitted")
                            or data!={"project_id":task["project_id"],"scope":task["scope"]})):
                        raise AgentError("当前没有可裁决的分镜引用，请刷新后核对。")
                action,data="plan",{"retry_failed":True}
            if action in {"episode-budget","prepare-budget-increase","confirm-budget-increase"}:
                return self.project_budget(action,data)
            if action=="listening-review":
                return self.listening_review()
            if action == "confirm-edits":
                self._confirm_edits(data)
                return
            if action == "human-review":
                self.human_review_action(data)
                return
            if action == "script-drafts":
                return {"drafts": self._script_drafts()}
            if action == "restore-draft":
                key = data.get("id")
                if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
                    raise AgentError("请选择已保存的剧本草稿。")
                fields = read_json(self.workspace.directory / "script-drafts" / (key + ".json"))
                if digest(fields) != key:
                    raise AgentError("草稿内容已改变，请重新选择。")
                self._keep_script_draft()
                # Restore as a new script, never replace an existing project's plan.
                action, data = "copy_script", {"form": fields}
            if action in {"draft", "copy_script"}:
                fields = data["form"] if action == "copy_script" else data
                candidate = {k: fields.get(k, v) for k, v in self.form.items()}
                if len(str(candidate["story"])) > 50000:
                    raise AgentError("剧本最多 5 万字")
                spec = Generation.read(candidate)
                if action == "copy_script":
                    self.project, self.selected = None, 0
                    self.phase, self.error, self.logs = "等待剧本", "", []
                elif self.project and self.project.generation_locked and spec != Generation.read(self.project):
                    raise AgentError("项目已开始制作，请先复制剧本新建。")
                self.form = candidate
                self.save_draft()
                return
            if action == "save_project":
                from .util import WorkspaceLock
                with WorkspaceLock(self.root / "data/worker.lock"):
                    if self.project:
                        disk = self.workspace.load(self.project.project_id)
                        if disk and (disk.generation_locked or disk.plan_path != self.project.plan_path
                                     or disk.output_path != self.project.output_path):
                            raise AgentError("项目已在其他窗口或命令行开始制作或更新，请先刷新或复制剧本新建。")
                    if self.project and self.project.generation_locked:
                        raise AgentError("项目已开始制作，请先复制剧本新建。")
                    self._refresh_config()
                    self._prepare_project(data["form"], draft=True)
                self.phase, self.error, self.logs = self.project.stage, "", []
                self.save_draft()
                return
            if action == "project":
                project = next((p for p in self.workspace.history() if p.project_id == data.get("id")), None)
                if not project:
                    raise AgentError("项目不存在")
                self._keep_script_draft()
                self._select(project)
                self.save_draft()
                return
            if action == "new":
                self._keep_script_draft()
                self.project, self.form = None, self.empty_form()
                self.form["strategy"]=self.settings.autonomy.default_strategy
                self.error, self.phase, self.logs = "", "等待剧本", []
                self.save_draft()
                return
            if action == "edit":
                self.edit_shot(data)
                return
            if action == "settings":
                self.save_settings(data)
                return
            if action in ("enable-casting", "share-identity", "new-identity", "confirm-identity", "confirm-outfit", "add-outfit", "supplement-identity", "clear-supplement", "approve-keyframe", "approve-episode",
                          "adopt-portrait","upload-portrait","use-library-portrait"):
                from .util import WorkspaceLock
                with WorkspaceLock(self.root/"data/worker.lock"):
                    self.casting_action(action, data)
                return
            if action == "generate-look":
                self.generate_look(data, cloud_scope=cloud_scope, accept_unverified=accept_unverified)
                return
            if action in ("import-asset","asset-from-shot","audio-tracks","approve-video"):
                self.production_action(action,data)
                return
            if action in ("approve-quality", "set-reference", "clear-reference"):
                self.quality_action(action, data)
                return
            if action not in ("make", "enhance", "plan", "render", "doctor", "regenerate", "regenerate-voice","keyframes","regenerate-video","regenerate-upscale"):
                raise AgentError("操作不存在")
            if action=="regenerate-voice" and "listening_source" in data:
                review=self.listening_review()
                speech=review["speech"]
                if (set(data)!={"line_id","listening_source"} or data["listening_source"]!=speech["source_job"]
                        or not review["remaining"] or speech.get("reason")
                        or not any(line["line_id"]==data["line_id"] and line["status"]!="matched"
                                   for line in speech["lines"])):
                    raise AgentError("请先核对听审版本、问题台词和剩余识别次数")
            self.settings = Settings.load(self.root)
            if action=="enhance":
                if not self.project or not self.project.plan_path or self.project.production_strategy=="manual":
                    raise AgentError("请先完成自主制作的直出版")
            elif action != "doctor":
                if "form" in data and not cloud_scope:
                    self._prepare_project(data["form"])
                elif not self.project:
                    raise AgentError("请先填写剧本")
                elif not self.project.generation_locked:
                    self.project.generation_started = True
                    self.workspace.save(self.project)
            if action in {"make","render","regenerate-voice","regenerate-video","regenerate-upscale"} and self.project.plan_path:
                from .workbench_recovery import require_tails
                with closing(Store(self.root/"data/state.db")) as store:
                    require_tails(self.root,store,self.project,self._plan())
            if action in ("regenerate", "regenerate-voice","regenerate-video","regenerate-upscale"):
                plan = self._plan()
                if not plan:
                    raise AgentError("请先生成分镜")
                if action in ("regenerate","regenerate-video","regenerate-upscale"):
                    item = next((s for s in plan.shots if s.shot_id == data.get("shot_id")), None)
                    if item and action=="regenerate":
                        item.seed = (item.seed + 1) % (2**63-1)
                else:
                    item = next((d for d in plan.dialogue if d.line_id == data.get("line_id")), None)
                if not item:
                    raise AgentError("请选择要重做的镜头或配音")
                if action=="regenerate-video":
                    if item.workflow_kind=="text_to_image": raise AgentError("请先将当前镜头改为动态首帧、首尾帧或 Ref2VA")
                    item.video_generation+=1
                    self.project.static_only=self.form["static_only"]=False
                elif action == "regenerate-upscale":
                    if not self.settings.upscale.enabled: raise AgentError("请先在设置中启用视频放大")
                    if item.workflow_kind == "text_to_image" or self.project.static_only: raise AgentError("视频放大用于已生成的动态镜头，请先启用按镜头制作")
                    item.upscale_generation += 1
                else: item.generation += 1
                plan.source_revision += 1
                self._save_plan(plan)
                if cloud_scope:
                    from .cloud_preflight import next_plan_scope
                    cloud_scope = next_plan_scope(self.root, self.settings, plan.project_id, cloud_scope, plan)
                action = "keyframes" if plan.production_strategy=="manual" and plan.character_lock_enabled and action == "regenerate" else "make"
            self.error = ""
            self.busy = True
            self.phase = "准备制作" if action != "doctor" else "正在检查环境"
            self.save_draft()
            self.worker = self.worker_factory(self.workspace, self.project if action != "doctor" else None, action,
                                              self._emit, retry_failed=bool(data.get("retry_failed")), retry_unknown=False,
                                              **({"cloud_scope": cloud_scope, "accept_unverified": accept_unverified} if cloud_scope else {}))
            self.thread = threading.Thread(target=self.worker.run, name="manju-production", daemon=False)
            self.thread.start()

    def casting_action(self, action, data):
        plan = self._plan()
        if not plan:
            raise AgentError("请先生成分镜")
        if action in {"adopt-portrait","upload-portrait","use-library-portrait"} or "casting_scope" in data:
            self._check_casting_scope(plan,data)
        with closing(Store(self.root/"data/state.db")) as store:
            if action in {"approve-keyframe", "approve-episode"}:
                snapshots = self.snapshot()["shots"]
                chosen = [s for s in snapshots if s["shot_id"] == data.get("shot_id")] if action == "approve-keyframe" else snapshots
                if not chosen or any(s["stale"] or not s.get("editorial") for s in chosen):
                    raise AgentError("还有未生成或已失效的关键帧，请先生成整集关键帧")
                if any(self.settings.quality.enabled and (not s["quality"] or s["quality"]["status"] not in ACCEPTED) for s in chosen):
                    raise AgentError("请先处理画面质检问题，再确认整集关键帧")
                for s in chosen:
                    report = s["editorial"]
                    if action == "approve-keyframe" and report["review_id"] != data.get("review_id"):
                        raise AgentError("确认要求已改变，请刷新后比较候选")
                    shot = next(x for x in plan.shots if x.shot_id == s["shot_id"])
                    jid = data.get("job_id") if action == "approve-keyframe" else report["selected_job"]
                    adopt(self.root, store, plan, shot, report, jid)
                self.cloud_confirmation = None
                self.project.output_path = ""
                self.project.stage = self.phase = "关键帧已采用 · 待继续制作"
                self.workspace.save(self.project)
                return
            if action == "enable-casting":
                if plan.character_lock_enabled:
                    raise AgentError("当前项目已启用角色锁定，无需重复迁移")
                plan = enable_cast(plan)
                # The source plan, original assets and delivery remain on disk.
                write_json(self.root/"projects"/plan.project_id/"ui/casting-migration.json", {"source_plan": self.project.plan_path, "source_output": self.project.output_path, "at": time.time(), "shared_identity_inferred": False})
            else:
                if not plan.character_lock_enabled:
                    raise AgentError("请先启用角色版本锁定")
                release_failed_cast(store, plan)
                c = next((c for c in plan.characters if c.character_id == data.get("character_id")), None)
                if not c:
                    raise AgentError("角色不存在")
                if "casting_scope" in data and action in {"confirm-identity","confirm-outfit","supplement-identity"}:
                    # The scoped desk only offers generated candidates. A global library
                    # selection has its own explicit command and evidence on the lock.
                    from .models import AssetRef
                    ref=AssetRef.model_validate(data.get("reference"))
                    item=store.library_asset(ref.asset_id,ref.version)
                    origin=item.get("casting_origin") or {}
                    if (not item.get("source_job") or origin.get("project_id")!=plan.project_id
                            or origin.get("character_id")!=c.character_id
                            or origin.get("visual_identity_id")!=c.visual_identity_id):
                        raise AgentError("请选择当前项目当前角色的候选，其他参考请从素材库选用。")
                if action == "new-identity":
                    from .models import VisualIdentity
                    identity_id = data.get("visual_identity_id", "")
                    if any(i.visual_identity_id == identity_id for i in plan.visual_identities):
                        raise AgentError("视觉身份 ID 已存在，请选择共享或填写新 ID")
                    identity = VisualIdentity(visual_identity_id=identity_id, name=c.name)
                    plan.visual_identities.append(identity)
                    c.visual_identity_id, c.shared_identity_confirmed = identity_id, False
                elif action == "share-identity":
                    from .character_lock import forbidden_identities
                    identity_id = data.get("visual_identity_id")
                    if identity_id in forbidden_identities(plan,c):
                        raise AgentError("剧本明确为不同人物，不能共享同一张脸。",code="identity_merge_without_evidence")
                    if data.get("confirm_shared") is not True:
                        raise AgentError("请明确确认这些剧情角色共享同一张脸")
                    if not any(i.visual_identity_id == identity_id for i in plan.visual_identities):
                        raise AgentError("所选视觉身份不存在")
                    c.visual_identity_id = identity_id
                    for member in plan.characters:
                        if member.visual_identity_id == identity_id:
                            member.shared_identity_confirmed = True
                            member.shared_identity_actor="user"
                            member.shared_identity_evidence={"policy":"manual-v1","confirmed_at":time.time()}
                else:
                    identity = next(i for i in plan.visual_identities if i.visual_identity_id == c.visual_identity_id)
                    if action in {"confirm-identity","confirm-outfit","adopt-portrait","upload-portrait","use-library-portrait"}:
                        if not self._select_portrait(store,plan,c,identity,action,data):
                            return
                    elif action == "add-outfit":
                        from .models import Outfit
                        if any(o.outfit_id == data.get("outfit_id") for o in c.outfits):
                            raise AgentError("该角色服装 ID 已存在，请选择不同状态的服装 ID")
                        c.outfits.append(Outfit(outfit_id=data.get("outfit_id"), description=data.get("description"), state=data.get("state", "")))
                    elif action == "supplement-identity":
                        if len(identity.supplemental) >= 2:
                            raise AgentError("补充参考最多2张；会占用镜头的3张输入容量")
                        identity.supplemental.append(make_lock(self.root, store, data.get("reference"), "character",plan=plan,character=c))
                    elif action == "clear-supplement":
                        identity.supplemental = []
            plan, errors = bind_cast(self.root, store, Plan.model_validate(plan.model_dump()), strict=False)
            plan.source_revision += 1
            self._save_plan(plan)
            self.project.last_error=self.error=""
            self.project.stage = self.phase = "角色定妆待确认" if errors else "角色版本已锁定 · 可生成整集关键帧"
            self.workspace.save(self.project)

    def _check_casting_scope(self,plan,data):
        if data.get("project_id")!=plan.project_id or data.get("casting_scope")!=digest(plan.model_dump()):
            raise AgentError("项目或定妆版本已经改变，请刷新角色页。")

    def _select_portrait(self,store,plan,c,identity,action,data):
        from .casting_queue import adopt_portrait,check_pending_look
        from .character_lock import single_outfit
        from .director import status
        from .models import AssetRef
        kind={"confirm-identity":"character","confirm-outfit":"outfit"}.get(action,data.get("kind"))
        if kind not in {"character","outfit"}:
            raise AgentError("请选择身份或服装。")
        outfit=None
        if kind=="outfit":
            outfit=next((o for o in c.outfits if o.outfit_id==data.get("outfit_id")),None)
            if not outfit:
                raise AgentError("该角色服装 ID 不存在")
        logical="look_"+digest([c.character_id,outfit.outfit_id if outfit else None])[:16]
        check_pending_look(store,plan.project_id,logical)
        check_pending_look(store,plan.project_id,c.character_id)
        if action=="adopt-portrait":
            candidate=adopt_portrait(self.root,store,plan,status(store,plan.project_id) or {},
                                     c,outfit,identity,data.get("token"))
        else:
            ref=data.get("reference")
            if action=="upload-portrait":
                content=base64.b64decode(data.get("content",""),validate=True)
                if kind=="character":
                    from hashlib import sha256
                    from .character_lock import validate_identity_groups
                    validate_identity_groups(plan,pending_upload=(identity.visual_identity_id,sha256(content).hexdigest()))
                item=import_asset(self.root,store,asset_id="upload_"+digest([plan.project_id,c.character_id,kind,data.get("outfit_id")])[:32],
                                  name=c.name,kind=kind,description=outfit.description if outfit else c.appearance,
                                  content=content,
                                  suffix=Path(data.get("filename","")).suffix)
                ref=AssetRef(asset_id=item["asset_id"],version=item["version"],purpose=kind)
            candidate=make_lock(self.root,store,ref,kind,plan=plan,character=c,outfit=outfit,
                                library_choice=action=="use-library-portrait")
        if outfit:
            state=str(data.get("state",outfit.state)).strip()[:1000]
            if same_lock(outfit.reference_lock,candidate) and outfit.state==state:
                return False
            outfit.reference_lock,outfit.state=candidate,state
        else:
            if same_lock(identity.reference_lock,candidate):
                return False
            for member in plan.characters:
                if member.visual_identity_id==identity.visual_identity_id:
                    for cost in member.outfits:
                        if same_lock(cost.reference_lock,identity.reference_lock):
                            cost.reference_lock=None
            identity.reference_lock=candidate
            combined=single_outfit(plan,c)
            if combined and data.get("include_outfit") is True and not combined.reference_lock:
                candidate.evidence["confirmed_outfit"]=combined.outfit_id
                combined.reference_lock=candidate.model_copy(deep=True)
        return True

    def generate_look(self, data, *, cloud_scope=None, accept_unverified=False):
        cloud = Generation.read(self.project) if cloud_scope else self._offline_cloud()
        plan = self._plan()
        c = next((c for c in plan.characters if c.character_id == data.get("character_id")), None) if plan else None
        if not c:
            raise AgentError("请先选择剧情角色")
        kind = data.get("kind", "character")
        if kind not in {"character", "outfit"}:
            raise AgentError("定妆候选只支持身份或服装")
        if "casting_scope" in data or data.get("regenerate"):
            self._check_casting_scope(plan,data)
        with closing(Store(self.root/"data/state.db")) as store:
            release_failed_cast(store, plan)
            if data.get("regenerate"):
                from .director import casting_prompt, status
                from .character_lock import validate_identity_groups
                validate_identity_groups(plan)
                outfit=next((o for o in c.outfits if o.outfit_id==data.get("outfit_id")),None) if kind=="outfit" else None
                if kind=="outfit" and not outfit:
                    raise AgentError("请选择当前角色的服装。")
                failed=(status(store,plan.project_id) or {}).get("casting_problems",{})
                row=next((r for r in failed.values() if r["character_id"]==c.character_id and
                          r["outfit_id"]==(outfit.outfit_id if outfit else "")),None)
                data={**data,"prompt":casting_prompt(plan,c,outfit,row),"seed":secrets.randbits(48)}
            refs, prompt, origin = look_request(self.root, store, plan, c, data)
            from .casting_queue import check_pending_look
            logical="look_"+digest([c.character_id,origin.get("outfit_id")])[:16]
            check_pending_look(store,plan.project_id,logical)
            check_pending_look(store,plan.project_id,c.character_id)
        self.settings = Settings.load(self.root)
        cancel_path = self.root/"projects"/plan.project_id/"cancel.request"
        cancel_path.unlink(missing_ok=True)
        self.busy, self.error, self.phase = True, "", "正在生成单张定妆候选"
        def run():
            from .engine import Production
            from .models import Shot, ShotCharacter
            from .util import WorkspaceLock
            import asyncio
            try:
                with WorkspaceLock(self.root/"data/worker.lock"):
                    kwargs = {"cloud_scope": cloud_scope, "accept_unverified": accept_unverified} if cloud_scope else (
                        {"simulated": True, "cloud_transport": self.cloud_transport} if cloud else {})
                    p = Production(self.root, self.settings, **kwargs)
                    try:
                        p.bind_project(plan.project_id)
                        p.cancel_path = cancel_path
                        p.retry_failed, p.retry_unknown = bool(data.get("retry_failed")), False
                        shot = Shot(shot_id=c.character_id, scene_id=plan.scenes[0].scene_id, characters=[ShotCharacter(character_id=c.character_id, outfit_id=origin.get("outfit_id"))], positive_prompt=prompt, seed=int(data.get("seed", 1)), image_route="reference" if refs else "text", image_references=refs)
                        from .director import portrait_plan as studio_plan
                        portrait_plan = studio_plan(plan).model_copy(update={"character_lock_enabled": False, "story_facts":None, "semantic_review":None})
                        w = None
                        if not cloud:
                            path = self.settings.comfyui.reference_image_workflow if refs else self.settings.comfyui.image_workflow
                            w = Workflow(self.settings.local_path(self.root, path))
                            if refs:
                                w.require_reference_count(len(refs))
                            p.comfy.preflight(w)
                        items = resolve(self.root, p.store, refs, media_type="image")
                        payload = image_payload(self.settings, portrait_plan, shot, w, items) | {"kind": kind, "appearance": c.appearance, "outfit_id": origin.get("outfit_id", data.get("outfit_id", "")), "identity_origin": origin}
                        jid = p.ensure(plan.project_id, "casting-candidates", "look_candidate", c.character_id, payload)
                        result = asyncio.run(p.execute(jid, lambda d: p.render_image(portrait_plan, shot, jid, w, prompt, shot.seed, d, items), p.gpu_slot, external="comfy"))
                        if not any(i.get("source_job") == jid for i in p.store.library()):
                            source = Path(result["path"])
                            outfit=next((o for o in c.outfits if o.outfit_id==origin.get("outfit_id")),None)
                            import_asset(self.root, p.store, asset_id=("look_" + c.character_id[:35] + "_" + kind), name=c.name + " · " + ("身份候选" if kind == "character" else "服装候选"), kind=kind, description=prompt, content=source.read_bytes(), suffix=source.suffix, source_job=jid, identity_origin=origin,
                                         casting_origin={**cast_target(plan,c,outfit),"character_id":c.character_id})
                        self.phase = "定妆候选已入库 · 等待明确选择并确认"
                    finally:
                        p.close()
            except Exception as exc:
                self.error, self.phase = safe_error(exc), "定妆候选需要处理"
            finally:
                self.busy = False
        self.thread = threading.Thread(target=run, name="manju-casting", daemon=False)
        self.thread.start()

    def production_action(self,action,data):
        plan=self._plan()
        with closing(Store(self.root/"data/state.db")) as store:
            if action in ("import-asset","asset-from-shot"):
                if action=="asset-from-shot":
                    shot=next((s for s in self.snapshot()["shots"] if s["shot_id"]==data.get("shot_id")),None)
                    if not shot or not shot["image"] or shot["stale"]:
                        raise AgentError("请选择当前有效关键帧")
                    source=self.media[shot["image"].split("/")[-1]]
                    content=source.read_bytes();suffix=source.suffix
                else:
                    content=base64.b64decode(data.get("content",""),validate=True);suffix=Path(data.get("filename","")).suffix
                import_asset(self.root,store,asset_id=data.get("asset_id",""),name=data.get("name",""),kind=data.get("kind","character"),description=data.get("description",""),content=content,suffix=suffix)
                self.phase="参考素材已保存 · 旧绑定继续使用原版本"
                return
            if not plan: raise AgentError("请先生成分镜")
            if action=="audio-tracks":
                from .models import AssetRef
                plan.audio_tracks=[AssetRef.model_validate(r) for r in data.get("tracks",[])]
                if any(r.purpose not in {"ambience","music"} for r in plan.audio_tracks):
                    raise AgentError("独立音轨只接受环境音/音效和配乐")
                resolve(self.root,store,plan.audio_tracks,media_type="audio")
                plan=Plan.model_validate(plan.model_dump());plan.source_revision+=1;self._save_plan(plan);return
            revision=digest(plan.model_dump())[:20]
            reports=store.video_quality(plan.project_id,revision)
            report=reports.get(data.get("shot_id"))
            if not report or report["run_id"]!=data.get("run_id") or report["status"]=="checking":
                raise AgentError("视频检查记录已改变，请刷新后采用")
            shot=next(s for s in plan.shots if s.shot_id==data["shot_id"])
            original=store.get(report["source_job"])
            expected=video_run_id(original["job_id"],video_context(plan,shot,original["payload"]),self.settings.quality,self.settings.aliyun.base_url,original["result"]["files"][0]["sha256"])
            if expected!=report["run_id"] or not store.reusable(original["job_id"]):
                raise AgentError("视频、检查模型或检查策略已改变，请重新检查后采用")
            resolve(self.root,store,shot.image_references+shot.video_references)
            if shot.end_frame: resolve(self.root,store,[shot.end_frame],media_type="image")
            jid=data.get("job_id")
            if jid not in {c["job_id"] for c in report["candidates"]} or not store.reusable(jid):
                raise AgentError("视频候选不存在或已损坏")
            from .media import Media
            result=store.get(jid)["result"]
            path=self._owned(result["path"])
            if not path.is_relative_to(self.root/"projects"/plan.project_id):
                raise AgentError("视频候选不属于该项目")
            Media(self.settings.media).probe_video(path)
            candidate=next(c for c in report["candidates"] if c["job_id"]==jid)
            if candidate.get("sha256")!=result["files"][0]["sha256"]:
                raise AgentError("视频候选内容已改变，请重新检查",code="adoption_stale",category="review_inconclusive")
            from .acceptance import record
            report.update(status="accepted_manual",selected_job=jid,selected_sha256=result["files"][0]["sha256"])
            report["assessment"]=record(store,jid,video_context(plan,shot,original["payload"]),self.settings.quality.model_dump(),scope="video_visual",status="accepted_manual",actor="user")
            report.setdefault("decisions",[]).append({"job_id":jid,"actor":"user","at":time.time()})
            store.put_video_quality(plan.project_id,revision,data["shot_id"],report)
            self.cloud_confirmation = None
            self.project.output_path="";self.project.stage=self.phase="视频已确认 · 待继续制作";self.workspace.save(self.project)

    def import_file(self, data):
        suffix = Path(str(data.get("name", ""))).suffix.lower()
        if suffix not in (".txt", ".md", ".docx"):
            raise AgentError("支持 TXT、Markdown、Word（.docx）")
        content = base64.b64decode(data["content"], validate=True)
        if len(content) > 10 * 1024**2:
            raise AgentError("剧本文件不能超过 10MB")
        path = self.workspace.directory / "imports" / (secrets.token_hex(12) + suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.write_bytes(content)
            return read_script(path)
        finally:
            path.unlink(missing_ok=True)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, app):
        self.app = app
        self.token, self.cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:" + str(self.server_port)
        self.bridge = None

    def start(self):
        threading.Thread(target=self.serve_forever, name="manju-ui-http", daemon=True).start()
        threading.Thread(target=self.app.check_connection, name="comfy-status", daemon=True).start()
        return self.url


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _headers(self, status, content_type, length, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _host_ok(self):
        return self.headers.get("Host") == "127.0.0.1:" + str(self.server.server_port)

    def _auth(self):
        return secrets.compare_digest(self.headers.get("X-Workbench-Token", ""), self.server.token)

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        if not self._host_ok():
            return self._json(403, {"error": "无效的本地请求"})
        path = urlsplit(self.path).path
        if path == "/api/state":
            if not self._auth():
                return self._json(403, {"error": "请从制作窗口打开"})
            return self._json(200, self.server.app.snapshot(include_library=urlsplit(self.path).query=="library=1"))
        if path.startswith("/media/"):
            if "manju_session=" + self.server.cookie not in self.headers.get("Cookie", "").split("; "):
                return self._json(403, {"error": "素材访问已失效"})
            file = self.server.app.media.get(path.removeprefix("/media/"))
            if not file or not file.is_file():
                return self._json(404, {"error": "素材已移动或删除"})
            return self._file(file, head, ranges=True)
        web = Path(__file__).parent / "web"
        if path == "/":
            body = (web / "index.html").read_text(encoding="utf-8").replace("__WORKBENCH_TOKEN__", self.server.token).encode("utf-8")
            self._headers(200, "text/html; charset=utf-8", len(body), {"Set-Cookie": f"manju_session={self.server.cookie}; HttpOnly; SameSite=Strict; Path=/", "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'"})
            if not head:
                self.wfile.write(body)
        elif path in ("/app.js", "/generation.js", "/sections.js", "/timeline.js", "/quality.js", "/production.js", "/casting.js", "/review.js", "/recovery.js", "/styles.css"):
            self._file(web / path[1:], head)
        else:
            self._json(404, {"error": "页面不存在"})

    def _file(self, file, head, ranges=False):
        size = file.stat().st_size
        start, end, status = 0, size-1, 200
        header = self.headers.get("Range", "")
        if ranges and header:
            try:
                unit, value = header.split("=", 1)
                first, last = value.split("-", 1)
                if unit != "bytes" or "," in value:
                    raise ValueError()
                if first:
                    start, end = int(first), min(int(last) if last else size-1, size-1)
                else:
                    start = max(0, size-int(last))
                if start < 0 or end < start or start >= size:
                    raise ValueError()
                status = 206
            except ValueError:
                self._headers(416, "text/plain", 0, {"Content-Range": f"bytes */{size}"})
                return
        extra = {"Accept-Ranges": "bytes"} if ranges else {}
        if status == 206:
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        self._headers(status, mimetypes.guess_type(str(file))[0] or "application/octet-stream", end-start+1, extra)
        if not head:
            try:
                with file.open("rb") as stream:
                    stream.seek(start)
                    remaining = end-start+1
                    while remaining > 0:
                        block = stream.read(min(65536, remaining))
                        if not block:
                            break
                        self.wfile.write(block)
                        remaining -= len(block)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def do_POST(self):
        if not self._host_ok() or not self._auth() or self.headers.get("Origin", self.server.url) != self.server.url:
            # Consume small rejected bodies before closing: Windows may otherwise
            # reset the socket and hide the explicit 403 from the client.
            try:
                size=int(self.headers.get("Content-Length","0"))
                if 0<size<=65536:
                    self.connection.settimeout(1)
                    self.rfile.read(size)
            except (ValueError,OSError):
                pass
            self.close_connection=True
            return self._json(403, {"error": "无效的本地请求"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > (175 if urlsplit(self.path).path in {"/api/import-asset","/api/upload-portrait"} else 15) * 1024**2:
                raise AgentError("请求内容过大或为空")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise AgentError("请求内容不合法")
            action = urlsplit(self.path).path.removeprefix("/api/")
            if action == "import":
                return self._json(200, {"story": self.server.app.import_file(data)})
            if action == "open":
                if not self.server.bridge:
                    raise AgentError("请在桌面窗口中使用打开文件功能")
                self.server.bridge.open(data.get("target"))
            else:
                reply=self.server.app.command(action, data)
                if reply is not None:return self._json(200,reply)
            self._json(200, {"ok": True})
        except Exception as exc:
            self._json(400, {"error": safe_error(exc)})
