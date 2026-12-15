"""Lazy ACP restart after the credential store changes underneath the agent.

``opencode auth ...`` runs as a *different* process from the ACP agent, so a
provider the user just connected can leave a running agent still answering
``auth_required``.  Fixing that means a new process — and ``restart()`` is
destructive: it cancels turns in flight and drops `active_session_id` plus every
cached session state.  The rule these tests pin is therefore: one restart, at the
next prompt, only when nothing is running, and a broadcast that tells connected
clients their session is gone.

They drive the real stdio fake agent (``tests/fake_acp.py``) rather than a mocked
client, so "exactly one restart" is observable as a real process boundary and the
events under test are the events a browser would receive.

Cleanup order matters: the temporary directory is registered *before* the client,
so the client is stopped first and the fake agent cannot write a record file into
a directory that is already being removed.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
# ``opencode-mobile/app`` for the module under test, ``tests`` so that
# ``from fake_acp import ...`` works both under
# ``python -m unittest discover -s tests`` and
# ``python -m unittest tests.test_credentials_restart`` (the dotted form does not
# put ``tests/`` on sys.path).
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import acp_client  # noqa: E402
from fake_acp import make_fake_acp  # noqa: E402


class _CredentialRestartTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # Registered first, so it runs last: `_start` adds `client.stop` after it
        # and async cleanups run LIFO.
        directory = tempfile.TemporaryDirectory(prefix="cred-restart-")
        self.addAsyncCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.events: list[dict[str, Any]] = []

    async def _start(self, mode: str = "ok") -> acp_client.ACPClient:
        cmd, env = make_fake_acp(self.root, mode=mode)
        client = acp_client.ACPClient(
            cwd=str(self.root),
            command=cmd,
            env=env,
            # Keep the metadata file inside the test; the default location is the
            # developer's own XDG config directory.
            meta_path=self.root / "session_meta.json",
        )
        client.subscribe(self._collect)
        await client.start()
        self.addAsyncCleanup(client.stop)
        return client

    async def _collect(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    def _of_type(self, kind: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == kind]

    @staticmethod
    async def _wait_until_running(client: acp_client.ACPClient, timeout: float = 5.0) -> None:
        """Wait for the turn task to be registered, without a fixed sleep."""

        async def _poll() -> None:
            while not client.has_any_running:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_poll(), timeout)

    # ------------------------------------------------------------------ tests

    async def test_a_marked_change_restarts_once_before_the_next_prompt(self) -> None:
        client = await self._start()
        await client.new_session()
        self.events.clear()
        client.mark_credentials_changed()

        with mock.patch.object(client, "restart", wraps=client.restart) as restart:
            await client.send_prompt("hello")

        self.assertEqual(restart.call_count, 1)
        self.assertFalse(client.credentials_changed)

    async def test_the_post_restart_broadcast_describes_an_empty_client_then_the_new_session(
        self,
    ) -> None:
        # What the UI gets after a restart-triggered prompt, in order: a state
        # sync with no session and no timeline (everything it held is stale), then
        # the state sync of the session the prompt actually created, then the turn.
        # Both syncs go through the app's builder, so both carry the auth block.
        client = await self._start()

        async def provider() -> dict[str, Any]:
            return {**client.snapshot(), "auth": {"loggedIn": True, "providers": []}}

        client.set_state_provider(provider)
        await client.new_session()
        self.events.clear()
        client.mark_credentials_changed()

        await client.send_prompt("hello")

        syncs = self._of_type("state_sync")
        self.assertGreaterEqual(len(syncs), 2, syncs)
        restarted = syncs[0]["state"]
        self.assertIsNone(restarted["sessionId"])
        self.assertEqual(restarted["timeline"], [])
        self.assertEqual(restarted["auth"], {"loggedIn": True, "providers": []})
        replaced = syncs[1]["state"]
        self.assertEqual(replaced["sessionId"], "sess-1")
        self.assertEqual(replaced["auth"], {"loggedIn": True, "providers": []})
        kinds = [event.get("type") for event in self.events]
        self.assertIn("turn_start", kinds)
        self.assertLess(kinds.index("state_sync"), kinds.index("turn_start"))

    async def test_no_restart_while_a_turn_is_running(self) -> None:
        client = await self._start(mode="hang_prompt")
        await client.new_session()
        turn = asyncio.create_task(client.send_prompt("first"))
        await self._wait_until_running(client)

        client.mark_credentials_changed()
        with mock.patch.object(client, "restart", wraps=client.restart) as restart:
            result = await client.send_prompt("second")

        self.assertEqual(restart.call_count, 0)
        self.assertTrue(result.get("queued"), result)
        # Left set on purpose: the restart happens before the next prompt, when
        # nothing is in flight.
        self.assertTrue(client.credentials_changed)

        await turn
        await client.cancel_turn()

    async def test_a_change_marked_during_the_restart_handshake_survives(self) -> None:
        # The restart is paused inside `start()` and a credential write lands then.
        # The process being started may have read the store before that write, so
        # the mark has to survive the restart and cause one more before the next
        # prompt - a flag cleared by the handshake would lose the change silently.
        client = await self._start()
        await client.new_session()

        gate = asyncio.Event()
        in_handshake = asyncio.Event()
        real_start = client.start

        async def gated_start(*args: Any, **kwargs: Any) -> dict[str, Any]:
            in_handshake.set()
            await gate.wait()
            return await real_start(*args, **kwargs)

        client.mark_credentials_changed()
        client.start = gated_start  # type: ignore[method-assign]
        try:
            task = asyncio.create_task(client.restart_if_credentials_changed())
            await asyncio.wait_for(in_handshake.wait(), 5.0)
            client.mark_credentials_changed()  # arrives mid-handshake
            gate.set()
            self.assertTrue(await asyncio.wait_for(task, 5.0))
        finally:
            client.start = real_start  # type: ignore[method-assign]

        # The change that landed during the handshake is still pending...
        self.assertTrue(client.credentials_changed)
        # ...and buys exactly one more restart, before the next prompt.
        with mock.patch.object(client, "restart", wraps=client.restart) as restart:
            await client.send_prompt("hello")
        self.assertEqual(restart.call_count, 1)
        self.assertFalse(client.credentials_changed)

    async def test_two_concurrent_checks_restart_only_once(self) -> None:
        client = await self._start()
        await client.new_session()
        client.mark_credentials_changed()

        with mock.patch.object(client, "restart", wraps=client.restart) as restart:
            results = await asyncio.gather(
                client.restart_if_credentials_changed(),
                client.restart_if_credentials_changed(),
            )

        self.assertEqual(restart.call_count, 1)
        self.assertEqual(sorted(results), [False, True])

    async def test_a_prompt_without_a_credential_change_never_restarts(self) -> None:
        client = await self._start()
        await client.new_session()
        self.events.clear()

        with mock.patch.object(client, "restart", wraps=client.restart) as restart:
            await client.send_prompt("hello")

        self.assertEqual(restart.call_count, 0)
        # Nothing announced a restart, so the chat the user is reading stays.
        self.assertEqual(self._of_type("state_sync"), [])
        self.assertFalse(await client.restart_if_credentials_changed())


if __name__ == "__main__":
    unittest.main()
