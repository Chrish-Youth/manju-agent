"""百炼北京区万相协议。显式传入传输层，提交、轮询、下载各执行一次。"""
from __future__ import annotations

import base64
import io
import json
import math
import re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from PIL import Image

from .generation import CloudOptions, Generation
from .util import AgentError, UnknownSubmission

_IMAGE = "/api/v1/services/aigc/multimodal-generation/generation"
_VIDEO = "/api/v1/services/aigc/video-generation/video-synthesis"
_TASK = "/api/v1/tasks/"
_SIZES = {"16:9": "1280*720", "9:16": "720*1280", "1:1": "1024*1024"}
_STD, _I2V, _FLASH = "wan-video-3.0", "wan-i2v-2.7", "wan-flash-2.6"
_MAX_SECONDS = {_STD: 30, _I2V: 15, _FLASH: 15}
_AUDIO_MIN = {_STD: 0, _I2V: 2, _FLASH: 3}
_MAX_PROMPT = {_STD: 20000, _I2V: 5000, _FLASH: 1500}
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_STATES = {"PENDING": "queued", "RUNNING": "running", "SUCCEEDED": "succeeded",
           "FAILED": "failed", "CANCELED": "failed", "UNKNOWN": "unknown"}
_UNCERTAIN = "未能确认百炼是否已受理，请核对原任务，勿重复提交。"
_REJECTIONS = {
    400: "请核对请求参数", 401: "请核对鉴权信息", 403: "请核对模型权限和账户状态",
    404: "请核对接口、模型或任务编号", 405: "请核对请求方式", 413: "请求体过大",
    415: "请核对素材格式", 422: "请核对请求参数", 429: "请求受限，请核对频率和额度",
}
# An alphanumeric token can be a credential or prompt fragment. Only echo known constants.
_ERROR_HINTS = {
    "DataInspectionFailed": "内容审核未通过",
    "InputDataInspectionFailed": "输入内容审核未通过",
    "OutputDataInspectionFailed": "生成内容审核未通过",
    "Arrearage": "账户欠费，请核对余额",
    "Throttling": "请求被限流",
    "Throttling.RateQuota": "请求频率超限",
    "Throttling.AllocationQuota": "请求额度受限",
    "InvalidParameter": "请求参数无效",
    "InvalidApiKey": "请核对 API 密钥",
    "AccessDenied": "访问被拒绝，请核对权限",
    "Model.AccessDenied": "请核对模型权限",
    "Model.NotFound": "请核对模型名称",
    "InternalError": "百炼服务内部错误",
}


def _error_code(data):
    if isinstance(data, dict):
        for item in (data.get("output"), data):
            code = item.get("code") if isinstance(item, dict) else None
            if isinstance(code, str) and code in _ERROR_HINTS:
                return code
    return None


def dispute_fields(value):
    """Normalize persisted or caller-supplied dispute labels into exact field names."""
    if not value:
        return ()
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split("、") if part.strip())
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(part.strip() for part in value if isinstance(part, str) and part.strip())
    return ()


def failure_detail(receipt):
    """Only fixed statuses, known codes and local explanations can enter a job or event."""
    if not isinstance(receipt, dict):
        return ""
    parts = []
    status = receipt.get("http_status")
    if type(status) is int and status in _REJECTIONS:
        parts.append(f"HTTP {status}")
    task_status = receipt.get("task_status")
    if task_status in ("FAILED", "CANCELED"):
        parts.append(task_status)
    code = _error_code(receipt)
    if code:
        parts.extend([code, _ERROR_HINTS[code]])
    elif type(status) is int and status in _REJECTIONS:
        parts.append(_REJECTIONS[status])
    return "（" + " · ".join(parts) + "）" if parts else ""


def _rejection(response):
    # A malformed or unreadable error body does not change a known HTTP rejection.
    evidence = {"http_status": response.status_code}
    try:
        code = _error_code(json.loads(response.read()))
        if code:
            evidence["code"] = code
    except (httpx.HTTPError, httpx.StreamError, OSError, ValueError, RecursionError):
        pass
    return AgentError("百炼拒绝了请求" + failure_detail(evidence) + "。", evidence=evidence)


