"""Session deletion, prompt auth failures and the CLI info allowlist.

Deletion and ``/usage`` used to be side effects of the donor CLI's own store and
report commands.  These tests drive the real stdio fake agent instead and assert
what actually goes on the wire: ``session/delete`` with a ``session/close``
fallback, an ACP ``auth_required`` failure turned into one user-facing sentence,
and a fixed allowlist for ``/usage``, ``/models`` and ``/version``.

``acp_client`` is imported as a module rather than ``from acp_client import
...`` on purpose: a test that needs a symbol this task adds then fails on its
own instead of breaking collection for every other test in the file.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from collections import deque
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
# ``opencode-mobile/app`` for the module under test, ``tests`` so that
# ``from fake_acp import ...`` works both under
# ``python -m unittest discover -s tests`` and ``python -m unittest
# tests.test_sessions`` (the dotted form does not put ``tests/`` on sys.path).
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import acp_client  # noqa: E402
from fake_acp import make_fake_acp  # noqa: E402


def _write_script(path: Path, body: str) -> Path:
    """Write an executable ``#!/bin/sh`` stand-in for the ``opencode`` binary."""
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class _Events:
    """Collects the client's broadcasts and waits for one kind without sleeping."""

    def __init__(self, client: acp_client.ACPClient) -> None:
        self.items: list[dict[str, Any]] = []
        self._signal = asyncio.Event()
        client.subscribe(self._collect)

    async def _collect(self, event: dict[str, Any]) -> None:
        self.items.append(event)
        self._signal.set()

    async def wait(self, kind: str, timeout: float = 5.0) -> dict[str, Any]:
        async def _poll() -> dict[str, Any]:
            while True:
                for item in self.items:
                    if item.get("type") == kind:
                        return item
                await self._signal.wait()
                self._signal.clear()

        return await asyncio.wait_for(_poll(), timeout)


def _find(events: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
    for item in events:
        if item.get("type") == kind:
            return item
    return None


class _SessionTest(unittest.IsolatedAsyncioTestCase):
    async def _start(self, tmp: str, mode: str = "ok") -> acp_client.ACPClient:
        cmd, env = make_fake_acp(Path(tmp), mode=mode)
        client = acp_client.ACPClient(
            cwd=tmp,
            command=cmd,
            env=env,
            # Keep the metadata/tombstone file inside the test; the default
            # location is the developer's own XDG config directory.
            meta_path=Path(tmp) / "session_meta.json",
        )
        await client.start()
        self.addAsyncCleanup(client.stop)
        return client


class TestDeleteSession(_SessionTest):
    async def test_delete_uses_session_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            await client.new_session()
            sessions = await client.delete_session("sess-1")

            record = json.loads((Path(tmp) / "session_delete.json").read_text())
            self.assertEqual(record["sessionId"], "sess-1")
            self.assertIsNone(client.snapshot()["sessionId"])
            self.assertEqual([s["sessionId"] for s in sessions], [])
            # A working `session/delete` must not need the close fallback.
            self.assertFalse((Path(tmp) / "session_close.json").exists())

    async def test_delete_falls_back_to_session_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="no_delete")
            await client.new_session()
            sessions = await client.delete_session("sess-1")

            record = json.loads((Path(tmp) / "session_close.json").read_text())
            self.assertEqual(record["sessionId"], "sess-1")
            self.assertIsNone(client.snapshot()["sessionId"])
            # The agent still lists it, so a tombstone keeps it out of the UI
            # instead of letting it reappear on the next restart.
            self.assertEqual(sessions, [])

    async def test_delete_clears_local_state_when_both_calls_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="no_delete_no_close")
            await client.new_session()
            # Neither call is supported: deletion still succeeds locally, so a
            # failing agent cannot leave a ghost session in the app.
            sessions = await client.delete_session("sess-1")

            self.assertIsNone(client.snapshot()["sessionId"])
            self.assertEqual(sessions, [])
            meta = json.loads((Path(tmp) / "session_meta.json").read_text())
            self.assertEqual(meta["sess-1"], {"deleted": True})


def _visible_state(events: list[dict[str, Any]], mark: int) -> dict[str, Any]:
    """Fold the broadcasts a browser received after ``mark`` into visible state.

    Only the messages under test matter: a `state_sync` replaces the session,
    timeline and running flag wholesale, exactly as `applyStateSync` does.
    """
    visible: dict[str, Any] = {"sessionId": "unset", "timeline": None, "isRunning": None}
    for event in events[mark:]:
        if event.get("type") == "state_sync":
            state = event.get("state") or {}
            visible = {
                "sessionId": state.get("sessionId"),
                "timeline": state.get("timeline"),
                "isRunning": state.get("isRunning"),
                "usage": state.get("usage"),
                "title": state.get("title"),
            }
    return visible


