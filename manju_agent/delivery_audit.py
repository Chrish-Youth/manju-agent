"""CPU-only final-file audit. Timelines and durations do not prove speech content."""
import io
import re
from collections import Counter
from pathlib import Path
from PIL import Image,ImageChops,ImageStat
from .util import AgentError,read_json,write_json,digest
from .media import artifact

VERSION="delivery-audit-v1"


def approved_export(store, settings, plan, director):
    """Resolve the approved artifact, never a loose historical delivery path."""
    return delivery_status(store,settings,plan,director)[1]


def delivery_status(store, settings, plan, director, *, inputs=None):
    """Check the live snapshot once for both workbench status and delivery."""
    from .director import matches_snapshot
    if not matches_snapshot(store,settings,plan,director,inputs=inputs):
        return False, None
    if director.get("result_state") not in {"delivered","delivered_with_defects"}:
        return True, None
    return True, _check_export(store,settings,plan,director)


def _check_export(store, settings, plan, director):
    from .episode_limits import check_duration
    from .judgment import validate_adoption
    from .speech_audit import verified_delivery
    try:
        jid=director["delivery_job"]
        export=store.verified_job(jid,invalidate=False)
        if (not export or export["kind"]!="export" or export["project_id"]!=plan.project_id
                or export["payload"]["snapshot_hash"]!=director["snapshot_hash"]):
            return None
        result=export["result"]
        if result["path"] != result["files"][0]["path"] or (plan.dialogue and result.get("preview")):
            return None
        sha=result["files"][0]["sha256"]
        direct = export["payload"].get("edition") in {"direct","hd"}
        if not direct and not verified_delivery(store,export,director.get("speech_audit",{}),
                                                configured=bool(settings.quality.asr_model)):
            return None
        audit=director["delivery"]["delivery_audit"]
        evidence=audit["report"]
        if "disclosure" in evidence or director.get("run_id"):
            from .director_repair import disclosure
            expected=disclosure(director)
            warnings=[p for p in director.get("remaining_problems",[]) if p.get("category")=="delivery_warning"]
            if (evidence.get("disclosure")!=expected or warnings!=expected["items"]
                    or (export["payload"].get("edition")=="direct" and director.get("delivery_audit")!=evidence)
                    or bool(warnings)!=(director["result_state"]=="delivered_with_defects")):
                return None
        if (evidence.get("version")!=VERSION or evidence.get("status") not in {"technical_passed","needs_review"}
                or evidence["errors"] or evidence["inputs"][0]["sha256"]!=sha
                or artifact(Path(audit["path"]))["sha256"]!=audit["files"][0]["sha256"]
                or read_json(Path(audit["path"]))!=evidence):
            return None
        clips=[dict(c,shot_id=s.shot_id) for c,s in zip(export["payload"]["clips"],plan.shots,strict=True)]
        check_duration(settings.limits.max_project_seconds,clips)
        check_duration(settings.limits.max_project_seconds,clips,measured=evidence["metrics"]["duration"])
        if direct:
            # New exports depend on the actual clip jobs and the local audit only.
            return export if store.reusable(jid, invalidate=False) else None
        for shot in plan.shots:
            selection=director["stage_results"][shot.shot_id]["export"]
            accepted=store.assessment(selection["assessment"])
            if (selection.get("job_id")!=jid or selection.get("sha256")!=sha or not accepted
                    or accepted["status"] not in {"accepted_agent","accepted_manual","accepted_defective"}):
                return None
            # All segments share one verified export. Recheck their individual
            # bindings without hashing the whole film again for each shot.
            binding=accepted["binding"]
            if (binding["job_id"]!=jid or binding["output_sha256"]!=sha
                    or binding["input_hash"]!=export["input_hash"] or digest(binding)!=selection["assessment"]):
                return None
            if accepted["status"]=="accepted_manual" and not accepted.get("evidence",{}).get("human_review"):
                return None
            validate_adoption(accepted,automatic=accepted["status"]=="accepted_agent")
        return export
    except (AgentError,OSError,ValueError,TypeError,KeyError,IndexError):
        return None