def live_blocker(options, video):
    if options.image_api != "wan-image-2.7" or video.api not in _MAX_SECONDS:
        return "所选图片或视频接口尚未适配。"
    if video.audio_mode == "driving":
        return "驱动音频上传尚未开放，可保存项目并参考有声报价。"
    if video.api != _STD:
        return "该视频接口尚未开放独立配音制作。"
    return ""


def _protocol(spec, options):
    if spec.production_mode != "cloud" or options.image_api != "wan-image-2.7":
        raise AgentError("请核对云端制作模式与百炼图片接口配置。")
    api = spec.validate_cloud(options).api
    if api not in _AUDIO_MIN:
        raise AgentError("当前视频接口尚未适配，请核对云端配置。")
    if api != _STD and spec.video_resolution == "480P":
        raise AgentError("当前视频接口不支持 480P，不会自动升档。")
    if api == _STD and spec.audio_mode != "separate" and not spec.native:
        raise AgentError("严格首帧模式不支持驱动音频，请使用独立配音。")
    return api


def _number(value):
    return type(value) in (int, float) and 0 < value < math.inf


def request_seconds(spec: Generation, options: CloudOptions, seconds: float) -> int:
    """仅计算提交时长。保留原剪辑长度，避免音频因视频过短而被服务端截断。"""
    api = _protocol(spec, options)
    maximum = _MAX_SECONDS[api]
    if not _number(seconds) or seconds > maximum:
        raise AgentError(f"镜头时长应为正数且不超过 {maximum} 秒，请调整后再制作。")
    return max(2, _AUDIO_MIN[api] if spec.audio_mode == "driving" else 0, math.ceil(seconds))


def _image_uri(source, *, normalize_png=False):
    limit = 20 * 1024 * 1024
    try:
        if isinstance(source, bytes):
            data = source
        else:
            path = Path(source)
            if path.as_posix().startswith("//"):
                raise AgentError("请提供本机图片文件。")
            with path.open("rb") as stream:
                data = stream.read(limit + 1)
        if len(data) > limit:
            raise AgentError("百炼单张输入图片不能超过 20 MB。")
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "BMP", "WEBP")) as image:
            w, h = image.size
            if min(w, h) < 240 or max(w, h) > 8000 or max(w, h) > 8 * min(w, h):
                raise AgentError("参考图片边长须为 240 至 8000 像素，长短边比例不能超过 8:1。")
            mime = Image.MIME[image.format]
            if image.format == "PNG" and ("A" in image.getbands() or "transparency" in image.info):
                if not normalize_png:
                    raise AgentError("百炼不支持带透明通道的 PNG，请先转为不透明图片。")
                # 只转换上传副本。保留原 RGB 像素，避免白底合成改变开场画面。
                rgb = image.convert("RGB")
                rgb.info.clear()
                buffer = io.BytesIO()
                rgb.save(buffer, "PNG")
                data = buffer.getvalue()
                if len(data) > limit:
                    raise AgentError("转为 RGB 后的输入图片超过 20 MB。")
            image.load()
    except (OSError, ValueError, TypeError, Image.DecompressionBombError):
        raise AgentError("输入图片无效，请使用完整的 JPEG、PNG、BMP 或 WEBP。") from None
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def _parameters(prompt, limit, seed):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > limit:
        raise AgentError(f"提示词不能为空或超过 {limit} 个字符。")
    params = {"watermark": False}
    if seed is not None:
        if type(seed) is not int or not 0 <= seed <= 2147483647:
            raise AgentError("百炼随机种子须为 0 至 2147483647 的整数。")
        params["seed"] = seed
    return params


def _https(url, *, oss=False):
    # 不在报错或 HTTP 客户端日志中输出带签名的临时地址。
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme == "https" and parsed.port in (None, 443) and parsed.username is None
                and not parsed.fragment and parsed.path and not re.search(r"[\s\\\x00-\x1f\x7f]", url)
                and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", host)
                and (not oss or re.fullmatch(r"[a-z0-9-]+\.oss-[a-z0-9-]+\.aliyuncs\.com", host))):
            return url
    except (TypeError, ValueError, AttributeError):
        pass
    raise AgentError("百炼结果地址无效，请核对原任务。" if oss else "驱动音频需要可公开访问的 HTTPS 地址。")


