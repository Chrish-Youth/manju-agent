"""Repair derived writer candidates only. Provider receipts are immutable."""
from copy import deepcopy

from pydantic import ValidationError

from .diagnostics import fail
from .models import Plan
from .planning import validate_writer_output
from .planning_repair import REPAIR_CALL
from .util import AgentError, digest, file_hash, read_json, write_json


def read_writer(client, directory, prompt, user, schema, *, retry_unknown, allow_completion):
    stage = "shot-plan"
    try:
        data, saved = client.structured_stage(directory, stage, prompt, user, schema, retry_unknown=retry_unknown)
    except AgentError as exc:
        if exc.problem["code"] not in {"planning_truncated", "planning_invalid_json"} or not allow_completion:
            raise
        # Never parse, concatenate or continue a partial document. A fresh
        # whole episode must cover the same frozen facts within the same cap.
        origin = file_hash(directory / "shot-plan-response.json")
        stage = "shot-plan-complete"
        instruction = (
            "\n前次输出不完整，禁止续写。按同一冻结故事事实重新生成一份完整 JSON，"
            "从第一镜到末镜覆盖全部事件与对白，保持人物、服装、道具归属和时间顺序。"
            "精简重复描述，不得缺省必需字段、删减事件、改变身份或省略证据。"
            f"本次输出上限为 {client.settings.shot_plan_max_tokens} tokens。原回执摘要 {origin}"
        )
        token = REPAIR_CALL.set(True)
        try:
            data, saved = client.structured_stage(directory, stage, prompt + instruction, user, schema,
                                                 retry_unknown=retry_unknown)
        finally:
            REPAIR_CALL.reset(token)
    return data, saved, stage


def _array(value):
    return value if isinstance(value, list) else []


def _map(value):
    return value if isinstance(value, dict) else {}


def reference_issues(data, facts):
    """Find bad foreign keys before Plan.references stops at the first error."""
    issues = []
    characters = {c.get("character_id"): c for c in _array(data.get("characters"))
                  if isinstance(c, dict) and isinstance(c.get("character_id"), str)}
    entities = {e.entity_id:e for e in facts.entities}
    people = {e.entity_id: e.name for e in facts.entities if e.entity_id in characters}
    clothes = {(o.entity_id, o.outfit_id): o for o in facts.outfits}
    def declared(table, key):
        return {v[key] for v in _array(data.get(table)) if isinstance(v,dict) and isinstance(v.get(key),str)}
    explicit_scenes = {s.scene_id for s in facts.scenes if s.provenance.basis=="explicit"}
    scene_ids = declared("scenes", "scene_id")
    line_ids = declared("dialogue", "line_id")
    scenes = {s.scene_id: s.description for s in facts.scenes if s.scene_id in scene_ids}
    props = {p.prop_id: p.description for p in facts.props}
    lines = {l.line_id: l for l in facts.dialogue if l.line_id in line_ids}

    def add(owner, field, old, path, options, *, proof=None, related=()):
        if not isinstance(old,str) or old in options:
            return
        issues.append({"object":owner,"field":field,"before":old,"path":list(path),
                       "related":[list(p) for p in related], "options":options,
                       "proven":proof if proof in options else None})

    for i, line in enumerate(_array(data.get("dialogue"))):
        row = _map(line)
        lid = row.get("line_id")
        if not isinstance(lid,str) or lid not in lines:
            continue
        fact = lines[lid]
        if fact.text == row.get("text") and fact.delivery == row.get("delivery","on_screen"):
            add(lid,"speaker_id",row.get("speaker_id"),("dialogue",i,"speaker_id"),people,
                proof=fact.speaker_id if fact.provenance.basis=="explicit" else None)
    for index, shot in enumerate(_array(data.get("shots"))):
        shot = _map(shot)
        sid = shot.get("shot_id")
        if not isinstance(sid,str):
            continue
        base = ("shots",index)
        ct = _map(shot.get("continuity"))
        start,end = (_map(ct.get(side)) for side in ("start","end"))
        scene = start.get("scene_id")
        add(sid,"scene_id",shot.get("scene_id"),base+("scene_id",),scenes,
            proof=scene if isinstance(scene,str) and scene in explicit_scenes and scene==end.get("scene_id") else None)
        for field,options in (("dialogue_ids",{k:v.text for k,v in lines.items()}),("prop_ids",props)):
            for n,old in enumerate(_array(shot.get(field))):
                add(sid,field,old,base+(field,n),options)
        for n, item in enumerate(_array(shot.get("characters"))):
            item = _map(item)
            cid = item.get("character_id")
            if not isinstance(cid,str):
                continue
            path = base+("characters",n)
            if cid not in people:
                add(sid,"character_id",cid,path+("character_id",),people)
                continue
            old = item.get("outfit_id")
            if not isinstance(old,str) or not old:
                continue
            declared_ids = {o.get("outfit_id") for o in _array(characters[cid].get("outfits"))
                            if isinstance(o,dict) and isinstance(o.get("outfit_id"),str)}
            options = {oid:f"{o.description} · {o.state}" for (c,oid),o in clothes.items()
                       if c==cid and oid in declared_ids}
            a,b = (_map(st.get("outfits")).get(cid) for st in (start,end))
            # Neither name similarity nor a singleton wardrobe proves an ID.
            # A conflicting ownership or an in-shot costume change needs a person.
            proven = (isinstance(a,str) and a==b and a in options
                      and entities[cid].provenance.basis!="ambiguous"
                      and clothes[cid,a].provenance.basis=="explicit"
                      and not any(oid==old and c!=cid for c,oid in clothes)
                      and not any(_map(x).get("field")=="outfit" and x.get("target_id")==cid
                                  for x in _array(ct.get("changes"))))
            related = [base+("continuity",side,"outfits",cid)
                       for side,value in (("start",a),("end",b)) if value==old]
            add(sid,"outfit_id",old,path+("outfit_id",),options,proof=a if proven else None,related=related)
            if old not in options:
                issues[-1].update(character_id=cid,character_name=people[cid],
                                  conflict="missing_fact" if old in declared_ids else "missing_reference",
                                  evidence={oid:clothes[cid,oid].provenance.model_dump() for oid in options})
                if old in declared_ids:
                    # Replacing a foreign key cannot legalize an invented definition.
                    issues[-1]["proven"]=None
                    issues[-1]["options"]={}
    return issues