def timelines(plan,timeline,*,no_voice=False):
    errors=[];warnings=[];clips=timeline["clips"];lines=timeline["dialogue"]
    expected=[s.shot_id for s in plan.shots];actual=[c["shot_id"] for c in clips]
    if actual!=expected:errors.append({"code":"shot_order_or_coverage","expected":expected,"actual":actual})
    offset=0;tol=2/timeline["fps"]
    for clip in clips:
        if abs(clip["start"]-offset)>tol or clip["duration"]<=0:errors.append({"code":"shot_gap_overlap","shot_id":clip["shot_id"]})
        offset+=clip["duration"]
    byid={line.line_id:line for line in plan.dialogue};counts=Counter(l["line_id"] for l in lines)
    if not no_voice and set(counts)!=set(byid):errors.append({"code":"dialogue_missing_or_extra","expected":list(byid),"actual":list(counts)})
    if any(n!=1 for n in counts.values()):errors.append({"code":"dialogue_duplicate","counts":dict(counts)})
    sequence=[lid for shot in plan.shots for lid in shot.dialogue_ids]
    if [l["line_id"] for l in lines]!=[lid for lid in sequence if lid in counts]:errors.append({"code":"dialogue_order"})
    for line in lines:
        original=byid.get(line["line_id"])
        if not original or line["text"]!=original.text:errors.append({"code":"dialogue_text","line_id":line["line_id"]})
        if not 0<=line["start"]<line["end"]<=offset+tol:errors.append({"code":"dialogue_time","line_id":line["line_id"]})
        if line.get("timing") in {"estimated_native","asr_aligned"}:
            clip = next((c for c in clips if c["shot_id"] == line.get("shot_id")), {})
            missing = (clip.get("audio_origin") == "static_fallback_audio_missing"
                       and line["timing"] == "estimated_native" and not clip.get("native_audio"))
            if missing:
                warnings.append({"code":"static_fallback_audio_missing","line_id":line["line_id"]})
            if (not missing and (clip.get("native_policy") != "wan_native" or not Path(clip.get("native_audio") or "").is_file())
                    or line["line_id"] not in next((s.dialogue_ids for s in plan.shots if s.shot_id == clip.get("shot_id")), [])
                    or line["start"] < clip["start"] or line["end"] > clip["start"] + clip["duration"] + tol):
                errors.append({"code":"native_dialogue_missing","line_id":line["line_id"]})
        elif not Path(line["audio_path"]).is_file():errors.append({"code":"dialogue_audio_missing","line_id":line["line_id"]})
    signatures=[(l.get("audio_path"),round(l["start"],3)) for l in lines]
    if len(signatures)!=len(set(signatures)):errors.append({"code":"duplicate_audio_placement"})
    if any(l.get("timing") == "estimated_native" for l in lines):
        warnings.append({"code":"native_subtitle_estimated","status":"not_checked","message":"原生对白字幕时间为估算，请试听核对。"})
    elif any(l.get("audio_path") for l in lines) and any(c.get("native_audio") for c in clips):warnings.append({"code":"native_joint_audio_and_tts","status":"not_checked","message":"H3音轨为联合混音；可能含人声，内容重复需识别或独立听审"})
    return {"status":"passed" if not errors else "failed","errors":errors,"warnings":warnings,"shot_order":actual,"dialogue_counts":dict(counts),"audio_content":"not_checked","lip_sync":"not_checked"}


def frame(media,path,at):
    # PNG stdout keeps this read-only for existing real files.
    import subprocess
    result=subprocess.run([str(media.ffmpeg),"-v","error","-ss",str(at),"-i",str(path),"-frames:v","1","-vf","scale=160:-2","-f","image2pipe","-vcodec","png","-"],capture_output=True,timeout=60)
    if result.returncode or not result.stdout:raise AgentError("成片顺序核对抽帧失败")
    return Image.open(io.BytesIO(result.stdout)).convert("RGB")


