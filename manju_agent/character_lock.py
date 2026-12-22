"""Explicit casting, immutable looks, and deterministic per-shot reference slots."""
from __future__ import annotations

import re
import time

from .models import AssetRef, ReferenceLock, VisualIdentity, Plan
from .outfit_portrait import approved_portrait, matches_lock
from .references import resolve, fingerprint
from .util import AgentError, digest

BINDING_VERSION = "casting-v2"


def enable(plan):
    plan = plan.model_copy(deep=True)
    if plan.character_lock_enabled:
        return plan
    plan.character_lock_enabled = True
    # Explicit story evidence can propose a common symbolic identity; the
    # relationship and actual face still need human confirmation before binding.
    from .story import identity_proposals
    proposed = {cid: group["visual_identity_id"] for group in identity_proposals(plan.story_facts) for cid in group["entity_ids"]} if plan.story_facts else {}
    for c in plan.characters:
        identity_id = c.visual_identity_id or proposed.get(c.character_id) or c.character_id
        if not any(i.visual_identity_id == identity_id for i in plan.visual_identities):
            plan.visual_identities.append(VisualIdentity(visual_identity_id=identity_id, name=c.name))
        c.visual_identity_id = identity_id
    return Plan.model_validate(plan.model_dump())


def make_lock(root, store, ref, purpose):
    ref = AssetRef.model_validate(ref)
    if ref.purpose != purpose:
        raise AgentError(f"定妆参考用途必须为 {purpose}")
    item = resolve(root, store, [ref], media_type="image")[0]
    return ReferenceLock(reference=ref, sha256=item["sha256"], confirmed_at=time.time())


def same_lock(current, candidate):
    """A repeated confirmation preserves the original timestamp and caches."""
    return bool(current and candidate and current.sha256 == candidate.sha256
                and (current.reference.asset_id, current.reference.version, current.reference.purpose)
                == (candidate.reference.asset_id, candidate.reference.version, candidate.reference.purpose))


def single_outfit(plan, character):
    if len(character.outfits) == 1 and sum(
            c.visual_identity_id == character.visual_identity_id for c in plan.characters) == 1:
        return character.outfits[0]
    return None


def release_failed_cast(store, plan):
    """Drop failed automatic selections from the working plan only."""
    if plan.production_strategy == "manual":
        return

    def failed(lock):
        if not lock or lock.actor != "agent":
            return False
        token = lock.evidence.get("assessment")
        review = store.assessment(token) if token else None
        return not review or review["status"] != "accepted_agent"

    for identity in plan.visual_identities:
        members = [c for c in plan.characters if c.visual_identity_id == identity.visual_identity_id]
        single = single_outfit(plan, members[0]) if members else None
        face = identity.reference_lock
        # Legacy head-only auditions never checked the rejected costume.
        if failed(face) or (face and face.actor == "agent" and single and
                            (not single.reference_lock or failed(single.reference_lock))):
            identity.reference_lock = None
        for c in members:
            for outfit in c.outfits:
                lock = outfit.reference_lock
                if failed(lock) or (not identity.reference_lock and lock and lock.actor == "agent"):
                    outfit.reference_lock = None


