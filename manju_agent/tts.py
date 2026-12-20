"""The same payload and synthesis handler for Agent jobs and the canvas bridge."""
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


def synthesize_job(production, jid, payload, directory):
    raw, metadata = production.aliyun.synthesize(payload["text"], payload["voice"], payload["instructions"], directory)
    production.store.update(jid, "validating")
    path = directory / "voice.wav"
    duration = production.media.audio(raw, path)
    return {"path": str(path), "duration": duration, "provider": "aliyun_bailian",
            "usage": metadata.get("usage"), "request_id": metadata.get("request_id"),
            "files": [artifact(path), artifact(raw), artifact(directory / "provider-result.json")]}
