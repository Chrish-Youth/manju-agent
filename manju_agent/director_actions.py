"""Scope a model proposal to the actions and parameters actually registered."""
import re

from .diagnostics import fail
from .planning import provider_schema

CAUSES={"restore_subject":{"missing_subject","extra_subject"},"restore_identity":{"identity_mismatch","motion_drift"},
        "restore_state":{"wrong_state"},"restore_scene_prop":{"wrong_scene_prop"},
        "align_facts":{"prompt_conflict"},"reduce_motion":{"motion_drift"},"retry_upscale":{"distortion"},
        "restore_geometry":{"distortion"},"match_reference":{"identity_mismatch","wrong_state"}}
IMAGE_RECIPES = ["restore_subject", "restore_identity", "restore_state", "restore_scene_prop",
                 "align_facts", "restore_geometry", "match_reference"]
VIDEO_RECIPES = ["reduce_motion", "restore_identity", "restore_scene_prop", "restore_subject",
                 "restore_state", "restore_geometry"]
RECOVERABLE={"director_proposal_invalid","director_illegal_parameters",
             "director_invalid_adoption","director_illegal_recipe","director_replacement_missing",
             "director_recipe_without_cause","director_repeated_failed_recipe","director_candidate_mismatch"}


def recipes(observation,allowed,registry):
    causes={i["code"] for i in observation.get("verdict",{}).get("issues",[])}
    failed=set(observation.get("failed_recipes",[]))
    if not observation.get("reference_focus"):
        failed.add("match_reference")
    return {action:[recipe for recipe in registry[action] if recipe not in failed and
                    (not action.startswith("repair_") or bool(causes & CAUSES.get(recipe,set())))] for action in allowed}


def schema(model,observation):
    value=provider_schema(model);props=value["properties"]
    allowed=observation["allowed_actions"]
    props["action"]["enum"]=list(allowed)
    props["recipe"]["enum"]=sorted({r for values in observation["allowed_recipes"].values() for r in values})
    if "split_shot" not in allowed:props["segments"]["maxItems"]=0
    if "align_facts" not in props["recipe"]["enum"]:props["replacement_prompt"]={"type":"null"}
    candidate=observation.get("candidate_id")
    props["candidate_id"]={"type":"null"} if candidate is None else {"type":"string","const":candidate}
    props["target_id"]={"type":"string","const":observation["target_id"]}
    props["evidence_ids"]["items"]={"type":"string","enum":observation["evidence_ids"]}
    return value


def _cast_details(plan, shot, recipe, issues):
    """Use the frozen cast for names and state, never a generated substitute."""
    targets = {i["character_id"] for i in issues if i.get("character_id") and i["code"] in CAUSES[recipe]}
    characters = {c.character_id: c for c in plan.characters}
    details = []
    for binding in shot.characters:
        if targets and binding.character_id not in targets:
            continue
        character = characters[binding.character_id]
        outfit = next((o for o in character.outfits if o.outfit_id == binding.outfit_id), None)
        attributes = [character.name]
        if recipe == "restore_identity":
            attributes.append(character.appearance)
        if recipe == "restore_state" and outfit:
            attributes.extend([outfit.description, outfit.state])
        if recipe == "restore_subject":
            attributes.append(binding.pose)
        details.append(", ".join(value for value in attributes if value))
    return "; ".join(details)


def reference_focus(plan, shot, inputs, verdict, tried):
    """A second, feature-specific correction needs both a finding and a real locked input."""
    result=[]
    cast={item.character_id:item for item in shot.characters}
    for subject in verdict.get("subjects",[]):
        cid=subject["character_id"]
        if cid not in cast:
            continue
        character=next(c for c in plan.characters if c.character_id==cid)
        codes={i["code"] for i in verdict["issues"] if i.get("character_id") in {None,cid}}
        guides=[]
        if "restore_identity" in tried and "identity_mismatch" in codes and subject["identity"]=="mismatch":
            face=next((i for i in plan.visual_identities if i.visual_identity_id==character.visual_identity_id),None)
            if face:
                guides.append(("character",cid,face.reference_lock,"eyes, nose, jaw and hairline"))
        if "restore_state" in tried and "wrong_state" in codes and subject["state"]=="mismatch":
            outfit=next((o for o in character.outfits if o.outfit_id==cast[cid].outfit_id),None)
            if outfit:
                guides.append(("outfit",cid+"/"+outfit.outfit_id,outfit.reference_lock,
                               " ".join((outfit.description,outfit.state)).strip()))
        for kind,target,lock,detail in guides:
            if not lock:
                continue
            for ref in inputs:
                actual = lock
                if kind=="character" and ref["purpose"]=="outfit" and cid in ref.get("identity_targets",[]):
                    oid=cast[cid].outfit_id
                    outfit=next((o for o in character.outfits if o.outfit_id==oid),None)
                    if not outfit or not outfit.reference_lock or f"{cid}/{oid}" not in ref["targets"]:
                        continue
                    actual=outfit.reference_lock
                elif kind=="outfit" and ref["purpose"]=="character" and cid in ref.get("identity_targets",[]):
                    if target not in ref["targets"]:
                        continue
                elif ref["purpose"]!=kind or target not in ref["targets"]:
                    continue
                if (ref["sha256"]==actual.sha256 and ref["asset_id"]==actual.reference.asset_id
                        and ref["version"]==actual.reference.version):
                    result.append({"name":character.name,"guide":ref["label"],"kind":kind,"detail":detail})
                    break
    return result


