"""Resolve evidence against exact source text without trusting model offsets."""
import copy
import hashlib
import re
from .diagnostics import fail
from .util import digest, file_hash, read_json, write_json

POLICY = "source-evidence-v1"


def source_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def occurrences(source, quote):
    """Exact spans, including repeated dialogue with different speakers."""
    result=[];start=source.find(quote)
    while start>=0:
        result.append([start,start+len(quote)])
        start=source.find(quote,start+1)
    return result


def exact(source, value):
    start,end,quote=(value.get(k) for k in ("start","end","quote"))
    return (type(start) is int and type(end) is int and isinstance(quote,str)
            and 0<=start<end<=len(source) and source[start:end]==quote)


def align(value, source, overrides=None):
    """Align a derived copy, leaving the original response and source intact.

    Edge omissions require a unique verbatim remainder. Internal omissions
    retain all intervening source words for the independent semantic reviewer.
    """
    result=copy.deepcopy(value);overrides=overrides or {};used=set()
    ellipsis=r"(?:\.{3,}|…+)"
    report={"policy":POLICY,"source_sha256":source_sha(source),"payload_sha256":digest(value),
            "checked":0,"changes":[],"unresolved":[]}
    def walk(item,path,context=""):
        if isinstance(item,dict):
            if {"start","end","quote"}<=set(item):
                report["checked"]+=1;before={k:item[k] for k in ("start","end","quote")}
                replacement=None;reason=None
                if path in overrides:
                    used.add(path);replacement=overrides[path];reason="explicit_source_override"
                    if not isinstance(replacement,dict) or set(replacement)!={"start","end","quote"} or not exact(source,replacement):
                        fail("story_evidence_override_invalid","人工定位必须为实际原文的精确片段",objects=[path])
                elif not re.sub(ellipsis,"",before["quote"]).strip():
                    report["unresolved"].append({"path":path,"code":"quote_not_exact_or_unsafe_abbreviation","quote":before["quote"],"original":before});return
                elif exact(source,before):return
                else:
                    quote=before["quote"];hits=occurrences(source,quote)
                    if len(hits)==1:
                        replacement={"start":hits[0][0],"end":hits[0][1],"quote":quote};reason="unique_exact_quote"
                    elif len(hits)>1:
                        # A repeated quote needs a unique contextual match. Ties
                        # cannot bind an event to a particular speaker or scene.
                        def nearby(span):
                            left=source.rfind("\n",0,span[0])+1
                            right=source.find("\n",span[1])
                            line=source[left:] if right<0 else source[left:right]
                            return sum(word in line for word in context.split() if len(word)>1 and word not in quote)
                        scores=[nearby(span) for span in hits]
                        best=max(scores)
                        if scores.count(best)!=1:
                            report["unresolved"].append({"path":path,"code":"ambiguous_quote",
                                "candidate_spans":hits,"quote":quote,"original":before})
                            return
                        start,end=hits[scores.index(best)]
                        replacement={"start":start,"end":end,"quote":quote}
                        reason="repeated_exact_quote"
                    else:
                        text=quote.strip()
                        trimmed=re.sub(rf"^{ellipsis}|{ellipsis}$","",text).strip()
                        edge=trimmed!=text
                        fragments=[trimmed] if edge else [part.strip() for part in re.split(ellipsis,text)]
                        spans=[occurrences(source,part) for part in fragments if part]
                        safe=((edge or len(fragments)>1) and all(fragments) and all(len(s)==1 for s in spans))
                        ordered=[s[0] for s in spans] if safe else []
                        safe=safe and all(a[1]<=b[0] for a,b in zip(ordered,ordered[1:]))
                        if safe:
                            start,end=ordered[0][0],ordered[-1][1]
                            expanded=source[start:end]
                            safe=end-start<=2000 and "\n" not in expanded and "\r" not in expanded
                            if safe:
                                replacement={"start":start,"end":end,"quote":expanded}
                                reason="trimmed_unique_edge_ellipsis" if edge else "expanded_exact_fragments_with_omitted_source_retained"
                        if not replacement:
                            report["unresolved"].append({"path":path,"code":"quote_not_exact_or_unsafe_abbreviation","quote":quote,"original":before});return
                item.update(replacement)
                if before!=replacement:report["changes"].append({"path":path,"reason":reason,"before":before,"after":replacement})
                return
            if (path.endswith(".continuity") and item.get("time_transition") in ("cut","continuous")
                    and item.get("transition_evidence") is not None):
                report["changes"].append({"path":path+".transition_evidence","reason":"no_time_jump",
                                          "before":item["transition_evidence"],"after":None})
                item["transition_evidence"]=None
            hints=" ".join(v for k,v in item.items() if k in ("name","text","speaker_id","note","description") and isinstance(v,str))
            for key,child in item.items():walk(child,f"{path}.{key}" if path else key,context+" "+hints)
        elif isinstance(item,list):
            for index,child in enumerate(item):walk(child,f"{path}.{index}",context)
    walk(result,"")
    if set(overrides)-used:
        fail("story_evidence_override_unknown","原文定位文件引用了不存在的证据字段",objects=sorted(set(overrides)-used))
    report["complete"]=not report["unresolved"]
    return result,report


