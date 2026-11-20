"""Scope a model proposal to the actions and parameters actually registered."""
from .planning import provider_schema

CAUSES={"restore_subject":{"missing_subject"},"restore_identity":{"identity_mismatch","motion_drift"},
        "restore_state":{"wrong_state"},"restore_scene_prop":{"wrong_scene_prop"},
        "align_facts":{"prompt_conflict"},"reduce_motion":{"motion_drift"},"retry_upscale":{"distortion"}}
RECOVERABLE={"director_proposal_invalid","director_illegal_parameters",
             "director_invalid_adoption","director_illegal_recipe","director_replacement_missing",
             "director_recipe_without_cause","director_repeated_failed_recipe","director_candidate_mismatch"}


def recipes(observation,allowed,registry):
    causes={i["code"] for i in observation.get("verdict",{}).get("issues",[])}
    failed=set(observation.get("failed_recipes",[]))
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


def correction_prompt(plan,shot,base,choice,verdict):
    """Visual prose only: IDs, hashes and protocol field names stay in the audit."""
    if choice.recipe=="align_facts":return choice.replacement_prompt
    scene=next(s.description for s in plan.scenes if s.scene_id==shot.scene_id)
    props=[p.description for p in plan.props if p.prop_id in shot.prop_ids]
    correction=" ".join(i["expected"] for i in verdict["issues"])
    prompt=base+"\nRebuild from the original locked identity and outfit references, never from the failed candidate. Keep the original story, cast, ownership, framing and allowed state changes. "+correction
    if choice.recipe=="restore_scene_prop":
        prompt+="\nThe scene is "+scene+". Make each required prop visibly recognizable in the composition: "+"; ".join(props)+". A screen-content close-up must retain enough of its actual required device to establish the physical prop."
    prompt+="\nDo not render these instructions, metadata, identifiers or explanations as captions. Preserve any interface text explicitly requested by the original shot."
    return prompt
