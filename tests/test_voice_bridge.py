"""Mock TTS provider, real persistence/FFmpeg/local HTTP. No paid API calls."""
import io
import json
import os
from pathlib import Path
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch
import wave

from manju_agent.engine import Production
from manju_agent.media import artifact
from manju_agent.models import Settings
from manju_agent.tts import tts_payload
from manju_agent.util import UnknownSubmission, read_json, write_json, digest
from manju_agent.voice_bridge import VoiceService, make_server
from test_pipeline import temporary_workspace


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = temporary_workspace("voice-")
        self.root = Path(self.temp.name)
        self.settings = Settings()
        self.settings.aliyun.base_url = "https://dashscope.aliyuncs.com/api/v1"
        self.settings.aliyun.tts_model = "cosyvoice-v1"
        self.settings.aliyun.voices = {"hero": "longxiaochun"}
        write_json(self.root / "config.json", self.settings.model_dump())
        self.env = patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-key-only"}); self.env.start()
        self.calls = 0
        self.fail_unknown = False
        def factory(root, settings):
            production = Production(root, settings)
            def synthesize(text, voice, instructions, directory):
                self.calls += 1
                if self.fail_unknown:
                    raise UnknownSubmission("mock timeout: result unknown")
                directory.mkdir(parents=True, exist_ok=True)
                raw = directory / "raw-audio.bin"
                with wave.open(str(raw), "wb") as writer:
                    writer.setnchannels(1); writer.setsampwidth(2); writer.setframerate(24000)
                    writer.writeframes(b"\0\0" * 24000)
                meta = {"raw_audio": artifact(raw), "request_id": "mock-request"}
                write_json(directory / "provider-result.json", meta)
                return raw, meta
            production.aliyun.synthesize = synthesize
            return production
        self.service = VoiceService(self.root, production_factory=factory)

    def tearDown(self):
        self.service.close(); self.env.stop(); self.temp.cleanup()

    def run_request(self, **extra):
        ticket = self.service.submit({"text": "不要开门。", "voice": "hero", **extra})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = self.service.status(ticket)
            if result["state"] in ("succeeded", "failed", "unknown"):
                return ticket, result
            time.sleep(0.02)
        self.fail("mock bridge did not complete")

    def test_old_hash_and_endpoint_cache_invalidation(self):
        expected = {"text": "x", "voice": "v", "instructions": "", "generation": 0,
                    "model": "cosyvoice-v1", "host": self.settings.aliyun.base_url, "simulated": False}
        self.assertEqual(tts_payload(self.settings, "x", "v"), expected)
        self.settings.aliyun.tts_ws_url = "wss://example.com/inference"
        self.assertNotEqual(digest(tts_payload(self.settings, "x", "v")), digest(expected))

    def test_cache_survives_service_restart(self):
        ticket, first = self.run_request()
        self.assertEqual(first["state"], "succeeded"); self.assertEqual(first["duration"], 1)
        self.assertEqual(self.calls, 1); self.assertGreater(len(self.service.audio(ticket)), 48000)
        self.service.records.clear()
        _, second = self.run_request()
        self.assertTrue(second["reused"]); self.assertEqual(self.calls, 1)

    def test_agent_job_is_reused_without_a_second_provider_call(self):
        ticket, first = self.run_request()
        # Same schema/handler result as an Agent job, even though project/line IDs differ.
        from manju_agent.store import Store
        store = Store(self.root / "data/state.db")
        job = store.get(first["job_id"])
        agent = store.ensure("episode", "v1", "tts", "line_1", job["payload"])
        store.update(agent, "succeeded", result=job["result"])
        store.update(first["job_id"], "planned")
        store.close()
        _, reused = self.run_request()
        self.assertEqual(reused["job_id"], agent); self.assertEqual(self.calls, 1)

    def test_payload_lookup_reuses_canvas_audio_for_agent(self):
        _, first = self.run_request()
        from manju_agent.store import Store
        store = Store(self.root / "data/state.db")
        try:
            payload = tts_payload(self.settings, "不要开门。", "longxiaochun")
            match = store.reusable_payload("tts", payload)
            self.assertEqual(match["job_id"], first["job_id"])
            self.assertIsNone(store.reusable_payload("tts", payload | {"generation": 1}))
            self.assertIsNone(store.reusable_payload("tts", payload, exclude=first["job_id"]))
        finally:
            store.close()

    def test_generation_and_voice_changes_create_candidates(self):
        _, first = self.run_request()
        _, second = self.run_request(generation=1)
        _, third = self.run_request(voice_id="longshu")
        self.assertEqual(self.calls, 3)
        self.assertNotEqual(first["job_id"], second["job_id"])
        self.assertNotEqual(first["job_id"], third["job_id"])
        self.assertTrue(Path(self.service.records[digest(tts_payload(self.settings, "不要开门。", "longxiaochun"))[:32]]["path"]).is_file())

    def test_unknown_is_not_automatically_resubmitted(self):
        self.fail_unknown = True
        _, first = self.run_request(); self.assertEqual(first["state"], "unknown")
        _, second = self.run_request(); self.assertEqual(second["state"], "unknown")
        self.assertEqual(self.calls, 1)
        self.fail_unknown = False
        _, third = self.run_request(retry_unknown=True)
        self.assertEqual(third["state"], "succeeded"); self.assertEqual(self.calls, 2)

    def test_parallel_identical_requests_share_one_task(self):
        request = {"text": "不要开门。", "voice": "hero"}
        tickets = [self.service.submit(request) for _ in range(6)]
        self.assertEqual(len(set(tickets)), 1)
        _, result = self.run_request()
        self.assertEqual(result["state"], "succeeded"); self.assertEqual(self.calls, 1)

    def test_damaged_audio_is_not_served_and_old_candidate_is_preserved(self):
        ticket, first = self.run_request()
        path = Path(self.service.records[ticket]["path"])
        path.write_bytes(b"broken")
        with self.assertRaisesRegex(Exception, "校验"):
            self.service.audio(ticket)
        _, second = self.run_request()
        self.assertEqual(second["state"], "succeeded"); self.assertEqual(self.calls, 2)
        self.assertEqual(path.read_bytes(), b"broken")

    def test_character_budget_and_configuration_errors(self):
        with self.assertRaisesRegex(Exception, "音色"):
            self.service.submit({"text": "hello", "voice": "missing"})
        with self.assertRaisesRegex(Exception, "预算"):
            self.service.submit({"text": "x" * 10001, "voice": "hero"})
        self.assertTrue(self.service.configuration()["ready"])
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": ""}):
            self.assertFalse(self.service.configuration()["ready"])

    def test_http_authentication_origin_and_audio_routes(self):
        server = make_server(self.root, 0, service=self.service, token="local-test-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urlopen(base + "/health") as response:
                self.assertEqual(json.load(response)["protocol"], "manju-voice-v1")
            for headers in ({}, {"X-Manju-Token": "local-test-token", "Origin": "https://example.com"}):
                with self.assertRaises(HTTPError) as failure:
                    urlopen(Request(base + "/config", headers=headers))
                self.assertIn(failure.exception.code, (401, 403))
            headers = {"X-Manju-Token": "local-test-token"}
            with urlopen(Request(base + "/config", headers=headers)) as response:
                value = json.load(response)
                self.assertNotIn("api_key", value)
                self.assertNotIn("test-key-only", json.dumps(value))
            ticket, result = self.run_request()
            with urlopen(Request(base + "/audio/" + ticket, headers=headers)) as response:
                self.assertEqual(response.headers.get_content_type(), "audio/wav")
            with self.assertRaises(HTTPError):
                urlopen(Request(base + "/audio/../../config.json", headers=headers))
        finally:
            server.shutdown(); server.server_close(); thread.join(3)


if __name__ == "__main__":
    unittest.main()
