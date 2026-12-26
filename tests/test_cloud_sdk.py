"""执行真实 SDK 的序列化、传输选择和响应解析，仅最底层网络替换为内存回执。"""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import requests

from manju_agent.aliyun import AliyunClient
from manju_agent.models import AliyunSettings
from manju_agent.util import AgentError, UnknownSubmission


KEY = "sk-cloud-sdk-test-only"
AUDIO = "https://example.oss-cn-beijing.aliyuncs.com/audio?Signature=offline-private"
MESSAGES = [{"role": "user", "content": [{"text": "仅供离线验证"}]}]
RESULT = {"request_id": "sdk-test", "output": {"choices": [
    {"message": {"role": "assistant", "content": [{"text": "收到"}]}, "finish_reason": "stop"}]}}


class CloudSDKTests(unittest.TestCase):
    def setUp(self):
        self.settings = AliyunSettings(base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                                       tts_model="qwen3-tts-instruct-flash", api_key_env="UNIT_TEST_API_KEY",
                                       timeout_seconds=23)
        self.calls, self.replies = [], []
        self.enterContext(patch.dict(os.environ, {self.settings.api_key_env: KEY}))
        self.transport = httpx.MockTransport(self.reply)
        self.addCleanup(self.transport.close)
        self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", side_effect=self.send))
        self.client = AliyunClient(self.settings, transport=self.transport)
        self.client.cloud_mode = True

    def reply(self, req):
        self.calls.append(req)
        result = self.replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def send(self, request, **kwargs):
        # 实际 SDK 走 requests。适配器以下使用同一个 MockTransport，禁止真实连接。
        value = self.transport.handle_request(httpx.Request(
            request.method, request.url, headers=request.headers, content=request.body,
            extensions={"timeout": kwargs["timeout"], "proxies": kwargs.get("proxies")}))
        result = requests.Response()
        result.request, result.url = request, request.url
        result.status_code = value.status_code
        result.headers.update(value.headers)
        result._content, result._content_consumed = value.read(), True
        return result

    def test_real_sdk_preserves_selected_service_and_streaming(self):
        self.replies.append(httpx.Response(200, json=RESULT))
        self.assertEqual(self.client.call(model="story", messages=MESSAGES)["request_id"], "sdk-test")
        self.settings.base_url = "https://ws-unit.cn-beijing.maas.aliyuncs.com/api/v1"
        self.replies.append(httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                           text="data: " + json.dumps(RESULT) + "\n\n"))
        result = self.client.call(model="review", messages=MESSAGES, stream=True, incremental_output=True)
        self.assertEqual(result["output"]["choices"][0]["message"]["content"], "收到")
        self.assertEqual(len(self.calls), 2)
        for request, host, model in zip(self.calls, ("dashscope.aliyuncs.com", "ws-unit.cn-beijing.maas.aliyuncs.com"),
                                        ("story", "review")):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.host, host)
            self.assertEqual(request.url.path, "/api/v1/services/aigc/multimodal-generation/generation")
            self.assertEqual(request.headers["Authorization"], "Bearer " + KEY)
            self.assertEqual(request.extensions["timeout"], 23)
            self.assertFalse(request.extensions["proxies"])
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], model)
            self.assertEqual(payload["input"]["messages"], MESSAGES)
            self.assertNotIn(KEY, repr(payload))
            self.assertNotIn("session", payload["parameters"])

    def test_no_sdk_or_outer_auto_retry_even_on_unknown_transport_failure(self):
        with patch("manju_agent.aliyun.time.sleep") as sleep, self.assertLogs("dashscope", level="ERROR") as logs:
            for error in (requests.ConnectionError(KEY), requests.ReadTimeout(KEY)):
                self.replies.append(error)
                before = len(self.calls)
                with self.assertRaises(UnknownSubmission) as failure:
                    self.client.call(model="review", messages=MESSAGES)
                self.assertNotIn(KEY, repr(failure.exception.problem))
                self.assertEqual(len(self.calls), before + 1)
            sleep.assert_not_called()
        self.assertNotIn(KEY, repr(logs.output))

    def test_redirects_never_replay_the_body_or_send_credentials_elsewhere(self):
        with self.assertLogs("dashscope", level="ERROR"):
            for status in (301, 302, 307, 308):
                self.replies.append(httpx.Response(status, headers={"Location": "https://other.example/"}))
                before = len(self.calls)
                with self.assertRaises(UnknownSubmission):
                    self.client.call(model="story", messages=MESSAGES)
                self.assertEqual(len(self.calls), before + 1)
        self.assertTrue(all(r.url.host == "dashscope.aliyuncs.com" for r in self.calls))

    def test_http_denial_keeps_safe_evidence(self):
        self.replies.append(httpx.Response(403, json={"code": KEY, "message": "Bearer " + KEY,
                                                      "request_id": KEY}))
        with self.assertRaises(AgentError) as failure:
            self.client.call(model="story", messages=MESSAGES)
        self.assertEqual(failure.exception.problem["code"], "aliyun_request_rejected")
        self.assertNotIn(KEY, repr(failure.exception.problem))
        self.assertEqual(len(self.calls), 1)

    def test_credential_or_host_change_blocks_before_sdk_transport(self):
        self.settings.base_url = "https://proxy.example/api/v1"
        with self.assertRaises(AgentError):
            self.client.call(model="story", messages=MESSAGES)
        self.settings.base_url = "https://dashscope.aliyuncs.com/api/v1"
        del os.environ[self.settings.api_key_env]
        with self.assertRaises(AgentError):
            self.client.call(model="story", messages=MESSAGES)
        self.assertFalse(self.calls)

    def test_real_sdk_qwen_tts_keeps_receipt_across_redirect_and_download_failure(self):
        receipt = {"request_id": "tts-unit", "output": {"audio": {"url": AUDIO}}}
        self.replies.extend([httpx.Response(200, json=receipt),
                             httpx.Response(307, headers={"Location": "https://other.example/"}),
                             httpx.ReadError(AUDIO), httpx.Response(200, content=b"local-test-audio")])
        with TemporaryDirectory() as temp:
            args = ("模拟台词", "Cherry", "平静", Path(temp))
            for error in (AgentError, httpx.TransportError):
                with self.assertRaises(error) as failure:
                    self.client.synthesize(*args)
                self.assertNotIn(AUDIO, str(failure.exception))
            raw, saved = self.client.synthesize(*args)
            self.assertEqual(raw.read_bytes(), b"local-test-audio")
            self.assertEqual(saved["request_id"], "tts-unit")
            self.assertNotIn("audio_url", saved)
            self.assertNotIn(KEY, (Path(temp) / "provider-result.json").read_text(encoding="utf-8"))
        self.assertEqual([r.method for r in self.calls], ["POST", "GET", "GET", "GET"])
        for download in self.calls[1:]:
            self.assertEqual(str(download.url), AUDIO)
            self.assertNotIn("Authorization", download.headers)
