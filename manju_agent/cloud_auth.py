"""北京百炼的本地凭据校验、只读模型授权查询和显式制作入口。"""
from __future__ import annotations

import json
import os
import re
from contextlib import nullcontext

import httpx

from .bailian import BailianClient
from .util import AgentError

_BEIJING = re.compile(
    r"https://(dashscope\.aliyuncs\.com|"
    r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.cn-beijing\.maas\.aliyuncs\.com)"
    r"/(?:api|compatible-mode)/v1/?"
)
_INVALID_REPLY = "百炼模型授权回执不完整或格式异常，无法核实权限。"


def service_url(settings) -> str:
    """匹配完整地址，拒绝其他地域、第三方代理、带凭据或额外参数的地址。"""
    match = _BEIJING.fullmatch(settings.aliyun.base_url)
    if not match or match[2] in {"trial", "coding", "coding-plan", "token-plan", "workspaceid"}:
        raise AgentError("全云端制作须使用北京百炼标准服务地址，请核对 aliyun.base_url。")
    host = match[1]
    ws = settings.aliyun.tts_ws_url
    if ws and ws != f"wss://{host}/api-ws/v1/inference":
        raise AgentError("请留空 aliyun.tts_ws_url，或填写与北京百炼服务同一主机的语音地址。")
    return "https://" + host


def _credentials(settings):
    service = service_url(settings)
    name = settings.aliyun.api_key_env
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise AgentError("请将 aliyun.api_key_env 设为环境变量名，不要填写密钥值。")
    key = os.environ.get(name)
    if not key:
        raise AgentError("未找到百炼 API Key，请在本机设置 aliyun.api_key_env 指定的环境变量。")
    if not re.fullmatch(r"sk-[!-~]+", key) or key.startswith("sk-sp-"):
        raise AgentError("请使用北京百炼通用 API Key，检查是否有空格、换行或误用套餐专属密钥。")
    return service, key


def validate_credentials(settings) -> str:
    """只检查本地设置，不联网，不返回密钥。"""
    return _credentials(settings)[0]


def _transport():
    try:
        return httpx.HTTPTransport(trust_env=False, retries=0)
    except (OSError, ValueError, httpx.HTTPError):
        raise AgentError("无法初始化百炼安全连接，请检查本机网络及证书。") from None


def create_client(settings, spec, options) -> BailianClient:
    """仅构造客户端，禁止在构造时查询或生成。"""
    service, key = _credentials(settings)
    transport = _transport()
    try:
        client = BailianClient(spec, options, transport=transport, api_key=key,
                               timeout=settings.aliyun.timeout_seconds)
    except Exception:
        transport.close()
        raise
    client.service = service
    return client


def _permission_page(transport, service, key, timeout, model, page):
    # 默认 AUTHORIZABLE 只表示可以授权。这里明确要求已授权的推理权限。
    request = httpx.Request(
        "GET", service + "/api/v1/models/permissions",
        params={"authorization_scope": "AUTHORIZED", "action": "INFERENCE",
                "model": model, "page_no": page, "page_size": 200},
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        extensions={"timeout": timeout},
    )
    response = transport.handle_request(request)
    try:
        status = response.status_code
        if status == 401:
            raise AgentError("百炼鉴权失败（401），请核对北京业务空间、密钥及有效期。")
        if status == 403:
            raise AgentError("百炼拒绝查询授权（403），请核对业务空间、密钥权限及 IP 白名单。")
        if status in (404, 405):
            raise AgentError("模型授权查询接口不可用，请核对北京业务空间专属地址。", code="probe_unavailable")
        if response.is_redirect:
            raise AgentError("模型授权查询接口不可用，请核对北京业务空间专属地址。不会跟随重定向。")
        if status in (408, 429) or 500 <= status < 600:
            raise AgentError(f"百炼模型授权查询暂不可用（HTTP {status}）。", code="probe_unavailable")
        if status != 200:
            raise AgentError(f"百炼模型授权查询失败（HTTP {status}），无法确认权限。")
        data = json.loads(response.read())
    finally:
        response.close()
    if isinstance(data, dict) and (data.get("success") is False or data.get("code") is not None):
        raise AgentError("百炼未返回成功的模型授权回执，请检查业务空间与查询权限。")
    if not isinstance(data, dict) or data.get("success") is not True:
        raise AgentError(_INVALID_REPLY, code="probe_unavailable")
    output = data.get("output")
    if (not isinstance(output, dict) or type(output.get("total")) is not int or output["total"] < 0
            or type(output.get("page_no", page)) is not int or output.get("page_no", page) != page
            or not isinstance(output.get("permissions"), list)):
        raise AgentError(_INVALID_REPLY, code="probe_unavailable")
    return output["total"], output["permissions"]


