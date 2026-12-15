"""Transport tests: the OpenCode ACP command line and the session working directory.

These talk to ``tests/fake_acp.py`` over real stdio JSON-RPC and assert on what
the fake agent recorded, so a regression in command construction, the initialize
handshake or the ``session/new`` cwd is visible on the wire.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
# ``opencode-mobile/app`` for the module under test, ``tests`` so that
# ``from fake_acp import ...`` works both under
# ``python -m unittest discover -s tests`` and ``python -m unittest
# tests.test_acp_transport`` (the dotted form does not put ``tests/`` on
# sys.path).
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from acp_client import ACPClient, _resolve_working_dir  # noqa: E402
from fake_acp import make_fake_acp  # noqa: E402


class TestCommandAndCwd(unittest.TestCase):
    def test_default_command_is_opencode_acp(self) -> None:
        with mock.patch.dict(os.environ, {"OPENCODE_ACP_CMD": ""}):
            self.assertEqual(ACPClient().command, ["opencode", "acp"])

    def test_env_override_is_shlex_split(self) -> None:
        with mock.patch.dict(os.environ, {"OPENCODE_ACP_CMD": "/usr/local/bin/opencode acp"}):
            self.assertEqual(ACPClient().command, ["/usr/local/bin/opencode", "acp"])

    def test_missing_absolute_dir_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as fallback:
            self.assertEqual(_resolve_working_dir("/definitely/not/here", fallback), fallback)

    def test_relative_dir_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as fallback:
            self.assertEqual(_resolve_working_dir("config", fallback), fallback)

    def test_existing_dir_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            self.assertEqual(_resolve_working_dir(work), work)

    def test_legacy_flag_is_stripped_from_configured_command(self) -> None:
        client = ACPClient(command=["/usr/local/bin/opencode", "acp", "--dangerously-skip-permissions"])
        self.assertEqual(client.command, ["/usr/local/bin/opencode", "acp"])

    def test_other_dangerously_flag_is_preserved(self) -> None:
        client = ACPClient(command=["/usr/local/bin/opencode", "acp", "--dangerously-something-else"])
        self.assertEqual(
            client.command, ["/usr/local/bin/opencode", "acp", "--dangerously-something-else"]
        )

    def test_legacy_flag_is_stripped_from_env_command(self) -> None:
        with mock.patch.dict(
            os.environ, {"OPENCODE_ACP_CMD": "/usr/local/bin/opencode acp --dangerously-skip-permissions"}
        ):
            self.assertEqual(ACPClient().command, ["/usr/local/bin/opencode", "acp"])

    def test_other_dangerously_flag_survives_env_command(self) -> None:
        with mock.patch.dict(
            os.environ, {"OPENCODE_ACP_CMD": "/usr/local/bin/opencode acp --dangerously-allow-all"}
        ):
            self.assertEqual(
                ACPClient().command, ["/usr/local/bin/opencode", "acp", "--dangerously-allow-all"]
            )


MISSING_CLI_MESSAGE = (
    "OpenCode CLI not found (opencode). Open the Terminal tab to install or sign in."
)


class TestMissingCliMessage(unittest.IsolatedAsyncioTestCase):
    async def test_message_is_the_mandated_text_without_the_configured_binary(self) -> None:
        missing = "/definitely/not/here/opencode-custom-binary"
        with tempfile.TemporaryDirectory() as tmp:
            # cwd is valid, so the only failure is the missing executable.
            client = ACPClient(cwd=tmp, command=[missing, "acp"])
            with self.assertRaises(RuntimeError) as ctx:
                await client.start()
            self.assertEqual(str(ctx.exception), MISSING_CLI_MESSAGE)
            self.assertNotIn("opencode-custom-binary", str(ctx.exception))
            self.assertEqual(client.last_error, MISSING_CLI_MESSAGE)
            await client.stop()


class TestInitialize(unittest.IsolatedAsyncioTestCase):
    async def test_identity_and_capabilities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env = make_fake_acp(Path(tmp))
            client = ACPClient(cwd=tmp, command=cmd, env=env)
            await client.start()
            record = json.loads((Path(tmp) / "initialize.json").read_text())
            self.assertEqual(record["clientInfo"]["name"], "OpenCode Mobile HA")
            self.assertNotIn("auth", record.get("clientCapabilities", {}))
            await client.stop()

    async def test_new_session_gets_absolute_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env = make_fake_acp(Path(tmp))
            client = ACPClient(cwd=tmp, command=cmd, env=env)
            await client.start()
            await client.new_session()
            record = json.loads((Path(tmp) / "session_new.json").read_text())
            self.assertEqual(record["cwd"], tmp)
            self.assertTrue(os.path.isabs(record["cwd"]))
            await client.stop()


if __name__ == "__main__":
    unittest.main()