def look_request(root, store, plan, character, data):
    """A confirmed person is always the source for look/outfit variations."""
    prompt = str(data.get("prompt", "")).strip()
    if not prompt or len(prompt) > 6000:
        raise AgentError("请填写不超过6000字的定妆提示词")
    kind = data.get("kind", "character")
    if kind not in {"character", "outfit"}:
        raise AgentError("定妆候选只支持身份或服装")
    refs = [AssetRef.model_validate(data["reference"])] if data.get("reference") else []
    identity = next((i for i in plan.visual_identities if i.visual_identity_id == character.visual_identity_id), None)
    origin = {}
    if plan.character_lock_enabled and identity and identity.reference_lock:
        locked_item(root, store, identity.reference_lock, "character")
        pinned = identity.reference_lock.reference.model_copy(update={"target_id": character.character_id})
        if refs and any((r.asset_id, r.version, r.purpose) != (pinned.asset_id, pinned.version, pinned.purpose) for r in refs):
            raise AgentError("人物变化必须引用当前已确认的身份版本；请先在角色页明确更换身份，不能用另一张脸生成同人物变化")
        refs = [pinned]
        origin = {"visual_identity_id": identity.visual_identity_id,
                  "asset_id": pinned.asset_id, "version": pinned.version,
                  "sha256": identity.reference_lock.sha256, "policy": "locked-look-v1"}
        prompt = ("Use Picture 1 as the identity source. Keep the SAME person, facial features, face shape, eyes, nose, mouth and hair length. "
                  "The reference face takes precedence over text that would change identity. Change only the requested clothing, wetness, pose or lighting. "
                  "Do not create another person. Requested look: " + prompt)
    elif plan.character_lock_enabled and kind == "outfit":
        raise AgentError("请先确认人物身份，再基于这张脸生成服装或湿透状态，不能独立文生图另造人物")
    outfit_id = data.get("outfit_id", "")
    if kind == "outfit":
        if not outfit_id and len(character.outfits) == 1:
            outfit_id = character.outfits[0].outfit_id
        outfit = next((o for o in character.outfits if o.outfit_id == outfit_id), None)
        if not outfit:
            raise AgentError("请选择要生成的服装/状态 ID")
        prompt += f"\nRequested outfit: {outfit.description}\nOutfit state: {outfit.state}"
        origin["outfit_id"] = outfit_id
        origin["outfit_description"] = outfit.description
        origin["outfit_state"] = outfit.state
    resolve(root, store, refs, media_type="image")
    return refs, prompt, origin


def locked_item(root, store, lock, purpose):
    if not lock or lock.reference.purpose != purpose:
        raise AgentError("尚未确认定妆参考的具体版本")
    item = resolve(root, store, [lock.reference], media_type="image")[0]
    if item["sha256"] != lock.sha256:
        raise AgentError("已锁定的定妆哈希不匹配，请重新确认版本")
    return item


def shot_context(plan, shot):
    if not plan.character_lock_enabled:
        return None
    ids = {r.character_id for r in shot.characters}
    chars = []
    for c in plan.characters:
        if c.character_id in ids:
            value = c.model_dump(exclude={"voice_id"})
            used = {r.outfit_id for r in shot.characters if r.character_id == c.character_id}
            value["outfits"] = [o.model_dump() for o in c.outfits if o.outfit_id in used]
            chars.append(value)
    visual_ids = {c["visual_identity_id"] for c in chars}
    return {"binding_version": BINDING_VERSION, "characters": chars,
            "identities": [i.model_dump() for i in plan.visual_identities if i.visual_identity_id in visual_ids],
            "shot_characters": [c.model_dump() for c in shot.characters],
            "scene": next(s.model_dump() for s in plan.scenes if s.scene_id == shot.scene_id),
            "props": [p.model_dump() for p in plan.props if p.prop_id in shot.prop_ids],
            "style": plan.style, "action": shot.action, "framing": shot.framing, "camera": shot.camera}


