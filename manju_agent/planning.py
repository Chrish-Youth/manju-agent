"""Provider boundaries: untrusted models cannot write operational state."""
from .diagnostics import fail


def provider_schema(model, *, exclude=()):
    source = model.model_json_schema()
    defs = source.get("$defs", {})
    if "Evidence" in defs:
        for key in ("start","end"):
            defs["Evidence"]["properties"].pop(key,None)
    def expand(node):
        if "$ref" in node: return expand(defs[node["$ref"].rsplit("/",1)[-1]])
        result = {k:v for k,v in node.items() if k not in {"$defs","default","title","properties","required","items"}}
        if node.get("type") == "object":
            props = node.get("properties", {})
            result.update(properties={k:expand(v) for k,v in props.items()}, required=list(props), additionalProperties=False)
        if "items" in node: result["items"] = expand(node["items"])
        if "anyOf" in node: result["anyOf"] = [expand(n) for n in node["anyOf"]]
        return result
    for key in exclude: source["properties"].pop(key, None)
    return expand(source)


def validate_writer_output(value, schema):
    """Reject extra fields even in json_object mode. Pydantic legacy permissiveness stays local."""
    def check(v, s, path):
        if isinstance(v,dict) and "anyOf" in s:
            s=next((option for option in s["anyOf"] if option.get("type")=="object"),s)
        if isinstance(v, dict) and s.get("type") == "object":
            allowed = s.get("properties", {})
            if set(allowed)=={"quote"}:
                allowed={**allowed,"start":{},"end":{}}  # Legacy receipts.
            if "outfits" in allowed and "scene_id" in allowed:
                allowed={**allowed,"visible_characters":{}}
            if set(v) - set(allowed):
                fail("planning_operational_field", "模型输出了未授权的素材/运行字段或未知字段", objects=[path], evidence={"fields":sorted(set(v)-set(allowed))})
            for key, child in v.items(): check(child, allowed[key], path+"."+key)
        elif isinstance(v,list) and "items" in s:
            for index, child in enumerate(v): check(child, s["items"], f"{path}[{index}]")
    check(value, schema, "output")


def review_compiled_prompt(client, prompt, context, directory):
    from .story import SemanticReview
    from .util import digest, write_json
    from .media import artifact
    import json
    schema = provider_schema(SemanticReview, exclude={"requirements_hash","actor","model","policy"})
    client.ready("story")
    value, _ = client.structured_stage(directory,"compiled-prompt-review","审查编译后的生成提示词是否与输入人物身份、服装状态、场景、道具、动作、原声策略和实际参考编号/用途矛盾。不得因格式检查通过判定语义通过。不得改核心剧情或身份。问题 blocked；无法判断 uncertain；无发现问题 pass。返回 JSON："+json.dumps(schema,ensure_ascii=False),json.dumps({"prompt":prompt,"requirements":context},ensure_ascii=False),schema)
    validate_writer_output(value,schema)
    review = SemanticReview.model_validate(value|{"requirements_hash":digest([prompt,context]),"actor":"cloud_reviewer","model":client.settings.llm_model,"policy":"compiled-semantics-v1"})
    path=directory/"review.json";write_json(path,review.model_dump())
    if review.decision != "pass":
        fail("compiled_prompt_semantics","编译提示词语义审查未通过",category="review_inconclusive",evidence=review.model_dump())
    return {"path":str(path),"review":review.model_dump(),"files":[artifact(path)]}
