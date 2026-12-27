"""Bind one project to the existing production jobs, with no local workflow fallback."""
import re
from pathlib import Path

from . import opening, native_voice
from threading import Lock
from .acceptance import attach
from .bailian import BailianClient, request_seconds
from .character_lock import input_map
from .cloud_jobs import CloudJobs
from .contracts import requirements, validate_targets
from .episode_limits import timeline, voice_demand
from .generation import CloudOptions
from .references import fingerprint
from .text_contracts import composite_result
from .util import AgentError, digest, file_hash, write_json


def cloud_payload(payload, route, service, simulated=True):
    values = {k: v for k, v in payload.items() if k not in {"megapixels", "workflow_hash"}}
    return {**values, **route, "provider": "aliyun", "service": service, "simulated": simulated}


def checked_path(item):
    path = Path(item["path"])
    if not path.is_file() or file_hash(path) != item["sha256"]:
        raise AgentError("云端生成参考文件已改变，请重新核对素材。")
    return path


def solo_video(plan, shot):
    """One visible person throughout. Do not erase a planned entrance or over-shoulder shot."""
    if len(shot.characters) != 1 or re.search(r"过肩|over[ -]the[ -]shoulder", shot.framing, re.I):
        return False
    cast = [shot.characters[0].character_id]
    ct = shot.continuity
    return not ct or (all(s.visible_characters in (None, cast) for s in (ct.start, ct.end))
                      and not any(c.field == "visible_cast" for c in ct.changes))


def video_view(plan, shot):
    """Share the visible action with review without changing the signed plan."""
    if not solo_video(plan, shot):
        return shot
    names = opening.offscreen_names(plan, shot)
    cid = shot.characters[0].character_id
    actors = {c.name for c in plan.characters if c.character_id == cid}
    if plan.story_facts:
        for entity in plan.story_facts.entities:
            if entity.entity_id == cid:
                actors.update((entity.name, *(a for a in entity.aliases if len(a) >= 2)))
    group = r"(?:两人|二人|双人|两位角色|双方同框)"
    body = re.compile(r"(画外(?:[左右]侧?|对面)?)的?(?:肩膀?|手(?!机|表|提包)臂?|背影?|头部?|脸庞?|身影|身体)")

    def clean(text):
        kept = []
        for sentence in re.split(r"(?<=[。；;！!？?\n])", text):
            outside = False
            for clause in re.split(r"(?<=[，,])", sentence):
                visible = opening.offscreen(clause, names)
                # Ignore another actor's performance until the visible actor takes over.
                # Mentioning a listener or the cause of a reaction does not change subject.
                subject = visible.partition("画外")[0]
                if any(name and name in subject for name in actors):
                    outside = False
                    visible = body.sub(r"\1", visible)
                elif visible != clause and (body.search(visible) or re.match(
                        r"\s*(?:随后|接着|然后|此时|同时|而|但|画面|镜头|[左右][上下]角)*画外", visible)):
                    outside = True
                if re.search(group, visible):
                    outside = True
                if outside:
                    continue
                visible = re.sub(r"被画外(?!的)", "被", visible)
                kept.append(re.sub(r"(看向|望向|看着|直视|注视着?)对方", r"\1画外", visible))
        return "".join(kept).rstrip("，,")

    camera = "保持单人构图。" if re.search(group, shot.camera) else clean(shot.camera)
    return shot.model_copy(update={"video_prompt": clean(shot.video_prompt),
                                   "action": clean(shot.action), "camera": camera})


def legacy_video_prompt(plan, shot, lines):
    """Reconstruct the original request for cache lookup only, never for generation."""
    text = "\n".join(dict.fromkeys(filter(None, [shot.video_prompt, shot.action, shot.camera])))
    names = {c.character_id: c.name for c in plan.characters}
    for line in lines:
        text += f"\n{line['start']:.2f}–{line['end']:.2f} 秒 {names.get(line['speaker_id'], '旁白')} {line['text']}"
    return text