def audit(media,plan,output,directory,*,no_voice=False,black_min_seconds=.5,disclosure=None,audit_dir=None):
    timeline_file=directory/"timeline.json";timeline=read_json(timeline_file)
    report={"version":VERSION,"timeline":timelines(plan,timeline,no_voice=no_voice),"scope":"file_technical_and_timeline_plus_sampled_order; not_visual_or_speech_acceptance"}
    metrics=media.video_metrics(output);errors=list(report["timeline"]["errors"])
    if abs(metrics["duration"]-timeline["duration"])>2/timeline["fps"]:errors.append({"code":"export_duration"})
    if [metrics["width"],metrics["height"]]!=[timeline["width"],timeline["height"]] or abs(metrics["fps"]-timeline["fps"])>.01:errors.append({"code":"export_geometry_or_fps"})
    if not metrics["audio_present"]:errors.append({"code":"export_audio_missing"})
    import subprocess
    streams=subprocess.run([str(media.ffmpeg),"-hide_banner","-i",str(output)],capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=30)
    audio_count=len(re.findall(r"Stream #\d+:\d+[^\n]*Audio:",streams.stderr))
    if audio_count!=1:errors.append({"code":"export_audio_stream_count","actual":audio_count,"expected":1})
    media.run(["-xerror","-v","error","-i",str(output),"-map","0:a:0","-vn","-f","null","-"])
    black=media.run(["-xerror","-v","info","-i",str(output),"-an","-vf",f"blackdetect=d={black_min_seconds}:pix_th=0.10:pic_th=0.85","-f","null","-"])
    intervals=[{"start":float(a),"end":float(b),"duration":float(c)} for a,b,c in re.findall(r"black_start:([\d.]+) black_end:([\d.]+) black_duration:([\d.]+)",black.stderr)]
    # Intentional fades/dark narrative scenes require a content decision.
    report["black_intervals"]={"status":"needs_review" if intervals else "passed","intervals":intervals,"threshold_seconds":black_min_seconds,"pixel_threshold":.1,"black_pixel_ratio":.85,"scope":"luminance_detector_with_subtitle_tolerance_not_narrative_judgment"}
    order=[]
    for clip in timeline["clips"]:
        for relative in (0, max(0,clip["duration"]/2-1/timeline["fps"])):
            source=frame(media,clip["path"],relative);final=frame(media,output,clip["start"]+relative)
            if source.size!=final.size:errors.append({"code":"order_sample_geometry","shot_id":clip["shot_id"]});continue
            # Ignore subtitle strip, tolerate final lossy encoding. This is a
            # technical order heuristic, never a person's identity judgment.
            box=(0,0,source.width,round(source.height*.65))
            difference=sum(ImageStat.Stat(ImageChops.difference(source.crop(box),final.crop(box))).mean)/3
            status="matched" if difference<=12 else "mismatch"
            order.append({"shot_id":clip["shot_id"],"relative_at":relative,"at":clip["start"]+relative,"mean_abs_pixel_difference":difference,"status":status})
            if status=="mismatch":errors.append({"code":"encoded_order_sample_mismatch","shot_id":clip["shot_id"],"at":clip["start"]+relative})
    audit_dir=audit_dir or directory
    ass=(directory/"subtitles.ass").read_text(encoding="utf-8-sig");expected=audit_dir/"audit-expected.ass"
    media.write_ass(expected,timeline["dialogue"],timeline["duration"],timeline["preview"],timeline["simulated"])
    if ass!=expected.read_text(encoding="utf-8-sig"):errors.append({"code":"subtitle_source_mismatch"})
    expected.unlink()
    report.update(status="failed" if errors else "needs_review" if intervals else "technical_passed",errors=errors,metrics=metrics,
                  encoded_order={"scope":"first_and_midpoint_top_65_percent_pixel_comparison","threshold":12,"samples":order,"all_frames_checked":False},
                  audio_content={"status":"not_checked","reason":"no_recognition_run"},audio_stream_count=audio_count,lip_sync="not_checked",inputs=[artifact(output),artifact(timeline_file)],policy={"black_min_seconds":black_min_seconds})
    if disclosure is not None:
        report["disclosure"]=disclosure
    path=audit_dir/"delivery-audit.json";write_json(path,report)
    return {"path":str(path),"report":report,"files":[artifact(path)]}