def correction_prompt(plan,shot,base,choice,verdict,*,legacy=False,focus=(),combined=False):
    """Visual prose only: IDs, hashes and protocol field names stay in the audit."""
    if choice.recipe=="align_facts":return choice.replacement_prompt
    scene=next(s.description for s in plan.scenes if s.scene_id==shot.scene_id)
    props=[p.description for p in plan.props if p.prop_id in shot.prop_ids]
    prompt=base+"\nRebuild from the original locked identity and outfit references, never from the failed candidate. Keep the original story, cast, ownership, framing and allowed state changes."
    if not legacy:
        if choice.recipe in {"restore_subject", "restore_identity", "restore_state"}:
            details = _cast_details(plan,shot,choice.recipe,verdict["issues"])
            focus = {
                "restore_subject": "Separate the required silhouettes within the specified framing. Keep each prescribed visible body region unobstructed without adding duplicates.",
                "restore_identity": "Match each visible face to its own original portrait, including facial proportions, eyes, nose and hairline. Do not blend identities or borrow a face from a costume guide.",
                "restore_state": "Keep the face and composition fixed. Match the assigned garment, material and physical condition to this exact story beat without transferring another character's outfit.",
            }[choice.recipe]
            if combined and choice.recipe=="restore_identity":
                focus = ("Use each person's assigned face reference, including an outfit portrait explicitly "
                         "assigned to that identity. Match facial proportions, eyes, nose and hairline. Never mix people.")
            prompt += "\n" + focus + (" " + details if details else "")
        elif choice.recipe == "restore_geometry":
            prompt += "\nCorrect distorted contours, joint alignment, hand anatomy and object contact where visible. Preserve the prescribed pose, perspective, crop and reference proportions."
        elif choice.recipe == "match_reference":
            if not focus:
                fail("director_reference_missing","缺少与问题匹配的已锁定参考，不能按局部特征返工")
            for item in focus:
                target = item["name"] + " from " + item["guide"]
                if item["kind"] == "character":
                    prompt += "\nReconstruct the visible face of " + target + ". Match the relative spacing, contours and proportions of these observed features: " + item["detail"] + ". Retain the scripted expression, gaze, pose and costume."
                else:
                    prompt += "\nUse only the garment region for " + target + ". Carry its silhouette, fabric surface and condition into the existing pose: " + item["detail"] + ". Preserve the original face and other subjects."
    if choice.recipe=="restore_scene_prop":
        prompt+="\nThe scene is "+scene+"."
        if props or legacy:
            prompt+=" Make each required prop visibly recognizable in the composition: "+"; ".join(props)+"."
        if legacy:
            prompt+=" A screen-content close-up must retain enough of its actual required device to establish the physical prop."
        else:
            prompt+=" Preserve the specified spatial relations and the current owner's grip. Retain the shape, scale and placement of each required object without adding a duplicate."
    prompt+="\nDo not render these instructions, metadata, identifiers or explanations as captions. Preserve any interface text explicitly requested by the original shot."
    return prompt


def video_correction(payload, recipe, *, legacy=False, guidance=""):
    """Recompile only the visual section. Preserve timing, references and sound fields."""
    if legacy:
        instruction = "Keep the original reference identity, clothing and props throughout; complete the same action with smaller, restrained motion and a stable camera."
    else:
        instructions = {
            "reduce_motion": "Reduce incidental motion and camera amplitude. Keep the full scripted change, smoothly paced.",
            "perform": "Start from the reference pose and complete the scripted action. Keep assigned dialogue and pauses unchanged. Listeners remain silent.",
            "remove_extra": "Keep only the assigned cast in frame, with no duplicates or bystanders.",
            "restore_identity": "Keep the original reference facial proportions, eyes, hairline and profile stable during turns and occlusion. Preserve each identity when the face returns to view.",
            "restore_subject": "Maintain distinct trajectories for every required person. Prevent unintended disappearances, duplicates or overlaps while preserving the scripted entrances, exits and framing.",
            "restore_state": "Keep each person's assigned clothing, material, color and physical condition continuous through the movement. Apply only the scripted changes at the specified beats.",
            "restore_scene_prop": "Lock the setting and spatial layout. Track each required prop's shape, position and contact with its owner across frames, including the specified transfers.",
            "restore_geometry": "Stabilize anatomy and object geometry across frames. Keep joint articulation, hand contact, perspective and silhouette continuous without warping.",
        }
        instruction = " ".join(instructions[r] for r in (recipe if isinstance(recipe,list) else [recipe]))
    if payload.get("provider") == "aliyun":
        return "\n".join(filter(None, [payload["prompt"], instruction, guidance]))
    from .h3 import BASE_FIELDS, REF_FIELDS, assemble
    keys = REF_FIELDS if payload["mode"] == "ref2va" else BASE_FIELDS
    parts = re.split(r"(?:^|\n\n)("+"|".join(keys)+r"): ", payload["prompt"])
    if len(parts) != 1 + 2 * len(keys) or tuple(parts[1::2]) != keys:
        fail("director_h3_structure","原提示词结构无法安全修正")
    fields = dict(zip(parts[1::2], parts[2::2]))
    key = "detailed_description" if payload["mode"] == "ref2va" else "integrated_multimodal_description"
    if guidance and assemble(payload["mode"],payload["duration"],fields,payload["references"]) != payload["prompt"]:
        fail("director_h3_structure", "原视频首尾定位或字段结构已改变，不能直接修正")
    fields[key] += " " + instruction + guidance
    return assemble(payload["mode"],payload["duration"],fields,payload["references"])
