"""Offline replay of a cut recorded twice and an omitted foreground reference."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_correctness as fixture
from test_pipeline import temporary_workspace
from manju_agent.aliyun import generation_schema
from manju_agent.planning_cast import normalize_writer_cast
from manju_agent.planning_repair import require_frozen
from manju_agent.story import Change, issues_for
from manju_agent.util import AgentError, UnknownSubmission, file_hash, read_json, write_json


def writer_plan():
    plan = fixture.facts_plan()
    plan.semantic_review = None
    for c, e in zip(plan.characters, plan.story_facts.entities):
        c.name = e.name
    first, second = plan.shots
    for state in (first.continuity.start, first.continuity.end):
        state.visible_characters = ["inside"]
    second.framing = "过肩近景，从屋内林晚身后看向门外林晚。"
    second.positive_prompt = "前景为屋内林晚虚化的肩部轮廓，门外林晚举起钥匙。"
    ct = second.continuity
    ct.time_transition = "cut"
    ct.start.visible_characters = ["outside", "inside"]
    ct.end.visible_characters = ["inside", "outside"]
    change = Change(field="visible_cast", target_id="cast", before="inside", after="outside,inside",
                    provenance={"basis":"creative", "note":"切换构图"})
    ct.incoming_changes = [change]
    ct.changes = [change.model_copy(deep=True)]
    return plan


def session(plan, *results):
    facts = plan.story_facts.model_dump(exclude={"source_text", "source_sha256", "version"})
    writer = fixture.trim(plan.model_dump(), generation_schema(plan.story_facts))
    return fixture.PlanningBoundaryTests().client(iter([facts, writer, *results]))


def run_plan(client, root, **kwargs):
    return client.plan(fixture.SOURCE, "facts-test", 30, "9:16", 10, root, allow_repair=True, **kwargs)


class WriterCastTests(unittest.TestCase):
    def test_original_only_normalization_preserves_real_changes_and_frozen_scope(self):
        p = writer_plan()
        original = p.model_dump()
        with temporary_workspace() as folder:
            root = Path(folder)
            q, audit = normalize_writer_cast(p, issues_for(p, semantic=False), root)
            self.assertEqual(p.model_dump(), original)
            self.assertEqual({i["reason"] for i in audit}, {"duplicate_cut_cast", "visible_foreground", "cast_id_order"})
            self.assertEqual(q.shots[0], p.shots[0])  # actual prop handoff
            shot = q.shots[1]
            self.assertEqual([c.character_id for c in shot.characters], ["outside", "inside"])
            self.assertEqual(shot.characters[1].outfit_id, "dry")
            self.assertEqual(shot.characters[1].pose, "前景为屋内林晚虚化的肩部轮廓")
            self.assertEqual(shot.continuity.changes, [])
            self.assertEqual(shot.continuity.incoming_changes[0].after, "inside,outside")
            self.assertEqual([i["code"] for i in issues_for(q)], ["semantic_review_stale"])
            self.assertEqual(normalize_writer_cast(q, issues_for(q, semantic=False), root), (q, []))
            with self.assertRaises(AgentError) as got:
                require_frozen(p, q)
            self.assertEqual(got.exception.problem["code"], "planning_repair_scope")
            self.assertIn("第 2 镜的出场人物", str(got.exception))
            self.assertEqual(got.exception.problem["objects"], ["s2"])
            self.assertEqual(got.exception.problem["evidence"]["cast_changes"][0]["before"], ["outside"])

    def test_no_inference_or_partial_rewrites_with_conflicting_evidence(self):
        with temporary_workspace() as folder:
            for case in ("offscreen", "direction", "absent", "alias", "unproven", "costume", "entry", "focus",
                         "wrong_before", "no_boundary", "explicit", "bad_proof", "duplicate", "ambiguous"):
                with self.subTest(case=case):
                    p = writer_plan()
                    shot = p.shots[1]
                    ct = shot.continuity
                    if case == "offscreen": shot.positive_prompt = "门外林晚独自举起钥匙，屋内林晚在画外。"
                    if case == "direction": shot.framing = "屋内林晚的主观视角。"
                    if case == "absent": ct.end.visible_characters = ["outside"]
                    if case == "alias": p.story_facts.entities[1].aliases = ["屋内林晚"]
                    if case == "focus": p.story_facts.entities[1].name = "另一人"
                    if case == "unproven": p.story_facts.entities[0].provenance.basis = "ambiguous"
                    if case == "costume": p.story_facts.outfits[0].provenance.basis = "creative"
                    if case == "entry": ct.start.visible_characters = ["inside"]
                    if case == "wrong_before": ct.changes[0].before = "outside"
                    if case == "no_boundary": ct.incoming_changes.clear()
                    if case == "explicit": ct.changes[0].provenance = p.story_facts.events[1].provenance
                    if case == "bad_proof": ct.changes[0].provenance.evidence = p.story_facts.events[1].provenance.evidence
                    if case == "duplicate": ct.incoming_changes[0].after = "outside,inside,inside"
                    if case == "ambiguous": ct.incoming_changes[0].provenance.basis = "ambiguous"
                    problems = issues_for(p, semantic=False)
                    self.assertTrue(problems)
                    result, audit = normalize_writer_cast(p, problems, Path(folder))
                    self.assertIs(result, p)
                    self.assertEqual(audit, [])

    def test_checked_repairs_and_unmatched_requests_keep_their_original_recovery_path(self):
        p = writer_plan()
        problems = issues_for(p, semantic=False)
        with temporary_workspace() as folder:
            root = Path(folder)
            origin = root/"previous"
            write_json(origin/"shot-plan-repair-request.json", {"state":"submitting", "request_hash":"original"})
            write_json(origin/"shot-plan-repair-response.json", {"request_hash":"other"})
            self.assertEqual(normalize_writer_cast(p, problems, root, [origin]), (p, []))
            write_json(origin/"shot-plan-repair-response.json", {"request_hash":"original"})
            write_json(origin/"planning-repair-check.json", {"issues":[]})
            self.assertEqual(normalize_writer_cast(p, problems, root, [origin]), (p, []))

    def test_cut_permutation_does_not_erase_a_real_exit(self):
        p = writer_plan()
        shot = p.shots[1]
        shot.characters.append(p.shots[0].characters[0])
        ct = shot.continuity
        ct.end.visible_characters = ["outside"]
        ct.changes[0].before, ct.changes[0].after = "inside,outside", "outside"
        with temporary_workspace() as folder:
            q, audit = normalize_writer_cast(p, issues_for(p, semantic=False), Path(folder))
            self.assertEqual([i["reason"] for i in audit], ["cast_id_order"])
            self.assertEqual(q.shots[1].continuity.changes, ct.changes)
            self.assertEqual(issues_for(q, semantic=False), [])

    def test_fresh_plan_skips_repair_but_semantic_review_can_block(self):
        review = {"decision":"uncertain", "issues":[{"code":"unclear", "objects":["s2"],
                  "expected":"identity", "evidence":"insufficient"}], "note":"fixture"}
        client, calls = session(writer_plan(), review)
        with temporary_workspace() as folder:
            root = Path(folder)
            with self.assertRaises(AgentError) as got:
                run_plan(client, root)
            self.assertEqual(got.exception.problem["code"], "planning_semantic_blocked")
            self.assertEqual(len(calls), 3)
            self.assertFalse((root / "shot-plan-repair-request.json").exists())
            self.assertFalse((root / "plan.json").exists())
            self.assertTrue((root / "semantic-review-v2-response.json").exists())
            review_input = json.loads(calls[2]["messages"][1]["content"][0]["text"])
            self.assertEqual(review_input["render_projection"][1]["visible_character_ids"], ["outside", "inside"])

    def test_recorded_rejection_restarts_from_original_without_using_repair_pose(self):
        p = writer_plan()
        bad = fixture.trim(p.model_dump(), generation_schema(p.story_facts))
        bad["shots"][1]["characters"].append({"character_id":"inside", "outfit_id":"dry", "pose":"untrusted pose"})
        client, calls = session(p, bad, {"decision":"pass", "issues":[], "note":"fixture"})
        with temporary_workspace() as folder:
            root = Path(folder)
            # Recreate a pre-fix failed attempt with an actual cached repair receipt.
            with patch("manju_agent.planning_cast.normalize_writer_cast", side_effect=lambda plan,*args:(plan, [])):
                with self.assertRaises(AgentError) as got:
                    run_plan(client, root)
            self.assertEqual(got.exception.problem["code"], "planning_repair_scope")
            hashes = {f:file_hash(f) for f in root.glob("*-response.json")}
            self.assertEqual(len(hashes), 3)
            prepared = run_plan(client, root, prepare_only=True)
            self.assertIsNone(prepared.semantic_review)
            self.assertFalse((root / "plan.json").exists())
            self.assertEqual(len(calls), 3)
            plan = run_plan(client, root)
            self.assertEqual(plan, run_plan(client, root))
            self.assertNotIn("untrusted pose", plan.model_dump_json())
            self.assertEqual(len(calls), 4)
            self.assertEqual(issues_for(plan), [])
            self.assertEqual(hashes, {f:file_hash(f) for f in hashes})
            self.assertTrue(read_json(root/"planning-normalization.json")["canonical_changes"])

    def test_unresolved_submission_is_not_bypassed_or_repeated(self):
        client, calls = session(writer_plan(), UnknownSubmission("disconnect"))
        with temporary_workspace() as folder:
            root = Path(folder)
            with patch("manju_agent.planning_cast.normalize_writer_cast", side_effect=lambda plan,*args:(plan, [])):
                with self.assertRaises(UnknownSubmission):
                    run_plan(client, root)
            with self.assertRaises(UnknownSubmission):
                run_plan(client, root)
            self.assertEqual(len(calls), 3)
            self.assertFalse((root / "semantic-review-v2-request.json").exists())
