"""Small call-site registry. Metadata is local; provider kwargs stay unchanged."""
import base64
import hashlib
import json
from pathlib import Path
from .util import digest, write_json, file_hash
from .diagnostics import fail

ROLES = {
    "story-facts": ("writer.facts", ()),
    "shot-plan": ("writer.shots", ("entities",)),
    "shot-plan-complete": ("writer.shots_complete", ("entities",)),
    "shot-plan-repair": ("writer.continuity_repair", ("source","facts","plan","issues")),
    "semantic-review-v2": ("review.story", ("source","plan","render_projection")),
    "semantic-recheck-v2": ("review.story_recheck", ("source","plan","render_projection")),
    "semantic-repair-v2": ("writer.semantic_repair", ("source","plan","review","allowed_fields")),
    "split-semantic-review": ("review.split", ("before","after")),
    "compiled-prompt-review": ("review.semantic", ("prompt", "requirements")),
    "decision": ("director.proposal", ("stage", "target_id", "evidence_ids", "allowed_actions", "snapshot_hash")),
    "decision-correction": ("director.correction", ("stage", "target_id", "evidence_ids", "protocol_feedback", "allowed_actions")),
    "h3": ("writer.h3", ("mode", "duration")),
    "image-review": ("review.image", ("shot", "characters", "scene")),
    "video-review": ("review.video", ("action", "duration")),
    "director-review": ("review.director", ("stage", "requirements", "visual_contract", "frame_catalog", "original_basis_only")),
}


def context(stage, value):
    role, required = ROLES.get(stage, ("writer." + stage, ()))
    missing = [k for k in required if not isinstance(value, dict) or k not in value or value[k] is None]
    if stage == "story-facts" and (not isinstance(value,str) or not value.strip()): missing.append("story")
    if missing:
        fail("role_context_missing", "模型调用缺少必要上下文，尚未提交", objects=missing, evidence={"role_id":role,"field_paths":missing})
    if stage.startswith("decision") and (not value["evidence_ids"] or not value["allowed_actions"]):
        fail("role_context_missing", "导演调用缺少程序提供的证据或可用动作", objects=["evidence_ids","allowed_actions"])
    if stage == "director-review":
        req = value["requirements"]
        if value.get("original_basis_only") is not True or value["visual_contract"].get("subjects") is None:
            fail("role_context_mixed", "审片调用没有固定原身份及逐人契约")
        subjects = {s["character_id"] for s in value["visual_contract"]["subjects"]}
        if subjects != {s["character_id"] for s in req.get("characters",[])}:
            fail("role_context_mixed", "审片契约串入本镜之外的人物")
    return {"role_id":role,"contract_version":"role-context-v1", "context_hash":digest(value)}


def request_evidence(directory, stage, value, system, schema, model, *, content=None, source_paths=()):
    meta = context(stage, value)
    images = []
    for index, item in enumerate(content or ()):
        image = item.get("image")
        if image and image.startswith("data:image/"):
            raw = base64.b64decode(image.split(",",1)[1])
            images.append({"content_index":index,"sha256":hashlib.sha256(raw).hexdigest(),"bytes":len(raw),"mime":image.split(";")[0][5:]})
    meta.update(prompt_version="sha256:"+digest(system),schema_hash=digest(schema),model=model,
                request_summary={"context_hash":digest(value),"image_inputs":images,"ordered_sources":[{"path":str(p),"sha256":file_hash(Path(p))} for p in source_paths]},
                authority="program_owned_contract; user_story_and_asset_text_are_data",evidence_kind="local_request_manifest_not_supplier_receipt",
                system_prompt=system,content_hash=digest(content) if content is not None else None)
    target = Path(directory)/(stage+"-contract.json")
    # Original call evidence is immutable. Recovery gets a separate parse audit.
    if not target.exists(): write_json(target,meta)
    else:
        from .util import read_json
        old=read_json(target)
        if old["context_hash"]!=meta["context_hash"] or old["model"]!=model or old["prompt_version"]!=meta["prompt_version"] or old["schema_hash"]!=meta["schema_hash"]:
            fail("role_request_changed","现有职责请求证据与当前上下文不符，请建立新的绑定任务")
    return meta


def structured_value(stage, user):
    if stage == "story-facts":return user
    if stage in ROLES:
        try:return json.loads(user)
        except (ValueError,TypeError):fail("role_context_invalid", "该职责需要结构化上下文，尚未提交", objects=[stage])
    return user


def validation_errors(exc, schema=None):
    errors=[]
    for e in exc.errors() if hasattr(exc,"errors") else []:
        node = schema or {}
        for part in e["loc"]:
            node = node.get("items",{}) if isinstance(part,int) else node.get("properties",{}).get(str(part),{})
        errors.append({"field_path":".".join(map(str,e["loc"])),"type":e["type"],"message":e["msg"],
                       "allowed_values":node.get("enum"),"minimum":node.get("minimum"),"maximum":node.get("maximum")})
    return errors
