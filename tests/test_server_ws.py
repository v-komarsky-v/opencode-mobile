"""WebSocket command dispatch and provider-auth state for the add-on server.

These drive :func:`_dispatch_ws_command` directly with fake client/manager and
collecting ``send_json``/``broadcast_all`` callables, so the contract the UI
speaks can be asserted without a socket.  They also build the aiohttp
application, which is where the wiring lives: the donor's Google-login manager
must be gone, an injected ``AuthManager`` must be reachable as ``app["auth"]``,
and a provider-auth snapshot failure must not blank out the whole state sync.
"""

from __future__ import annotations

import logging
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# ``opencode-mobile/app`` for the module under test, ``tests`` so that a future
# shared helper imports both under ``python -m unittest discover -s tests`` and
# ``python -m unittest tests.test_server_ws`` (the dotted form does not put
# ``tests/`` on sys.path).
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from auth_manager import AuthManager  # noqa: E402
from acp_client import ACPClient  # noqa: E402
from server import _dispatch_ws_command, create_app  # noqa: E402

# The server logs a line per auth command and `AuthManager` reports a failed
# listing at ERROR; tests read them through assertLogs and do not want them on
# stderr.
logging.getLogger("opencode.server").addHandler(logging.NullHandler())
logging.getLogger("opencode.auth").addHandler(logging.NullHandler())


class FakeClient:
    def __init__(self) -> None:
        self.auth_required = False
        self.calls: list[tuple[str, str]] = []
        self.stopped = False
        self.credentials_changed = False
        self.state_provider = None

    def snapshot(self) -> dict:
        return {"connected": True, "authRequired": self.auth_required, "timeline": []}

    async def run_cli_info(self, name: str) -> dict:
        self.calls.append(("info", name))
        return {"command": name, "data": None, "text": "ok"}

    def mark_credentials_changed(self) -> None:
        self.credentials_changed = True

    def set_state_provider(self, provider) -> None:
        self.state_provider = provider

    async def state_sync_payload(self) -> dict:
        """What this client would put in a `state_sync` it broadcasts itself.

        Stands in for `ACPClient._broadcast_state_sync`: the same provider, the
        same payload, so a test can compare it with what the server sends.
        """
        if self.state_provider is None:
            return self.snapshot()
        return await self.state_provider()

    async def stop(self) -> None:
        self.stopped = True


class FakeAuth:
    def __init__(self) -> None:
        self.imported: list[str] = []
        self.logged_in = False
        self.logged_out: list[str] = []
        self.key_logins: list[tuple[str, str]] = []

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


class TestDispatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = FakeClient()
        self.auth = FakeAuth()
        self.sent: list[dict] = []
        self.broadcast: list[dict] = []

        async def send_json(payload: dict) -> None:
            self.sent.append(payload)

        async def broadcast_all(payload: dict) -> None:
            self.broadcast.append(payload)

        self.send_json, self.broadcast_all = send_json, broadcast_all

    async def dispatch(self, data: dict) -> None:
        await _dispatch_ws_command(self.client, self.auth, self.broadcast_all, self.send_json, data)

    async def test_sync_includes_auth(self) -> None:
        await self.dispatch({"type": "sync"})
        self.assertEqual(self.sent[0]["type"], "state_sync")
        self.assertIn("auth", self.sent[0]["state"])

    async def test_sync_survives_a_failing_auth_snapshot(self) -> None:
        async def boom() -> dict:
            raise RuntimeError("opencode auth list failed")

        self.auth.snapshot = boom
        await self.dispatch({"type": "sync"})

        # Still one state sync: the chat timeline must not disappear because the
        # credentials listing failed.  The auth block keeps its shape (so the UI
        # can render "not connected") and carries the reason.
        self.assertEqual(self.sent[0]["type"], "state_sync")
        auth = self.sent[0]["state"]["auth"]
        self.assertIs(auth["loggedIn"], False)
        self.assertEqual(auth["providers"], [])
        self.assertIn("opencode auth list failed", auth["error"])

    async def test_auth_import_broadcasts_state(self) -> None:
        await self.dispatch({"type": "auth_import", "payload": '{"tokens": []}'})
        self.assertEqual(self.auth.imported, ['{"tokens": []}'])
        self.assertTrue(any(m["type"] == "auth_state" and m["loggedIn"] for m in self.broadcast))

    async def test_auth_key_login_clears_auth_required(self) -> None:
        self.client.auth_required = True
        await self.dispatch({"type": "auth_login_key", "provider": "opencode-go", "key": "sk-1"})
        self.assertFalse(self.client.auth_required)
        self.assertEqual(self.auth.key_logins, [("opencode-go", "sk-1")])
        self.assertTrue(any(m["type"] == "auth_state" and m["loggedIn"] for m in self.broadcast))

    async def test_auth_logout_broadcasts_state(self) -> None:
        self.auth.logged_in = True
        await self.dispatch({"type": "auth_logout", "provider": "opencode-go"})
        self.assertEqual(self.auth.logged_out, ["opencode-go"])
        self.assertTrue(any(m["type"] == "auth_state" and not m["loggedIn"] for m in self.broadcast))

    async def test_auth_error_is_returned_as_ws_error(self) -> None:
        async def boom(payload: str) -> dict:
            raise ValueError("Invalid auth JSON")

        self.auth.import_credentials = boom
        await self.dispatch({"type": "auth_import", "payload": "x"})
        self.assertEqual(self.sent[0]["type"], "error")
        self.assertIn("Invalid auth JSON", self.sent[0]["error"])

    async def test_auth_import_without_a_payload_is_an_error(self) -> None:
        await self.dispatch({"type": "auth_import"})
        self.assertEqual(self.sent[0]["type"], "error")
        self.assertIn("payload", self.sent[0]["error"].lower())
        self.assertEqual(self.auth.imported, [])

    async def test_an_oversized_payload_is_rejected_before_anything_is_written(self) -> None:
        # The real manager, not the fake: the size rule is its own, and the check
        # must happen in front of the temp file.  The binary is never reached.
        with tempfile.TemporaryDirectory(prefix="server-auth-") as tmp:
            auth = AuthManager(binary="not-the-opencode-cli", tmp_dir=tmp)
            payload = '{"tokens": ["' + "x" * 300_000 + '"]}'
            await _dispatch_ws_command(
                self.client,
                auth,
                self.broadcast_all,
                self.send_json,
                {"type": "auth_import", "payload": payload},
            )
            self.assertEqual(self.sent[0]["type"], "error")
            self.assertIn("too large", self.sent[0]["error"])
            self.assertEqual(list(Path(tmp).iterdir()), [])

    async def test_auth_key_login_without_a_key_is_an_error(self) -> None:
        await self.dispatch({"type": "auth_login_key", "provider": "opencode-go"})
        self.assertEqual(self.sent[0]["type"], "error")
        self.assertEqual(self.auth.key_logins, [])

    async def test_auth_commands_never_log_the_payload_or_the_key(self) -> None:
        with self.assertLogs("opencode.server", level="DEBUG") as logs:
            await self.dispatch({"type": "auth_import", "payload": '{"tokens": ["tok-import"]}'})
            await self.dispatch({"type": "auth_login_key", "provider": "opencode-go", "key": "sk-log"})
        text = "\n".join(logs.output)
        self.assertNotIn("tok-import", text)
        self.assertNotIn("sk-log", text)

    async def test_run_local_command_is_forwarded(self) -> None:
        await self.dispatch({"type": "run_local_command", "command": "models"})
        self.assertEqual(self.client.calls, [("info", "models")])
        self.assertEqual(self.sent[0]["type"], "local_command_result")

    async def test_run_local_command_forwards_a_name_it_does_not_know(self) -> None:
        # The allowlist lives in ACPClient.run_cli_info; the server adds none, so a
        # rejection arrives as a plain WS error rather than a silent no-op.
        async def boom(name: str) -> dict:
            raise ValueError(f"Unsupported CLI info command: {name}")

        self.client.run_cli_info = boom
        await self.dispatch({"type": "run_local_command", "command": "not-a-command"})
        self.assertEqual(self.sent[0]["type"], "error")
        self.assertIn("Unsupported CLI info command", self.sent[0]["error"])

    async def test_the_donor_login_commands_are_gone(self) -> None:
        for cmd in ("start_login", "submit_login_code", "cancel_login"):
            with self.subTest(command=cmd):
                self.sent.clear()
                await self.dispatch({"type": cmd, "code": "x"})
                self.assertEqual(self.sent[0]["type"], "error")
                self.assertIn("Unknown command", self.sent[0]["error"])

    async def test_auth_commands_mark_the_credentials_as_changed(self) -> None:
        # The server must not restart the ACP process itself: it only records that
        # the store moved, and the restart happens lazily before the next prompt.
        for command in (
            {"type": "auth_import", "payload": '{"tokens": []}'},
            {"type": "auth_login_key", "provider": "opencode-go", "key": "sk-1"},
            {"type": "auth_logout", "provider": "opencode-go"},
        ):
            with self.subTest(command=command["type"]):
                self.client.credentials_changed = False
                await self.dispatch(command)
                self.assertTrue(self.client.credentials_changed)

    async def test_a_failed_auth_command_does_not_mark_anything(self) -> None:
        async def boom(payload: str) -> dict:
            raise ValueError("Invalid auth JSON")

        self.auth.import_credentials = boom
        await self.dispatch({"type": "auth_import", "payload": "x"})
        self.assertEqual(self.sent[0]["type"], "error")
        self.assertFalse(self.client.credentials_changed)

    async def test_a_committed_write_survives_a_failing_listing(self) -> None:
        # The real manager over a stub CLI: `auth import` succeeds, `auth list`
        # fails.  The write is committed, so the dispatcher must not report an
        # error - it must mark the client for restart and broadcast the degraded
        # auth state, whose `error` key is what the UI renders.
        with tempfile.TemporaryDirectory(prefix="server-auth-") as tmp:
            root = Path(tmp)
            binary = root / "opencode-stub"
            binary.write_text(
                '#!/bin/sh\ncase "$2" in\n  import) exit 0 ;;\n'
                '  *) printf "state directory is corrupt\\n" >&2; exit 3 ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            binary.chmod(0o755)
            auth = AuthManager(binary=str(binary), tmp_dir=root / "tmp")

            await _dispatch_ws_command(
                self.client,
                auth,
                self.broadcast_all,
                self.send_json,
                {"type": "auth_import", "payload": '{"tokens": []}'},
            )

            self.assertEqual([m for m in self.sent if m["type"] == "error"], [])
            self.assertTrue(self.client.credentials_changed)
            states = [m for m in self.broadcast if m["type"] == "auth_state"]
            self.assertEqual(len(states), 1)
            self.assertIs(states[0]["loggedIn"], False)
            self.assertEqual(states[0]["providers"], [])
            self.assertIn("opencode auth list failed", states[0]["error"])
            # The payload file did not survive the failed read.
            self.assertEqual(list((root / "tmp").iterdir()), [])

    async def test_unknown_command(self) -> None:
        await self.dispatch({"type": "nope"})
        self.assertIn("Unknown command", self.sent[0]["error"])


class TestCreateApp(unittest.IsolatedAsyncioTestCase):
    async def asyncCleanup(self) -> None:
        app = getattr(self, "app", None)
        if app is not None:
            await app.cleanup()

    def test_injected_collaborators_are_exposed(self) -> None:
        client, auth = FakeClient(), FakeAuth()
        self.app = create_app(acp=client, auth=auth, ttyd_url="")

        self.assertIs(self.app["acp"], client)
        self.assertIs(self.app["auth"], auth)
        self.assertNotIn("login_mgr", self.app)

    def test_defaults_construct_the_opencode_collaborators(self) -> None:
        self.app = create_app(ttyd_url="")

        self.assertIsInstance(self.app["acp"], ACPClient)
        self.assertIsInstance(self.app["auth"], AuthManager)
        self.assertNotIn("login_mgr", self.app)

    async def test_state_sync_reports_whether_the_terminal_is_enabled(self) -> None:
        # The UI hides its Terminal control from this flag, so every sync
        # producer must carry the app's own setting - not an env guess.
        for ttyd_url, expected in (("", False), ("http://127.0.0.1:7682", True)):
            client, auth = FakeClient(), FakeAuth()
            self.app = create_app(acp=client, auth=auth, ttyd_url=ttyd_url)
            payload = await client.state_sync_payload()
            self.assertIs(payload["terminalEnabled"], expected)

    async def test_every_state_sync_has_the_same_shape_auth_included(self) -> None:
        # `state_sync` reaches a browser from two producers: the server (connect
        # and `sync`) and the client itself (a new session, a loaded session, the
        # post-restart announcement).  They must agree - a consumer cannot be
        # expected to know that one variant lacks the provider block.
        client, auth = FakeClient(), FakeAuth()
        self.app = create_app(acp=client, auth=auth, ttyd_url="")
        sent: list[dict] = []

        async def send_json(payload: dict) -> None:
            sent.append(payload)

        async def broadcast_all(payload: dict) -> None:
            pass

        await _dispatch_ws_command(client, auth, broadcast_all, send_json, {"type": "sync"})
        normal = sent[0]["state"]
        restarted = await client.state_sync_payload()

        self.assertEqual(set(restarted), set(normal))
        self.assertIn("auth", restarted)
        self.assertEqual(restarted["auth"], await auth.snapshot())

        # A failing `opencode auth list` takes the same fallback shape it takes on
        # the server's path, so the two producers stay interchangeable.
        async def boom() -> dict:
            raise RuntimeError("opencode auth list failed")

        auth.snapshot = boom
        failed = await client.state_sync_payload()
        self.assertEqual(set(failed), set(normal))
        self.assertIs(failed["auth"]["loggedIn"], False)
        self.assertEqual(failed["auth"]["providers"], [])
        self.assertIn("opencode auth list failed", failed["auth"]["error"])

    async def test_cleanup_does_not_await_a_donor_login_manager(self) -> None:
        # on_cleanup used to await LoginManager.cancel(); the auth manager has no
        # such lifecycle, and the app must still shut down cleanly.
        client = FakeClient()
        self.app = create_app(acp=client, auth=FakeAuth(), ttyd_url="")
        self.app.freeze()  # aiohttp only sends the cleanup signal once frozen
        await self.app.cleanup()
        self.assertTrue(client.stopped)
        self.assertFalse(self.app["websockets"])


if __name__ == "__main__":
    unittest.main()
