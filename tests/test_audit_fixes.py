"""Audit-fix tests: ingress source guard, slow WS commands, terminal headers.

These are behavioural where practical: the ingress middleware is driven with
``make_mocked_request(...).clone(remote=...)`` (aiohttp's only supported way to
fake ``request.remote``) as well as through a real ``TestClient`` on loopback,
the slow-command behaviour goes over a real WebSocket on one connection, and
the terminal proxy is driven against a fake ttyd upstream capturing headers.
"""

from __future__ import annotations

import asyncio
import base64
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import server  # noqa: E402
from server import create_app  # noqa: E402

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request  # noqa: E402
from multidict import CIMultiDict  # noqa: E402

import logging

logging.getLogger("opencode.server").addHandler(logging.NullHandler())

AUDIO_B64 = base64.b64encode(b"fake audio bytes").decode()


class FakeClient:
    def __init__(self) -> None:
        self.connected = True
        self.agent_info = {"name": "fake"}
        self.cwd = "/tmp"
        self.active_session_id = "sess-1"
        self.auth_required = False
        self.credentials_changed = False
        self.state_provider = None
        self.calls: list[tuple] = []

    def snapshot(self) -> dict:
        return {
            "connected": True,
            "authRequired": self.auth_required,
            "sessionId": self.active_session_id,
            "timeline": [],
        }

    def set_state_provider(self, provider) -> None:
        self.state_provider = provider

    def subscribe(self, callback):
        self.calls.append(("subscribe",))
        return lambda: self.calls.append(("unsubscribe",))

    def mark_credentials_changed(self) -> None:
        self.credentials_changed = True

    async def start(self) -> None:
        self.connected = True

    async def new_session(self, mode_id=None) -> None:
        self.calls.append(("new_session", mode_id))

    async def stop(self) -> None:
        self.calls.append(("stop",))

    async def restart(self) -> None:
        self.calls.append(("restart",))

    async def run_cli_info(self, name: str) -> dict:
        self.calls.append(("info", name))
        return {"command": name, "data": None, "text": "ok"}


class FakeAuth:
    def __init__(self) -> None:
        self.logged_in = False
        self.imported: list[str] = []
        self.key_logins: list[tuple[str, str]] = []
        self.logged_out: list[str] = []

    async def snapshot(self) -> dict:
        return {"loggedIn": self.logged_in, "providers": []}

    async def import_credentials(self, payload: str) -> dict:
        self.imported.append(payload)
        self.logged_in = True
        return await self.snapshot()

    async def login_with_key(self, provider: str, key: str) -> dict:
        self.key_logins.append((provider, key))
        self.logged_in = True
        return await self.snapshot()

    async def logout(self, provider: str) -> dict:
        self.logged_out.append(provider)
        self.logged_in = False
        return await self.snapshot()


class TestIngressSourceGuard(unittest.IsolatedAsyncioTestCase):
    def test_helper_allows_supervisor_and_loopback_only(self) -> None:
        allowed = server._is_allowed_remote
        for remote in ("172.30.32.2", "127.0.0.1", "::1"):
            self.assertTrue(allowed(remote), remote)
        for remote in ("192.168.1.50", "10.0.0.5", "172.30.32.3", "", None,
                       "172.30.32.2.evil.example", "127.0.0.1 "):
            self.assertFalse(allowed(remote), repr(remote))

    async def test_middleware_rejects_foreign_remote_with_403(self) -> None:
        async def handler(_request):
            return web.Response(text="ok")

        for remote in ("192.168.1.50", "172.30.32.99"):
            request = make_mocked_request("GET", "/api/health").clone(remote=remote)
            resp = await server._ingress_source_middleware(request, handler)
            self.assertEqual(resp.status, 403, remote)

    async def test_middleware_passes_allowed_remotes(self) -> None:
        async def handler(_request):
            return web.Response(text="ok")

        for remote in ("172.30.32.2", "127.0.0.1", "::1"):
            request = make_mocked_request("GET", "/api/health").clone(remote=remote)
            resp = await server._ingress_source_middleware(request, handler)
            self.assertEqual(resp.status, 200, remote)
            self.assertEqual(resp.text, "ok")

    async def test_loopback_test_client_reaches_health_and_index(self) -> None:
        app = create_app(acp=FakeClient(), auth=FakeAuth(), ttyd_url="")
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/health")
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            self.assertTrue(body["ok"])
            resp = await client.get("/")
            self.assertEqual(resp.status, 200)
        finally:
            await client.close()


