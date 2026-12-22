"""Resolve redundant cast metadata from the original writer, before any repair."""
import re

from .models import Plan, ShotCharacter
from .story import issues_for
from .util import read_json
from .validation_budget import pending_marker


def _same_cast(value, ids):
    # Preserve multiplicity. An unknown, missing or repeated ID is not a permutation.
    return value is not None and sorted(value.split(",") if value else []) == sorted(ids)


def _normalize_cut(shot, previous, audit):
    ct = shot.continuity
    if not previous or not ct or ct.time_transition not in {"cut", "continuous"}:
        return
    before, after = previous.visible_characters, ct.start.visible_characters
    if before is None or after is None or set(before) == set(after):
        return
    incoming = [c for c in ct.incoming_changes if c.field == "visible_cast"]
    if len(incoming) != 1:
        return
    change = incoming[0]
    if (change.target_id != "cast" or change.provenance.basis == "ambiguous"
            or not _same_cast(change.before, before) or not _same_cast(change.after, after)):
        return
    ordered = [",".join(sorted(ids)) for ids in (before, after)]
    if [change.before, change.after] != ordered:
        audit.append({"object": shot.shot_id, "field": "incoming_changes.visible_cast",
                      "before": [change.before, change.after], "after": ordered, "reason": "cast_id_order"})
        change.before, change.after = ordered

    # A cut is not a second entrance during a static cast shot. Only discard
    # a duplicate creative annotation. Never discard evidence or a real exit.
    within = [c for c in ct.changes if c.field == "visible_cast"]
    if len(within) != 1 or ct.end.visible_characters is None or sorted(after) != sorted(ct.end.visible_characters):
        return
    duplicate = within[0]
    if (duplicate.target_id == "cast" and duplicate.provenance.basis == "creative"
            and not duplicate.provenance.evidence and _same_cast(duplicate.before, before)
            and _same_cast(duplicate.after, after)):
        audit.append({"object": shot.shot_id, "field": "changes.visible_cast",
                      "before": duplicate.model_dump(), "after": None, "reason": "duplicate_cut_cast"})
        ct.changes.remove(duplicate)


def align_framing(shot, characters, audit):
    """Resolve clear framing cues before deriving the first frame's visible IDs."""
    parts = [p for p in re.split(r"[，,。；;]", shot.positive_prompt)
             if not re.search(r"画外|场外|镜头外|不入画|不出镜|画面外|未入镜", p)]
    named = {c.character_id: c for c in characters if c.name and any(c.name in p for p in parts)}
    foreground = {cid: p for cid, c in named.items() for p in parts
                  if c.name in p and "前景" in p and re.search("肩|背影|后脑", p)}
    before = [c.character_id for c in shot.characters]
    if set(before) == named.keys():
        return
    framing = shot.framing + " " + " ".join(parts)
    pair = foreground or re.search(r"双人|两人同框|两人之间|两人中间|两人相对|two[- ]shot", framing, re.I)
    if pair:
        if len(named) != 2 or not set(before) < named.keys():
            return
    elif "单人" not in shot.framing or len(named) != 1 or not named.keys() < set(before):
        return
    ct = shot.continuity
    cast = [c for c in shot.characters if c.character_id in named]
    for cid, character in named.items():
        if cid in before:
            continue
        outfit = ct.start.outfits.get(cid)
        if not outfit and len(character.outfits) == 1:
            outfit = character.outfits[0].outfit_id
        if character.outfits and not any(o.outfit_id == outfit for o in character.outfits):
            return
        cast.append(ShotCharacter(character_id=cid, outfit_id=outfit, pose=foreground.get(cid, "")))
    for c in cast:
        if c.character_id not in before and c.outfit_id:
            ct.start.outfits.setdefault(c.character_id, c.outfit_id)
            ct.end.outfits.setdefault(c.character_id, c.outfit_id)
    shot.characters = cast
    audit.append({"object":shot.shot_id, "field":"characters", "before":before,
                  "after":[c.character_id for c in cast], "reason":"visible_cast", "framing":shot.framing})


