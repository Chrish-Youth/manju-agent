"""Exact source repair and saved planning recovery, with no real SDK calls."""
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_correctness as fixture
from test_pipeline import temporary_workspace
from manju_agent.source_evidence import align, resolve, normalize_outfits, source_sha
from manju_agent.story import StoryFacts, validate_facts, requirements
from manju_agent.util import AgentError, file_hash, read_json, write_json
from tools.repair_story_evidence import CacheOnlyClient, recover


def wrong(quote):
    return {"start":900,"end":901,"quote":quote}


def corrupt_offsets(value):
    if isinstance(value,dict):
        if {"start","end","quote"}<=set(value):
            value.update(start=900,end=901)
        else:
            for child in value.values():corrupt_offsets(child)
    elif isinstance(value,list):
        for child in value:corrupt_offsets(child)


class ExactEvidenceTests(unittest.TestCase):
    def test_unique_chinese_quote_uses_unicode_positions_without_mutating_input(self):
        source="🙂开场。屋内林晚穿白毛衣。"
        value={"claim":"人物不变","evidence":[wrong("屋内林晚")]}
        before=copy.deepcopy(value)
        result,report=align(value,source)
        self.assertEqual(value,before)
        self.assertEqual(result["claim"],value["claim"])
        self.assertEqual(result["evidence"][0],{"start":4,"end":8,"quote":"屋内林晚"})
        self.assertTrue(report["complete"])
        self.assertEqual(report["changes"][0]["reason"],"unique_exact_quote")

    def test_repeated_quote_keeps_valid_supplied_position_but_never_guesses(self):
        source="办公室。门口。办公室。"
        valid={"start":7,"end":10,"quote":"办公室"}
        result,report=align({"valid":valid,"invalid":wrong("办公室")},source)
        self.assertEqual(result["valid"],valid)
        self.assertEqual(result["invalid"],wrong("办公室"))
        self.assertFalse(report["complete"])
        self.assertEqual(report["unresolved"][0]["code"],"ambiguous_quote")
        self.assertEqual(report["unresolved"][0]["candidate_spans"],[[0,3],[7,10]])

    def test_abbreviation_retains_omitted_negation_for_independent_review(self):
        source="她看向门外，但两人不是同一张脸。镜中人没有回答。"
        result,report=align(wrong("她看向门外...镜中人没有回答"),source)
        self.assertEqual(result["quote"],source[:-1])
        self.assertIn("不是同一张脸",result["quote"])
        self.assertTrue(report["complete"])

    def test_unsafe_abbreviations_and_paraphrases_remain_blocked(self):
        for source,quote in [
            ("她开门。\n他回答。","她开门...他回答"),
            ("她开门。他回答。","他回答…她开门"),
            ("她开门。她开门。他回答。","她开门...他回答"),
            ("开门"+"等"*2001+"回答","开门...回答"),
            ("她开门。他回答。","她拉开了门"),
            ("她开门。他回答。","...他回答"),
        ]:
            with self.subTest(quote=quote):
                _,report=align(wrong(quote),source)
                self.assertFalse(report["complete"])

    def prepare(self,root,source="办公室。门口。办公室。"):
        write_json(root/"story-facts-response.json",{"text":"original response"})
        override={"source_sha256":source_sha(source),
                  "response_sha256":file_hash(root/"story-facts-response.json"),
                  "evidence":{"evidence.0":{"start":7,"end":10,"quote":"办公室"}}}
        return source,override

    def test_explicit_override_is_exact_bound_to_receipt_and_audited(self):
        with temporary_workspace() as folder:
            root=Path(folder);source,override=self.prepare(root)
            value={"evidence":[wrong("办公室")]}
            with self.assertRaises(AgentError) as got:resolve(root,"story-facts",value,source)
            self.assertEqual(got.exception.problem["code"],"story_evidence_resolution_required")
            write_json(root/"story-facts-evidence-overrides.json",override)
            self.assertEqual(resolve(root,"story-facts",value,source)["evidence"][0],override["evidence"]["evidence.0"])
            report=read_json(root/"story-facts-evidence-alignment.json")
            self.assertTrue(report["complete"])
            self.assertEqual(report["changes"][0]["reason"],"explicit_source_override")
            self.assertTrue(list((root/"evidence-history").glob("*.json")))

    def test_stale_source_or_response_override_is_rejected(self):
        for changed in ("source","response"):
            with self.subTest(changed=changed),temporary_workspace() as folder:
                root=Path(folder);source,override=self.prepare(root)
                write_json(root/"story-facts-evidence-overrides.json",override)
                if changed=="source":source+="变更"
                else:write_json(root/"story-facts-response.json",{"text":"changed"})
                with self.assertRaises(AgentError) as got:resolve(root,"story-facts",{"evidence":[wrong("办公室")]},source)
                self.assertEqual(got.exception.problem["code"],"story_evidence_override_stale")

    def test_invalid_and_unknown_override_fields_do_not_bypass_source_check(self):
        with self.assertRaises(AgentError) as got:
            align({"evidence":[wrong("办公室")]},"办公室。",{"missing":wrong("办公室")})
        self.assertEqual(got.exception.problem["code"],"story_evidence_override_unknown")
        with self.assertRaises(AgentError) as got:
            align({"evidence":[wrong("办公室")]},"办公室。",{"evidence.0":{"start":0,"end":3,"quote":"卧室里"}})
        self.assertEqual(got.exception.problem["code"],"story_evidence_override_invalid")