class TestDeleteActiveSessionSync(_SessionTest):
    """Deleting the session on screen must broadcast an idle, empty sync.

    The browser keeps its own copy of the session; clearing the server's
    `active_session_id` alone leaves the old chat (and, for a running turn,
    a permanent spinner, because the tombstone suppresses `turn_end`).
    """

    async def test_deleting_the_active_session_idle_broadcasts_an_empty_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            events = _Events(client)
            await client.new_session()
            await client.send_prompt("hi")
            await events.wait("turn_end")

            mark = len(events.items)
            await client.delete_session("sess-1")

            visible = _visible_state(events.items, mark)
            self.assertIsNone(visible["sessionId"])
            self.assertEqual(visible["timeline"], [])
            self.assertFalse(visible["isRunning"])
            self.assertEqual(visible["usage"], {})
            self.assertEqual(visible["title"], "New Chat")

    async def test_deleting_the_active_session_mid_turn_broadcasts_an_empty_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="hang_prompt")
            events = _Events(client)
            await client.new_session()
            await client.send_prompt("hi")
            self.assertTrue(client.snapshot()["isRunning"])

            mark = len(events.items)
            await client.delete_session("sess-1")
            for _ in range(20):
                await asyncio.sleep(0.01)

            visible = _visible_state(events.items, mark)
            self.assertIsNone(visible["sessionId"])
            self.assertEqual(visible["timeline"], [])
            self.assertFalse(visible["isRunning"])
            # And the suppressed `turn_end` must not arrive late to clear it
            # into some other shape either.
            self.assertIsNone(_find(events.items[mark:], "turn_end"))


class TestPromptAuth(_SessionTest):
    async def test_prompt_without_credentials_flags_auth_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="auth_error")
            events = _Events(client)
            await client.new_session()

            await client.send_prompt("hi")
            failure = await events.wait("turn_error")

            self.assertEqual(failure["error"], acp_client.AUTH_REQUIRED_MESSAGE)
            self.assertTrue(client.snapshot()["authRequired"])

    async def test_model_limit_error_is_not_treated_as_auth_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="model_limit")
            events = _Events(client)
            await client.new_session()

            await client.send_prompt("hi")
            failure = await events.wait("turn_error")

            # The agent's own text reaches the chat, and no sign-in banner is
            # raised: a spent quota is not a missing credential.
            self.assertIn("rate limit", failure["error"])
            self.assertFalse(client.snapshot()["authRequired"])
            self.assertIsNone(_find(events.items, "auth_required"))