def selection(review, choices):
    required = {str(n): item for n,item in enumerate(review["issues"]) if not item["proven"]}
    if (not isinstance(choices,dict) or set(choices)!=set(required)
            or any(not isinstance(value,str) or value not in required[n]["options"] for n,value in choices.items())):
        raise AgentError("请逐项确认当前分镜引用，仅可选择冻结事实中已声明的对象")
    return {"actor":"user","scope":digest(review),"choices":choices}


def verify_selection(store, jid, path):
    """The editable draft directory cannot supply a user action on its own."""
    if not path.is_file():
        return
    with store.lock:
        row=store.db.execute("SELECT json_extract(detail,'$.selection_sha256') FROM events WHERE job_id=? "
                             "AND json_extract(detail,'$.type')='planning_reference_selection' "
                             "AND json_extract(detail,'$.actor')='user' ORDER BY event_id DESC LIMIT 1",(jid,)).fetchone()
    if not row or row[0]!=file_hash(path):
        fail("planning_reference_stale","分镜选择与本次确认记录不符，请重新核对。")


def _proof(directory,stage,facts,issues):
    return {"stage":stage, "response_sha256":file_hash(directory/(stage+"-response.json")),
            "facts_response_sha256":file_hash(directory/"story-facts-response.json"),
            "source_sha256":facts.source_sha256, "facts_hash":digest(facts.model_dump()), "issues":issues}


def validated_plan(directory, stage, data, schema, facts):
    validate_writer_output(data,schema)
    if not isinstance(data,dict):
        fail("planning_invalid_json","分镜需要完整的 JSON 对象，已保留原回执")
    issues = reference_issues(data,facts)
    candidate = deepcopy(data)
    if issues:
        proof = _proof(directory,stage,facts,issues)
        write_json(directory/"reference-review.json",proof)
        if any(not i["options"] for i in issues):
            fail("planning_reference_missing_fact","分镜存在缺少冻结依据的引用。请先核实剧本或声明表，不能猜测或删除设定。",
                 objects=list(dict.fromkeys(i["object"] for i in issues)),actions=["inspect_reference_conflicts"],
                 evidence={"issues":issues,"scope":digest(proof)})
        decision = directory/"reference-selection.json"
        choices = {}
        if any(not item["proven"] for item in issues):
            if not decision.is_file():
                fail("planning_reference_ambiguous","分镜引用与冻结故事事实冲突，请逐项核对。未采用旧回执。",
                     objects=list(dict.fromkeys(i["object"] for i in issues)),actions=["resolve_references"],
                     evidence={"issues":issues,"scope":digest(proof)})
            record=read_json(decision)
            choices=record.get("choices")
            if record!=selection(proof,choices):
                fail("planning_reference_stale","原文、事实或回执已变更，旧选择失效")
        changes=[]
        for n,item in enumerate(issues):
            selected = item["proven"] or choices[str(n)]
            for path in (item["path"],*item["related"]):
                node=candidate
                for part in path[:-1]:
                    node=node[part]
                if node[path[-1]]!=item["before"]:
                    fail("planning_reference_stale","同一字段存在冲突，不能自动替换")
                node[path[-1]]=selected
                changes.append({"path":path,"before":item["before"],"after":selected,
                                "basis":"frozen_and_continuity" if item["proven"] else "user"})
        write_json(directory/("reference-candidate-"+digest([proof,choices])[:16]+".json"),
                   {"scope":digest(proof),"changes":changes,"semantic_review":"still_required"})
    validate_writer_output(candidate,schema)
    from .opening import normalize_writer
    try:
        return normalize_writer(Plan.model_validate({
            **candidate,
            "props": [{"prop_id": p.prop_id, "description": p.description} for p in facts.props],
            "story_facts": facts.model_dump(),
        }))
    except ValidationError as exc:
        errors=[{"path":".".join(map(str,e["loc"])) or "plan","message":e["msg"][:240]}
                for e in exc.errors(include_input=False,include_url=False)]
        fail("planning_invalid_structure","分镜结构或引用仍不合法，已保留原回执。"+errors[0]["message"],
             actions=["inspect_planning_candidate"],evidence={"errors":errors})