def _foreground_reference(shot, facts, characters):
    """Recover one omitted foreground reference, never infer a cast from wardrobe alone."""
    ct = shot.continuity
    if not ct or len(shot.characters) != 1 or ct.time_transition not in {"cut", "continuous"}:
        return
    visible = ct.start.visible_characters or []
    subject = shot.characters[0].character_id
    if (len(visible) != 2 or subject not in visible or len(set(visible)) != 2
            or sorted(visible) != sorted(ct.end.visible_characters or [])
            or ct.start.scene_id != ct.end.scene_id or any(c.field == "visible_cast" for c in ct.changes)):
        return
    cid = next(i for i in visible if i != subject)
    for person in visible:
        entity = next((e for e in facts.entities if e.entity_id == person), None)
        if (not entity or not entity.name.strip() or person not in characters
                or entity.name != characters[person].name or entity.provenance.basis != "explicit"
                or not any(entity.name in e.quote for e in entity.provenance.evidence)
                or any(entity.name in (e.name, *e.aliases) for e in facts.entities if e.entity_id != person)):
            return
    outfit = ct.start.outfits.get(cid)
    if (not outfit or outfit != ct.end.outfits.get(cid)
            or not any(o.outfit_id == outfit for o in characters[cid].outfits)
            or not any(o.entity_id == cid and o.outfit_id == outfit and o.provenance.basis == "explicit"
                       for o in facts.outfits)):
        return
    # Both the direction and the actual image description must identify the
    # foreground. A point of view, a mere mention or an off-screen speaker is insufficient.
    name = re.escape(characters[cid].name)
    focus = re.escape(characters[subject].name)
    direction = rf"从{name}(?:背后|身后|肩后)(?:看向?|拍摄){focus}"
    if not re.fullmatch(rf"过肩(?:镜头|近景|中景)?[，,：: ]*{direction}[。.]?", shot.framing.strip()):
        return
    foreground = re.split(r"[，,。；;]", shot.positive_prompt.strip(), maxsplit=1)[0]
    detail = r"(?:后脑勺(?:和肩膀)?|肩膀|肩部|背影)(?:轮廓)?"
    if not re.fullmatch(rf"前景(?:是|为){name}(?:(?:模糊|虚化)的|的(?:模糊|虚化)?){detail}", foreground):
        return
    return ShotCharacter(character_id=cid, outfit_id=outfit, pose=foreground)


def normalize_writer_cast(plan, issues, directory, origins=()):
    """Accept only complete local solutions. Otherwise retain the exact original repair request."""
    supported = {"visible_cast_mismatch", "continuity_break", "unapproved_state_change"}
    if not issues or any(i["code"] not in supported for i in issues):
        return plan, []
    for folder in (directory, *origins):
        marker = folder / "shot-plan-repair-request.json"
        receipt = folder / "shot-plan-repair-response.json"
        # Preserve an existing checked repair and the normal reconciliation path for unknown sends.
        if (folder / "planning-repair-check.json").is_file():
            return plan, []
        if pending_marker(marker):
            request_hash = read_json(marker).get("request_hash")
            if not request_hash or not receipt.is_file() or read_json(receipt).get("request_hash") != request_hash:
                return plan, []

    result = plan.model_copy(deep=True)
    characters = {c.character_id: c for c in result.characters}
    audit = []
    previous = None
    for shot in result.shots:
        _normalize_cut(shot, previous, audit)
        ref = _foreground_reference(shot, result.story_facts, characters)
        if ref:
            audit.append({"object": shot.shot_id, "field": f"characters[{len(shot.characters)}]", "before": None,
                          "after": ref.model_dump(), "reason": "visible_foreground",
                          "framing": shot.framing})
            shot.characters.append(ref)
        previous = shot.continuity.end if shot.continuity else None

    if not audit or issues_for(result, semantic=False):
        return plan, []
    return Plan.model_validate(result.model_dump()), audit