class PlanningEvidenceRecoveryTests(unittest.TestCase):
    def facts(self):
        return fixture.facts_plan().story_facts.model_dump()

    def test_identical_outfits_coalesce_without_losing_evidence_or_notes(self):
        with temporary_workspace() as folder:
            facts=self.facts();first=facts["outfits"][0]
            duplicate=copy.deepcopy(first)
            duplicate["provenance"]=fixture.explicit("屋内林晚穿干燥白毛衣")
            duplicate["provenance"]["note"]="第二条声明"
            first["provenance"]["note"]="第一条声明"
            facts["outfits"].append(duplicate);before=copy.deepcopy(facts)
            normalized=normalize_outfits(Path(folder),facts)
            self.assertEqual(facts,before)
            self.assertEqual(len(normalized["outfits"]),2)
            self.assertEqual(len(normalized["outfits"][0]["provenance"]["evidence"]),2)
            self.assertIn("第一条声明\n第二条声明",normalized["outfits"][0]["provenance"]["note"])
            validate_facts(StoryFacts.model_validate(normalized))
            report=read_json(Path(folder)/"story-facts-normalization.json")
            self.assertEqual(report["semantic_review"],"still_required")
            self.assertEqual(report["changes"][0]["duplicate"],duplicate)

    def test_conflicting_outfit_description_state_or_basis_is_never_selected(self):
        for field,value in (("description","黑色雨衣"),("state","湿透"),("basis","creative")):
            with self.subTest(field=field),temporary_workspace() as folder:
                facts=self.facts();duplicate=copy.deepcopy(facts["outfits"][0])
                if field=="basis":duplicate["provenance"][field]=value
                else:duplicate[field]=value
                facts["outfits"].append(duplicate)
                normalized=normalize_outfits(Path(folder),facts)
                with self.assertRaises(AgentError) as got:validate_facts(StoryFacts.model_validate(normalized))
                self.assertEqual(got.exception.problem["code"],"story_duplicate_outfit")

    def test_saved_story_response_repairs_positions_and_duplicate_without_new_calls(self):
        with temporary_workspace() as folder:
            root=Path(folder);facts=self.facts()
            facts.pop("source_text");facts.pop("source_sha256");facts.pop("version")
            corrupt_offsets(facts)
            # Repeated names require already valid positions or an explicit
            # override; this test only repairs uniquely located quotations.
            facts["entities"]=self.facts()["entities"]
            facts["outfits"].append(copy.deepcopy(facts["outfits"][0]))
            client,calls=fixture.PlanningBoundaryTests().client(iter([facts]))
            (root/"story.txt").write_text(fixture.SOURCE,encoding="utf-8")
            recovered=client.story_facts(fixture.SOURCE,root)
            response_hash=file_hash(root/"story-facts-response.json")
            self.assertEqual(len(calls),1)
            self.assertEqual(len(recovered.outfits),2)
            with patch.object(CacheOnlyClient,"ready",lambda *args:None),patch("dashscope.MultiModalConversation.call",side_effect=AssertionError("real SDK forbidden")):
                report=recover(root,client.settings)
            self.assertTrue(report["response_unchanged"])
            self.assertEqual(report["new_model_calls"],0)
            self.assertEqual(file_hash(root/"story-facts-response.json"),response_hash)
            self.assertIn("independent_semantic_review",report["remaining"])
            self.assertFalse((root/"plan.json").exists())

    def test_shot_evidence_repairs_before_semantic_review_and_receipts_reuse(self):
        with temporary_workspace() as folder:
            replies=list(fixture.PlanningBoundaryTests().replies())
            corrupt_offsets(replies[1])
            client,calls=fixture.PlanningBoundaryTests().client(iter(replies))
            root=Path(folder);plan=client.plan(fixture.SOURCE,"facts-test",30,"9:16",10,root)
            report=read_json(root/"shot-plan-evidence-alignment.json")
            self.assertTrue(report["complete"])
            self.assertGreater(len(report["changes"]),0)
            self.assertEqual(plan.semantic_review.requirements_hash,requirements(plan))
            self.assertEqual(len(calls),3)
            self.assertIn("她把钥匙交给门外林晚",calls[2]["messages"][1]["content"][0]["text"])
            self.assertEqual(client.plan(fixture.SOURCE,"facts-test",30,"9:16",10,root),plan)
            self.assertEqual(len(calls),3)

    def test_source_alignment_does_not_override_failed_semantic_review(self):
        with temporary_workspace() as folder:
            review={"decision":"blocked","issues":[{"code":"wrong_clothing","objects":["outside"],"expected":"湿白毛衣","evidence":"提示词写了干燥"}],"note":"模拟审查阻止"}
            replies=list(fixture.PlanningBoundaryTests().replies(review=review))
            corrupt_offsets(replies[1])
            client,calls=fixture.PlanningBoundaryTests().client(iter(replies))
            root=Path(folder)
            with self.assertRaises(AgentError) as got:client.plan(fixture.SOURCE,"facts-test",30,"9:16",10,root)
            self.assertEqual(got.exception.problem["code"],"planning_semantic_blocked")
            self.assertEqual(len(calls),3)
            self.assertFalse((root/"plan.json").exists())

    def test_missing_cached_result_cannot_issue_sdk_request(self):
        with temporary_workspace() as folder:
            root=Path(folder);client,_=fixture.PlanningBoundaryTests().client(iter([]))
            (root/"story.txt").write_text(fixture.SOURCE,encoding="utf-8")
            with self.assertRaises(AgentError):recover(root,client.settings)
            offline=CacheOnlyClient(client.settings);offline.ready=lambda *args:None
            with patch("dashscope.MultiModalConversation.call",side_effect=AssertionError("real SDK forbidden")):
                with self.assertRaises(AgentError):offline.story_facts(fixture.SOURCE,root)
            self.assertFalse((root/"story-facts-response.json").exists())

    def test_changed_source_does_not_reuse_cached_receipt_or_call_again(self):
        with temporary_workspace() as folder:
            replies=list(fixture.PlanningBoundaryTests().replies())
            client,calls=fixture.PlanningBoundaryTests().client(iter(replies[:1]))
            root=Path(folder);client.story_facts(fixture.SOURCE,root)
            with self.assertRaises(AgentError) as got:client.story_facts(fixture.SOURCE+"下一集。",root)
            self.assertEqual(got.exception.problem["code"],"planning_request_changed")
            self.assertEqual(len(calls),1)


if __name__=="__main__":unittest.main()
