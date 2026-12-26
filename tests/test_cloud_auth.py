"""只使用合成设置、假环境变量和内存回执，不调用百炼。"""
import os
import unittest
from unittest.mock import patch

import httpx

from manju_agent.cloud_auth import create_client, probe_access, service_url, validate_credentials
from manju_agent.models import Settings
from manju_agent.util import AgentError
from test_bailian import specs, video_receipt


HOST = "ws-unit.cn-beijing.maas.aliyuncs.com"
SERVICE = "https://" + HOST
ENV = "MANJU_TEST_ONLY_AUTH"
KEY = "sk-unit-test-only"


def row(model, inference=True):
    return {"model": model, "permissions": {"inference": inference}}


def receipt(*rows, page=1, total=None):
    return httpx.Response(200, json={"code": None, "success": True,
                                     "output": {"total": len(rows) if total is None else total,
                                                "page_no": page, "permissions": rows}})


class CloudAuthTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(aliyun=dict(base_url=SERVICE + "/api/v1", api_key_env=ENV,
                                            timeout_seconds=36))
        self.aliyun = self.settings.aliyun
        self.calls, self.replies = [], []
        self.transport = httpx.MockTransport(self.handle)
        self.addCleanup(self.transport.close)
        env = patch.dict(os.environ, {ENV: KEY})
        env.start()
        self.addCleanup(env.stop)

    def handle(self, request):
        self.calls.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def probe(self, *models):
        checks = probe_access(self.settings, models, transport=self.transport)
        self.assertTrue(checks)
        self.assertNotIn(KEY, repr(checks))
        return checks

    def error(self, *models):
        checks = self.probe(*models)
        self.assertTrue(any(c["status"] == "error" for c in checks))
        return repr(checks)

    def test_beijing_hosts_and_protocols(self):
        for host in (HOST, "dashscope.aliyuncs.com"):
            for path in ("/api/v1", "/compatible-mode/v1/"):
                self.aliyun.base_url = "https://" + host + path
                self.aliyun.tts_ws_url = f"wss://{host}/api-ws/v1/inference"
                self.assertEqual(validate_credentials(self.settings), "https://" + host)
        self.assertFalse(self.calls)

    def test_other_hosts_plans_and_address_injection_fail_locally(self):
        for base in ("http://" + HOST, SERVICE + ":443", SERVICE + "@evil.example",
                     SERVICE + ".evil.example", "https://u@" + HOST, SERVICE + "?secret=" + KEY,
                     SERVICE + "#", SERVICE + "\\", SERVICE + "\n", SERVICE + "/../x",
                     "https://dashscope-intl.aliyuncs.com", "https://trial.cn-beijing.maas.aliyuncs.com",
                     "https://x.y.cn-beijing.maas.aliyuncs.com", "https://ws-unit.us-east-1.maas.aliyuncs.com"):
            self.aliyun.base_url = base + "/api/v1"
            self.error("model")
            with self.assertRaises(AgentError):
                create_client(self.settings, *specs())
        self.aliyun.base_url = SERVICE + "/api/v1"
        for ws in ("wss://evil.example", "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
                   "wss://" + HOST + "/api-ws/v1/inference?token=" + KEY):
            self.aliyun.tts_ws_url = ws
            self.error("model")
        self.assertFalse(self.calls)

    def test_never_uses_fallback_secret_or_echoes_credentials(self):
        os.environ["DASHSCOPE_API_KEY"] = KEY
        del os.environ[ENV]
        self.assertEqual(service_url(self.settings), SERVICE)
        self.error("model")
        for key in ("", KEY + "\r\nX-Other: x", " " + KEY, "sk-sp-fake", "密钥", "other"):
            os.environ[ENV] = key
            self.error("model")
            with self.assertRaises(AgentError):
                create_client(self.settings, *specs())
        self.aliyun.api_key_env = KEY
        self.error("model")
        self.assertFalse(self.calls)

    def test_incomplete_or_unsafe_model_list_makes_no_request(self):
        for models in ((), ("",), ("valid", "m&action=other"), ("m\n",), ("m", None), (KEY,)):
            self.error(*models)
        for models in ("model", None, iter([])):
            checks = probe_access(self.settings, models, transport=self.transport)
            self.assertEqual(checks[0]["status"], "error")
        self.assertFalse(self.calls)

    def test_exact_read_only_query_deduplicates_models_and_warns_about_key_scope(self):
        models = ["text", "vl", "tts", "picture.1", "video-2"]
        self.replies.extend(receipt(row(m)) for m in models)
        checks = self.probe(*models, "text")
        self.assertFalse(any(c["status"] == "error" for c in checks))
        self.assertTrue(any(c["status"] == "warning" and "IP" in c["message"] for c in checks))
        self.assertEqual(len(self.calls), len(models))
        for m, request in zip(models, self.calls):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.content, b"")
            self.assertEqual(request.url.host, HOST)
            self.assertEqual(request.url.path, "/api/v1/models/permissions")
            self.assertEqual(dict(request.url.params), dict(authorization_scope="AUTHORIZED", action="INFERENCE",
                                                            model=m, page_no="1", page_size="200"))
            self.assertEqual(request.headers["authorization"], "Bearer " + KEY)
            self.assertEqual(request.extensions["timeout"]["read"], 10)

    def test_pagination_and_wrong_model_are_not_grants(self):
        self.replies.extend([receipt(row("other"), total=2), receipt(row("m"), total=2, page=2)])
        self.assertFalse(any(c["status"] == "error" for c in self.probe("m")))
        self.assertEqual([r.url.params["page_no"] for r in self.calls], ["1", "2"])
        for reply in (receipt(row("m-v2")), receipt(), receipt(row("m", False))):
            self.replies.append(reply)
            self.assertIn("未查到", self.error("m"))

    def test_malformed_untrusted_receipts_fail_closed(self):
        for reply in (receipt(row("m", 1)), receipt(row("m", "true")), receipt({"model": "m"}),
                      receipt(row("m"), total=0), receipt(row("m"), page=2), receipt(total=1),
                      httpx.Response(200, text=KEY), httpx.Response(200, json={"success": False, "message": KEY}),
                      httpx.Response(200, json={"data": [{"id": "m"}]})):
            self.replies.append(reply)
            self.assertNotIn("未查到", self.error("m"))
        self.replies.extend([receipt(row("other"), total=2), receipt(row("other"), total=2, page=2)])
        self.assertIn("回执", self.error("m"))
        self.replies.extend([receipt(row("m"), total=2), receipt(row("m", False), total=2, page=2)])
        self.assertIn("回执", self.error("m"))

    def test_network_and_auth_failures_stop_without_retry_or_redirect(self):
        for status in (301, 307, 401, 403, 404, 405, 429, 500):
            response = httpx.Response(status, text=KEY, headers={"location": "https://evil.example/" + KEY})
            self.replies.append(response)
            before = len(self.calls)
            message = self.error("m", "n")
            self.assertNotIn("未查到", message)
            self.assertIn(str(status) if status in (401, 403, 429, 500) else "专属地址", message)
            self.assertEqual(len(self.calls), before + 1)
            self.assertTrue(response.is_closed)
        self.replies.append(httpx.ReadTimeout(KEY))
        self.assertIn("超时", self.error("m"))
        self.assertTrue(all(r.url.host == HOST for r in self.calls))

    def test_real_factory_is_lazy_and_uses_new_credentials_and_timeouts(self):
        with patch.object(httpx.HTTPTransport, "handle_request", side_effect=self.transport.handle_request):
            for key in (KEY, KEY + "-rotated"):
                os.environ[ENV] = key
                count = len(self.calls)
                client = create_client(self.settings, *specs())
                try:
                    self.assertFalse(client.simulated)
                    self.assertEqual(client.service, SERVICE)
                    self.assertEqual(len(self.calls), count)
                    self.replies.append(receipt(row("m")))
                    checks = probe_access(self.settings, ["m"])
                    self.assertFalse(any(c["status"] == "error" for c in checks))
                    self.replies.append(httpx.Response(200, json=video_receipt("RUNNING")))
                    self.assertEqual(client.query("vid-1")["state"], "running")
                    request = self.calls[-1]
                    self.assertEqual(str(request.url), SERVICE + "/api/v1/tasks/vid-1")
                    self.assertEqual(request.extensions["timeout"]["read"], 36)
                    for req in self.calls[count:]:
                        self.assertEqual(req.headers["authorization"], "Bearer " + key)
                finally:
                    client.close()

    def test_unverified_is_distinct_from_rejection_and_insecure_transport(self):
        self.aliyun.base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        for reply in (httpx.Response(404), httpx.Response(405), httpx.Response(503), httpx.ReadTimeout(KEY),
                      httpx.Response(200, json={"success": True, "output": {"items": []}})):
            self.replies.append(reply)
            self.assertTrue(self.probe("video", "image")[-1]["unverified"])
        self.assertEqual(len(self.calls), 5)
        for reply in (httpx.Response(401), httpx.Response(403), httpx.Response(307),
                      httpx.Response(200, json={"success": False, "code": "AccessDenied"}),
                      httpx.ConnectError(KEY), receipt(), receipt(row("video", False))):
            self.replies.append(reply)
            result = self.probe("video")
            self.assertTrue(any(c["status"] == "error" for c in result))
            self.assertFalse(any(c.get("unverified") for c in result))
