"""Machine-readable problems for the future director; never infer model blame."""
from .util import AgentError, UnknownSubmission, safe_error


def submission_unknown(exc):
    return isinstance(exc, UnknownSubmission) or (isinstance(exc, AgentError) and
        (exc.problem["category"]=="submission_unknown" or exc.problem["code"]=="submission_unknown"))


# Only a confirmed defect in the source video permits replacing it with a still.
VIDEO_SOURCE_ERRORS = {"video_too_short", "video_stream_missing"}


def optional_repair_failed(exc):
    """Keep the preceding candidate only for a local repair limit or a bad candidate."""
    return (isinstance(exc, AgentError) and not submission_unknown(exc)
            and exc.problem["code"] in VIDEO_SOURCE_ERRORS | {
                "director_repair_budget", "invalid_visual_media", "invalid_visual_output"})


def problem(code, message, *, category="input_constraint", objects=(), actions=("edit_plan",), constraints=(), evidence=None):
    return {"code": code, "category": category, "message": message, "objects": list(objects),
            "actions": list(actions), "immutable_constraints": list(constraints),
            "evidence": evidence or {}, "attribution": "agent" if category in {"input_constraint", "execution_mapping"} else "undetermined"}


def fail(code, message, **kw):
    p = problem(code, message, **kw)
    raise AgentError(p.pop("message"), **{k: v for k, v in p.items() if k != "immutable_constraints"}, constraints=p["immutable_constraints"])


def from_exception(exc, *, stage, jid=None):
    import httpx
    if isinstance(exc, AgentError):
        p = dict(exc.problem)
    else:
        p = problem("unexpected_failure", safe_error(exc), category="undetermined", actions=("inspect_evidence",))
    p["message"] = safe_error(exc)
    if isinstance(exc,(httpx.HTTPStatusError,httpx.TransportError)):
        p.update(category="external_service",code="external_service_failed",attribution="undetermined")
    p["evidence"] = {**p["evidence"], "stage": stage, "job_id": jid if jid is not None else p["evidence"].get("job_id")}
    if jid:
        p["objects"] = list(dict.fromkeys([*p["objects"], jid]))
    return p