def video_prompt(plan, shot, lines, audio_mode):
    delivery = {d.line_id: d.delivery for d in plan.dialogue}
    if audio_mode in ("separate", native_voice.MODE):
        # A writer may also have copied dialogue into an action or camera description.
        fields = {key: getattr(shot, key) for key in ("video_prompt", "action", "camera")}
        texts = {d.text for d in plan.dialogue if d.line_id in shot.dialogue_ids}
        for text in sorted(texts | {line["text"] for line in lines}, key=lambda t: (-len(t), t)):
            words = text.strip(" \t\n，。！？、…,.!?")
            if words:
                # Don't remove a one-character reply from unrelated action words.
                lead = r'(?:[：:]\s*[“「『"]?|[“「『"])' if len(words) == 1 else r'[：:]?[“「『"]?'
                pattern = lead + re.escape(words) + r'[。！？…,.!?]*[”」』"]?'
                fields = {key: re.sub(pattern, "自然说话", value) for key, value in fields.items()}
        shot = shot.model_copy(update=fields)
    view = video_view(plan, shot)
    parts = list(dict.fromkeys(filter(None, [view.video_prompt, view.action, view.camera])))
    names = {c.character_id: c.name for c in plan.characters}
    cast = {c.character_id for c in shot.characters}
    if audio_mode == native_voice.MODE:
        parts.insert(0, "以图1为构图、人物造型和光线基准，延续原有画风。" if lines else "延续首帧画风，不要生成任何人声。")
        speakers = list(dict.fromkeys(line["speaker_id"] for line in lines))
        for i, speaker in enumerate(speakers, 1):
            parts.append(f"{names[speaker]}的音色参考音频{i}，只参考声线和年龄感，不复述样音。")
        parts.append("仅说指定台词一次，不增删、不重复。自然普通话，口型随发音同步，说完闭嘴。无背景音乐、无额外人声，仅保留轻微环境声与动作音。")
    speaking = False
    for line in lines:
        speaker = line["speaker_id"]
        if audio_mode == native_voice.MODE:
            emotion = next(d.emotion for d in plan.dialogue if d.line_id == line["line_id"])
            cue = "画外音，画内人物不跟读。" if delivery[line["line_id"]] != "on_screen" else ""
            parts.append(f"{cue}{names[speaker]}（{emotion}）说：“{line['text']}”")
            continue
        if audio_mode != "separate":
            cue = f"{names.get(speaker, '旁白')} {line['text']}"
        elif speaker in cast and delivery.get(line["line_id"]) == "on_screen":
            cue = f"{names[speaker]}张口自然说话。"
            speaking = True
        else:
            cue = "画外音，画内人物不跟读。"
        parts.append(f"{line['start']:.2f}–{line['end']:.2f} 秒 {cue}")
    if speaking:
        parts.append("各人仅在自己的说话时段开口，其余时间闭嘴倾听或反应。")
    if solo_video(plan, shot):
        parts.append("全程仅画内 1 人，不切镜、不引入其他人物。")
    if any(t["kind"] in {"exact", "story_free"} for t in shot.text_requirements):
        parts.append("单镜头连续拍摄，禁止切镜，仅保留剧情要求的场内文字，禁止字幕、额外文字或水印。")
    else:
        parts.append("单镜头连续拍摄，禁止切镜，画面内禁止出现任何字幕、文字或水印。")
    return "\n".join(parts)


def planned_requests(plan, spec, options, settings=None, store=None, *, simulated=False):
    """Apply the same voice reuse, pauses and frame grid as the cloud renderer."""
    durations = {}
    if spec.native:
        durations = native_voice.durations(plan)
    elif settings is not None:
        reused = voice_demand(store, settings, plan, simulated)[1] if store else {}
        durations = timeline(plan, settings, reused, static_only=False, with_voice=True, cloud=True)
    return {shot.shot_id: request_seconds(spec, options, durations.get(shot.shot_id, shot.estimated_duration_seconds))
            for shot in plan.shots if shot.workflow_kind != "text_to_image"}


def check_shots(plan, spec, options, *, supports_last_frame, no_voice=False, audio_source=None,
                settings=None, store=None):
    for shot in plan.shots:
        if spec.native and shot.dialogue_ids:
            if shot.workflow_kind == "text_to_image" or no_voice:
                raise AgentError("原生对白需要动态有声镜头。")
            if shot.video_mode == "first_last" or shot.end_frame:
                raise AgentError("原生对白使用参考图和样音，不能同时指定尾帧。")
        if shot.workflow_kind == "text_to_image":
            continue
        if shot.video_mode == "ref2va" or shot.video_references:
            raise AgentError("全云端制作只支持首帧或首尾帧，不能忽略额外视频参考。")
        if shot.video_mode == "first_last" and not supports_last_frame:
            raise AgentError("所选模型不支持尾帧，请核对制作规格。")
        if not spec.native and (shot.native_audio != "mute" or shot.allow_native_dialogue):
            raise AgentError("云端成片只混入原配音，请关闭视频原声和原生对白。")
        if spec.audio_mode == "driving":
            if no_voice or len(shot.dialogue_ids) != 1 or audio_source is None:
                raise AgentError("驱动音频需要单句完整配音和可用的音频地址，未启用自动上传。")
    # During dispatch the director handles newly overlong audio via its existing split path.
    return planned_requests(plan, spec, options, settings, store)