class TestAuthTranslation(unittest.TestCase):
    """A failed ``session/prompt`` becomes what the turn reports to the UI."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client = acp_client.ACPClient(
            cwd=tmp.name, meta_path=Path(tmp.name) / "session_meta.json"
        )

    def test_auth_required_becomes_the_mandated_error_with_a_cause(self) -> None:
        original = acp_client.ACPError(
            "auth_required", code=-32000, method="session/prompt"
        )
        with self.assertRaises(RuntimeError) as ctx:
            self.client._raise_prompt_failure(original)

        self.assertEqual(str(ctx.exception), acp_client.AUTH_REQUIRED_MESSAGE)
        self.assertIs(ctx.exception.__cause__, original)
        self.assertTrue(self.client.auth_required)

    def test_non_auth_errors_are_re_raised_unchanged(self) -> None:
        original = acp_client.ACPError("model rate limit exceeded", code=-32603)
        with self.assertRaises(acp_client.ACPError) as ctx:
            self.client._raise_prompt_failure(original)

        self.assertIs(ctx.exception, original)
        self.assertFalse(self.client.auth_required)


class TestACPErrorShape(_SessionTest):
    async def test_method_not_found_error_exposes_its_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="no_delete")
            await client.new_session()

            with self.assertRaises(acp_client.ACPError) as ctx:
                await client._request(
                    "session/delete", {"sessionId": "sess-1"}, timeout=5.0
                )

            # The deletion fallback branches on the code, not on English prose.
            self.assertEqual(ctx.exception.code, -32601)
            self.assertEqual(ctx.exception.method, "session/delete")
            self.assertIn("Method not found", str(ctx.exception))


class TestCliInfo(_SessionTest):
    async def test_usage_command_reports_session_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            events = _Events(client)
            await client.new_session()
            await client.send_prompt("hi")
            # The final token counts arrive with the prompt result, after the
            # `usage_update` context notification, so wait for the turn to end.
            turn_end = await events.wait("turn_end")

            result = await client.run_cli_info("usage")

            self.assertEqual(result["command"], "usage")
            self.assertEqual(result["text"], "")
            self.assertIn("session", result["data"])
            session = result["data"]["session"]
            # Both halves: the context object from `usage_update` ...
            self.assertEqual(session["used"], 1200)
            self.assertEqual(session["size"], 200000)
            # ... and the final per-turn token counts from `session/prompt`.
            self.assertEqual(session["inputTokens"], 321)
            self.assertEqual(session["outputTokens"], 54)
            self.assertEqual(session["thoughtTokens"], 12)
            self.assertEqual(session["cachedReadTokens"], 900)
            self.assertEqual(session["cachedWriteTokens"], 7)
            # The `turn_end` the browser receives carries the same merged usage.
            self.assertEqual(turn_end["usage"]["inputTokens"], 321)
            self.assertEqual(turn_end["usage"]["cachedReadTokens"], 900)
            self.assertEqual(turn_end["usage"]["used"], 1200)
            # Provider/auth information is delivered by the auth state, not here.
            self.assertNotIn("providers", result["data"])

    async def test_usage_never_spawns_a_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            # A prefix that cannot be executed: reaching it would raise.
            result = await client.run_cli_info(
                "usage", cli_prefix=["/definitely/not/here/opencode"]
            )
            self.assertEqual(result["data"]["session"], {})

    async def test_models_command_runs_the_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = _write_script(
                Path(tmp) / "opencode", 'echo "opencode/deepseek-v4.1-flash-free"'
            )
            client = await self._start(tmp)

            result = await client.run_cli_info("models", cli_prefix=[str(fake_bin)])

            self.assertEqual(result["command"], "models")
            self.assertIn("deepseek", result["text"])
            self.assertIsNone(result["data"])

    async def test_version_command_runs_the_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = _write_script(Path(tmp) / "opencode", 'echo "2.5.1"')
            client = await self._start(tmp)

            result = await client.run_cli_info("version", cli_prefix=[str(fake_bin)])

            self.assertEqual(result["command"], "version")
            self.assertEqual(result["text"], "2.5.1")
            self.assertIsNone(result["data"])

    async def test_unknown_info_command_rejected_before_spawning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "spawned"
            fake_bin = _write_script(Path(tmp) / "opencode", f'touch "{marker}"')
            # No agent at all: the allowlist must be checked before anything runs.
            client = acp_client.ACPClient(
                cwd=tmp, meta_path=Path(tmp) / "session_meta.json"
            )

            with self.assertRaises(ValueError):
                await client.run_cli_info("changelog", cli_prefix=[str(fake_bin)])

            self.assertFalse(marker.exists(), "an unknown name spawned the CLI")

    async def test_output_masks_bearer_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = _write_script(
                Path(tmp) / "opencode", 'echo "Authorization: Bearer sk-live-token"'
            )
            client = await self._start(tmp)

            result = await client.run_cli_info("version", cli_prefix=[str(fake_bin)])

            self.assertNotIn("sk-live-token", result["text"])
            self.assertIn("[REDACTED]", result["text"])

    async def test_timeout_reports_no_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = _write_script(
                Path(tmp) / "opencode",
                # `exec` makes the shell *become* the sleeping process, so the
                # one the client kills is the one holding stdout: this test
                # measures the client's timeout, not sh's child handling.
                'echo "Authorization: Bearer sk-live-token"\nexec sleep 30',
            )
            client = await self._start(tmp)
            original_timeout = acp_client.CLI_INFO_TIMEOUT
            acp_client.CLI_INFO_TIMEOUT = 0.25
            self.addCleanup(setattr, acp_client, "CLI_INFO_TIMEOUT", original_timeout)

            with self.assertRaises(RuntimeError) as ctx:
                await client.run_cli_info("version", cli_prefix=[str(fake_bin)])

            self.assertIn("Timed out", str(ctx.exception))
            # The timed-out command's partial output is never echoed back.
            self.assertNotIn("sk-live-token", str(ctx.exception))


class TestCliInfoAllowlist(unittest.TestCase):
    """The allowlist is data: these names are the whole supported surface."""

    def test_allowlist_is_exactly_the_supported_commands(self) -> None:
        self.assertEqual(
            sorted(acp_client.CLI_INFO_COMMANDS),
            ["models", "usage", "version"],
            "the info-command allowlist changed",
        )


class TestDeleteDuringTurn(_SessionTest):
    """A session deleted mid-turn must not be resurrected by that turn."""

    async def test_deleting_a_running_session_leaves_no_state_behind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="hang_prompt")
            events = _Events(client)
            await client.new_session()
            await client.send_prompt("hi")

            # The fake never answers, so the turn really is in flight when the
            # deletion arrives.
            self.assertIn("sess-1", client._running_tasks)
            self.assertTrue(client.snapshot()["isRunning"])

            mark = len(events.items)
            await client.delete_session("sess-1")
            # Let every completion path of the cancelled turn run.
            for _ in range(20):
                await asyncio.sleep(0.01)

            self.assertNotIn("sess-1", client._running_tasks)
            self.assertNotIn("sess-1", client._unread_sessions)
            snap = client.snapshot()
            self.assertIsNone(snap["sessionId"])
            self.assertEqual(snap["runningSessionIds"], [])
            self.assertEqual(snap["unreadSessionIds"], [])
            self.assertEqual(snap["waitingSessionIds"], [])
            # The agent was told to stop the turn, and the session is gone from
            # its own listing.
            self.assertTrue((Path(tmp) / "session_cancel.json").exists())
            self.assertEqual(snap["timeline"], [])
            # Nothing broadcast after the deletion may mention it again.
            late = [event for event in events.items[mark:] if "sess-1" in json.dumps(event)]
            self.assertEqual(late, [])
            self.assertIsNone(_find(events.items[mark:], "turn_error"))
            self.assertIsNone(_find(events.items[mark:], "turn_end"))


class TestAuthRecovery(_SessionTest):
    """A repaired provider must clear the sign-in flag, with a broadcast."""

    async def test_successful_prompt_clears_auth_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="auth_then_ok")
            events = _Events(client)
            await client.new_session()

            await client.send_prompt("hi")
            failure = await events.wait("turn_error")
            self.assertEqual(failure["error"], acp_client.AUTH_REQUIRED_MESSAGE)
            self.assertTrue(client.snapshot()["authRequired"])

            mark = len(events.items)
            await client.send_prompt("hi again")
            await events.wait("turn_end")

            self.assertFalse(client.snapshot()["authRequired"])
            cleared = [
                event
                for event in events.items[mark:]
                if event.get("type") == "auth_required"
            ]
            # The broadcast carries the value the snapshot now reports.
            self.assertEqual([event.get("authRequired") for event in cleared], [False])


class TestAuthFlagScope(unittest.IsolatedAsyncioTestCase):
    """`authRequired` is client-wide, but a failure of another session holds it."""

    async def test_another_sessions_success_does_not_clear_the_flag(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = acp_client.ACPClient(
            cwd=tmp.name, meta_path=Path(tmp.name) / "session_meta.json"
        )
        events = _Events(client)
        client._auth_failed_sessions.add("sess-a")
        client.auth_required = True

        await client._note_auth_recovered("sess-b")
        self.assertTrue(client.auth_required)
        self.assertEqual([e for e in events.items if e["type"] == "auth_required"], [])

        # The session that actually failed is what releases it.
        await client._note_auth_recovered("sess-a")
        self.assertFalse(client.auth_required)
        self.assertEqual(
            [e.get("authRequired") for e in events.items if e["type"] == "auth_required"],
            [False],
        )


class TestCompletionRacesDelete(_SessionTest):
    """A turn that finishes while its session is deleted must stay dead.

    The hanging-turn test above covers cancellation; this one covers the other
    order - the prompt has already completed and the turn is about to act on the
    result when the deletion lands.
    """

    async def test_completion_cannot_resurrect_a_deleted_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            events = _Events(client)
            await client.new_session()

            # Gate the await that follows the turn's tombstone check, so the
            # deletion lands between "the prompt completed" and "the turn acts on
            # it" - the window in which the turn used to become untracked.
            reached = asyncio.Event()
            release = asyncio.Event()
            original = client._note_auth_recovered
            calls = {"n": 0}

            async def gated(sid: str) -> None:
                calls["n"] += 1
                if calls["n"] == 1:
                    reached.set()
                    await release.wait()
                await original(sid)

            client._note_auth_recovered = gated  # type: ignore[method-assign]

            await client.send_prompt("first")
            # Queued behind the running turn: the message that must never reach
            # the agent once the session is gone.
            queued = await client.send_prompt("second")
            self.assertTrue(queued["queued"])
            await asyncio.wait_for(reached.wait(), timeout=5)

            mark = len(events.items)
            await client.delete_session("sess-1")
            release.set()
            # Let the finishing (or cancelled) turn run every remaining path.
            for _ in range(20):
                await asyncio.sleep(0.01)

            # No second prompt went out for the deleted session ...
            sent = json.loads((Path(tmp) / "session_prompt.json").read_text())
            self.assertEqual([block.get("text") for block in sent["prompt"]], ["first"])
            # ... and it owns no state or events any more.
            self.assertNotIn("sess-1", client._running_tasks)
            self.assertNotIn("sess-1", client._unread_sessions)
            self.assertNotIn("sess-1", client._session_states)
            self.assertIsNone(client.snapshot()["sessionId"])
            late = [event for event in events.items[mark:] if "sess-1" in json.dumps(event)]
            self.assertEqual(late, [])
            self.assertIsNone(_find(events.items[mark:], "turn_end"))
            self.assertIsNone(_find(events.items[mark:], "turn_error"))


class TestCancelledRequestCleanup(_SessionTest):
    async def test_cancelled_turn_leaves_no_pending_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="hang_prompt")
            await client.new_session()
            await client.send_prompt("hi")
            # `send_prompt` returns before its turn task has written the request.
            for _ in range(100):
                if client._pending_requests:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(client._pending_requests), 1)

            await client.delete_session("sess-1")
            for _ in range(20):
                await asyncio.sleep(0.01)

            # A repeated delete/cancel cycle must not accumulate dead futures.
            self.assertEqual(client._pending_requests, {})


class TestTombstoneBound(unittest.TestCase):
    def test_tombstones_are_bounded_to_the_newest_entries(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = acp_client.ACPClient(
            cwd=tmp.name, meta_path=Path(tmp.name) / "session_meta.json"
        )
        limit = acp_client.DELETED_SESSIONS_LIMIT

        for index in range(limit + 5):
            client._mark_session_deleted(f"sess-{index}")

        self.assertEqual(len(client._deleted_sessions), limit)
        self.assertNotIn("sess-0", client._deleted_sessions)
        self.assertIn(f"sess-{limit + 4}", client._deleted_sessions)

    def test_pruner_skips_deleting_and_running_sessions(self) -> None:
        """The bound may never evict an id that is still actionable."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = acp_client.ACPClient(
            cwd=tmp.name, meta_path=Path(tmp.name) / "session_meta.json"
        )
        limit = acp_client.DELETED_SESSIONS_LIMIT
        client._deleting_sessions.add("sess-deleting")
        client._running_tasks["sess-running"] = object()  # only membership is checked
        client._mark_session_deleted("sess-deleting")
        client._mark_session_deleted("sess-running")

        for index in range(limit * 2):
            client._mark_session_deleted(f"sess-{index}")

        self.assertIn("sess-deleting", client._deleted_sessions)
        self.assertIn("sess-running", client._deleted_sessions)
        # Only the two protected entries may exceed the bound.
        self.assertLessEqual(len(client._deleted_sessions), limit + 2)

    def test_a_re_deleted_session_keeps_its_newer_tombstone(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = acp_client.ACPClient(
            cwd=tmp.name, meta_path=Path(tmp.name) / "session_meta.json"
        )
        limit = acp_client.DELETED_SESSIONS_LIMIT

        client._mark_session_deleted("sess-a")
        client._forget_deleted_session("sess-a")
        client._mark_session_deleted("sess-a")
        for index in range(limit - 1):
            client._mark_session_deleted(f"sess-b{index}")

        # A forgotten tombstone must not evict the newer one when it ages out.
        self.assertIn("sess-a", client._deleted_sessions)


class TestLateUpdateAfterDelete(_SessionTest):
    """A deleted session's late event cannot reach the empty chat.

    `active_session_id` is None right after deleting the active session, so the
    protection has to come from the routing rule and not from a retained
    tombstone: the tombstone is dropped as soon as the deletion settles, and the
    update is then dropped as an update for an unknown session.
    """

    async def test_a_late_update_cannot_reach_the_empty_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            events = _Events(client)
            await client.new_session()
            await client.delete_session("sess-1")
            self.assertIsNone(client.snapshot()["sessionId"])
            self.assertNotIn("sess-1", client._deleted_sessions)

            mark = len(events.items)
            await client._handle_session_update(
                {
                    "sessionId": "sess-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "ghost"},
                    },
                }
            )

            self.assertEqual(client.snapshot()["timeline"], [])
            self.assertEqual(
                [event for event in events.items[mark:] if "sess-1" in json.dumps(event)],
                [],
            )