class GenerationReferences:
    """One short-lived selection for capacity checks and physical generator slots."""
    def __init__(self, root, store, plan):
        self.root, self.store, self.plan = root, store, plan
        self.characters = {c.character_id: c for c in plan.characters}
        self.identities = {i.visual_identity_id: i for i in plan.visual_identities}
        self.portraits = {}

    def portrait(self, character, outfit):
        key = character.character_id, outfit.outfit_id
        if key not in self.portraits:
            identity = self.identities.get(character.visual_identity_id)
            face = identity.reference_lock if identity else None
            if same_lock(face, outfit.reference_lock):
                return True
            if not outfit.reference_lock and self.plan.production_strategy == "autonomous":
                return False
            item = locked_item(self.root, self.store, outfit.reference_lock, "outfit")
            origin = item.get("identity_origin")
            if isinstance(origin, dict) and origin.get("sha256") and face and not matches_lock(origin, face):
                raise AgentError("服装候选来自另一身份版本，需基于当前固定身份重新制作或明确重新指定服装",
                                 code="outfit_identity_origin_stale", category="input_constraint")
            self.portraits[key] = approved_portrait(self.store, self.plan, character, outfit, face, item)
        return self.portraits[key]

    def for_shot(self, shot):
        refs = []
        for cast in shot.characters:
            c = self.characters[cast.character_id]
            identity = self.identities.get(c.visual_identity_id)
            outfit = next((o for o in c.outfits if o.outfit_id == cast.outfit_id), None)
            if (c.outfits or cast.outfit_id) and not outfit:
                raise AgentError(f"{c.name} 尚未选择本镜头服装 ID")
            if identity and not identity.reference_lock and self.plan.production_strategy == "autonomous":
                if outfit and outfit.reference_lock and outfit.reference_lock.actor == "user":
                    refs.append(outfit.reference_lock.reference.model_copy(update={"target_id": outfit.outfit_id}))
                continue
            locked_item(self.root, self.store, identity.reference_lock if identity else None, "character")
            combined = outfit and self.portrait(c, outfit)
            if combined and outfit.reference_lock.reference.purpose == "outfit":
                refs.append(outfit.reference_lock.reference.model_copy(update={"target_id": outfit.outfit_id}))
            else:
                refs.append(identity.reference_lock.reference.model_copy(update={"target_id": c.character_id}))
            for lock in identity.supplemental:
                locked_item(self.root, self.store, lock, "character")
                refs.append(lock.reference.model_copy(update={"target_id": c.character_id}))
            if outfit and not combined and outfit.reference_lock:
                refs.append(outfit.reference_lock.reference.model_copy(update={"target_id":outfit.outfit_id}))
        refs.extend(r for r in shot.image_references if r.purpose not in {"character", "outfit"})
        unique = {}
        for ref in refs:
            unique.setdefault((ref.asset_id, ref.version, ref.purpose), ref)
        return list(unique.values())


