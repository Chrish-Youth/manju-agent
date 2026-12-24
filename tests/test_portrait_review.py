"""Offline casting decisions. No service, image model or production project."""
import copy
import json
import unittest
from pathlib import Path

from manju_agent.acceptance import adopt_checked, current
from manju_agent.character_lock import cast_item
from manju_agent.director import portrait_correction
from manju_agent.director_review import PRIMARY_AUDITION, PORTRAIT_RULE, response_schema
from manju_agent.judgment import validate_adoption
from manju_agent.offline_guard import forbid_inference
from manju_agent.portrait_review import apply_portrait_facts, VERSION
from manju_agent.util import AgentError, digest, read_json
from manju_agent.visual_audit import VisualVerdict, validate
from test_correctness import approve_semantics
from test_director import Harness, fake_visual
from test_pipeline import temporary_workspace


def context(stage="identity"):
    primary = stage == "identity"
    subject = dict(character_id="hero", identity_required=not primary, state_required=True,
                   identity_sha256=None if primary else "a"*64)
    return {"stage":stage, "casting_audition":PRIMARY_AUDITION if primary else None,
            "outfit":"浅黄色针织衫", "state":"dry/normal", "frame_catalog":[{"index":0}],
            "visual_contract":{"portrait_layout":PORTRAIT_RULE, "subjects":[subject], "required_checks":[]}}


def variation(ctx, *differences):
    value = fake_visual(ctx)
    for person in value["subjects"]:
        person.pop("position", None)
        person.pop("face_comparison", None)
    value.update(decision="rework", summary="仅有允许的差异，模型总判误填返工")
    value["portrait"].update(reason="variation_only", variations=list(differences or ["background_scenery"]),
                             specified_details="not_specified")
    return value


def resolve(raw, ctx=None):
    ctx = ctx or context()
    before = copy.deepcopy(raw)
    verdict = VisualVerdict.model_validate(raw)
    validate(verdict, ctx["visual_contract"], 1)
    audit = apply_portrait_facts(verdict, raw, ctx, "e"*64)
    assert before == raw == audit["original"]
    return verdict, audit