class TestSlowWsCommands(unittest.IsolatedAsyncioTestCase):
    async def _connect(self, client: TestClient):
        ws = await client.ws_connect("/ws")
        first = await ws.receive_json()
        self.assertEqual(first["type"], "state_sync")
        return ws

    async def test_slow_transcribe_does_not_block_sync_on_same_connection(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled = False

        async def gated_transcriber(api_key, audio, mime_type):
            nonlocal cancelled
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
            return "hello world"

        app = create_app(
            acp=FakeClient(),
            auth=FakeAuth(),
            ttyd_url="",
            gemini_api_key="test-key",
            transcriber=gated_transcriber,
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            ws = await self._connect(client)
            await ws.send_json(
                {"type": "transcribe", "audio": AUDIO_B64, "mimeType": "audio/webm"}
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            # Transcription is still gated; a sync must answer anyway.
            await ws.send_json({"type": "sync"})
            msg = await asyncio.wait_for(ws.receive_json(), timeout=5)
            self.assertEqual(msg["type"], "state_sync")
            self.assertFalse(release.is_set())
            release.set()
            result = await asyncio.wait_for(ws.receive_json(), timeout=5)
            self.assertEqual(result["type"], "transcribe_result")
            self.assertEqual(result["text"], "hello world")
            await ws.close()
        finally:
            release.set()
            await client.close()
        self.assertFalse(cancelled)

    async def test_disconnect_cancels_pending_slow_command(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled = False

        async def gated_transcriber(api_key, audio, mime_type):
            nonlocal cancelled
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
            return "never"

        app = create_app(
            acp=FakeClient(),
            auth=FakeAuth(),
            ttyd_url="",
            gemini_api_key="test-key",
            transcriber=gated_transcriber,
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            ws = await self._connect(client)
            await ws.send_json(
                {"type": "transcribe", "audio": AUDIO_B64, "mimeType": "audio/webm"}
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            await ws.close()
            # The server cancels the pending task in handle_ws's finally and
            # awaits its unwind before returning.
            for _ in range(100):
                if cancelled:
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(cancelled, "pending transcribe was not cancelled on disconnect")
        finally:
            release.set()
            await client.close()

    async def test_auth_mutations_are_serialized_by_the_per_app_lock(self) -> None:
        # Two concurrent auth_* dispatches sharing one manager must not run
        # their mutations at the same time: the second waits for the first.
        client = FakeClient()
        auth = FakeAuth()
        order: list[str] = []
        login_started = asyncio.Event()
        release_login = asyncio.Event()

        async def gated_login(provider, key):
            order.append("login-start")
            login_started.set()
            await release_login.wait()
            order.append("login-end")
            auth.logged_in = True
            return await auth.snapshot()

        async def plain_logout(provider):
            order.append("logout")
            auth.logged_in = False
            return await auth.snapshot()

        auth.login_with_key = gated_login
        auth.logout = plain_logout

        sent: list[dict] = []
        broadcast: list[dict] = []

        async def send_json(payload):
            sent.append(payload)

        async def broadcast_all(payload):
            broadcast.append(payload)

        app = create_app(acp=client, auth=auth, ttyd_url="")
        lock = app.get("auth_lock")
        first = asyncio.create_task(
            server._dispatch_ws_command(
                client, auth, broadcast_all, send_json,
                {"type": "auth_login_key", "provider": "opencode-go", "key": "sk-1"},
                auth_lock=lock,
            )
        )
        second = asyncio.create_task(
            server._dispatch_ws_command(
                client, auth, broadcast_all, send_json,
                {"type": "auth_logout", "provider": "opencode-go"},
                auth_lock=lock,
            )
        )
        await asyncio.wait_for(login_started.wait(), timeout=5)
        await asyncio.sleep(0.1)
        self.assertEqual(order, ["login-start"], "logout ran while login held the lock")
        release_login.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        self.assertEqual(order, ["login-start", "login-end", "logout"])


class TestTerminalForwardHeaders(unittest.IsolatedAsyncioTestCase):
    def test_helper_strips_ingress_secrets(self) -> None:
        headers = CIMultiDict(
            {
                "Host": "supervisor",
                "Cookie": "session=secret",
                "Authorization": "Bearer secret-token",
                "X-Remote-User-Id": "42",
                "X-Remote-User-Name": "owner",
                "X-Ingress-Path": "/api/hassio_ingress/abc",
                "Content-Type": "application/json",
                "Accept": "text/html",
                "Upgrade": "websocket",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                "Sec-WebSocket-Version": "13",
            }
        )
        fwd = server._terminal_forward_headers(headers)
        lowered = {k.lower() for k in fwd}
        for stripped in (
            "cookie", "authorization", "host",
            "x-remote-user-id", "x-remote-user-name", "x-ingress-path",
        ):
            self.assertNotIn(stripped, lowered)
        for kept in ("content-type", "accept", "upgrade",
                     "sec-websocket-key", "sec-websocket-version"):
            self.assertIn(kept, lowered)

    async def test_proxy_does_not_forward_secrets_to_upstream(self) -> None:
        captured: dict[str, str] = {}

        async def upstream_handler(request):
            captured.update({k.lower(): v for k, v in request.headers.items()})
            return web.Response(text="terminal-ok")

        upstream_app = web.Application()
        upstream_app.router.add_route("*", "/{tail:.*}", upstream_handler)
        upstream = TestClient(TestServer(upstream_app))
        await upstream.start_server()
        try:
            upstream_url = str(upstream.make_url("/")).rstrip("/")
            app = create_app(acp=FakeClient(), auth=FakeAuth(), ttyd_url=upstream_url)
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                resp = await client.get(
                    "/terminal/",
                    headers={
                        "Cookie": "session=secret",
                        "Authorization": "Bearer secret-token",
                        "X-Remote-User-Id": "42",
                        "X-Ingress-Path": "/api/hassio_ingress/abc",
                        "Accept": "text/html",
                    },
                )
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.text(), "terminal-ok")
            finally:
                await client.close()
        finally:
            await upstream.close()

        for stripped in ("cookie", "authorization", "x-remote-user-id", "x-ingress-path"):
            self.assertNotIn(stripped, captured)
        self.assertEqual(captured.get("accept"), "text/html")


if __name__ == "__main__":
    unittest.main()