class TestLoadRacesDelete(_SessionTest):
    """A load that already holds the lock must not undo a queued deletion."""

    async def test_delete_wins_over_a_concurrent_load_of_the_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="hang_prompt")
            events = _Events(client)
            await client.new_session()
            await client.send_prompt("hi")
            self.assertIn("sess-1", client._running_tasks)

            # Park `load_session` inside the session lock, so the deletion marks
            # the id and then queues behind it.
            reached = asyncio.Event()
            release = asyncio.Event()
            ensure_connected = client.ensure_connected

            async def gated() -> None:
                reached.set()
                await release.wait()
                await ensure_connected()

            client.ensure_connected = gated
            load = asyncio.create_task(client.load_session("sess-1"))
            await asyncio.wait_for(reached.wait(), timeout=5)
            client.ensure_connected = ensure_connected

            delete = asyncio.create_task(client.delete_session("sess-1"))
            for _ in range(20):
                await asyncio.sleep(0.01)
            self.assertFalse(delete.done(), "the deletion must wait for the lock")

            release.set()
            await asyncio.wait_for(load, timeout=5)
            await asyncio.wait_for(delete, timeout=5)
            for _ in range(20):
                await asyncio.sleep(0.01)

            # The session ended up deleted, and no turn for it survived.
            self.assertTrue((Path(tmp) / "session_delete.json").exists())
            self.assertIsNone(client.snapshot()["sessionId"])
            self.assertNotIn("sess-1", client._session_states)
            self.assertNotIn("sess-1", client._running_tasks)
            self.assertNotIn("sess-1", client._unread_sessions)
            self.assertEqual(
                [
                    event
                    for event in events.items
                    if event.get("type") in ("turn_end", "turn_error")
                    and event.get("sessionId") == "sess-1"
                ],
                [],
            )


