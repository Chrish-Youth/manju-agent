"""Offline inspection/migration and explicit manual review entry points."""
from pathlib import Path
import time
from .models import Plan
from .story import StoryFacts, SemanticReview, validate_facts, issues_for, requirements
from .util import read_json, write_json, file_hash
from .diagnostics import fail


def save_copy(source, target, plan, *, action):
    source, target = Path(source).resolve(), Path(target).resolve()
    if source == target or target.exists():
        fail("migration_overwrite", "请选择尚不存在的新计划路径；原文件不能覆盖")
    write_json(target, plan.model_dump())
    write_json(target.with_suffix(".migration.json"), {"action":action, "source":str(source),
                "source_sha256":file_hash(source), "output":str(target), "output_sha256":file_hash(target),
                "at":time.time(), "confirmed_assets_reselected":False, "original_rewritten":False})
    return target


def migrate(source, facts_path, target):
    plan = Plan.model_validate(read_json(Path(source)))
    facts = StoryFacts.model_validate(read_json(Path(facts_path)))
    validate_facts(facts)
    plan.story_facts = facts
    plan.semantic_review = None
    # Keep every old shot, identity lock and human decision; missing continuity
    # is a visible blocker to resolve in the new copy, never invented as evidence.
    saved = save_copy(source,target,plan,action="attach_story_facts")
    return {"plan":str(saved), "issues":issues_for(plan), "ready":False}


def confirm_semantics(plan, note):
    """Bind an explicit human review to this exact, structurally valid plan."""
    if not plan.story_facts or not note.strip():
        fail("manual_review_evidence", "需要统一故事事实和人工检查说明")
    found = issues_for(plan,semantic=False)
    if found:
        fail("manual_review_structural_block", "确定性错误尚未修复，人工确认不能绕过", evidence={"issues":found})
    if plan.semantic_review and plan.semantic_review.decision == "blocked" and plan.semantic_review.requirements_hash == requirements(plan):
        fail("manual_review_known_error", "当前语义审查已发现明确错误，请先修正要求，不能直接放行")
    plan.semantic_review = SemanticReview(decision="pass", requirements_hash=requirements(plan), actor="user",model="manual",note=note)


def review_manually(source, target, note):
    plan = Plan.model_validate(read_json(Path(source)))
    confirm_semantics(plan, note)
    return {"plan":str(save_copy(source,target,plan,action="manual_semantic_review")), "review":plan.semantic_review.model_dump()}
