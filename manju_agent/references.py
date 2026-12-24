"""Immutable, version-pinned reference library shared by projects."""
from __future__ import annotations

import re
import time
from pathlib import Path

from PIL import Image

from .media import artifact
from .util import AgentError, canonical


def import_asset(root, store, *, asset_id, name, kind, description, content, suffix, source_job=None, identity_origin=None, casting_origin=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", asset_id):
        raise AgentError("素材 ID 只能用英文字母、数字、下划线和短横线，最多64位")
    if kind not in {"character","outfit","scene","prop","composition","motion","end_frame","ambience","music"}:
        raise AgentError("不支持的素材用途")
    suffix = suffix.lower()
    image = suffix in {".png", ".jpg", ".jpeg", ".webp"}
    if not image and suffix not in {".mp4", ".wav", ".mp3"}:
        raise AgentError("参考库支持 PNG/JPG/WebP、MP4、WAV/MP3")
    if not content or len(content) > 128 * 1024**2:
        raise AgentError("素材为空或超过128MB")
    if (kind == "motion" and suffix != ".mp4") or (kind in {"ambience","music"} and suffix not in {".wav",".mp3"}) or (kind not in {"motion","ambience","music"} and not image):
        raise AgentError("素材文件格式与用途不匹配")
    # DB write transaction assigns one version; never overwrite an older file.
    with store.lock, store.db:
        version = store.db.execute("SELECT COALESCE(MAX(version),0)+1 FROM library_assets WHERE asset_id=?", (asset_id,)).fetchone()[0]
        path = root / "library" / asset_id / f"v{version}" / ("source" + suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(content)
        try:
            if image:
                with Image.open(path) as im:
                    im.verify()
            else:
                from .media import Media
                from .models import Settings
                media = Media(Settings.load(root).media)
                if kind == "motion":
                    media.probe_video(path)
                else:
                    media.run(["-v","error","-i",str(path),"-map","0:a:0","-f","null","-"])
        except Exception as exc:
            path.unlink(missing_ok=True)
            raise AgentError("素材无法完整解码，请换一个有效文件") from exc
        metadata = {"asset_id":asset_id,"version":version,"name":str(name)[:100],"kind":kind,"description":str(description)[:3000],"media_type":"image" if image else "video" if suffix==".mp4" else "audio","created":time.time(),**artifact(path)}
        if source_job:
            metadata["source_job"] = source_job
            if casting_origin:
                metadata["casting_origin"]=casting_origin
        if identity_origin:
            metadata["identity_origin"] = identity_origin
        store.db.execute("INSERT INTO library_assets VALUES(?,?,?)", (asset_id,version,canonical(metadata)))
    return metadata


def resolve(root, store, refs, *, media_type=None):
    result = []
    for ref in refs:
        item = store.library_asset(ref.asset_id, ref.version)
        path = Path(item["path"]).resolve()
        if not path.is_relative_to((root / "library").resolve()) or not path.is_file() or store.asset_hash(path) != item["sha256"]:
            raise AgentError(f"参考 {ref.asset_id} v{ref.version} 缺失或被修改，请导入新版本后重新绑定", code="reference_changed", category="input_constraint", objects=[ref.asset_id])
        if media_type and item["media_type"] != media_type:
            raise AgentError(f"参考 {ref.asset_id} 必须是{media_type}素材")
        if ref.purpose!=item["kind"] and not (item["media_type"]=="image" and ref.purpose in {"composition","end_frame"}):
            raise AgentError(f"参考 {ref.asset_id} 的用途与素材类型不一致，请重新绑定")
        result.append({**item, "purpose":ref.purpose,"target_id":ref.target_id})
    return result


def fingerprint(items):
    return [{k:i[k] for k in ("asset_id","version","sha256","purpose","target_id","description","media_type")} for i in items]


def review_references(root, store, plan, shot):
    refs = store.references(plan.project_id)
    for item in resolve(root,store,shot.image_references + shot.video_references):
        if item["purpose"] == "character" and item["target_id"] and item["media_type"] == "image":
            refs[item["target_id"]] = item
    if plan.character_lock_enabled:
        from .character_lock import cast_item, same_lock
        for cast in shot.characters:
            c = next(c for c in plan.characters if c.character_id == cast.character_id)
            identity = next(i for i in plan.visual_identities if i.visual_identity_id == c.visual_identity_id)
            if identity.reference_lock:
                refs[c.character_id] = cast_item(root,store,plan,c,identity.reference_lock)
            else:
                refs.pop(c.character_id, None)
            if cast.outfit_id:
                outfit = next(o for o in c.outfits if o.outfit_id == cast.outfit_id)
                key = f"outfit:{c.character_id}/{cast.outfit_id}"
                if same_lock(identity.reference_lock, outfit.reference_lock):
                    refs[key] = refs[c.character_id]
                elif outfit.reference_lock:
                    refs[key] = cast_item(root,store,plan,c,outfit.reference_lock,outfit)
                else:
                    refs.pop(key, None)
    return refs