class PortraitRules(unittest.TestCase):
    def test_only_portrait_schema_requests_new_fields(self):
        general = response_schema(VisualVerdict)
        self.assertNotIn("portrait", general["properties"])
        for kwargs in ({"portrait":True}, {"primary_audition":True}):
            schema = response_schema(VisualVerdict, **kwargs)
            self.assertIn("portrait", schema["required"])
            self.assertIn("evidence", schema["properties"]["subjects"]["items"]["required"])
            fields = schema["properties"]["portrait"]
            self.assertEqual(set(fields["properties"]), set(fields["required"]))
            self.assertFalse(fields["additionalProperties"])
        with self.assertRaises(ValueError):
            resolve(variation(context()), context("image"))

    def test_positive_original_pass_stays_pass(self):
        for stage in ("identity", "outfit"):
            ctx = context(stage)
            verdict, audit = resolve(fake_visual(ctx), ctx)
            self.assertEqual(verdict.decision, "pass")
            self.assertFalse(audit["corrected"])

    def test_compliant_pass_with_allowed_observations_keeps_original_verdict(self):
        # Providers may enumerate every allowed variation even on a clean pass.
        notes = ["background_scenery", "soft_lighting", "natural_folds", "natural_expression",
                 "unspecified_neckline", "unspecified_sleeves", "unspecified_fit", "unspecified_texture"]
        for stage in ("identity", "outfit"):
            ctx = context(stage)
            for variations in (notes[:1], notes, notes[::-1]):
                with self.subTest(stage=stage, variations=variations):
                    raw = variation(ctx, *variations)
                    raw.update(decision="pass", summary="单人，外貌、服装和背景均符合要求。")
                    raw["portrait"]["reason"] = "compliant"
                    verdict, audit = resolve(raw, ctx)
                    self.assertEqual(verdict.decision, "pass")
                    self.assertEqual(verdict.summary, raw["summary"])
                    self.assertFalse(audit["corrected"])
                    self.assertEqual(audit["original"], raw)

    def test_compliant_observations_do_not_override_errors_or_incomplete_evidence(self):
        for field, value in (("clothing_type", "mismatch"), ("anatomy", "mismatch"),
                             ("hair", "uncertain"), ("affected_parts", ["face"]),
                             ("variations", ["unknown"]), ("single_view", None)):
            with self.subTest(field=field):
                raw = variation(context())
                raw["decision"] = "pass"
                raw["portrait"].update(reason="compliant", **{field:value})
                self.assertNotEqual(resolve(raw)[0].decision, "pass")
        for change in ({"issues":[None]}, {"issues":[{"code":"wrong_state","noncritical":True}]},
                       {"state_passed":False}, {"person_count":2}, {"subjects":[]},
                       {"decision":"uncertain"}, {"decision":"rework"}):
            with self.subTest(change=change):
                raw = variation(context())
                raw["portrait"]["reason"] = "compliant"
                verdict, audit = resolve({**raw, "decision":"pass", **change})
                self.assertNotEqual(verdict.decision, "pass")
                self.assertFalse(audit["corrected"])

    def test_only_confirmed_variations_can_correct_rework(self):
        for changes in (["background_scenery"], ["soft_lighting"], ["natural_folds"], ["natural_expression"],
                        ["unspecified_neckline", "unspecified_sleeves", "unspecified_fit", "unspecified_texture"],
                        ["background_scenery", "natural_folds", "unspecified_neckline"]):
            with self.subTest(changes=changes):
                raw = variation(context(), *changes)
                verdict, audit = resolve(raw)
                self.assertEqual(verdict.decision, "pass")
                self.assertFalse(verdict.issues)
                self.assertTrue(audit["corrected"])
                self.assertIn(changes[0], audit["reason"])
                self.assertEqual(audit["original"]["decision"], "rework")

    def test_minor_background_note_requires_independent_positive_facts(self):
        raw = variation(context())
        raw["issues"] = [{"code":"wrong_scene_prop", "evidence":"背景有远山", "noncritical":True}]
        verdict, audit = resolve(raw)
        self.assertTrue(audit["corrected"])
        self.assertEqual(audit["original"]["issues"], raw["issues"])
        self.assertEqual(verdict.issues, [])
        raw["issues"][0]["noncritical"] = False
        self.assertEqual(resolve(raw)[0].decision, "rework")

    def test_mismatch_cannot_hide_behind_pass_or_minor_background(self):
        expected = dict(single_view="extra_subject", gender_age="identity_mismatch", hair="identity_mismatch",
                        appearance="identity_mismatch", anatomy="distortion", clothing_type="wrong_state",
                        clothing_color="wrong_state", clothing_state="wrong_state", specified_details="wrong_state",
                        background="wrong_scene_prop")
        for key, code in expected.items():
            for decision in ("pass", "rework"):
                with self.subTest(field=key, decision=decision):
                    raw = variation(context())
                    raw["decision"] = decision
                    raw["portrait"][key] = "mismatch"
                    verdict, audit = resolve(raw)
                    self.assertEqual(verdict.decision, "rework")
                    self.assertIn(code, [i.code for i in verdict.issues])
                    self.assertFalse(audit["corrected"])
                    self.assertTrue(portrait_correction(verdict.model_dump()))

    def test_malformed_absent_or_uncertain_dimensions_never_pass(self):
        for key in list(variation(context())["portrait"]):
            for decision in ("pass", "rework"):
                for value in (None, "uncertain", True, "not_evaluated"):
                    with self.subTest(field=key, decision=decision, value=value):
                        raw = variation(context())
                        raw["decision"] = decision
                        if value is None:
                            del raw["portrait"][key]
                        else:
                            raw["portrait"][key] = value
                        self.assertNotEqual(resolve(raw)[0].decision, "pass")

    def test_missing_subject_face_count_style_and_state_block(self):
        for change in (dict(subjects=[]), dict(person_count=True), dict(person_count="1"), dict(person_count=2),
                       dict(face_visible=False), dict(face_visible=1), dict(style_passed=False), dict(style_passed=None),
                       dict(state_passed=None), dict(state_passed=False), dict(identity_passed=True),
                       dict(checks=[{"status":"fail"}]), dict(checks=[{"status":"uncertain"}]),
                       dict(checks=[None]), dict(issues=[None]), dict(portrait=None), dict(unresolved=True)):
            for decision in ("pass", "rework"):
                with self.subTest(change=change, decision=decision):
                    raw = {**variation(context()), **change, "decision":decision}
                    self.assertNotEqual(resolve(raw)[0].decision, "pass")

    def test_mixed_hard_unknown_or_dropped_issues_block_even_if_marked_minor(self):
        for code in ("missing_subject", "extra_subject", "identity_mismatch", "wrong_state", "distortion",
                     "motion_drift", "unclear", "prompt_conflict", "other", "novel_blocker"):
            for decision in ("pass", "rework"):
                with self.subTest(code=code, decision=decision):
                    raw = variation(context())
                    raw.update(decision=decision, issues=[{"code":"wrong_scene_prop", "noncritical":True},
                                                          {"code":code, "noncritical":True}])
                    self.assertNotEqual(resolve(raw)[0].decision, "pass")

    def test_uncertainty_and_explicit_detail_conflicts_never_turn_into_pass(self):
        for change in ({"specified_details":"match"}, {"specified_details":"mismatch"}, {"affected_parts":["face"]},
                       {"variations":[]}, {"variations":["unrecognized"]}, {"reason":"defect"},
                       {"reason":"uncertain"}, {"reason":"compliant"}, {"extra_fact":"mismatch"}):
            with self.subTest(change=change):
                raw = variation(context(), "unspecified_neckline")
                raw["portrait"].update(change)
                self.assertNotEqual(resolve(raw)[0].decision, "pass")
        raw = variation(context())
        raw["decision"] = "uncertain"
        self.assertEqual(resolve(raw)[0].decision, "uncertain")

    def test_unrequested_details_cannot_override_an_explicit_plan(self):
        for outfit, detail in (("浅黄高领针织衫", "unspecified_neckline"), ("长袖衬衫", "unspecified_sleeves"),
                               ("修身外套", "unspecified_fit"), ("条纹衬衫", "unspecified_texture"),
                               ("ribbed sweater", "unspecified_texture"), ("高领外套", "background_scenery")):
            with self.subTest(outfit=outfit):
                ctx = dict(context(), outfit=outfit)
                verdict, audit = resolve(variation(ctx, detail), ctx)
                self.assertEqual(verdict.decision, "rework")
                self.assertFalse(audit["corrected"])

    def test_claiming_variations_without_actual_evidence_never_corrects(self):
        for change in (dict(issues=[{"code":"wrong_scene_prop","noncritical":True}]),
                       dict(issues=[{"code":"wrong_scene_prop","noncritical":True,"evidence":"note",
                                     "character_id":"other"}]), dict(summary="")):
            self.assertFalse(resolve({**variation(context()), **change})[1]["corrected"])
        raw = variation(context())
        raw["subjects"][0]["unrecognized_failure"] = True
        self.assertFalse(resolve(raw)[1]["corrected"])

    def test_wrong_subject_identity_and_occlusion_never_pass(self):
        for change in (dict(character_id="another"), dict(identity="match"), dict(identity="uncertain"),
                       dict(visibility="occluded"), dict(visibility="partial"), dict(visibility="back_view"),
                       dict(state="uncertain"), dict(state="mismatch"), dict(evidence="")):
            with self.subTest(change=change):
                raw = variation(context())
                raw["subjects"][0].update(change)
                self.assertNotEqual(resolve(raw)[0].decision, "pass")
        raw = variation(context())
        raw["subjects"].append(dict(raw["subjects"][0]))
        self.assertNotEqual(resolve(raw)[0].decision, "pass")

    def test_outfit_requires_original_face_and_positive_confirmation(self):
        ctx = context("outfit")
        self.assertTrue(resolve(variation(ctx), ctx)[1]["corrected"])
        for identity in ("mismatch", "uncertain", "not_applicable"):
            raw = variation(ctx)
            raw["subjects"][0]["identity"] = identity
            self.assertNotEqual(resolve(raw, ctx)[0].decision, "pass")
        for claim in (None, False):
            self.assertNotEqual(resolve({**variation(ctx), "identity_passed":claim}, ctx)[0].decision, "pass")
        ctx["visual_contract"]["subjects"][0]["identity_sha256"] = None
        self.assertNotEqual(resolve(variation(ctx), ctx)[0].decision, "pass")

    def test_legacy_rejections_cannot_be_rewritten_from_summary(self):
        # Synthetic equivalents of both historical failure shapes. Never access a project.
        for state, code in ((None, "distortion"), (False, "wrong_state")):
            raw = variation(context())
            del raw["portrait"]
            raw.update(state_passed=state, summary="浅黄针织衫，背景有日落",
                       issues=[{"code":"wrong_scene_prop"}, {"code":code}])
            self.assertEqual(resolve(raw)[0].decision, "rework")