class TestDeleteBurst(_SessionTest):
    """A burst of deletions must not expose a live turn or a late update."""

    async def test_a_burst_cannot_evict_a_live_turns_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="hang_prompt")
            events = _Events(client)
            await client.new_session()
            await client.send_prompt("first")
            queued = await client.send_prompt("second")
            self.assertTrue(queued["queued"])

            # Park the deletion *before* it touches the turn, so the turn is still
            # running (and not cancelled) while the burst is marked.
            reached = asyncio.Event()
            release = asyncio.Event()
            cancel_turn = client.cancel_turn

            async def gated_cancel(session_id: str | None = None) -> None:
                reached.set()
                await release.wait()
                await cancel_turn(session_id=session_id)

            client.cancel_turn = gated_cancel
            delete = asyncio.create_task(client.delete_session("sess-1"))
            await asyncio.wait_for(reached.wait(), timeout=5)

            live = client._running_tasks["sess-1"]
            self.assertFalse(live.cancelled(), "the burst must run with a live turn")

            for index in range(acp_client.DELETED_SESSIONS_LIMIT * 2):
                client._mark_session_deleted(f"gone-{index}")

            # The live turn's tombstone survived the burst ...
            self.assertIn("sess-1", client._deleted_sessions)

            release.set()
            await asyncio.wait_for(delete, timeout=5)
            for _ in range(20):
                await asyncio.sleep(0.01)

            # ... the queued message was never dispatched for the deleted session,
            # and no chat event names it.
            sent = json.loads((Path(tmp) / "session_prompt.json").read_text())
            self.assertEqual([block.get("text") for block in sent["prompt"]], ["first"])
            self.assertNotIn("sess-1", client._running_tasks)
            self.assertNotIn("sess-1", client._unread_sessions)
            self.assertEqual(
                [
                    event
                    for event in events.items
                    if event.get("type") in ("turn_end", "turn_error")
                    and event.get("sessionId") == "sess-1"
                ],
                [],
            )

            # With no active session, evicting every retained tombstone must not
            # let a late update of the deleted session through either.
            for index in range(acp_client.DELETED_SESSIONS_LIMIT * 2):
                client._mark_session_deleted(f"later-{index}")
            mark = len(events.items)
            await client._handle_session_update(
                {
                    "sessionId": "sess-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "ghost"},
                    },
                }
            )
            self.assertEqual(client.snapshot()["timeline"], [])
            self.assertEqual(
                [event for event in events.items[mark:] if "ghost" in json.dumps(event)],
                [],
            )


