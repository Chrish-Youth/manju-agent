"""Separate review evidence from dispatch limits. Never grants spending authority."""
import json

from . import routes
from .media import artifact
from .models import Settings
from .util import AgentError, digest
from .workflows import Workflow


VERSION = "review-settings-v1"
# Default to material. Only explicitly named controls may change under a review.
SCHEDULING = {
    "limits": ("max_jobs", "max_retries"),
    "autonomy": ("max_model_calls", "max_gpu_tasks", "shot_concurrency"),
    "aliyun": ("timeout_seconds", "api_concurrency", "max_tts_characters_per_run"),
    "comfyui": ("job_timeout_seconds", "poll_seconds"),
}
DELIVERY = {
    "quality": ("asr_model", "asr_max_calls", "black_min_seconds"),
    "media": ("native_audio_gain", "ambience_gain", "music_gain"),
}


def _extract(values, fields):
    return {section: {k: values[section].pop(k) for k in keys} for section, keys in fields.items()}


def scopes(settings):
    from .director import production_values
    values = production_values(settings)
    full = digest(values)
    # Active manifests and their API graphs are included separately, by route.
    for name in tuple(values["comfyui"]):
        if name.endswith("_workflow"):
            del values["comfyui"][name]
    del values["upscale"]["workflow"]
    scheduling = _extract(values, SCHEDULING)
    delivery = _extract(values, DELIVERY)
    delivery["speech_alignment_policy"] = values.pop("speech_alignment_policy", None)
    return {"version": VERSION, "material": digest(values), "scheduling": digest(scheduling),
            "delivery": digest(delivery), "full": full}


class ReviewInputs:
    """Common inputs for one synchronous check. No job, approval or budget decisions are cached."""
    def __init__(self, root, settings, *, workflow=Workflow):
        self.root, self.settings = root, settings
        self.scopes = scopes(settings)
        self._routes = {}
        self._workflow = workflow

    def fingerprint(self, stage):
        return digest([VERSION, self.scopes["material"], self.scopes["delivery"] if stage=="export" else None])

    def manifest(self, plan, report):
        if report.get("generation_spec", {}).get("production_mode") == "cloud":
            from .generation import CloudOptions, project_generation
            spec = project_generation(self.root, plan.project_id)
            if spec.model_dump() != report["generation_spec"]:
                raise AgentError("项目制作规格已改变，请核对原项目。")
            return spec.route(CloudOptions.load(self.root)), []
        active = frozenset(routes.required(plan,self.settings,static_only=report.get("motion_mode")=="static_comic_camera"))
        if active not in self._routes:
            self._routes[active] = workflows(self.root,self.settings,active,self._workflow)
        return self._routes[active]


def workflows(root, settings, active, load):
    configured = routes.paths(settings)
    files = {}
    hashes = {}
    for route in sorted(active):
        path, capability = configured[route]
        manifest = settings.local_path(root, path)
        workflow = load(manifest)
        if capability:
            workflow.require(capability)
        hashes[route] = workflow.hash
        for path in (manifest, manifest.parent / workflow.manifest["api_workflow"]):
            if path not in files:
                files[path] = artifact(path)
    return hashes, list(files.values())


def capture(root, settings, plan, report):
    inputs = ReviewInputs(root,settings)
    saved = inputs.scopes
    try:
        hashes, files = inputs.manifest(plan,report)
        saved["workflows"] = digest([hashes, files])
    except (AgentError, OSError, ValueError, TypeError, KeyError):
        # The route preflight owns the diagnostic. An incomplete snapshot
        # may still be shown, but cannot authorize a future review.
        saved["workflows"] = None
    return saved