def _has_inference(transport, service, key, timeout, model) -> bool | None:
    # 精确过滤通常只有一条记录。兼容分页结果，遇到重复页或不一致的总数即停止。
    seen = set()
    expected = None
    granted = False
    for page in range(1, 21):
        total, rows = _permission_page(transport, service, key, timeout, model, page)
        if (expected is not None and expected != total) or len(seen) + len(rows) > total:
            raise AgentError(_INVALID_REPLY)
        expected = total
        for row in rows:
            mid = row.get("model") if isinstance(row, dict) else None
            if not isinstance(mid, str) or not mid or mid in seen:
                raise AgentError(_INVALID_REPLY)
            seen.add(mid)
            if mid == model:
                permissions = row.get("permissions")
                if not isinstance(permissions, dict) or type(permissions.get("inference")) is not bool:
                    raise AgentError(_INVALID_REPLY, code="probe_unavailable")
                granted = permissions["inference"]
        if len(seen) == total:
            # 默认空间实际能推理时，AUTHORIZED 也可能返回空列表。
            return granted if total else None
        if not rows:
            break
    raise AgentError(_INVALID_REPLY)


def probe_access(settings, models, *, transport=None) -> list[dict]:
    """仅在显式预检时调用。只查所选模型，不发送剧本、素材或推理请求。"""
    checks = []
    try:
        service, key = _credentials(settings)
        models = () if isinstance(models, (str, bytes)) else tuple(models or ())
        if not models or any(not isinstance(m, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", m)
                             or m.startswith("sk-") for m in models):
            raise AgentError("请核对云端制作需要的模型编号，未发起授权查询。")
        timeout = httpx.Timeout(min(10, settings.aliyun.timeout_seconds)).as_dict()
        with (nullcontext(transport) if transport is not None else _transport()) as http:
            for model in dict.fromkeys(models):
                granted = _has_inference(http, service, key, timeout, model)
                if granted is None:
                    checks.append(dict(name="模型权限 · " + model, status="error", code="empty_authorized_list",
                                       message="授权列表为空，未查到该模型的推理权限。"))
                    continue
                checks.append(dict(name="模型权限 · " + model, status="ok" if granted else "error",
                                   message="业务空间已授权推理。" if granted else
                                   "未查到该模型的推理授权，请核对模型编号并在业务空间开通。"))
        checks.insert(0, dict(name="百炼鉴权", status="ok", message="已通过模型授权查询接口鉴权。"))
        checks.append(dict(name="密钥使用限制", status="warning",
                           message="业务空间授权之外，实际调用还受密钥模型范围、IP 白名单、余额和额度限制。"))
    except AgentError as exc:
        checks.append(dict(name="百炼鉴权与授权查询", status="error", message=str(exc)))
        if exc.problem["code"] == "probe_unavailable":
            checks[-1]["unverified"] = True
    except (ValueError, RecursionError):
        checks.append(dict(name="百炼授权查询", status="error", message=_INVALID_REPLY, unverified=True))
    except httpx.TimeoutException:
        checks.append(dict(name="百炼授权查询", status="error", message="百炼授权查询超时。", unverified=True))
    except (OSError, httpx.HTTPError):
        checks.append(dict(name="百炼授权查询", status="error", message="连接百炼失败或超时，无法确认权限。"))
    return checks
