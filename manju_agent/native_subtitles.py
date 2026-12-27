"""Shot-local native speech checks. Only script text reaches the subtitle renderer."""
from difflib import SequenceMatcher
from math import isfinite
from pathlib import Path

from . import speech_audit
from .media import artifact
from .speech_audit import normalize
from .util import AgentError, digest, file_hash, write_json


def align(lines, duration, sentences):
    spans, heard = [], []
    for sentence in sentences if isinstance(sentences, list) else []:
        if not isinstance(sentence, dict):
            continue
        words = sentence.get("words") or []
        text = sentence.get("text") or ""
        tokens = []
        for unit in words if isinstance(words, list) else []:
            if isinstance(unit, dict):
                tokens.append((unit, unit.get("text") or unit.get("word") or ""))
        if not text:
            text = "".join(w for _, w in tokens if isinstance(w, str))
        if not isinstance(text, str) or not normalize(text):
            continue
        heard.append(text)
        if "".join(normalize(w) for _, w in tokens if isinstance(w, str)) != normalize(text):
            tokens = []
        for units in (tokens, [(sentence, text)]):
            chars = []
            for unit, word in units:
                word = normalize(word) if isinstance(word, str) else ""
                if not word:
                    continue
                a, b = unit.get("begin_time"), unit.get("end_time")
                if not all(type(v) in (int, float) and isfinite(v) for v in (a, b)):
                    chars = []
                    break
                a, b = max(0, a / 1000), min(duration, b / 1000)
                if a >= b or (chars and a < chars[-1][1]):
                    chars = []
                    break
                step = (b - a) / len(word)
                chars.extend((a + i * step, a + (i+1) * step) for i in range(len(word)))
            if chars:
                spans.extend(chars)
                break

    expected = [normalize(l["text"]) for l in lines]
    observed = normalize("".join(heard))
    match = SequenceMatcher(None, "".join(expected), observed, autojunk=False)
    score = match.ratio()
    report = dict(expected=[l["text"] for l in lines], heard="".join(heard),
                  similarity=round(score, 3), status="estimated_fallback")
    if not observed or len(spans) != len(observed) or score < .35:
        return lines, report

    anchors = {a+i:b+i for a,b,n in match.get_matching_blocks() for i in range(n)}
    bounds, pos = [], 0
    for text in expected:
        hits = [anchors[k] for k in range(pos, pos+len(text)) if k in anchors]
        pos += len(text)
        bounds.append((spans[hits[0]][0], spans[hits[-1]][1]) if hits else None)
    if len(lines) == 1:
        a, b = min(x[0] for x in spans), max(x[1] for x in spans)
        bounds = [(a, min(duration, a+.8) if b-a < .6 else b)]
    result = []
    for i, line in enumerate(lines):
        prev = result[-1]["end"] if result else 0
        if bounds[i]:
            start, end = bounds[i]
        else:
            j = next((k for k in range(i+1,len(lines)) if bounds[k]), len(lines))
            stop = bounds[j][0] if j < len(lines) else duration
            weights = [max(1,len(t)) for t in expected[i:j]]
            start, end = prev, prev + (stop-prev)*weights[0]/sum(weights)
        start, end = max(prev, round(start, 3)), min(duration, round(end, 3))
        if end <= start:
            return lines, report
        result.append(dict(line, start=start, end=end, timing="asr_aligned" if bounds[i] else "estimated_native"))
    report["status"] = "matched" if observed == "".join(expected) else "speech_partial_mismatch"
    return result, report


async def check(p, project, revision, shot, clip, lines):
    q, sid = p.settings.quality, shot.shot_id
    audio = clip.get("native_audio")
    sentences, reason, jid = [], "", None
    if not audio:
        reason = "static_fallback_audio_missing"
    elif not q.asr_model or not q.asr_max_calls or p.simulated:
        reason = "disabled"
    else:
        path = Path(audio)
        payload = dict(audio_sha256=file_hash(path), model=q.asr_model, pcm=speech_audit.PCM_POLICY)
        # Look up before allocating a job slot. A capped project can still reuse a receipt.
        jid = digest([project, "subtitle_align", sid, digest(payload)])[:32]
        known = p.store.db.execute("SELECT attempts FROM jobs WHERE job_id=?", (jid,)).fetchone()
        cached = known and p.store.verified_job(jid, invalidate=False)
        if cached:
            response = cached["result"]
        elif known and known["attempts"]:
            response = {"reason":"previous_attempt"}
        elif speech_audit.recognition_attempts(p, project) >= q.asr_max_calls:
            jid = None
            response = {"reason":"limit"}
        else:
            jid = p.ensure(project, revision, "subtitle_align", sid, payload)
            def recognize(folder):
                pcm = folder / "speech.pcm"
                key = "asr:" + jid + ":1"
                try:
                    p.media.run(["-v","error","-i",path,"-ar","16000","-ac","1","-f","s16le",pcm])
                except (AgentError, OSError):
                    response = {"reason":"conversion_failed"}
                else:
                    if p.cloud:
                        p.cloud.check_stop()
                    if p.validation_budget:
                        p.validation_budget.claim(key, "asr")
                    try:
                        raw = speech_audit.recognize(p.aliyun, q.asr_model, pcm)
                        response = dict(sentences=raw["sentences"], request_id=raw.get("request_id"))
                    except Exception:
                        response = {"reason":"recognition_failed"}
                    if p.director:
                        p.director.budget.submitted(key, {"request_id":response.get("request_id")})
                    if p.validation_budget:
                        p.validation_budget.finish(key, state="unknown" if response.get("reason") else "succeeded",
                                                   evidence={"request_id":response.get("request_id")})
                receipt = folder / "recognition.json"
                write_json(receipt, response)
                return dict(response, files=[artifact(receipt)])
            response = await p.execute(jid, recognize, p.api_slots, external="asr")
        sentences, reason = response.get("sentences", []), response.get("reason", "")
    cues, report = align(lines, clip["duration"], sentences)
    report.update(reason=reason, job_id=jid, audio_origin=clip.get("audio_origin","video" if audio else "missing"),
                  cues=[{k:l[k] for k in ("line_id","start","end","timing")} for l in cues])
    if p.director:
        p.director.report.setdefault("native_speech", {})[sid] = report
        if reason != "disabled" and report["status"] != "matched":
            code, message = "speech_missing_or_unaligned", "对白未能对齐，字幕采用估算时间，请试听。"
            if not audio:
                code, message = reason, "静态回退无可用原声，仅保留字幕，请重做本镜。"
            elif report["status"] == "speech_partial_mismatch":
                code, message = report["status"], "识别与台词有差异，请试听。"
            p.director.warn(shot, "speech", message, jid)
            p.director.report["shot_warnings"][sid]["speech"].update(code=code, codes=[code])
    return cues