def historical_hashes(settings, store, project):
    """An older record must match an entire historical digest, including its limits."""
    from .director import settings_fingerprint, legacy_settings_fingerprints
    defaults = Settings().model_dump()
    with store.lock:
        row = (store.db.execute("SELECT policy FROM director_budgets WHERE project=?", (project,)).fetchone()
               if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='director_budgets'").fetchone() else None)
    if row:
        defaults["autonomy"].update(json.loads(row[0]))
    for variant in (settings.model_dump(), defaults):
        original = settings.model_dump()
        for section, names in SCHEDULING.items():
            for name in names:
                original[section][name] = variant[section][name]
        candidate = Settings.model_validate(original)
        yield settings_fingerprint(candidate)
        yield from legacy_settings_fingerprints(candidate, store, project)


def basis(report):
    # A later run can stop on preflight before it reaches any old problem.
    # Never rebind the previous queue just by refreshing the run settings.
    saved = report.get("settings_scopes") or {}
    return digest([VERSION, report.get("snapshot_hash"), report.get("motion_mode"),
                   saved.get("material"), saved.get("workflows")])


def _legacy_routes_match(store, plan, report, known):
    from .reconciliation import GPU
    shot_ids={s.shot_id for s in plan.shots}
    jobs={result["job_id"] for sid,stages in report.get("stage_results",{}).items() if sid in shot_ids
          for result in stages.values() if isinstance(result,dict) and result.get("job_id")}
    for problem in report.get("remaining_problems",[]):
        check=problem.get("evidence",{}).get("assessment")
        if isinstance(check,str):
            check=store.assessment(check)
        if check:
            jobs.add(check["binding"]["job_id"])
    seen=set()
    while jobs:
        jid=jobs.pop()
        if jid in seen:
            continue
        seen.add(jid)
        job=store.get(jid)
        payload=job["payload"]
        if job["project_id"]!=plan.project_id or digest(payload)!=job["input_hash"]:
            return False
        if job["kind"] in GPU:
            graph=payload.get("workflow_hash")
            if job["kind"] in {"video","video_candidate"}:
                route=payload["mode"]+("_fine" if payload.get("profile")=="fine" else "")
            elif job["kind"]=="upscale":
                route="upscale"
            else:
                route="reference" if payload.get("references") or payload.get("refs") else "text"
            if not graph or graph!=known.get(route):
                return False
        with store.lock:
            jobs.update(row[0] for row in store.db.execute("SELECT dependency FROM dependencies WHERE job_id=?",(jid,)))
    return bool(seen)


def review_block(root, store, settings, plan, report, *, inputs=None):
    """Also called on the frozen plan after replaying confirmed rejections."""
    if not report or report.get("snapshot_hash") != digest(plan.model_dump()):
        return "分镜、人物、参考版本或时间线已改变，需按当前版本重新检查。"
    try:
        settings.validate_plan(plan, check_dimensions=True)
        if "review_basis" in report and report["review_basis"] != basis(report):
            return "原争议与本次分镜、工作流或检查要求不符，需重新检查。"
        inputs = inputs or ReviewInputs(root,settings)
        original = report.get("settings_hash")
        saved = report.get("settings_scopes")
        if saved and saved.get("full") == original:
            if saved.get("version") != VERSION or saved.get("material") != inputs.scopes["material"]:
                return "画面参数、视觉模型或审核要求已改变，需重新检查。"
            if not saved.get("workflows") or saved["workflows"] != digest(inputs.manifest(plan,report)):
                return "本集所需工作流已改变或无法校验，请核对后重新检查。"
        else:
            if not original or original not in historical_hashes(settings, store, plan.project_id):
                return "无法核实旧版配置、视觉模型与原检查是否一致，请恢复原配置或重新检查。"
            known, _ = inputs.manifest(plan,report)
            # Older reports did not save a route manifest. Compare the graphs
            # actually used by the registered jobs, never synthesize old proof.
            if not _legacy_routes_match(store,plan,report,known):
                return "原任务的工作流或输入依据与当前版本不符，请重新检查。"
    except (AgentError, KeyError, TypeError, OSError, ValueError, AttributeError):
        return "无法核实原审核依据、工作流或当前分镜限制，请核对后重新检查。"
    return ""