def reference_task(root, store, settings, project, *, decision=None):
    """Expose only the active unpublished draft. Recompute every selectable path."""
    from pathlib import Path
    import json
    from .aliyun import AliyunClient, generation_schema
    from .cli import planning_payload
    from .story import StoryFacts, validate_facts, source_hash
    if not project or project.plan_path:
        return None
    pid = project.project_id
    with store.lock:
        row = store.db.execute("""
            SELECT v.revision,v.path,j.job_id FROM revisions v
            JOIN revision_jobs r ON r.project_id=v.project_id AND r.revision=v.revision
            JOIN jobs j ON j.job_id=r.job_id WHERE v.project_id=? AND j.project_id=v.project_id
            AND j.kind='story' AND j.state='failed'""", (pid,)).fetchone()
        if not row:
            return None
        problem = store.db.execute("SELECT detail FROM problems WHERE job_id=? ORDER BY problem_id DESC LIMIT 1",
                                   (row["job_id"],)).fetchone()
    problem = json.loads(problem[0]) if problem else {}
    action={"planning_reference_ambiguous":"resolve_references",
            "planning_reference_missing_fact":"inspect_reference_conflicts"}.get(problem.get("code"))
    if not action or action not in problem.get("actions",[]):
        return None
    stale = "当前草稿、原文、模型或回执已改变，请核对后重新生成分镜。"
    story = Path(project.story_file).read_text(encoding="utf-8-sig")
    payload = planning_payload(settings, AliyunClient(settings.aliyun), pid, story, project.seconds,
                               project.aspect, project.production_strategy)
    revision = "draft-" + digest(payload)[:20]
    folder = root / "projects" / pid / "drafts" / revision
    target = folder / "plan.json"
    if (row["revision"]!=revision or store.get(row["job_id"])["payload"]!=payload
            or Path(row["path"]).resolve()!=target.resolve() or target.exists()
            or not folder.resolve().is_relative_to((root / "projects" / pid).resolve())
            or (folder/"story.txt").read_text(encoding="utf-8")!=story):
        raise AgentError(stale)
    facts = StoryFacts.model_validate(read_json(folder/"story-facts.json"))
    validate_facts(facts)
    proof = read_json(folder/"reference-review.json")
    stage = proof["stage"]
    if stage not in ("shot-plan","shot-plan-complete"):
        raise AgentError(stale)
    receipt = folder / (stage+"-response.json")
    saved = read_json(receipt)
    raw = json.loads(saved["text"])
    validate_writer_output(raw,generation_schema(facts))
    scope = digest(proof)
    if (saved.get("finish_reason")=="length" or scope!=problem["evidence"].get("scope")
            or facts.source_text!=story or facts.source_sha256!=source_hash(story)
            or proof!=_proof(folder,stage,facts,reference_issues(raw,facts))):
        raise AgentError(stale)
    task = {"project_id":pid, "scope":scope, "action":action, "issues":proof["issues"], "job_id":row["job_id"], "story":story}
    path = folder/"reference-selection.json"
    if path.exists():
        verify_selection(store,row["job_id"],path)
        previous = read_json(path)
        if previous!=selection(proof,previous["choices"]):
            raise AgentError(stale)
        task["submitted"] = True
    if decision is not None:
        if (action!="resolve_references" or path.exists() or set(decision)!={"project_id","scope","choices","confirm"}
                or decision["confirm"] is not True or decision["project_id"]!=pid or decision["scope"]!=scope):
            raise AgentError("分镜裁决已变更、重复或未确认，请刷新后逐项核对。")
        record = selection(proof,decision["choices"])
        write_json(path,record)
        store.event(row["job_id"],{"type":"planning_reference_selection","actor":"user","scope":scope,
                                  "selection_sha256":file_hash(path)})
    return task