class PortraitIntegration(unittest.TestCase):
    def setUp(self):
        blocked = self.enterContext(forbid_inference())
        self.addCleanup(self.assertFalse, blocked)
        self.h = Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(self.h.close)

    def run_correction(self):
        h = self.h
        h.plan.story_facts.identity_relations[0].relation = "different_people"
        approve_semantics(h.plan)
        submitted = []
        def review(ctx, *args):
            if ctx["stage"] == "identity":
                submitted.append(ctx["visual_contract"]["subjects"][0]["character_id"])
                return variation(ctx)
            return h.review(ctx, *args)
        h.d.review_provider = review
        h.run(keyframes_only=True)
        self.assertCountEqual(submitted, [c.character_id for c in h.plan.characters])
        self.assertEqual(len([s for s,_ in h.generations if s.startswith("look_")]), len(submitted))
        lock = h.d.plan.visual_identities[0].reference_lock
        self.assertEqual(lock.actor, "agent")
        return h.p.store.assessment(lock.evidence["assessment"])

    def test_correction_persists_through_automatic_adoption_without_extra_calls(self):
        report = self.run_correction()
        store = self.h.p.store
        self.assertTrue(current(store, report))
        self.assertEqual(report["status"], "accepted_agent")
        evidence = report["evidence"]
        job = store.get(evidence["review_job"])
        path = Path(job["result"]["path"])
        saved = read_json(path)
        self.assertEqual(read_json(path.parent/"request.json")["portrait_policy"], VERSION)
        self.assertEqual(read_json(path.parent/"provider-result.json")["value"], saved["portrait_review"]["original"])
        self.assertEqual(saved["portrait_review"], evidence["portrait_review"])
        self.assertEqual(saved["verdict"]["portrait_correction"], digest(evidence["portrait_review"]))
        self.assertEqual(saved["portrait_review"]["original"]["decision"], "rework")
        self.assertEqual(saved["verdict"]["decision"], "pass")
        self.assertEqual(saved["portrait_review"]["source_sha256"], report["binding"]["output_sha256"])
        for row in self.h.d.report["stage_results"].values():
            if "image" in row:
                stage = store.assessment(row["image"]["assessment"])
                self.assertNotIn("portrait_review", stage["evidence"])

    def test_changed_evidence_receipt_or_binding_cannot_authorize_adoption(self):
        report = self.run_correction()
        store = self.h.p.store
        for change in ("original", "reason", "remove", "scope", "hash", "other_job", "strip_both"):
            with self.subTest(change=change):
                bad = copy.deepcopy(report)
                ev = bad["evidence"]
                if change=="original":
                    ev["portrait_review"]["original"]["state_passed"] = False
                elif change=="reason":
                    ev["portrait_review"]["reason"] = "tampered"
                elif change=="remove":
                    del ev["portrait_review"]
                elif change=="scope":
                    bad["binding"]["scope"] = "image_visual"
                elif change=="hash":
                    del ev["verdict"]["portrait_correction"]
                elif change=="strip_both":
                    del ev["verdict"]["portrait_correction"]
                    del ev["portrait_review"]
                else:
                    ev["review_job"] = bad["binding"]["job_id"]
                self.assertFalse(current(store, bad))
                with self.assertRaises(AgentError):
                    adopt_checked(store, bad, evidence={"stage":"identity"})
        job = store.get(report["evidence"]["review_job"])
        (Path(job["result"]["path"]).parent/"provider-result.json").write_text("{}", encoding="utf8")
        self.assertFalse(current(store, report))
        plan = self.h.d.plan
        identity = plan.visual_identities[0]
        character = next(c for c in plan.characters if c.visual_identity_id == identity.visual_identity_id)
        with self.assertRaises(AgentError):
            cast_item(self.h.root, store, plan, character, identity.reference_lock)

    def test_only_the_failed_character_is_retried_and_queued(self):
        h = self.h
        h.plan.story_facts.identity_relations[0].relation = "different_people"
        approve_semantics(h.plan)
        attempts = []
        def review(ctx, *args):
            self.assertEqual(ctx["stage"], "identity")
            cid = ctx["visual_contract"]["subjects"][0]["character_id"]
            attempts.append(cid)
            value = variation(ctx)
            if cid == "inside":
                value["decision"] = "pass"
                value["portrait"]["clothing_color"] = "mismatch"
            return value
        h.d.review_provider = review
        with self.assertRaises(AgentError) as caught:
            h.run(keyframes_only=True)
        self.assertEqual(caught.exception.problem["code"], "director_casting_unresolved")
        self.assertEqual(attempts.count("inside"), h.d.budget.policy["max_cast_candidates"])
        self.assertEqual(attempts.count("outside"), 1)
        self.assertEqual(len(attempts), len(h.generations))
        problem, = h.d.report["casting_problems"].values()
        self.assertEqual(problem["character_id"], "inside")
        self.assertEqual(len(problem["portrait_jobs"]), attempts.count("inside"))
        self.assertIn("specified clothing", h.p.store.get(problem["portrait_jobs"][-1])["payload"]["prompt"])
        self.assertNotIn("edge to edge", h.p.store.get(problem["portrait_jobs"][-1])["payload"]["prompt"])

    def test_actual_prompt_and_raw_receipt_are_specific_to_casting(self):
        h = self.h
        calls = []
        def reply(**kw):
            system = kw["messages"][0]["content"][0]["text"]
            parts = kw["messages"][1]["content"]
            ctx = json.loads(next(p["text"] for p in parts if p.get("text","").startswith("{")))
            casting = ctx["stage"] in {"identity", "outfit"}
            self.assertEqual("variation_only" in system, casting)
            self.assertEqual("核对人数、人物外观、服装状态、画风、场景、关键道具和剧情" in system, not casting)
            calls.append(ctx["stage"])
            value = variation(ctx) if casting else fake_visual(ctx)
            return {"request_id":"local", "output":{"choices":[{"finish_reason":"stop",
                    "message":{"content":json.dumps(value, ensure_ascii=False)}}]}}
        h.d.review_provider = None
        h.p.aliyun.ready = lambda *args: None
        h.d.original_call = reply
        h.run(keyframes_only=True)
        self.assertEqual(calls.count("identity"), 1)
        self.assertEqual(calls.count("outfit"), sum(len(c.outfits) for c in h.plan.characters))
        self.assertIn("image", calls)
        lock = h.d.plan.characters[0].outfits[0].reference_lock
        report = h.p.store.assessment(lock.evidence["assessment"])
        validate_adoption(report, automatic=True)
        job = h.p.store.get(report["evidence"]["review_job"])
        raw = read_json(Path(job["result"]["path"]).parent/"raw-response.json")
        self.assertEqual(json.loads(raw["text"]), report["evidence"]["portrait_review"]["original"])
        self.assertTrue(report["evidence"]["portrait_review"]["corrected"])
        before = list(calls)
        h.run(keyframes_only=True)
        self.assertEqual(calls, before)
        (Path(job["result"]["path"]).parent/"raw-response.json").write_text("{}", encoding="utf8")
        self.assertFalse(current(h.p.store, report))

    def test_recover_from_raw_preserves_the_correction_and_does_not_resubmit(self):
        h = self.h
        calls = []
        def reply(**kwargs):
            parts = kwargs["messages"][1]["content"]
            ctx = json.loads(next(p["text"] for p in parts if p.get("text","").startswith("{")))
            calls.append(ctx["stage"])
            value = variation(ctx) if ctx["stage"] == "identity" else fake_visual(ctx)
            return {"request_id":"local", "output":{"choices":[{"finish_reason":"stop",
                    "message":{"content":json.dumps(value)}}]}}
        h.d.review_provider = None
        h.p.aliyun.ready = lambda *args: None
        h.d.original_call = reply
        review = h.d.review
        recovered = []
        async def interrupt_after_review(p, plan, shot, jid, stage, **kwargs):
            verdict, checked = await review(p, plan, shot, jid, stage, **kwargs)
            if stage != "identity":
                return verdict, checked
            rid = checked["evidence"]["review_job"]
            path = Path(p.store.get(rid)["result"]["path"])
            original = (path.parent/"raw-response.json").read_bytes()
            path.unlink()
            (path.parent/"provider-result.json").unlink()
            before = h.d.budget.rows()
            again, restored = await review(p, plan, shot, jid, stage, **kwargs)
            self.assertEqual(again, verdict)
            self.assertEqual(restored["token"], checked["token"])
            self.assertEqual(restored["evidence"]["portrait_review"], checked["evidence"]["portrait_review"])
            self.assertEqual((path.parent/"raw-response.json").read_bytes(), original)
            self.assertEqual(before, h.d.budget.rows())
            self.assertEqual(p.store.get(rid)["attempts"], 1)
            recovered.append(rid)
            return again, restored
        h.d.review = interrupt_after_review
        h.run(keyframes_only=True)
        self.assertEqual(len(recovered), 1)
        self.assertEqual(calls.count("identity"), 1)
