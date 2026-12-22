"""An outfit can guide a face only with the original, output-bound casting review."""
from .judgment import validate_adoption
from .review_contracts import SEMANTICS
from .util import AgentError, digest


def matches_lock(source, lock):
    return bool(isinstance(source, dict) and lock
                and (source.get("asset_id"), source.get("version"), source.get("sha256"))
                == (lock.reference.asset_id, lock.reference.version, lock.sha256))


def approved_portrait(store, plan, character, outfit, face, item):
    """Read evidence without adopting, invalidating jobs or inferring a face from a filename."""
    token = outfit.reference_lock.evidence.get("assessment")
    if not isinstance(token, str) or not token or not item.get("source_job") or not matches_lock(item.get("identity_origin"), face):
        return False
    try:
        checked = store.assessment(token)
        if not checked or checked["status"] != "accepted_agent":
            return False
        validate_adoption(checked, automatic=True)
        binding = checked["binding"]
        if (digest(binding) != token or checked["token"] != token or binding["scope"] != "outfit_visual"
                or binding["version"] != "acceptance-v1"
                or binding["job_id"] != item["source_job"] or binding["output_sha256"] != item["sha256"]):
            return False
        source = store.verified_job(item["source_job"], invalidate=False)
        review = store.verified_job(checked["evidence"]["review_job"], invalidate=False)
        if (not source or not review or source["project_id"] != plan.project_id
                or review["project_id"] != plan.project_id or review["kind"] != "director_review"
                or source["kind"] not in {"look_candidate", "image_candidate"}
                or source["result"]["files"][0]["sha256"] != item["sha256"]
                or source["payload"].get("workflow_hash") != binding["workflow_hash"]
                or source["input_hash"] != binding["input_hash"] or digest(source["payload"]) != source["input_hash"]):
            return False
        payload = review["payload"]
        ctx = payload["context"]
        if (digest(payload) != review["input_hash"] or payload["source_job"] != item["source_job"]
                or payload["source_sha256"] != item["sha256"] or digest(ctx) != binding["requirements_hash"]
                or digest(payload["policy"]) != binding["policy_hash"] or ctx["stage"] != "outfit"):
            return False
        cid = character.character_id
        inputs = source["payload"]["refs"]
        if (len(inputs) != 1 or inputs[0]["purpose"] != "character" or inputs[0]["target_id"] != cid
                or not matches_lock(inputs[0], face) or not matches_lock(ctx["references"][cid], face)):
            return False
        basis = ctx["visual_contract"]
        [subject] = basis["subjects"]
        [cast] = ctx["requirements"]["cast"]["characters"]
        if (subject["character_id"] != cid or subject["visual_identity_id"] != character.visual_identity_id
                or subject["outfit_id"] != outfit.outfit_id or subject["identity_sha256"] != face.sha256
                or not subject["identity_required"] or not subject["state_required"]
                or cast["character_id"] != cid or cast["appearance"] != character.appearance
                or ctx["outfit"] != outfit.description or ctx["state"] != outfit.state):
            return False
        raw = checked["evidence"]["verdict"]
        if (raw != review["result"]["verdict"] or raw["decision"] != "pass"
                or basis["review_semantics"] != SEMANTICS or "person_count" not in basis["required_checks"]):
            return False
        return (raw.get("face_visible") is True and raw.get("person_count") == 1
                and raw.get("identity_passed") is True and raw.get("state_passed") is True)
    except (AgentError, KeyError, ValueError, IndexError, TypeError, AttributeError, OSError):
        # A missing legacy receipt cannot authorize a combined slot. Binding
        # still verifies the actual files, identity origin and capacity.
        return False
