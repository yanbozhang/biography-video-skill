import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from biography_video.models import Settings
from biography_video.providers.api import APIProvider, ProviderRejected, data_uri, validate_base
from biography_video.store import SubmissionUnknown


class ProviderTests(unittest.TestCase):
    def provider(self, handler):
        return APIProvider(Settings(), httpx.Client(transport=httpx.MockTransport(handler)))

    def test_chat_contract_and_json_result(self):
        def handler(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertIn("messages", json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})
        p = self.provider(handler)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "TEST_ONLY_NOT_A_CREDENTIAL"}):
            self.assertEqual(p.chat("system", "user"), {"ok": True})
        p.close()

    def test_post_5xx_is_unknown_and_not_retried(self):
        calls = []
        def handler(request):
            calls.append(1)
            return httpx.Response(503, text="private response content")
        p = self.provider(handler)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "TEST_ONLY_NOT_A_CREDENTIAL"}):
            with self.assertRaises(SubmissionUnknown) as caught:
                p.chat("system", "user")
            self.assertNotIn("private response", str(caught.exception))
        self.assertEqual(len(calls), 1)
        p.close()

    def test_http_429_does_not_retry_paid_submission(self):
        p = self.provider(lambda request: httpx.Response(429, text="secret"))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "TEST_ONLY_NOT_A_CREDENTIAL"}):
            with self.assertRaisesRegex(ProviderRejected, "429"):
                p.chat("system", "user")
        p.close()

    def test_image_edits_uploads_original_reference(self):
        buffer = io.BytesIO()
        Image.new("RGB", (16, 16)).save(buffer, format="PNG")
        raw = buffer.getvalue()
        def handler(request):
            self.assertEqual(request.url.path, "/v1/images/edits")
            self.assertIn(b'name="image[]"', request.content)
            self.assertIn(raw, request.content)
            self.assertIn(b'name="input_fidelity"\r\n\r\nhigh', request.content)
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(raw).decode()}]})
        p = self.provider(handler)
        with tempfile.TemporaryDirectory(dir=os.environ.get("BIOGRAPHY_TEST_TMP")) as tmp:
            ref, out = Path(tmp)/"ref.png", Path(tmp)/"out.png"
            ref.write_bytes(raw)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "TEST_ONLY_NOT_A_CREDENTIAL"}):
                p.image("keep identity", [ref], out)
            self.assertEqual(out.read_bytes(), raw)
        p.close()

    def test_runway_request_uses_first_frame_contract(self):
        def handler(request):
            body = json.loads(request.content)
            self.assertEqual(request.url.path, "/v1/image_to_video")
            self.assertTrue(body["promptImage"].startswith("data:image/png;base64,"))
            self.assertEqual(request.headers["X-Runway-Version"], "2024-11-06")
            self.assertEqual(body["duration"], 5)
            return httpx.Response(200, json={"id": "task-id"})
        p = self.provider(handler)
        with tempfile.TemporaryDirectory(dir=os.environ.get("BIOGRAPHY_TEST_TMP")) as tmp:
            img = Path(tmp)/"ref.png"
            Image.new("RGB", (16,16)).save(img)
            with patch.dict(os.environ, {"RUNWAY_API_KEY": "TEST_ONLY_NOT_A_CREDENTIAL"}):
                self.assertEqual(p.submit_video("slow", img, 5, "1280:720"), "task-id")
        p.close()

    def test_credentials_cannot_be_embedded_in_urls(self):
        for url in ["http://api.example.com", "https://user:pass@api.example.com", "https://api.example.com?token=x"]:
            with self.assertRaises(ValueError):
                validate_base(url)
