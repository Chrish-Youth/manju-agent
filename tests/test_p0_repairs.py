"""Director v3. Offline writer inputs, bounded redraws, and real local state files."""
import asyncio
import copy
from pathlib import Path
import unittest
from unittest.mock import Mock

from manju_agent import director_repair as repairs, opening
from manju_agent.character_lock import enable, image_payload, reference_prompt, scene_description
from manju_agent.director import status
from manju_agent.human_review import review_queue
from manju_agent.judgment import fallback_severity, validate_adoption
from manju_agent.models import Settings, ShotCharacter
from manju_agent.offline_guard import forbid_inference
from manju_agent.util import AgentError, read_json
from test_correctness import facts_plan, approve_semantics
from test_director import Harness, PASS, fake_visual
from test_pipeline import temporary_workspace


def finding(code, **details):
    return {**PASS, "decision":"rework", "summary":"合成审片样本",
            "issues":[{"code":code, **details}]}


def set_up_shot(plan):
    plan.production_strategy="autonomous"
    plan.characters[0].name="小雨"
    plan.characters[1].name="阿林"
    plan.scenes[0].description="图书馆，傍晚，窗外夕阳，光线温暖，气氛安静。有一张小圆桌位于画面中央区域。"
    shot=plan.shots[0]
    shot.workflow_kind="image_to_video"
    shot.framing="近景，小雨看向右侧的阿林"
    shot.action="小雨把钥匙交给阿林"
    shot.positive_prompt="与阿林同框"
    shot.characters[0].pose="身子微微向前倾，靠近阿林。，抿嘴微笑。，轻轻拍了一下桌子或做出决定的手势。"
    approve_semantics(plan)
    return shot