def bind(root, store, plan, *, strict=True):
    """Return a copy. Preserve manual scene/prop inputs, reject every overflow."""
    plan = plan.model_copy(deep=True)
    if not plan.character_lock_enabled:
        return plan, []
    release_failed_cast(store, plan)
    selector = GenerationReferences(root, store, plan)
    chars, identities = selector.characters, selector.identities
    errors = []
    users = {}
    for c in plan.characters:
        users.setdefault(c.visual_identity_id, []).append(c)
    for group in users.values():
        if len(group) > 1 and not all(c.shared_identity_confirmed for c in group):
            errors.append("共享视觉身份需要明确确认：" + "、".join(c.name for c in group))
    blocked_identities, blocked_outfits, blocked_shots = set(), set(), set()
    # One identity decision per person/shared face, rather than one per shot.
    for identity_id, group in users.items():
        identity = identities.get(identity_id)
        try:
            if identity and not identity.reference_lock and plan.production_strategy == "autonomous":
                continue
            locked_item(root, store, identity.reference_lock if identity else None, "character")
            for lock in identity.supplemental:
                locked_item(root, store, lock, "character")
        except AgentError as exc:
            blocked_identities.add(identity_id)
            errors.append(f"{'、'.join(c.name for c in group)} 身份：{exc}；在角色页确认一次，所有出场镜头自动引用")
    used_outfits, missing_outfits = {}, {}
    for shot in plan.shots:
        for cast in shot.characters:
            c = chars[cast.character_id]
            if c.outfits and not cast.outfit_id:
                missing_outfits.setdefault(c.character_id, []).append(shot.shot_id)
                blocked_shots.add(shot.shot_id)
            elif cast.outfit_id:
                used_outfits.setdefault((c.character_id, cast.outfit_id), []).append(shot.shot_id)
    for cid, shot_ids in missing_outfits.items():
        errors.append(f"{chars[cid].name} 尚未选择服装 ID：镜头 {'、'.join(shot_ids)}；请选择已有服装状态，无需重新定妆")
    for (cid, outfit_id), shot_ids in used_outfits.items():
        c = chars[cid]
        try:
            outfit = next(o for o in c.outfits if o.outfit_id == outfit_id)
            selector.portrait(c, outfit)
        except (AgentError, StopIteration) as exc:
            blocked_outfits.add((cid, outfit_id))
            errors.append(f"{c.name} 服装 {outfit_id}：{str(exc) or '服装 ID 不存在'}；在角色页确认一次，自动用于 {len(shot_ids)} 个镜头")
    for shot in plan.shots:
        if not shot.characters:
            shot.image_references = [r for r in shot.image_references if r.purpose not in {"character", "outfit"}]
            if shot.image_route == "reference" and not shot.image_references:
                shot.image_route = "text"
            if shot.video_mode == "ref2va":
                shot.video_references = [r for r in shot.video_references if r.purpose not in {"character", "outfit"}]
            continue
        if shot.shot_id in blocked_shots or any(
                chars[c.character_id].visual_identity_id in blocked_identities
                or (c.character_id, c.outfit_id) in blocked_outfits for c in shot.characters):
            continue
        try:
            refs = selector.for_shot(shot)
            if len(refs) > 3:
                occupied = "、".join(f"{r.purpose}:{r.target_id} ({r.asset_id} v{r.version})" for r in refs)
                raise AgentError(f"需要 {len(refs)} 张参考，Qwen 关键帧最多 3 张；未丢弃任何参考。{occupied}。请拆分镜头、移除可选多视图/构图参考或使用经验证的更大容量路线")
            if len({r.asset_id for r in refs}) != len(refs):
                raise AgentError("同镜头不能绑定同一素材的多个版本或冲突用途，请明确版本")
            resolve(root, store, refs, media_type="image")
            shot.image_route, shot.image_references = ("reference" if refs else "text"), refs
            if shot.video_mode == "ref2va":
                video_refs = refs + [r for r in shot.video_references if r.purpose not in {"character", "outfit"}]
                unique_video = {}
                for ref in video_refs:
                    unique_video.setdefault((ref.asset_id, ref.version, ref.purpose), ref)
                video_refs = list(unique_video.values())
                if len(video_refs) > 8 or len({r.asset_id for r in video_refs}) != len(video_refs):
                    raise AgentError("Ref2VA 自动绑定超过8份或有冲突版本，未丢弃参考")
                shot.video_references = video_refs
        except (AgentError, StopIteration) as exc:
            errors.append(f"镜头 {shot.shot_id}：{exc}")
    errors = list(dict.fromkeys(errors))
    if strict and errors:
        raise AgentError("角色定妆待确认 / 自动绑定受阻：" + "；".join(errors), code="casting_blocked", category="input_constraint", objects=[plan.project_id], actions=["confirm_casting", "edit_references"], evidence={"issues":errors})
    return Plan.model_validate(plan.model_dump()), errors