class TestDeleteProtectionOrder(_SessionTest):
    async def test_the_deleting_marker_precedes_the_tombstone(self) -> None:
        """The id must be protected from the instant its tombstone exists."""
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            await client.new_session()

            marker_present: list[bool] = []
            mark = client._mark_session_deleted

            def checked(sid: str) -> None:
                marker_present.append(sid in client._deleting_sessions)
                mark(sid)

            client._mark_session_deleted = checked
            await client.delete_session("sess-1")

            self.assertEqual(marker_present, [True])


class TestDeleteMarkerLifetime(_SessionTest):
    async def test_a_failure_while_tombstoning_releases_the_deleting_marker(self) -> None:
        """No exception path may strand the marker and keep the id protected."""
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            await client.new_session()

            mark = client._mark_session_deleted

            def failing(sid: str) -> None:
                mark(sid)  # the tombstone is in place when the error strikes
                raise RuntimeError("boom")

            client._mark_session_deleted = failing
            with self.assertRaisesRegex(RuntimeError, "boom"):
                await client.delete_session("sess-1")
            client._mark_session_deleted = mark

            self.assertEqual(client._deleting_sessions, set())
            self.assertNotIn("sess-1", client._deleted_sessions)

            await client.load_session("sess-1")
            self.assertEqual(client.snapshot()["sessionId"], "sess-1")