class OpeningTests(unittest.TestCase):
    def test_old_signed_plan_and_redraw_share_one_view(self):
        plan=enable(facts_plan())
        shot=set_up_shot(plan)
        before=plan.model_dump()
        base=image_payload(Settings(),plan,shot,None,[])
        view=base["locked_cast"]
        self.assertNotIn("阿林",view["action"])
        self.assertIn("钥匙",view["action"])
        self.assertEqual(view["scene"]["description"],"图书馆，傍晚，窗外夕阳，光线温暖")
        note=repairs.image_prompt(plan,shot,"旧补丁，阿林同框",finding("extra_subject"))
        new=reference_prompt(plan,shot,note,[],stage="image_candidate")
        self.assertNotEqual(base["compiled_prompt"],new)
        for text in (base["compiled_prompt"],new):
            for forbidden in ("阿林","圆桌","拍了","旧补丁","气氛","做出"):
                self.assertNotIn(forbidden,text)
            for required in ("身子微微向前倾","看向画外右侧","朝向画外","抿嘴微笑","钥匙","共1人"):
                self.assertIn(required,text)
        self.assertEqual(plan.model_dump(),before)

    def test_timeline_stops_before_result_and_keeps_opening_state(self):
        for raw,expected in [
            ("愣在原地，随后慢慢放松。，从惊讶转为巨大的喜悦，嘴角上扬。","愣在原地，惊讶"),
            ("原本紧绷的表情瞬间松弛，忍不住笑出声","紧绷的表情"),
            ("低头，沉默两秒后抬头，目光坚定","低头"),
            ("手握水杯，然后开始喝水，喝完放下","手握水杯"),
            ("站立，逐渐变得开心","站立"),
            ("看向左侧，慢慢转身","看向左侧"),
            ("仅露肩部，背对镜头","仅露肩部，背对镜头"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(opening.static_pose(raw),expected)
                self.assertEqual(opening.static_pose(expected),expected)

    def test_words_inside_a_static_description_are_not_later_beats(self):
        for pose in ("站在最后一排，抬头看向前方", "坐在最后一个座位上，低头", "坐在开始放映的银幕前，双手抱膝",
                     "低头看着已经结束通话的手机", "双手举着刚完成的画作，面向镜头",
                     "站在缓缓流动的河边，双手插兜", "从窗口看到街道，双手扶窗"):
            with self.subTest(pose=pose):
                self.assertEqual(opening.static_pose(pose),pose)
        # A real change is still never drawn as if it had already happened.
        for raw,expected in [("慢慢走向门口",""), ("最后转身离开",""), ("他已经笑了起来",""),
                             ("坐着开始喝杯里的水","坐着"), ("眼神从惊讶转为喜悦","惊讶")]:
            with self.subTest(raw=raw):
                self.assertEqual(opening.static_pose(raw),expected)

    def test_normalized_transition_uses_original_words_not_the_matching_mask(self):
        plan=enable(facts_plan())
        shot=set_up_shot(plan)
        for raw,initial in [("表情从刚才的紧张转为放松","刚才的紧张"),
                            ("从坐在最后一排到站上讲台","坐在最后一排")]:
            with self.subTest(raw=raw):
                shot.characters[0].pose=raw
                opening.normalize_writer(plan)
                self.assertEqual(shot.characters[0].pose,initial)
                self.assertEqual(opening.static_pose(initial),initial)
                self.assertNotIn("□",image_payload(Settings(),plan,shot,None,[])["compiled_prompt"])

    def test_place_survives_furniture_words_and_any_clause_order(self):
        for raw,place,removed in [
            ("中央公园，清晨，薄雾阳光","中央公园",""),
            ("图书馆中央大厅，午后，自然光","图书馆中央大厅",""),
            ("办公桌前，夜晚，台灯光","办公桌前",""),
            ("沙发旁的客厅，夜晚，电视蓝光","沙发旁的客厅",""),
            ("角落里的旧书店，灯光昏黄。","角落里的旧书店",""),
            ("山顶背景下的古寺，云雾缭绕。","古寺",""),
            ("充满未来感的实验室，冷白灯光","充满未来感的实验室",""),
            ("深夜，废弃仓库","废弃仓库",""),
            ("傍晚，中央公园的长椅旁，路灯昏黄","中央公园",""),
            ("夕阳斜照，社区阅览室里有一张圆桌","社区阅览室","圆桌"),
            ("医院，三楼病房，深夜，两侧摆放着椅子","三楼病房","椅子"),
            ("教室内有一张讲台，午后","教室","讲台"),
            # A clause ending in a place can still be about a person.
            ("陈宇家，傍晚，母亲站在厨房","陈宇家，傍晚","母亲"),
            ("车站，深夜，两人坐在候车室","车站，深夜","两人"),
            # Regression cases that lost their place or light, or kept a cut-off word.
            ("次日清晨，北方林场家属院的红砖平房拆除现场。","北方林场家属院的红砖平房拆除现场",""),
            ("次日清晨，家属院废墟。薄雾笼罩，断壁残垣，推土机停在远处。光线清冷而柔和。","家属院废墟，薄雾笼罩","推土机"),
            ("昏暗的客厅，只有一盏暖黄色台灯照明。墙上挂着一面大镜子。窗外暴雨如注","台灯照明，窗外暴雨如注","镜子"),
            ("80年代厂庆露天广场（闪回）。工人们欢呼，年轻时的父亲和老邻居并肩站立。","厂庆露天广场","父亲"),
        ]:
            with self.subTest(raw=raw):
                short=opening.environment(raw)
                self.assertIn(place,short)
                if removed:self.assertNotIn(removed,short)
                self.assertEqual(opening.environment(short),short)
        self.assertEqual(opening.environment("傍晚的社区阅览室，夕阳斜照，形成光斑。室内有一张小圆桌和两把椅子，环境安静。"),
                         "傍晚的社区阅览室，夕阳斜照，形成光斑")

    def test_generator_and_reviewer_receive_the_same_place(self):
        plan=enable(facts_plan())
        shot=set_up_shot(plan)
        plan.scenes[0].description="图书馆中央大厅，午后，自然光。摆放着多张长桌。"
        payload=image_payload(Settings(),plan,shot,None,[])
        for text in (payload["compiled_prompt"],payload["locked_cast"]["scene"]["description"],
                     scene_description(plan,shot),
                     reference_prompt(plan,shot,"返工",[],stage="image_candidate")):
            self.assertIn("图书馆中央大厅，午后，自然光",text)
            self.assertNotIn("长桌",text)

    def test_normalization_keeps_the_written_scene(self):
        plan=enable(facts_plan())
        shot=set_up_shot(plan)
        written=plan.scenes[0].description
        opening.normalize_writer(plan)
        self.assertEqual(plan.scenes[0].description,written)
        self.assertNotIn("拍了",shot.characters[0].pose)
        self.assertNotIn("圆桌",image_payload(Settings(),plan,shot,None,[])["compiled_prompt"])

    def test_shared_scene_does_not_remove_visible_layout_or_pair(self):
        plan=enable(facts_plan())
        shot=set_up_shot(plan)
        shot.characters.append(ShotCharacter(character_id="outside",pose="看向小雨"))
        shot.framing="双人中景，小雨与阿林隔着小圆桌相对"
        self.assertNotIn("圆桌",scene_description(plan,shot))
        text=reference_prompt(plan,shot,"",[])
        self.assertIn(shot.framing,text)
        self.assertIn("靠近阿林",text)
        self.assertNotIn("画面中央",text)

    def test_alias_and_count_conflict_removed_without_changing_reference_numbers(self):
        plan=enable(facts_plan())
        shot=set_up_shot(plan)
        plan.story_facts.entities[1].aliases=["林老师"]
        shot.framing="双人中景，小雨看向左边的林老师"
        text=reference_prompt(plan,shot,"",[])
        self.assertIn("单人中景，小雨看向画外左边",text)
        self.assertNotIn("林老师",text)
        self.assertEqual(opening.offscreen("Picture 1，望向P",["P"]),"Picture 1，望向画外")

    def test_motion_uses_only_interval_and_distinct_samples(self):
        plan=facts_plan()
        shot=plan.shots[0]
        d=Mock()
        d.report={"stage_results":{"s1":{"image":{"assessment":"a"}}}}
        d.store.assessment.return_value={"status":"accepted_agent","evidence":{"verdict":PASS}}
        d.redraw_after_video={}
        def retry(start,end,*,extra=False):
            v=finding("motion_drift",at_seconds=start,end_seconds=end,expected="不匹配原文的同义转述")
            if extra:v["issues"].append({"code":"distortion"})
            evidence={"verdict":v,"frames":[{"role":"result","relative_at":t} for t in (0,.5,.5,1,2)]}
            return repairs.retry(d,plan,shot,"video",[(0,"jid",evidence,None)])
        self.assertTrue(retry(.5,1))
        for start,end in [(0,2),(.4,.6),(None,2),(.1,None),(1,.5)]:
            self.assertFalse(retry(start,end))
        self.assertFalse(retry(0,2,extra=True))
        self.assertFalse(d.redraw_after_video)
        d.store.assessment.return_value={"status":"accepted_defective","evidence":{"verdict":finding("wrong_state")}}
        d.store.get.return_value={"payload":{}}
        self.assertFalse(retry(0,2))
        self.assertIn("s1",d.redraw_after_video)

    def test_fallback_cannot_be_promoted_or_downgraded(self):
        verdict=finding("extra_subject",noncritical=True)
        self.assertEqual(fallback_severity(verdict),"critical")
        self.assertEqual(fallback_severity(finding("distortion",noncritical=True)),"minor")
        self.assertEqual(fallback_severity({}),"unverified")
        legacy={"status":"accepted_defective","actor":"agent","binding":{"scope":"image_fallback"},
                "evidence":{"automatic_fallback":True,"reason":"legacy","verdict":verdict}}
        validate_adoption(legacy)
        with self.assertRaises(AgentError):validate_adoption(legacy,automatic=True)
        for patch in ({"fallback_severity":"minor"},{"requires_review":False}):
            bad=copy.deepcopy(legacy)
            bad["evidence"].update(patch)
            with self.assertRaises(AgentError):validate_adoption(bad)

    def test_improvement_requires_an_actual_resolution(self):
        before=finding("extra_subject")
        self.assertFalse(repairs.improved(before,finding("distortion")))
        self.assertFalse(repairs.improved(before,{**before,"issues":[]}))
        self.assertTrue(repairs.improved({**before,"issues":[*before["issues"],{"code":"distortion"}]},before))


class RepairFlowTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(forbid_inference())
        self.h=Harness(Path(self.enterContext(temporary_workspace())))
        self.addCleanup(self.h.close)
        self.shot=set_up_shot(self.h.plan)
        self.script={}
        self.seen=[]
        def review(context,frames,refs):
            stage=context["stage"]
            if context["requirements"]["shot_id"]=="s1" and stage in self.script:
                self.seen.append(context)
                if self.script[stage]:
                    return fake_visual(context,self.script[stage].pop(0))
            return self.h.review(context,frames,refs)
        self.h.d.review_provider=review

    def jobs(self,kind):
        return [r[0] for r in self.h.p.store.db.execute(
            "SELECT job_id FROM jobs WHERE logical_id='s1' AND kind=?",(kind,))]

    def test_identical_retry_costs_nothing_and_critical_warning_survives_resume(self):
        h=self.h
        self.script["image"]=[finding("extra_subject") for _ in range(3)]
        self.assertEqual(h.run()["result_state"],"delivered_with_defects")
        report=read_json(h.d.directory/"state.json")
        self.assertEqual(len(self.jobs("image_candidate")),1)
        self.assertEqual(report["budget"]["reserved"]["repair"],1)
        self.assertEqual(len(self.seen),2)
        for request in self.seen:
            req=request["requirements"]
            self.assertNotIn("阿林",req["characters"][0]["pose"])
            self.assertNotIn("圆桌",req["cast"]["scene"]["description"])
            self.assertNotIn("阿林",req["cast"]["framing"])
        attempt,=report["repair_attempts"].values()
        self.assertEqual(attempt["remaining"],["extra_subject"])
        self.assertFalse(attempt["adopted"])
        self.assertEqual(set(attempt["changed_fields"]),{"prompt_digest","seed"})
        self.assertEqual(report["repair_summary"]["attempts"],1)
        warning=report["shot_warnings"]["s1"]["image"]
        self.assertEqual(warning["job_id"],self.jobs("image")[0])
        self.assertEqual(warning["severity"],"critical")
        problem,=report["remaining_problems"]
        self.assertEqual(problem["evidence"],warning)
        self.assertEqual(problem["objects"],["s1"])
        review,=review_queue(h.root,h.p.store,h.d.production_settings,h.d.plan,report)
        self.assertFalse(review["can_decide"] or review["blocking"])
        self.assertEqual(review["code"],problem["code"])
        from manju_agent.workbench import Workbench
        snapshot=Workbench(h.root).snapshot()
        self.assertTrue(snapshot["director_current"] and snapshot["output"])
        task,=snapshot["recovery_tasks"]
        item,=snapshot["human_reviews"]
        self.assertEqual(task["action"],"review-warning")
        self.assertEqual(task["review_id"],item["review_id"])
        self.assertEqual(snapshot["next_action"],"make")
        self.assertEqual(snapshot["shots"][0]["warnings"]["image"],warning)
        for saved in (read_json(h.d.directory/"delivery.json")["director"],status(h.p.store,h.plan.project_id)):
            self.assertEqual(saved["repair_attempts"],report["repair_attempts"])
        before=len(h.generations)
        h.run()
        self.assertEqual(len(h.generations),before)
        self.assertEqual(h.d.report["repair_summary"]["attempts"],0)
        self.assertFalse(h.d.report["repair_attempts"])
        self.assertEqual(h.d.report["budget"]["reserved"]["repair"],1)
        self.assertNotEqual(h.d.report["run_id"],report["run_id"])
        self.assertEqual(h.d.report["shot_warnings"]["s1"]["image"]["code"],"extra_subject")

    def test_duplicate_compiled_text_blocked_even_if_raw_note_differs(self):
        h=self.h
        h.run(keyframes_only=True)
        base=self.jobs("image")[0]
        from unittest.mock import patch
        text=h.p.store.get(base)["payload"]["compiled_prompt"]
        with patch("manju_agent.director.reference_prompt",return_value=text):
            result=asyncio.run(h.d.repaired_image(h.p,h.d.plan,h.d.plan.shots[0],base,None,[],2,
                                                   finding("extra_subject"),previous=base))
        self.assertIsNone(result)
        self.assertFalse(self.jobs("image_candidate"))
        self.assertEqual(h.d.budget.snapshot()["reserved"]["repair"],0)

    def test_generation_failure_has_a_durable_entry_without_a_fake_recheck(self):
        h=self.h
        self.script["image"]=[finding("extra_subject")]
        base=h.p.image_provider
        def fail_redraw(shot,directory):
            if "仅绘制这一位" in shot.positive_prompt:
                raise AgentError("injected invalid candidate",code="invalid_visual_media")
            return base(shot,directory)
        h.p.image_provider=fail_redraw
        h.run(keyframes_only=True)
        report=read_json(h.d.directory/"state.json")
        attempt,=report["repair_attempts"].values()
        self.assertEqual(attempt["outcome"],"generation_failed")
        self.assertNotIn("candidate_assessment",attempt)
        self.assertEqual(report["repair_summary"]["passed_recheck"],0)
        self.assertEqual(report["remaining_problems"][0]["code"],"extra_subject")

    def test_changed_code_rebuilds_from_base_and_adopts_only_verified_improvement(self):
        h=self.h
        self.script["image"]=[finding("extra_subject"),finding("distortion"),PASS]
        self.assertEqual(h.run()["result_state"],"delivered")
        first,second=h.d.report["repair_attempts"].values()
        self.assertEqual(first["newly_reported"],["distortion"])
        self.assertFalse(first["adopted"])
        self.assertEqual(second["previous_job"],first["candidate_job"])
        self.assertEqual(second["outcome"],"verified")
        self.assertTrue(second["adopted"])
        payload=h.p.store.get(second["candidate_job"])["payload"]
        self.assertEqual(payload["repair_basis_job"],self.jobs("image")[0])
        self.assertNotIn("仅绘制这一位",payload["compiled_prompt"])
        self.assertIn("肢体结构",payload["compiled_prompt"])
        self.assertFalse(h.d.report["remaining_problems"])

    def test_zero_second_drift_no_video_retry_with_accepted_image(self):
        h=self.h
        self.script["video"]=[finding("motion_drift",at_seconds=0.,end_seconds=2.)]
        self.assertEqual(h.dynamic()["result_state"],"delivered_with_defects")
        self.assertFalse(self.jobs("video_candidate"))
        self.assertFalse(self.jobs("image_candidate"))
        self.assertEqual(len(h.posts),2)
        warning=h.d.report["shot_warnings"]["s1"]["video"]
        self.assertEqual((warning["origin"],warning["route"]),("first_frame","stop"))
        self.assertEqual(warning["issues"][0]["at_seconds"],0)
        self.assertEqual(h.d.report["repair_summary"]["attempts"],0)

    def test_motion_paraphrase_can_repair_video_and_clear_warning(self):
        h=self.h
        self.script["video"]=[finding("motion_drift",at_seconds=.1,end_seconds=4.,expected="同义转述"),PASS]
        self.assertEqual(h.dynamic()["result_state"],"delivered")
        self.assertEqual(len(self.jobs("video_candidate")),1)
        attempt,=h.d.report["repair_attempts"].values()
        self.assertEqual(attempt["origin"],"in_motion")
        self.assertEqual(attempt["outcome"],"verified")
        self.assertEqual(attempt["no_longer_reported"],["motion_drift"])
        self.assertTrue(attempt["adopted"])
        self.assertFalse(h.d.report["remaining_problems"])

    def test_zero_second_defective_opening_replaces_pair_without_video_candidate(self):
        h=self.h
        self.script["image"]=[{**finding("wrong_state"),"decision":"uncertain"},PASS]
        self.script["video"]=[finding("motion_drift",at_seconds=0.,end_seconds=2.),PASS]
        self.assertEqual(h.dynamic()["result_state"],"delivered")
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(len(self.jobs("video")),2)
        still,=self.jobs("image_candidate")
        self.assertEqual(h.d.report["stage_results"]["s1"]["image"]["job_id"],still)
        self.assertEqual(h.d.report["repair_attempts"][still]["outcome"],"verified")
        self.assertEqual(h.d.report["repair_summary"]["adopted"],2)
        self.assertFalse(h.d.report["remaining_problems"])

    def test_unusable_reshoot_instruction_keeps_the_original_pair(self):
        h=self.h
        self.script["image"]=[{**finding("wrong_state"),"decision":"uncertain"},PASS]
        self.script["video"]=[finding("motion_drift",at_seconds=0.,end_seconds=2.)]
        original,written=h.d.original_call,[]
        def write(**kwargs):
            reply=original(**kwargs)
            if "Rewrite a single continuous H3" in str(kwargs["messages"][0]["content"]):
                written.append(1)
                if len(written)>len(h.plan.shots):
                    reply["output"]["choices"][0]["message"]["content"]="not JSON"
            return reply
        h.d.original_call=write
        self.assertEqual(h.dynamic()["result_state"],"delivered_with_defects")
        # Exactly one requested reshoot, no second rewrite after its rejection.
        self.assertEqual(len(written),len(h.plan.shots)+1)
        self.assertEqual(len(self.jobs("video")),1)  # s1 only: no replacement was dispatched
        self.assertEqual(h.d.report["repair_summary"]["adopted"],0)
        self.assertEqual(h.d.report["fallback_shots"],[])

    def test_unimproved_pair_restores_both_warnings_and_original_jobs(self):
        h=self.h
        self.script["image"]=[{**finding("wrong_state"),"decision":"uncertain"},PASS]
        self.script["video"]=[finding("motion_drift",at_seconds=0.,end_seconds=2.) for _ in range(2)]
        self.assertEqual(h.dynamic()["result_state"],"delivered_with_defects")
        self.assertFalse(self.jobs("video_candidate"))
        self.assertEqual(h.d.report["repair_summary"]["adopted"],0)
        self.assertEqual(len(h.d.report["remaining_problems"]),2)
        warnings=h.d.report["shot_warnings"]["s1"]
        for stage in ("image","video"):
            self.assertEqual(warnings[stage]["job_id"],h.d.report["stage_results"]["s1"][stage]["job_id"])
        self.assertIn("补拍未改善",warnings["video"]["summary"])