def input_map(plan, shot, items):
    """Slots here have the same order as ComfyClient.references and Qwen image1..3."""
    result = []
    for index, item in enumerate(items, 1):
        targets = [item["target_id"]] if item.get("target_id") else []
        identity_targets = []
        if plan.character_lock_enabled:
            for cast in shot.characters:
                c = next(c for c in plan.characters if c.character_id == cast.character_id)
                identity = next(i for i in plan.visual_identities if i.visual_identity_id == c.visual_identity_id)
                locks = [identity.reference_lock, *identity.supplemental] if item["purpose"] == "character" else []
                if item["purpose"] == "character" and cast.outfit_id and matches_lock(item, identity.reference_lock):
                    outfit = next(o for o in c.outfits if o.outfit_id == cast.outfit_id)
                    if same_lock(identity.reference_lock, outfit.reference_lock):
                        identity_targets.append(c.character_id)
                        targets.append(f"{c.character_id}/{cast.outfit_id}")
                if item["purpose"] == "outfit" and cast.outfit_id:
                    outfit = next(o for o in c.outfits if o.outfit_id == cast.outfit_id)
                    locks = [outfit.reference_lock]
                    # Binding has already checked the review. Label only the actual
                    # slot used in place of this character's primary portrait.
                    if (matches_lock(item, outfit.reference_lock) and outfit.reference_lock.evidence.get("assessment")
                            and matches_lock(item.get("identity_origin"), identity.reference_lock)
                            and not any(r["purpose"] == "character" and matches_lock(r, identity.reference_lock) for r in items)):
                        identity_targets.append(c.character_id)
                if any(lock and (lock.reference.asset_id, lock.reference.version) == (item["asset_id"], item["version"]) for lock in locks):
                    targets.append(c.character_id if item["purpose"] == "character" else f"{c.character_id}/{cast.outfit_id}")
        result.append({"number": index, "input": f"image{index}", "label": f"Picture {index}",
                       **fingerprint([item])[0], "targets": list(dict.fromkeys(targets))})
        if identity_targets:
            result[-1]["identity_targets"] = list(dict.fromkeys(identity_targets))
    return result


def scene_description(plan, shot):
    scene = next(s.description for s in plan.scenes if s.scene_id == shot.scene_id)
    if len(shot.characters) != 1:
        return scene
    # Keep location and light without importing other actors or group blocking.
    parts = []
    for clause in re.split(r"[，,。；;]", scene):
        if any(c.name and c.name in clause for c in plan.characters):
            continue
        place = re.split(r"两人|二人|双人|两个人|面对面|相对而坐", clause, maxsplit=1)[0]
        place = re.sub(r"(?:位于|摆在|放在)$", "", place.strip())
        if place:
            parts.append(place)
    return "，".join(parts)


def opening_pose(text):
    """Keep the opening beat of a sequence and independent setting sentences."""
    return re.sub(r"(?<=[^，,。；;\n])[，,；;。]\s*(?:随后|接着|然后|继而|紧接着|最终)[^。！？\n]*", "", text)


def reference_prompt(plan, shot, prompt, items):
    opening = shot.workflow_kind != "text_to_image" and prompt.startswith(shot.positive_prompt)
    if opening:
        prompt = opening_pose(shot.positive_prompt) + prompt[len(shot.positive_prompt):]
    if not items and not (plan.character_lock_enabled and shot.characters):
        return prompt
    import json
    for number in re.findall(r"(?:Picture\s*|image)(\d+)", prompt, flags=re.IGNORECASE):
        if not 1 <= int(number) <= len(items):
            raise AgentError(f"提示词引用 Picture {number}，但实际只输入 {len(items)} 张参考")
    mapping = [{k: r[k] for k in ("label", "input", "purpose", "targets", "description", "identity_targets") if k in r}
               for r in input_map(plan, shot, items)]
    for ref in mapping:
        for cid in ref.get("identity_targets", ()):
            name = next(c.name for c in plan.characters if c.character_id == cid)
            prompt += (f"\n{ref['label']} is the approved portrait of {name} ({cid}). "
                       "Use this same picture for both the face and the exact outfit/state of this person. "
                       "Keep each person's features and clothing separate.")
    requirements = None
    if plan.character_lock_enabled:
        requirements = {"cast": [], "style":plan.style, "framing":shot.framing}
        if shot.characters:
            requirements["scene"] = scene_description(plan, shot)
        if len(shot.characters)>1:
            requirements["props"] = [p.description for p in plan.props if p.prop_id in shot.prop_ids]
        elif len(shot.characters)==1:
            prompt+=" Only the listed person is in frame. Off-screen people must stay outside the frame."
        else:
            requirements["props"]=list(shot.prop_ids)
        for cast in shot.characters:
            c = next(c for c in plan.characters if c.character_id == cast.character_id)
            outfit = next((o for o in c.outfits if o.outfit_id == cast.outfit_id), None)
            requirements["cast"].append({"character_id": c.character_id, "name": c.name, "visual_identity_id": c.visual_identity_id,
                                         "appearance": c.appearance, "pose": opening_pose(cast.pose) if opening else cast.pose,
                                         "outfit": {"outfit_id": outfit.outfit_id, "description": outfit.description, "state": outfit.state} if outfit else None})
            if not any(i.reference_lock and i.visual_identity_id == c.visual_identity_id for i in plan.visual_identities):
                prompt += f" Draw {c.name} ({c.character_id}) from the written description. Never copy another person's face."
    if not items:
        return prompt + "\nCast and clothing requirements:\n" + json.dumps(requirements, ensure_ascii=False)
    # Keep operational hashes, confirmation timestamps and voice settings in the
    # cache/audit records; only visual instructions belong in the model prompt.
    return prompt + "\nReference input order and roles (Picture N is Qwen imageN):\n" + json.dumps(mapping, ensure_ascii=False) + "\nPreserve each assigned character's identity when visible. Do not turn a foreground shoulder or back toward the camera. Apply only the assigned outfit/state, scene and prop references. Keep shared visual identities the same face even when clothing or wetness differs. Do not copy the portrait background into the scene.\nCast and clothing requirements:\n" + json.dumps(requirements, ensure_ascii=False)