class TestSessionUpdateRouting(unittest.IsolatedAsyncioTestCase):
    """An update is only ever applied to the session it names."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client = acp_client.ACPClient(
            cwd=tmp.name, meta_path=Path(tmp.name) / "session_meta.json"
        )

    @staticmethod
    def _chunk(text: str, session_id: str | None = None) -> dict:
        params: dict = {
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            }
        }
        if session_id is not None:
            params["sessionId"] = session_id
        return params

    async def test_an_unknown_session_with_no_active_session_is_dropped(self) -> None:
        events = _Events(self.client)
        self.assertIsNone(self.client.active_session_id)

        await self.client._handle_session_update(self._chunk("ghost", "ghost-1"))

        self.assertEqual(self.client.snapshot()["timeline"], [])
        self.assertEqual(events.items, [])

    async def test_an_update_without_a_session_id_still_reaches_the_active(self) -> None:
        """Agents that omit the id keep working: it means "the session on screen"."""
        await self.client._handle_session_update(self._chunk("no-id"))

        self.assertEqual(
            [item["text"] for item in self.client.snapshot()["timeline"]], ["no-id"]
        )

    async def test_an_active_sessions_update_is_applied(self) -> None:
        self.client.active_session_id = "sess-1"
        self.client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")
        events = _Events(self.client)

        await self.client._handle_session_update(self._chunk("hello", "sess-1"))

        self.assertEqual(
            [item["text"] for item in self.client.snapshot()["timeline"]], ["hello"]
        )
        self.assertTrue(any(event.get("type") == "assistant_chunk" for event in events.items))

    async def test_an_unknown_session_with_an_active_session_is_dropped(self) -> None:
        self.client.active_session_id = "sess-1"
        self.client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")
        events = _Events(self.client)

        await self.client._handle_session_update(self._chunk("ghost", "ghost-1"))

        self.assertEqual(self.client.snapshot()["timeline"], [])
        self.assertEqual(events.items, [])

    async def test_an_empty_session_id_is_dropped_even_with_an_active_session(self) -> None:
        """A present but empty id is not "absent": it must not reach the chat on screen."""
        self.client.active_session_id = "sess-1"
        self.client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")

        await self.client._handle_session_update(self._chunk("ghost", ""))

        self.assertEqual(self.client.snapshot()["timeline"], [])

    async def test_a_null_session_id_is_dropped_even_with_an_active_session(self) -> None:
        self.client.active_session_id = "sess-1"
        self.client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")
        params = self._chunk("ghost")
        params["sessionId"] = None

        await self.client._handle_session_update(params)

        self.assertEqual(self.client.snapshot()["timeline"], [])

    async def test_a_blank_session_id_is_dropped(self) -> None:
        await self.client._handle_session_update(self._chunk("ghost", "   "))

        self.assertEqual(self.client.snapshot()["timeline"], [])

    async def test_a_missing_session_id_routes_to_the_active_session(self) -> None:
        self.client.active_session_id = "sess-1"
        self.client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")

        await self.client._handle_session_update(self._chunk("no-id"))

        self.assertEqual(
            [item["text"] for item in self.client.snapshot()["timeline"]], ["no-id"]
        )

    async def test_a_known_session_id_routes_to_its_own_state(self) -> None:
        self.client.active_session_id = "sess-1"
        self.client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")
        self.client._session_states["sess-2"] = acp_client.SessionState(session_id="sess-2")

        await self.client._handle_session_update(self._chunk("other", "sess-2"))

        self.assertEqual(self.client.snapshot()["timeline"], [])
        self.assertEqual(
            [item["text"] for item in self.client._session_states["sess-2"].timeline],
            ["other"],
        )

    async def test_the_active_id_routes_to_the_active_state_even_unregistered(self) -> None:
        self.client.active_session_id = "sess-1"

        await self.client._handle_session_update(self._chunk("hello", "sess-1"))

        self.assertEqual(
            [item["text"] for item in self.client._active_state().timeline], ["hello"]
        )

    async def test_a_tombstoned_id_is_dropped_even_while_its_state_exists(self) -> None:
        self.client.active_session_id = "sess-1"
        self.client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")
        self.client._mark_session_deleted("sess-1")

        await self.client._handle_session_update(self._chunk("ghost", "sess-1"))

        self.assertEqual(self.client.snapshot()["timeline"], [])


class TestRegistrationBarrier(_SessionTest):
    """Updates for a session whose ``session/new`` is still registering are held.

    The reply and the agent's first notification for the new id can reach the
    reader back to back.  The notification must neither be dropped (the id is not
    registered yet) nor depend on how the event loop schedules the caller: it is
    held and flushed in arrival order once the state exists.
    """

    @staticmethod
    def _update(text: str, session_id: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            }
        }
        if session_id is not None:
            params["sessionId"] = session_id
        return {"jsonrpc": "2.0", "method": "session/update", "params": params}

    @staticmethod
    def _intercept_new_session(client: acp_client.ACPClient, script: Any) -> None:
        """Answer ``session/new`` from ``script`` on the reader, never the agent.

        ``script(client, request_id)`` runs synchronously inside the write, so the
        reply and every notification after it are handled before the caller has
        registered anything.
        """
        real_write = client._write_json

        async def write(payload: dict[str, Any]) -> None:
            if payload.get("method") == "session/new":
                await script(client, payload["id"])
                return
            await real_write(payload)

        client._write_json = write

    async def test_an_update_sent_right_after_the_reply_is_applied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)

            async def script(c: acp_client.ACPClient, rid: Any) -> None:
                await c._handle_incoming({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "sess-new"}})
                await c._handle_incoming(self._update("fresh", "sess-new"))

            self._intercept_new_session(client, script)
            await client.new_session()

            self.assertEqual(client.snapshot()["sessionId"], "sess-new")
            self.assertEqual(
                [item["text"] for item in client.snapshot()["timeline"]], ["fresh"]
            )
            self.assertEqual(client._held_session_updates, deque())

    async def test_held_updates_are_bounded_and_cleared_when_registration_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            limit = acp_client.HELD_SESSION_UPDATES_LIMIT
            seen: dict[str, int] = {}

            async def script(c: acp_client.ACPClient, rid: Any) -> None:
                for index in range(limit + 50):
                    await c._handle_incoming(self._update(f"ghost-{index}", "never-registered"))
                seen["held"] = len(c._held_session_updates)
                await c._handle_incoming(
                    {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "boom"}}
                )

            self._intercept_new_session(client, script)
            with self.assertRaises(acp_client.ACPError):
                await client.new_session()

            self.assertEqual(seen["held"], limit)
            self.assertEqual(client._held_session_updates, deque())
            self.assertEqual(client._registrations_in_flight, 0)
            self.assertEqual(client.snapshot()["timeline"], [])

    async def test_an_update_without_a_session_id_is_not_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            client.active_session_id = "sess-1"
            client._session_states["sess-1"] = acp_client.SessionState(session_id="sess-1")
            seen: dict[str, Any] = {}

            async def script(c: acp_client.ACPClient, rid: Any) -> None:
                await c._handle_incoming(self._update("no-id"))
                seen["timeline"] = [item["text"] for item in c._active_state().timeline]
                await c._handle_incoming({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "boom"}})

            self._intercept_new_session(client, script)
            with self.assertRaises(acp_client.ACPError):
                await client.new_session()

            self.assertEqual(seen["timeline"], ["no-id"])


class TestDeletedSessionCannotEmitAfterAwaits(_SessionTest):
    """A handler stalled mid-update must not emit for a since-deleted session.

    The probe is a subscriber gated on the *first* `running_sessions`
    broadcast it receives once armed: the tool-call handler parks inside its
    ask-question status broadcast, the deletion runs to completion underneath
    it, and only then is the gate released.  Without a tombstone re-check
    after that await, the handler goes on to broadcast the `tool_call` -
    after `delete_session` has already returned.
    """

    async def test_no_tool_call_escapes_after_deletion_completes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp)
            await client.new_session()

            items: list[dict[str, Any]] = []
            reached = asyncio.Event()
            release = asyncio.Event()
            armed = {"on": True}

            async def gated(event: dict[str, Any]) -> None:
                items.append(event)
                if armed["on"] and event.get("type") == "running_sessions":
                    armed["on"] = False
                    reached.set()
                    await release.wait()

            client.subscribe(gated)
            handler = asyncio.create_task(
                client._handle_session_update(
                    {
                        "sessionId": "sess-1",
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-ask-1",
                            "name": "ask_question",
                            "title": "Ask",
                            "kind": "other",
                            "status": "in_progress",
                            "args": {},
                        },
                    }
                )
            )
            await asyncio.wait_for(reached.wait(), timeout=5)

            await client.delete_session("sess-1")
            mark = len(items)
            self.assertIsNotNone(_find(items, "state_sync"))

            release.set()
            await asyncio.wait_for(handler, timeout=5)

            self.assertEqual(
                [event for event in items[mark:] if event.get("type") == "tool_call"],
                [],
                "a tool_call for the deleted session escaped after deletion",
            )


class TestSecretRedaction(unittest.IsolatedAsyncioTestCase):
    """Raw agent output must not carry credentials into logs or broadcasts."""

    @staticmethod
    def _reader(lines: list[str]) -> asyncio.StreamReader:
        reader = asyncio.StreamReader()
        for line in lines:
            reader.feed_data((line + "\n").encode("utf-8"))
        reader.feed_eof()
        return reader

    def _client(self, tmp: str) -> acp_client.ACPClient:
        return acp_client.ACPClient(
            cwd=tmp, meta_path=Path(tmp) / "session_meta.json"
        )

    async def test_stderr_secrets_reach_neither_logs_nor_the_auth_broadcast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp)
            events = _Events(client)
            client._proc = types.SimpleNamespace(
                stderr=self._reader(
                    [
                        "sign in required Authorization: Bearer bearer-secret-1 "
                        "supervisor-secret-value"
                    ]
                )
            )
            with patch.dict(os.environ, {"SUPERVISOR_TOKEN": "supervisor-secret-value"}):
                with self.assertLogs("opencode.acp", level="DEBUG") as logs:
                    await asyncio.wait_for(client._read_stderr(), timeout=5)

            logged = "\n".join(logs.output)
            self.assertNotIn("bearer-secret-1", logged)
            self.assertNotIn("supervisor-secret-value", logged)
            auth_events = [e for e in events.items if e.get("type") == "auth_required"]
            self.assertEqual(len(auth_events), 1)
            self.assertEqual(auth_events[0]["message"], acp_client.AUTH_REQUIRED_MESSAGE)
            self.assertNotIn("bearer-secret-1", json.dumps(events.items))
            self.assertNotIn("supervisor-secret-value", json.dumps(events.items))

    async def test_non_json_stdout_secrets_reach_no_log_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp)
            client._proc = types.SimpleNamespace(
                stdout=self._reader(
                    ["not json Bearer bearer-secret-2 supervisor-secret-value"]
                )
            )
            with patch.dict(os.environ, {"SUPERVISOR_TOKEN": "supervisor-secret-value"}):
                with self.assertLogs("opencode.acp", level="WARNING") as logs:
                    await asyncio.wait_for(client._read_stdout(), timeout=5)

            logged = "\n".join(logs.output)
            self.assertNotIn("bearer-secret-2", logged)
            self.assertNotIn("supervisor-secret-value", logged)


class TestFailedLoadRestoresPreviousSession(_SessionTest):
    """A failed `session/load` must not leave the new id active."""

    async def test_a_failed_load_restores_the_previous_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = await self._start(tmp, mode="load_error")
            events = _Events(client)
            await client.new_session()
            await client.send_prompt("hi")
            await events.wait("turn_end")
            before = client.snapshot()
            self.assertEqual(before["sessionId"], "sess-1")

            mark = len(events.items)
            with self.assertRaises(acp_client.ACPError):
                await client.load_session("sess-2")

            after = client.snapshot()
            self.assertEqual(after["sessionId"], "sess-1")
            self.assertEqual(after["title"], before["title"])
            self.assertEqual(after["usage"], before["usage"])
            self.assertNotIn("sess-2", client._session_states)
            # Every sync published for the attempt names the restored
            # session, never the one that does not exist.
            syncs = [e for e in events.items[mark:] if e.get("type") == "state_sync"]
            self.assertTrue(syncs)
            for sync in syncs:
                self.assertEqual(sync["state"]["sessionId"], "sess-1")

            # A following prompt targets the restored session, not the dead id.
            await client.send_prompt("again")
            for _ in range(200):
                ends = [e for e in events.items if e.get("type") == "turn_end"]
                if len(ends) >= 2:
                    break
                await asyncio.sleep(0.01)
            record = json.loads((Path(tmp) / "session_prompt.json").read_text())
            self.assertEqual(record["sessionId"], "sess-1")


if __name__ == "__main__":
    unittest.main()