class CloudGeneration:
    def __init__(self, production, project, spec, transport, audio_source):
        self.project, self.spec = project, spec
        self.options = CloudOptions.load(production.root)
        video = spec.validate_cloud(self.options)
        self.route = spec.route(self.options)
        self.samples = {}
        self._voices = {}
        self._upload_lock = Lock()
        if transport is None:
            from .cloud_auth import create_client
            from .cloud_preflight import require_scope
            confirmed = require_scope(production.root, production.settings, project, production.cloud_scope,
                          probe=True, options=self.options, accept_unverified=production.accept_unverified)
            self.samples = confirmed.get("voice_samples", {})
            self.client = create_client(production.settings, spec, self.options)
        else:
            if spec.native:
                from .cloud_preflight import saved_project
                self.samples = saved_project(production.root, project).voice_samples or {}
            self.client = BailianClient(spec, self.options, transport=transport)
        self.audio_source = audio_source
        self.p = production
        self.jobs = CloudJobs(
            production.store, self.client, project, media=production.media,
            image_yuan_per_output=self.options.image_yuan_per_output,
            video_yuan_per_second=video.resolutions[spec.video_resolution],
            poll_interval=0 if self.client.simulated else 15,
            timeout=10 if self.client.simulated else 1800, image_postprocess=self.compose,
            stop_check=self.check_stop)

    def check_stop(self):
        if self.p.director:
            self.p.director.stop_check()
        elif self.p.cancel_path and self.p.cancel_path.exists():
            raise AgentError("已停止后续派发，保留百炼原任务编号。", code="director_stopped")

    def compose(self, job, result, directory):
        payload = job["payload"]
        texts = payload.get("text_requirements", payload.get("requirements", {}).get("text_requirements", []))
        return composite_result(result, texts, directory, self.p.settings.media.font_file)

    def precheck(self, plan, *, static_only, no_voice):
        if not static_only:
            if self.spec.native:
                native_voice.validate_samples(self.p.root, plan, self.samples)
            check_shots(plan, self.spec, self.options, supports_last_frame=self.client.supports_last_frame,
                        no_voice=no_voice, audio_source=self.audio_source)

    def image(self, plan, shot, job, refs, directory):
        payload = job["payload"]
        validate_targets(plan, shot, refs)
        if fingerprint(refs) != payload.get("references", payload.get("refs", [])):
            raise AgentError("参考图与任务中保存的顺序或身份不符。")
        slots = input_map(plan, shot, refs)
        if slots != payload.get("reference_input_map", slots):
            raise AgentError("参考图编号与当前角色、服装映射不符。")
        prompt = payload.get("compiled_prompt", payload["prompt"])
        if slots:
            write_json(directory / "reference-inputs.json", slots)
        write_json(directory / "contract.json", {"prompt": prompt, "reference_input_map": slots,
                   "requirements": requirements(plan, shot, job["kind"]), **self.route})
        # 生成尾帧时会先把首帧作为图生图参考，定妆图也可能来自同一生成服务。
        generated = {i for i, item in enumerate(refs) if item.get("source_job") or
                     (job["kind"] == "end_frame" and i == 0 and item["asset_id"] == "first_frame")}
        return self.client.build_image(prompt, plan.aspect_ratio, references=[checked_path(i) for i in refs],
                                       generated_refs=generated,
                                       seed=payload["seed"] % (2**31))

    def video_binding(self, revision, legacy_prompt, payload, kind="video"):
        # An unrelated retake changes the plan revision. Outside the original frozen
        # plan require an exact v1 prompt too: it alone contains the action and camera.
        current = digest(cloud_payload(payload, self.route, self.client.service, self.client.simulated))
        with self.p.store.lock:
            rows = self.p.store.db.execute("""
                SELECT DISTINCT j.input_hash, json_extract(j.payload,'$.prompt')
                FROM jobs j JOIN revision_jobs r ON r.job_id=j.job_id
                WHERE r.project_id=j.project_id AND j.project_id=? AND j.kind=? AND j.logical_id=? AND j.attempts>0
                  AND json_extract(j.payload,'$.provider')='aliyun'
                  AND (j.input_hash=? OR (json_extract(j.payload,'$.video_prompt_version') IS NULL
                       AND (r.revision=? OR json_extract(j.payload,'$.prompt')=?)))""",
                (self.project, kind, payload["requirements"]["shot_id"], current, revision, legacy_prompt)).fetchall()
        if any(expected == current for expected, _ in rows):
            return payload
        for expected, prompt in rows:
            old = {**payload, "prompt": prompt}
            old.pop("video_prompt_version", None)
            if digest(cloud_payload(old, self.route, self.client.service, self.client.simulated)) == expected:
                return old
        return payload

    def voice_url(self, sha):
        with self._upload_lock:
            self.check_stop()
            if sha not in self._voices:
                data = native_voice.read_sample(self.p.root, self.project, sha)
                self._voices[sha] = self.client.upload_voice(data, self.check_stop)
            return self._voices[sha]

    def video(self, plan, shot, revision, duration, items, dialogue, deps, assessments):
        # The approved frames encode the looks. Preserve the scripted action and
        # actual line timing without issuing a separate prompt-rewriter request.
        frames = [{"label": label, "sha256": item["sha256"], "purpose": "composition"}
                  for item, label in zip(items, ("first_frame", "last_frame"))]
        lines = [{k: v for k, v in line.items() if k != "audio_path"} for line in dialogue]
        prompt = video_prompt(plan, shot, lines, self.spec.audio_mode)
        payload = {"prompt": prompt, "video_prompt_version": 2, "mode": shot.video_mode, "duration": duration,
                   "request_seconds": request_seconds(self.spec, self.options, duration),
                   "keyframe_job": deps[0], "keyframe_sha256": frames[0]["sha256"],
                   "first_frame_sha256": frames[0]["sha256"],
                   "last_frame_sha256": frames[1]["sha256"] if len(frames) == 2 else None,
                   "references": frames, "performance": {"dialogue": lines},
                   "requirements": requirements(plan, shot, "video"), "native_audio": "mute",
                   "aspect_ratio": plan.aspect_ratio, "generation": shot.video_generation,
                   "seed": (shot.seed + shot.video_generation) % (2**31)}
        if self.spec.audio_mode == "driving":
            payload["audio_sha256"] = file_hash(Path(dialogue[0]["audio_path"]))
        if self.spec.native:
            ids = dict.fromkeys(line["speaker_id"] for line in lines)
            payload.update(native_audio="keep", video_prompt_version=3,
                           voice_references=[dict(character_id=cid, sha256=self.samples[cid]) for cid in ids])
            if lines:
                frames[0]["label"] = "reference_image"
        else:
            payload = self.video_binding(revision, legacy_video_prompt(plan, shot, lines), payload)
        jid = self.p.ensure(plan.project_id, revision, "video", shot.shot_id, payload, deps)
        for dep in deps:
            attach(self.p.store, jid, dep, assessments.get(dep))

        def generate(directory, jid=jid, *, candidate_payload=None):
            current = candidate_payload or payload
            audio = {}
            if self.spec.native:
                audio = dict(aspect=plan.aspect_ratio,
                             voice_urls=[self.voice_url(r["sha256"]) for r in current["voice_references"]])
            if self.spec.audio_mode == "driving":
                wav = checked_path({"path": dialogue[0]["audio_path"], "sha256": payload["audio_sha256"]})
                if wav.stat().st_size > 15 * 1024 * 1024:
                    raise AgentError("驱动配音超过 15 MB，未上传或提交。")
                seconds = self.p.media.audio_duration(wav)
                if not self.client.min_audio_seconds <= seconds <= current["request_seconds"]:
                    raise AgentError("完整配音时长不符合驱动音频要求，未裁剪或提交。")
                audio = {"audio_url": self.audio_source(wav), "audio_seconds": seconds}
            return self.client.build_video(
                current["prompt"], checked_path(items[0]), current["request_seconds"],
                last_frame=checked_path(items[1]) if len(items) == 2 else None,
                seed=current["seed"] % (2**31), **audio)
        return jid, generate