def image_payload(settings, plan, shot, workflow, refs, simulated=False):
    payload = {"prompt": shot.positive_prompt, "seed": shot.seed, "generation": shot.generation,
               "aspect_ratio": plan.aspect_ratio, "megapixels": settings.comfyui.megapixels,
               "workflow_hash": workflow.hash if workflow else "offline-v1",
               "service": settings.comfyui.base_url, "simulated": simulated}
    if not refs and plan.character_lock_enabled and shot.characters:
        payload["compiled_prompt"] = reference_prompt(plan, shot, shot.positive_prompt, refs)
    if refs:
        payload["compiled_prompt"] = reference_prompt(plan,shot,shot.positive_prompt,refs)
        payload["references"] = fingerprint(refs)
        payload["reference_prompt_version"] = BINDING_VERSION
        payload["reference_input_map"] = input_map(plan, shot, refs)
    if plan.character_lock_enabled:
        payload["locked_cast"] = shot_context(plan, shot)
    from .story import shot_facts
    if plan.story_facts:
        payload["story_requirements"] = shot_facts(plan, shot)
    if shot.text_requirements:payload["text_requirements"]=shot.text_requirements
    return payload


def endpoint_shot(plan, shot, *, end=False):
    if not end or not shot.continuity:
        return shot
    result=shot.model_copy(deep=True)
    result.scene_id=shot.continuity.end.scene_id
    if shot.continuity.end.visible_characters is not None:
        from .models import ShotCharacter
        existing={c.character_id:c for c in result.characters}
        result.characters=[existing.get(cid,ShotCharacter(character_id=cid)) for cid in shot.continuity.end.visible_characters]
    for cast in result.characters:
        if cast.character_id in shot.continuity.end.outfits:
            cast.outfit_id=shot.continuity.end.outfits[cast.character_id]
    return result


def endpoint_references(root,store,plan,shot):
    end=endpoint_shot(plan,shot,end=True)
    if not plan.character_lock_enabled:
        return end,resolve(root,store,end.image_references,media_type="image")
    copy=plan.model_copy(deep=True);copy.shots=[end]
    copy.dialogue=[l for l in copy.dialogue if l.line_id in end.dialogue_ids]
    bound,_=bind(root,store,copy)
    return bound.shots[0],resolve(root,store,bound.shots[0].image_references,media_type="image")
