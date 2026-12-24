"""The same payload and synthesis handler for Agent jobs and the canvas bridge."""
import json
from pathlib import Path

from .media import artifact


def voice_for(settings, plan, line):
    char = next(c for c in plan.characters if c.character_id == line.speaker_id)
    voices = settings.aliyun.voices
    return voices.get(char.character_id) or voices.get(char.name) or voices.get(char.voice_id) or char.voice_id or voices.get("default", "")


def tts_payload(settings, text, voice, instructions="", generation=0, simulated=False):
    result = {"text": text, "voice": voice, "instructions": instructions,
              "generation": generation, "model": settings.aliyun.tts_model,
              "host": settings.aliyun.base_url, "simulated": simulated}
    # Preserve old job hashes for the default endpoint and sample rate.
    if settings.aliyun.tts_ws_url:
        result["tts_ws_url"] = settings.aliyun.tts_ws_url
    if settings.media.audio_sample_rate != 48000:
        result["sample_rate"] = settings.media.audio_sample_rate
    return result


def reusable_voice(store, payload, exclude=None):
    """Keep the original request identity for recovery. Compare effective inputs only for completed audio."""
    if payload["generation"] or payload["simulated"]:
        return None
    exact = store.reusable_payload("tts", payload, exclude=exclude, invalidate=False)
    if exact or not payload["model"].startswith("cosyvoice-"):
        return exact
    # Legacy receipts explicitly record whether the synthesizer used emotion.
    # Match every other key, including endpoint, format and generation.
    with store.lock:
        rows = store.db.execute(
            "SELECT job_id,payload FROM jobs WHERE kind='tts' AND state='succeeded' "
            "AND json_extract(payload,'$.text')=? AND json_extract(payload,'$.voice')=? ORDER BY updated DESC",
            (payload["text"],payload["voice"])).fetchall()
    for jid,raw in rows:
        if jid==exclude or {**json.loads(raw),"instructions":""} != {**payload,"instructions":""}:
            continue
        job = store.verified_job(jid, invalidate=False)
        if not job:
            continue
        files = {Path(f["path"]).name:Path(f["path"]) for f in job["result"].get("files",[])}
        if files.get("voice.wav") != Path(job["result"].get("path","")):
            continue
        try:
            receipt = json.loads(files["provider-result.json"].read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, KeyError):
            continue
        if isinstance(receipt,dict) and receipt.get("instructions_applied") is False:
            return job
    return None


def synthesize_job(production, jid, payload, directory):
    raw, metadata = production.aliyun.synthesize(payload["text"], payload["voice"], payload["instructions"], directory)
    production.store.update(jid, "validating")
    path = directory / "voice.wav"
    duration = production.media.audio(raw, path)
    return {"path": str(path), "duration": duration, "provider": "aliyun_bailian",
            "usage": metadata.get("usage"), "request_id": metadata.get("request_id"),
            "files": [artifact(path), artifact(raw), artifact(directory / "provider-result.json")]}
