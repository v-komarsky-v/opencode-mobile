"""Gemini-backed `transcribe` WS command: validation, fallback model, secrecy.

The HTTP call is driven through a fake aiohttp session (never the network) and
the command through ``_dispatch_ws_command`` with an injected transcriber, so
the assertions are about the real request body, retry rule and WS contract.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import server  # noqa: E402
from server import (  # noqa: E402
    GeminiTranscribeError,
    _dispatch_ws_command,
    _gemini_transcribe,
    _load_gemini_api_key,
    create_app,
)

SECRET = "AIza-test-secret-key-12345"
AUDIO_B64 = base64.b64encode(b"fake audio bytes").decode()


class FakeClient:
    auth_required = False

    def snapshot(self):
        return {"connected": True, "authRequired": False, "timeline": []}

    def mark_credentials_changed(self):
        pass

    def set_state_provider(self, provider):
        pass

    async def stop(self):
        pass


class FakeAuth:
    async def snapshot(self):
        return {"loggedIn": False, "providers": []}


class FakeResp:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class FakeSession:
    """Records posts and replays queued responses in order."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return self.responses.pop(0)


def gemini_payload(text):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


class TestLoadGeminiApiKey(unittest.TestCase):
    def test_reads_options_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "options.json"
            path.write_text(json.dumps({"gemini_api_key": f"  {SECRET}  "}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(_load_gemini_api_key(path), SECRET)

    def test_falls_back_to_env_when_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "options.json"
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": SECRET}, clear=True):
                self.assertEqual(_load_gemini_api_key(missing), SECRET)

    def test_falls_back_to_env_when_file_has_empty_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "options.json"
            path.write_text(json.dumps({"gemini_api_key": ""}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": SECRET}, clear=True):
                self.assertEqual(_load_gemini_api_key(path), SECRET)


class TestGeminiHttp(unittest.IsolatedAsyncioTestCase):
    async def test_request_body_headers_and_text_extraction(self):
        session = FakeSession([FakeResp(200, gemini_payload("hello world"))])
        text = await _gemini_transcribe(SECRET, AUDIO_B64, "audio/webm", session=session)
        self.assertEqual(text, "hello world")
        self.assertEqual(len(session.calls), 1)
        call = session.calls[0]
        self.assertEqual(
            call["url"],
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-transcribe-1:generateContent",
        )
        self.assertEqual(call["headers"]["x-goog-api-key"], SECRET)
        self.assertEqual(
            call["json"],
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"inline_data": {"mime_type": "audio/webm", "data": AUDIO_B64}}
                        ],
                    }
                ],
                "generationConfig": {"audioTranscriptionConfig": {"mode": "SMART"}},
            },
        )

    async def test_unavailable_preferred_model_retries_with_previous_generation(self):
        session = FakeSession(
            [FakeResp(404, {"error": "not found"}), FakeResp(200, gemini_payload("via fallback"))]
        )
        text = await _gemini_transcribe(SECRET, AUDIO_B64, "audio/webm", session=session)
        self.assertEqual(text, "via fallback")
        self.assertEqual(
            [c["url"] for c in session.calls],
            [
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-transcribe-1:generateContent",
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-3.5-transcribe:generateContent",
            ],
        )

    async def test_429_is_not_retried_and_raises(self):
        session = FakeSession([FakeResp(429, {"error": "quota"})])
        with self.assertRaises(GeminiTranscribeError) as ctx:
            await _gemini_transcribe(SECRET, AUDIO_B64, "audio/webm", session=session)
        self.assertIn("429", str(ctx.exception))
        self.assertEqual(len(session.calls), 1)


class TestTranscribeDispatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []
        self.calls = []

        async def send_json(payload):
            self.sent.append(payload)

        async def broadcast_all(payload):
            pass

        self.send_json, self.broadcast_all = send_json, broadcast_all

    async def dispatch(self, data, *, api_key=SECRET, transcriber=None):
        await _dispatch_ws_command(
            FakeClient(),
            FakeAuth(),
            self.broadcast_all,
            self.send_json,
            data,
            gemini_api_key=api_key,
            transcriber=transcriber,
        )

    def transcriber(self, result="hello world", error=None):
        async def fake(api_key, audio, mime_type):
            self.calls.append((api_key, audio, mime_type))
            if error is not None:
                raise error
            return result

        return fake

    async def test_no_key_errors_without_http_call(self):
        await self.dispatch(
            {"type": "transcribe", "audio": AUDIO_B64, "mimeType": "audio/webm"},
            api_key="",
            transcriber=self.transcriber(),
        )
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["type"], "error")
        self.assertIn("Gemini transcription unavailable", self.sent[0]["error"])
        self.assertIn("browser recognition", self.sent[0]["error"])

    async def test_success_sends_transcribe_result(self):
        await self.dispatch(
            {"type": "transcribe", "audio": AUDIO_B64, "mimeType": "audio/webm;codecs=opus"},
            transcriber=self.transcriber(),
        )
        self.assertEqual(
            self.sent, [{"type": "transcribe_result", "text": "hello world", "engine": "gemini"}]
        )
        # The codecs parameter is stripped before the API call allowlist/payload.
        self.assertEqual(self.calls, [(SECRET, AUDIO_B64, "audio/webm")])

    async def test_invalid_inputs_rejected_before_http(self):
        oversized = base64.b64encode(b"x" * (8 * 1024 * 1024 + 1)).decode()
        cases = [
            ({"type": "transcribe", "audio": "!!!not-base64!!!", "mimeType": "audio/webm"}, "base64"),
            ({"type": "transcribe", "audio": AUDIO_B64, "mimeType": "video/mp4"}, "unsupported"),
            ({"type": "transcribe", "audio": oversized, "mimeType": "audio/webm"}, "too large"),
            ({"type": "transcribe", "mimeType": "audio/webm"}, "audio"),
        ]
        for data, needle in cases:
            with self.subTest(needle=needle):
                self.sent.clear()
                await self.dispatch(data, transcriber=self.transcriber())
                self.assertEqual(self.calls, [])
                self.assertEqual(self.sent[0]["type"], "error")
                self.assertIn(needle, self.sent[0]["error"].lower())

    async def test_429_sends_error_not_result(self):
        await self.dispatch(
            {"type": "transcribe", "audio": AUDIO_B64, "mimeType": "audio/webm"},
            transcriber=self.transcriber(error=GeminiTranscribeError("quota exceeded (HTTP 429)")),
        )
        self.assertEqual([m["type"] for m in self.sent], ["error"])
        self.assertIn("429", self.sent[0]["error"])
        self.assertIn("browser recognition", self.sent[0]["error"])

    async def test_key_appears_in_no_sent_message(self):
        await self.dispatch(
            {"type": "transcribe", "audio": AUDIO_B64, "mimeType": "audio/webm"},
            transcriber=self.transcriber(),
        )
        await self.dispatch(
            {"type": "transcribe", "audio": AUDIO_B64, "mimeType": "audio/webm"},
            transcriber=self.transcriber(error=GeminiTranscribeError("quota exceeded (HTTP 429)")),
        )
        wire = json.dumps(self.sent)
        self.assertNotIn(SECRET, wire)
        self.assertNotIn(AUDIO_B64, wire)

    async def test_create_app_wires_injected_transcriber_and_key(self):
        fake = self.transcriber()
        app = create_app(
            acp=FakeClient(),
            auth=FakeAuth(),
            ttyd_url="",
            gemini_api_key=SECRET,
            transcriber=fake,
        )
        self.assertIs(app["transcriber"], fake)
        self.assertEqual(app["gemini_api_key"], SECRET)
        await app.cleanup()


if __name__ == "__main__":
    unittest.main()