def resolve(directory, stage, value, source):
    overrides={};override_path=directory/(stage+"-evidence-overrides.json")
    response_path=directory/(stage+"-response.json")
    if override_path.is_file():
        supplied=read_json(override_path)
        if supplied.get("source_sha256")!=source_sha(source) or supplied.get("response_sha256")!=file_hash(response_path):
            fail("story_evidence_override_stale","原文或模型返回已变化，已有定位修正不能沿用",objects=[str(override_path)])
        overrides=supplied.get("evidence",{})
        if not isinstance(overrides,dict):fail("story_evidence_override_invalid","原文定位文件格式无效")
    result,report=align(value,source,overrides)
    report.update(stage=stage,response_sha256=file_hash(response_path))
    if overrides:report["override_file"]={"path":str(override_path),"sha256":file_hash(override_path)}
    target=directory/(stage+"-evidence-alignment.json")
    if target.is_file():
        old=read_json(target)
        if old!=report:write_json(directory/"evidence-history"/(stage+"-"+digest(old)[:16]+".json"),old)
    write_json(target,report)
    if not report["complete"]:
        first=report["unresolved"][0]
        reason="引文在原文重复出现，需明确定位" if first["code"]=="ambiguous_quote" else "引文含改写或无法安全展开，需补原文片段"
        fail("story_evidence_resolution_required",f"{reason}：{first['path']}；共{len(report['unresolved'])}项，已保留定位报告",
             objects=[v["path"] for v in report["unresolved"]],actions=["inspect_evidence","edit_story_evidence"],
             evidence={"alignment_report":str(target),"unresolved":report["unresolved"]})
    return result


def normalize_outfits(directory, value):
    """Coalesce equal declarations, retaining all evidence for semantic review.

    Different descriptions, states, entities, IDs, or provenance bases are
    never selected or reconciled here; strict fact validation still blocks
    those duplicate IDs. Equal text is not proof that its evidence supports it.
    """
    result=copy.deepcopy(value)
    seen={};outfits=[];changes=[]
    for index,item in enumerate(result.get("outfits",[])):
        key=(item["entity_id"],item["outfit_id"])
        previous=seen.get(key)
        if previous is None:
            seen[key]=(index,item);outfits.append(item);continue
        original_index,kept=previous
        same=({k:v for k,v in kept.items() if k!="provenance"}
              =={k:v for k,v in item.items() if k!="provenance"}
              and kept["provenance"]["basis"]==item["provenance"]["basis"])
        if not same:
            outfits.append(item);continue
        before=copy.deepcopy(kept)
        for evidence in item["provenance"]["evidence"]:
            if evidence not in kept["provenance"]["evidence"]:
                kept["provenance"]["evidence"].append(evidence)
        notes=[kept["provenance"]["note"],item["provenance"]["note"]]
        kept["provenance"]["note"]="\n".join(dict.fromkeys(note for note in notes if note))
        changes.append({"reason":"identical_outfit_declaration","kept_index":original_index,
                        "duplicate_index":index,"before":before,"duplicate":item,"after":copy.deepcopy(kept)})
    result["outfits"]=outfits
    report={"policy":"identical-outfit-declaration-v1","input_sha256":digest(value),
            "output_sha256":digest(result),"changes":changes,"semantic_review":"still_required"}
    target=directory/"story-facts-normalization.json"
    if target.is_file():
        old=read_json(target)
        if old!=report:write_json(directory/"evidence-history"/("normalization-"+digest(old)[:16]+".json"),old)
    write_json(target,report)
    return result
