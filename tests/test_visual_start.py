import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from manju_agent.aliyun import AliyunClient
from manju_agent.models import AliyunSettings
from manju_agent.quality import visual_request_options
from manju_agent.util import AgentError, read_json, write_json
from manju_agent.validation_budget import call_marked, pending_marker


class VisualStartTests(unittest.TestCase):
    def test_selected_vl_model_uses_json_without_thinking(self):
        options = visual_request_options("qwen3-vl-plus")
        self.assertEqual(options, {"response_format": {"type": "json_object"}, "enable_thinking": False})
        self.assertEqual(visual_request_options("qwen3.8-flash"), options)
        self.assertEqual(visual_request_options("qwen-vl-max"), {})

    def test_rejection_receipt_is_redacted_and_not_retried(self):
        calls = []
        key = "sk-private-test-credential"
        def rejected(**kwargs):
            calls.append(kwargs["model"])
            return {"status_code": 404, "code": "InvalidParameter", "request_id": "rejected-test",
                    "message": "Unknown model; Bearer " + key}
        client = AliyunClient(AliyunSettings(base_url="https://dashscope.aliyuncs.com/api/v1"), call=rejected)
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"DASHSCOPE_API_KEY": key}):
            marker = Path(folder) / "request.json"
            write_json(marker, {"state": "submitting"})
            with self.assertRaises(AgentError) as error:
                call_marked(client, marker, model="unavailable-model", messages=[])
            receipt = read_json(marker)
            self.assertEqual(error.exception.problem["code"], "aliyun_request_rejected")
            self.assertEqual(receipt["state"], "rejected")
            self.assertEqual(receipt["provider_response"]["request_id"], "rejected-test")
            self.assertEqual(receipt["provider_response"]["http_status"], 404)
            self.assertNotIn(key, str(receipt))
            self.assertTrue(pending_marker(marker))
            self.assertEqual(calls, ["unavailable-model"])