class BailianClient:
    service = "https://dashscope.aliyuncs.com"

    def __init__(self, spec: Generation, options: CloudOptions, *, transport=None, api_key=None, timeout=120):
        # 真实传输与凭据由显式的云端入口提供。离线调用不会自动切换到网络。
        self.simulated = type(transport) is httpx.MockTransport
        if not self.simulated and (type(transport) is not httpx.HTTPTransport or not api_key):
            raise AgentError("缺少明确指定的百炼传输层或鉴权信息，未发起请求。")
        self._api_key = api_key or "offline"
        self.spec, self.options = spec, options
        self.api = _protocol(spec, options)
        self.max_seconds = _MAX_SECONDS[self.api]
        self.supports_last_frame = self.api != _FLASH
        self.min_audio_seconds = _AUDIO_MIN[self.api]
        self._transport = transport
        self._timeout = httpx.Timeout(timeout, connect=min(timeout, 10)).as_dict()

    def close(self):
        self._transport.close()

    def build_image(self, prompt, aspect, *, references=(), seed=None, generated_refs=()):
        if aspect not in _SIZES or len(references) > 9:
            raise AgentError("请使用项目支持的画幅，每次最多可传入 9 张参考图。")
        params = _parameters(prompt, 5000, seed)
        params.update(size=_SIZES[aspect], n=1, enable_sequential=False)
        content = [{"text": prompt}]
        body = {"model": self.spec.image_model, "parameters": params,
                "input": {"messages": [{"role": "user", "content": content}]}}
        # 北京共享域名限制整个 JSON 体积。逐张检查，避免超限后继续读取其余图片。
        size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
        for index, source in enumerate(references):
            uri = _image_uri(source, normalize_png=index in generated_refs)
            size += len(uri) + len('{"image":""},')
            if size > 16 * 1024 * 1024:
                raise AgentError("图片请求超过共享域名 16 MiB 限制，请压缩参考图后重试。")
            content.insert(-1, {"image": uri})
        return body

    def upload_voice(self, data, check_stop):
        """Only the temporary object gets the sample. Never log or persist credentials."""
        if not self.spec.native:
            raise AgentError("当前模式不上传样音。")
        check_stop()
        reply = self._call("/api/v1/uploads?action=getPolicy&model=wan3.0-video")
        check_stop()
        try:
            policy = reply.get("data") or reply.get("output") or reply
            host = policy["upload_host"]
            url = urlsplit(host)
            if (url.scheme != "https" or not url.hostname or not url.hostname.endswith(".aliyuncs.com")
                    or url.username or url.password or url.port not in (None, 443)):
                raise ValueError
            key = policy["upload_dir"] + "/sample.wav"
            form = {"key":key, "OSSAccessKeyId":policy["oss_access_key_id"],
                    "Signature":policy["signature"], "policy":policy["policy"],
                    "x-oss-object-acl":policy["x_oss_object_acl"],
                    "x-oss-forbid-overwrite":policy["x_oss_forbid_overwrite"],
                    "x-oss-content-type":"audio/wav", "success_action_status":"200"}
            request = httpx.Request("POST", host, data=form, files={"file":("sample.wav",data,"audio/wav")},
                                    extensions={"timeout":self._timeout})
            response = self._transport.handle_request(request)
            try:
                if response.is_success:
                    return "oss://" + key
            finally:
                response.close()
        except (KeyError, ValueError, TypeError, AttributeError, httpx.HTTPError, OSError):
            pass
        raise AgentError("样音临时上传失败，未提交视频。")

    def build_video(self, prompt, first_frame, seconds, *, last_frame=None, audio_url=None,
                    audio_seconds=None, seed=None, voice_urls=(), aspect=None):
        params = _parameters(prompt, _MAX_PROMPT[self.api], seed)
        duration = request_seconds(self.spec, self.options, seconds)
        params.update(resolution=self.spec.video_resolution, duration=duration, prompt_extend=False)
        driving = self.spec.audio_mode == "driving"
        if voice_urls and (not self.spec.native or last_frame is not None or len(voice_urls) > 5
                           or any(not u.startswith("oss://") for u in voice_urls) or aspect not in _SIZES):
            raise AgentError("请检查参考样音、画幅，原生对白不能同时指定尾帧。")
        if last_frame is not None and not self.supports_last_frame:
            raise AgentError("当前视频接口不支持尾帧，不能忽略尾帧提交。")
        if driving:
            _https(audio_url)
            if not _number(audio_seconds) or not self.min_audio_seconds <= audio_seconds <= 30:
                raise AgentError(f"驱动音频须为 {self.min_audio_seconds} 至 30 秒。")
            if audio_seconds > duration:
                raise AgentError("驱动音频长于申请视频时长，无法完整保留对白。")
        elif audio_url is not None or audio_seconds is not None:
            raise AgentError("独立配音模式不接收驱动音频。")

        inputs = {"prompt": prompt}
        frame = _image_uri(first_frame, normalize_png=True)
        if self.api == _FLASH:
            inputs["img_url"] = frame
            params["audio"] = driving
            if driving:
                inputs["audio_url"] = audio_url
        else:
            media = [{"type": "first_frame", "url": frame}]
            if last_frame is not None:
                media.append({"type": "last_frame", "url": _image_uri(last_frame, normalize_png=True)})
            if driving:
                media.append({"type": "driving_audio", "url": audio_url})
            inputs["media"] = media
            if self.api == _STD:
                params.update(audio=self.spec.native, ratio=aspect if voice_urls else "adaptive")
                if voice_urls:
                    media[0]["type"] = "reference_image"
                    media.extend({"type":"reference_audio", "url":url} for url in voice_urls)
        body = {"model": self.spec.video_model, "parameters": params, "input": inputs}
        if (self.service == "https://dashscope.aliyuncs.com"
                and len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) > 16 * 1024 * 1024):
            raise AgentError("视频请求超过共享域名 16 MiB 限制，请压缩首尾帧后重试。")
        return body

    def _call(self, path, body=None):
        headers = {"Authorization": "Bearer " + self._api_key}
        if path == _VIDEO:
            headers["X-DashScope-Async"] = "enable"
            if self.spec.native and any(m["type"] == "reference_audio" for m in body["input"]["media"]):
                headers["X-DashScope-OssResourceResolve"] = "enable"
        post = body is not None
        request = httpx.Request("POST" if post else "GET", self.service + path, headers=headers, json=body,
                                extensions={"timeout": self._timeout})
        try:
            response = self._transport.handle_request(request)
            try:
                if response.status_code in _REJECTIONS:
                    raise _rejection(response)
                if response.is_success:
                    data = json.loads(response.read())
                    if isinstance(data, dict):
                        return data
            finally:
                response.close()
        except (httpx.HTTPError, OSError, ValueError):
            pass
        if post:
            raise UnknownSubmission(_UNCERTAIN)
        raise AgentError("暂时无法查询百炼任务，请使用原任务编号续查。")

    def submit(self, request):
        """同步图片只有 request_id；异步视频仅按 task_id 查询，禁止自动重发。"""
        image = "messages" in request["input"]
        params = request["parameters"]
        if image:
            if (request["model"] != self.spec.image_model or params.get("n") != 1
                    or params.get("enable_sequential") is not False or params.get("size") not in _SIZES.values()):
                raise AgentError("图片提交参数与项目不符。")
            data = self._call(_IMAGE, request)
            try:
                rid = data["request_id"]
                choices = data["output"]["choices"]
                content = choices[0]["message"]["content"]
                url = content[0]["image"]
                if (_ID.fullmatch(rid) and len(choices) == len(content) == 1 and isinstance(url, str) and url
                        and choices[0].get("finish_reason", "stop") == "stop"
                        and _usage_number((data.get("usage") or {}).get("image_count", 1)) == 1):
                    return {"request_id": rid, "task_id": "", "state": "succeeded", "outputs": 1, "url": url}
            except (KeyError, TypeError, IndexError, AttributeError):
                pass
            raise UnknownSubmission(_UNCERTAIN)
        if (request["model"] != self.spec.video_model or params.get("resolution") != self.spec.video_resolution
                or params.get("prompt_extend") is not False or type(params.get("duration")) is not int
                or params.get("duration") != request_seconds(self.spec, self.options, params.get("duration"))):
            raise AgentError("视频提交参数与项目不符。")
        return self._video_receipt(self._call(_VIDEO, request))

    def query(self, task_id, *, include_disputed=False, prior_disputes=()):
        if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
            raise AgentError("百炼任务编号无效。")
        receipt = self._video_receipt(self._call(_TASK + task_id), task_id, prior_disputes)
        # 普通查询不交付规格有争议的结果；制作端可取回原片单独留存。
        if receipt.get("disputed") and not include_disputed:
            return {"task_id": task_id, "state": "unknown"}
        return receipt

    def _video_receipt(self, data, expected=None, prior_disputes=()):
        output = data.get("output")
        task = output.get("task_id") if isinstance(output, dict) else None
        if expected is not None and task != expected:
            raise AgentError("百炼查询回执与原任务编号不符，请核对原任务。")
        if not isinstance(task, str) or not _ID.fullmatch(task):
            raise UnknownSubmission(_UNCERTAIN)
        state = _STATES.get(str(output.get("task_status")), "unknown")
        result = {"task_id": task, "state": state}
        if state == "failed":
            result["task_status"] = output["task_status"]
            code = _error_code(data)
            if code:
                result["code"] = code
        if state == "succeeded":
            url = output.get("video_url")
            if not isinstance(url, str) or not url.strip():
                return {"task_id": task, "state": "unknown"}
            result["url"] = url
            usage = data["usage"] if isinstance(data.get("usage"), dict) else {}
            served = usage.get("served_model")
            if isinstance(served, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,139}", served):
                result["served_model"] = served
            sr = usage.get("SR")
            resolution = _usage_number(str(sr).strip().upper().removesuffix("P"))
            source = usage.get("input_video_duration")
            # 首次缺项不拒收，已发现的冲突须由原任务明确澄清。
            prior = dispute_fields(prior_disputes)
            checks = [("模型", served, _matches_model(served, self.spec.video_model)),
                      ("分辨率", sr, resolution == int(self.spec.video_resolution[:-1])),
                      ("输入视频时长", source, _usage_number(source) == 0)]
            disputed = [key for key, value, matches in checks
                        if not matches and (value is not None or key in prior)]
            if disputed:
                result["disputed"] = "、".join(disputed)
            duration = _usage_number(usage.get("duration"))
            if duration is None:
                duration = _usage_number(usage.get("output_video_duration"))
            if "disputed" not in result and _number(duration):
                result["billed_seconds"] = duration
        return result

    def download(self, url):
        # 直接使用无客户端默认头、无重定向的传输，避免在 httpx INFO 日志暴露签名。
        try:
            request = httpx.Request("GET", _https(url, oss=True),
                                    extensions={"timeout": self._timeout})
            response = self._transport.handle_request(request)
            try:
                if response.status_code == 200:
                    body = response.read()
                    if body:
                        return body
            finally:
                response.close()
        except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL):
            pass
        raise AgentError("百炼结果下载失败，请从原任务恢复下载，勿重复提交。")


def _usage_number(value):
    """只归一化回执，提交参数仍须严格校验。"""
    if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value.strip()):
        value = float(value)
    if type(value) in (int, float) and 0 <= value < math.inf:
        return value


def _matches_model(served, expected):
    if served == expected:
        return True
    if not isinstance(served, str) or not served.startswith(expected + "-"):
        return False
    suffix = served[len(expected) + 1:]
    try:
        day = date.fromisoformat(suffix).isoformat()
        return suffix in (day, day.replace("-", ""))
    except ValueError:
        return False
