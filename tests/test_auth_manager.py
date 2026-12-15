"""Credential tests: the `opencode auth ...` CLI behind :class:`AuthManager`.

The manager is the only place in the add-on that touches a credential, so these
tests assert two things at once: the argv the CLI actually received (through a
throwaway ``#!/bin/sh`` stand-in that records it one element per line, so a
joined ``--method key`` cannot pass) and the things that must *not* happen — a
payload left behind in the temp directory, a key or payload echoed back in an
exception message, the container's ``HOME`` reaching the CLI's state directory,
or a cancelled call leaving an `opencode` process behind.

R5: the fake binary and the recorder live in ``self.root``; only the payload
file may ever appear in ``self.tmp_dir``, because the import test asserts that
directory is empty afterwards.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
# ``opencode-mobile/app`` for the module under test, ``tests`` so that a future
# shared helper imports both under ``python -m unittest discover -s tests`` and
# ``python -m unittest tests.test_auth_manager`` (the dotted form does not put
# ``tests/`` on sys.path).
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from auth_manager import LIST_FAILED, AuthManager  # noqa: E402

# The manager logs its diagnostics (that is where CLI text and exit codes go);
# tests read them through assertLogs and do not want them on stderr.
logging.getLogger("opencode.auth").addHandler(logging.NullHandler())

# What the real `opencode auth list --format json` prints for one connected
# provider.  Kept as a literal because the shape, not a parser, is the contract.
PROVIDERS_JSON = (
    '[{"id":"opencode","name":"OpenCode","connections":'
    '[{"type":"credential","id":"c1","label":"Personal","method":"oauth"}]}]'
)

# The UI-facing shape: `type`/`id` of a connection are dropped, `label` and
# `method` are what the settings screen renders.
PROVIDERS_SNAPSHOT = {
    "loggedIn": True,
    "providers": [
        {
            "id": "opencode",
            "name": "OpenCode",
            "connections": [{"label": "Personal", "method": "oauth"}],
        }
    ],
}

# Arguments are recorded one per line; this is the separator-free way to assert
# that `--method` and `key` were two argv elements and not one.
_FAKE_TEMPLATE = """#!/bin/sh
# Stand-in for `opencode auth ...`: no network, no sleeps unless @HANG@, and it
# records what it saw under $RECORDS.
rec="$RECORDS"
printf '%s' "$HOME" > "$rec/home"
printf '%s' "$$" > "$rec/pid"
case "$1 $2" in
  "auth list")
    printf '%s\\n' "$@" > "$rec/list.argv"
    echo x >> "$rec/list.calls"
    if [ @LIST_EXIT@ -ne 0 ]; then
      printf '%s\\n' @LIST_STDERR@ >&2
      exit @LIST_EXIT@
    fi
    printf '%s\\n' @LIST_JSON@
    ;;
  "auth import")
    printf '%s\\n' "$@" > "$rec/import.argv"
    printf '%s' "$3" > "$rec/import.path"
    printf '%s' "$(stat -c %a "$3")" > "$rec/import.mode"
    cat "$3" > "$rec/import.payload"
    if [ @IMPORT_EXIT@ -ne 0 ]; then
      printf '%s\\n' @IMPORT_STDERR@ >&2
      printf 'Bearer sk-bearer-secret\\n' >&2
      exit @IMPORT_EXIT@
    fi
    if [ @HANG@ -ne 0 ]; then exec sleep 5; fi
    ;;
  "auth login")
    printf '%s\\n' "$@" > "$rec/login.argv"
    if [ @LOGIN_EXIT@ -ne 0 ]; then
      printf 'rejected %s\\n' "$*" >&2
      printf 'Bearer sk-bearer-secret\\n' >&2
      exit @LOGIN_EXIT@
    fi
    ;;
  "auth logout")
    printf '%s\\n' "$@" > "$rec/logout.argv"
    printf '{}'
    ;;
esac
exit 0
"""


def _shq(value: str) -> str:
    """Single-quote ``value`` for /bin/sh (JSON has double quotes, not these)."""
    return "'" + value.replace("'", "'\\''") + "'"


class TestAuthManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="auth-manager-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        # R5: three separate paths.  ``tmp_dir`` is the only one the import test
        # demands to be empty, so neither the fake binary nor the recorder may
        # live inside it.
        self.tmp_dir = self.root / "tmp"
        self.fake = self.root / "opencode"
        self.records = self.root / "records"
        self.tmp_dir.mkdir()
        self.records.mkdir()
        self._install_fake()

    # ------------------------------------------------------------------ setup

    def _install_fake(
        self,
        *,
        list_json: str = PROVIDERS_JSON,
        list_exit: int = 0,
        list_stderr: str = "auth list exploded",
        import_exit: int = 0,
        import_stderr: str = "invalid credentials JSON",
        login_exit: int = 0,
        hang: bool = False,
        env_extra: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> None:
        script = (
            _FAKE_TEMPLATE.replace("@LIST_JSON@", _shq(list_json))
            .replace("@LIST_STDERR@", _shq(list_stderr))
            .replace("@LIST_EXIT@", str(list_exit))
            .replace("@IMPORT_EXIT@", str(import_exit))
            .replace("@IMPORT_STDERR@", _shq(import_stderr))
            .replace("@LOGIN_EXIT@", str(login_exit))
            .replace("@HANG@", "1" if hang else "0")
        )
        self.fake.write_text(script)
        self.fake.chmod(0o755)

        env = {"RECORDS": str(self.records)}
        env.update(env_extra or {})
        kwargs: dict[str, object] = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        self.mgr = AuthManager(
            binary=str(self.fake), env=env, tmp_dir=self.tmp_dir, **kwargs
        )

    def _record(self, name: str) -> str:
        path = self.records / name
        return path.read_text() if path.exists() else ""

    def _argv(self, action: str) -> list[str]:
        return self._record(f"{action}.argv").splitlines()

    def _list_calls_made(self) -> int:
        return len(self._record("list.calls").splitlines())

    async def _wait_until_reaped(self, pid: int) -> None:
        """Poll `os.kill(pid, 0)` for a bounded time: the reap is asynchronous now."""
        for _ in range(200):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.01)
        self.fail(f"pid {pid} was never reaped")

    # ------------------------------------------------------- what the UI reads

    async def test_snapshot_lists_providers(self) -> None:
        snap = await self.mgr.snapshot()
        self.assertTrue(snap["loggedIn"])
        self.assertEqual(snap["providers"][0]["id"], "opencode")
        self.assertEqual(snap["providers"][0]["connections"][0]["label"], "Personal")
        # The whole shape is the contract Task 8 broadcasts on `auth_state`.
        self.assertEqual(snap, PROVIDERS_SNAPSHOT)
        self.assertEqual(self._argv("list"), ["auth", "list", "--format", "json"])

    async def test_empty_auth_means_logged_out(self) -> None:
        self._install_fake(list_json="[]")
        snap = await self.mgr.snapshot()
        self.assertFalse(snap["loggedIn"])
        self.assertEqual(snap["providers"], [])

    async def test_unparsable_list_output_is_the_mandated_error(self) -> None:
        for output in ("not json", '{"providers": []}', "[1]", '[{"name": "x"}]'):
            with self.subTest(output=output):
                self._install_fake(list_json=output)
                with self.assertRaises(RuntimeError) as ctx:
                    await self.mgr.snapshot()
                self.assertEqual(str(ctx.exception), "opencode auth list failed")

    async def test_list_failure_is_the_mandated_error(self) -> None:
        self._install_fake(list_exit=3, list_stderr="state directory is corrupt")
        with self.assertLogs("opencode.auth", level="ERROR") as logs:
            with self.assertRaises(RuntimeError) as ctx:
                await self.mgr.snapshot()
        # Exact contract: no exit code, no CLI text in the message...
        self.assertEqual(str(ctx.exception), "opencode auth list failed")
        # ...but the operator still gets both in the log.
        logged = "\n".join(logs.output)
        self.assertIn("exit 3", logged)
        self.assertIn("state directory is corrupt", logged)

    async def test_malformed_connections_are_rejected(self) -> None:
        malformed = (
            '[{"id": "opencode", "connections": ""}]',
            '[{"id": "opencode", "connections": null}]',
            '[{"id": "opencode", "connections": {}}]',
            '[{"id": "opencode", "connections": [1]}]',
        )
        for output in malformed:
            with self.subTest(output=output):
                self._install_fake(list_json=output)
                with self.assertRaises(RuntimeError) as ctx:
                    await self.mgr.snapshot()
                self.assertEqual(str(ctx.exception), "opencode auth list failed")

        # A *missing* connections field is legitimate: a provider with none.
        self._install_fake(list_json='[{"id": "opencode", "name": "OpenCode"}]')
        snap = await self.mgr.snapshot()
        self.assertFalse(snap["loggedIn"])
        self.assertEqual(snap["providers"][0]["connections"], [])

    # -------------------------------------------------------------- importing

    async def test_import_writes_temp_file_and_removes_it(self) -> None:
        payload = '{"tokens": []}'
        result = await self.mgr.import_credentials(payload)

        # The CLI was handed a file, not stdin, and that file held the payload.
        self.assertEqual(self._record("import.payload").strip(), payload)
        path = Path(self._record("import.path"))
        self.assertEqual(path.parent, self.tmp_dir)
        self.assertEqual(self._argv("import"), ["auth", "import", str(path)])
        # 0600 despite any umask, and nothing left behind.
        self.assertEqual(self._record("import.mode").strip(), "600")
        self.assertEqual(list(self.tmp_dir.iterdir()), [])
        # Every method answers with a fresh snapshot, not the pre-import state.
        self.assertEqual(result, PROVIDERS_SNAPSHOT)

    async def test_a_committed_change_with_a_failing_listing_is_not_an_error(self) -> None:
        # The mutation is the contract; the listing is only a read.  When the write
        # succeeded and the read that follows fails, the caller must still get a
        # usable auth block: raising here would turn a committed credential change
        # into a user-visible failure, and the add-on would neither mark the
        # credentials for an ACP restart nor tell the UI anything changed.
        degraded = {"loggedIn": False, "providers": [], "error": LIST_FAILED}
        calls = (
            ("import", lambda mgr: mgr.import_credentials('{"tokens": []}')),
            ("login", lambda mgr: mgr.login_with_key("opencode-go", "sk-1")),
            ("logout", lambda mgr: mgr.logout("opencode-go")),
        )
        for action, call in calls:
            with self.subTest(action=action):
                self._install_fake(list_exit=3, list_stderr="state directory is corrupt")
                with self.assertLogs("opencode.auth", level="ERROR") as logs:
                    result = await call(self.mgr)
                self.assertEqual(result, degraded)
                # The reason is fixed text, and the CLI's own words stay in the log.
                self.assertNotIn("corrupt", result["error"])
                self.assertIn("state directory is corrupt", "\n".join(logs.output))
                # No payload file survives the failed read either.
                self.assertEqual(list(self.tmp_dir.iterdir()), [])

    async def test_import_rejects_invalid_json_without_cli_call(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid auth JSON"):
            await self.mgr.import_credentials("{not json")
        # No CLI call, and no temp file was ever created.
        self.assertFalse((self.records / "import.argv").exists())
        self.assertEqual(list(self.tmp_dir.iterdir()), [])

    async def test_import_rejects_oversized_payload(self) -> None:
        with self.assertRaisesRegex(ValueError, "too large"):
            await self.mgr.import_credentials("[" + "0," * 200_000 + "0]")
        self.assertFalse((self.records / "import.argv").exists())
        self.assertEqual(list(self.tmp_dir.iterdir()), [])

    async def test_import_rejects_a_json_scalar(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid auth JSON"):
            await self.mgr.import_credentials("42")
        self.assertFalse((self.records / "import.argv").exists())

    async def test_import_failure_removes_the_file_and_hides_the_payload(self) -> None:
        # The CLI rejects the document and quotes one of its *field values*, not
        # the whole document: that fragment is the leak this test exists for.
        self._install_fake(import_exit=3, import_stderr="invalid token sk-fragment-secret")
        payload = '{"tokens": [{"secret": "sk-fragment-secret"}]}'
        with self.assertLogs("opencode.auth", level="ERROR") as logs:
            with self.assertRaises(RuntimeError) as ctx:
                await self.mgr.import_credentials(payload)

        self.assertEqual(str(ctx.exception), "opencode auth import failed")
        self.assertNotIn("sk-fragment-secret", str(ctx.exception))
        logged = "\n".join(logs.output)
        self.assertIn("exit 3", logged)
        self.assertIn("[REDACTED]", logged)
        self.assertNotIn("sk-fragment-secret", logged)
        self.assertNotIn(payload, logged)
        self.assertEqual(list(self.tmp_dir.iterdir()), [])

    # ------------------------------------------------------------ key login

    async def test_login_with_key_passes_method_and_answer(self) -> None:
        result = await self.mgr.login_with_key("opencode-go", "sk-test")
        # Element by element: `--method key` as one argument could not pass this.
        self.assertEqual(
            self._argv("login"),
            ["auth", "login", "opencode-go", "--method", "key", "--answer", "key=sk-test"],
        )
        self.assertEqual(result, PROVIDERS_SNAPSHOT)

    async def test_login_key_reaches_the_cli_as_one_verbatim_argument(self) -> None:
        # No shell is involved, so metacharacters stay inside their argv element.
        for key in ("sk-a;b&c", "sk-$(id)", "sk-`id`"):
            with self.subTest(key=key):
                await self.mgr.login_with_key("opencode-go", key)
                self.assertEqual(self._argv("login")[-1], f"key={key}")

    async def test_login_rejects_bad_provider(self) -> None:
        with self.assertRaises(ValueError):
            await self.mgr.login_with_key("../../etc", "sk-test")
        self.assertFalse((self.records / "login.argv").exists())

    async def test_provider_ids_are_validated_everywhere(self) -> None:
        for bad in ("../../etc", "", "-x", "OpenCode", "opencode/../x", "a", "x" * 66):
            with self.subTest(provider=bad):
                with self.assertRaisesRegex(ValueError, "Invalid provider id"):
                    await self.mgr.login_with_key(bad, "sk-test")
                with self.assertRaisesRegex(ValueError, "Invalid provider id"):
                    await self.mgr.logout(bad)
        self.assertFalse((self.records / "login.argv").exists())
        self.assertFalse((self.records / "logout.argv").exists())

    async def test_login_rejects_an_empty_or_unusable_key(self) -> None:
        for bad in ("", " ", "sk test", "sk-\ttest", "sk-тест"):
            with self.subTest(key=bad):
                with self.assertRaises(ValueError):
                    await self.mgr.login_with_key("opencode-go", bad)
        self.assertFalse((self.records / "login.argv").exists())

    async def test_login_failure_hides_the_key_and_bearer_tokens(self) -> None:
        self._install_fake(login_exit=1)
        with self.assertLogs("opencode.auth", level="ERROR") as logs:
            with self.assertRaises(RuntimeError) as ctx:
                await self.mgr.login_with_key("opencode-go", "sk-test")

        self.assertEqual(str(ctx.exception), "opencode auth login failed")
        self.assertNotIn("sk-test", str(ctx.exception))
        logged = "\n".join(logs.output)
        self.assertIn("key=[REDACTED]", logged)
        self.assertNotIn("sk-test", logged)
        self.assertNotIn("sk-bearer-secret", logged)

    # --------------------------------------------------------------- logout

    async def test_logout_calls_cli(self) -> None:
        result = await self.mgr.logout("opencode")
        self.assertEqual(self._argv("logout"), ["auth", "logout", "opencode"])
        self.assertEqual(result, PROVIDERS_SNAPSHOT)

    # ------------------------------------------------------------- process

    async def test_every_method_returns_a_fresh_snapshot(self) -> None:
        results = []
        for call in (
            lambda: self.mgr.import_credentials('{"tokens": []}'),
            lambda: self.mgr.login_with_key("opencode-go", "sk-test"),
            lambda: self.mgr.logout("opencode"),
        ):
            before = self._list_calls_made()
            results.append(await call())
            # One `auth list` per mutation: the snapshot is re-read, not cached.
            self.assertEqual(self._list_calls_made(), before + 1)
        for result in results:
            self.assertEqual(result, PROVIDERS_SNAPSHOT)
        self.assertIsNot(results[0], results[1])
        self.assertIsNot(results[1], results[2])

    async def test_home_is_forced_into_the_data_home(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": "/host-home"}):
            self._install_fake()
            await self.mgr.snapshot()
        # The container's HOME must not reach the CLI's state directory.
        self.assertEqual(self._record("home"), "/data/home")

        self._install_fake(env_extra={"HOME": "/custom/home"})
        await self.mgr.snapshot()
        # An explicit override still wins: `self.env` is applied last.
        self.assertEqual(self._record("home"), "/custom/home")

    async def test_timeout_is_reported_without_output(self) -> None:
        # `wait_for(..., 0)` cancels before the child is read, so this is
        # deterministic and needs no sleep.
        self._install_fake(timeout=0)
        with self.assertRaises(RuntimeError) as ctx:
            await self.mgr.snapshot()
        self.assertIn("timed out", str(ctx.exception))

    async def test_cancelling_reaps_the_child_and_removes_the_temp_file(self) -> None:
        self._install_fake(hang=True)
        task = asyncio.create_task(self.mgr.import_credentials('{"tokens": []}'))
        # The fake records its pid before it blocks, so this waits for a real
        # process rather than for a sleep of our own.
        for _ in range(200):
            if (self.records / "import.argv").exists():
                break
            await asyncio.sleep(0.01)
        else:
            self.fail("the fake CLI never started")
        # The payload file exists while the child holds it open.
        self.assertEqual(len(list(self.tmp_dir.iterdir())), 1)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        pid = int(self._record("pid"))
        # Killed immediately, then reaped by a task the caller does not own, so
        # the pid goes away asynchronously rather than before the call returns.
        await self._wait_until_reaped(pid)
        self.assertEqual(list(self.tmp_dir.iterdir()), [])

    async def test_a_second_cancel_cannot_abort_reaping(self) -> None:
        self._install_fake(hang=True)
        task = asyncio.create_task(self.mgr.import_credentials('{"tokens": []}'))
        for _ in range(200):
            if (self.records / "import.argv").exists():
                break
            await asyncio.sleep(0.01)
        else:
            self.fail("the fake CLI never started")
        pid = int(self._record("pid"))

        # Capture the exact reaper task the cancellation path creates, so the test
        # can assert what the caller's second cancellation does to it.  `getattr`
        # keeps the failure about the missing guarantee rather than an attribute.
        reapers: list[asyncio.Task[int]] = []
        kill_and_reap = getattr(self.mgr, "_kill_and_reap", None)
        if kill_and_reap is not None:

            def spy(proc: asyncio.subprocess.Process) -> None:
                kill_and_reap(proc)
                reapers.extend(t for p, t in self.mgr._reapers.items() if p.pid == pid)

            self.mgr._kill_and_reap = spy  # type: ignore[method-assign]

        task.cancel()
        # The call kills the child and hands the reaping to a task of its own
        # while it unwinds; the second cancellation below lands on that unwinding,
        # which is where the old code was sitting inside `await proc.wait()`.
        for _ in range(200):
            if reapers:
                break
            await asyncio.sleep(0)
        else:
            self.fail("the killed child was not handed to a reaper the caller does not own")

        task.cancel()  # second cancellation of the caller, while the reaper is pending
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(reapers[0].cancelled(), "the caller's cancellation reached the reaper")
        await self._wait_until_reaped(pid)
        # Bounded await, not an immediate assert: on Python 3.11 the threaded
        # child watcher reaps the pid from its thread and queues the transport
        # callback that wakes `proc.wait()`, so the pid can be gone while the
        # reaper task has not run a loop turn yet. Awaiting it (shielded, so
        # this wait cannot cancel it) proves it completes instead of assuming
        # the pid poll already implies it.
        await asyncio.wait_for(asyncio.shield(reapers[0]), timeout=5)
        self.assertTrue(reapers[0].done())
        # The handle is dropped once the reaper is done: the map stays bounded.
        self.assertEqual(self.mgr._reapers, {})
        self.assertEqual(list(self.tmp_dir.iterdir()), [])

    async def test_the_reaper_is_idempotent_and_releases_its_handle(self) -> None:
        proc = await asyncio.create_subprocess_exec(
            "sleep",
            "5",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.mgr._kill_and_reap(proc)
        self.mgr._kill_and_reap(proc)  # twice: no second reaper, no exception
        self.assertEqual(len(self.mgr._reapers), 1)
        reaper = next(iter(self.mgr._reapers.values()))

        await self._wait_until_reaped(proc.pid)
        # As in the second-cancellation test above: the pid disappearing (the
        # threaded watcher reaps it off-loop on Python 3.11) does not mean the
        # transport has woken `proc.wait()` yet, so await the reaper itself.
        await asyncio.wait_for(asyncio.shield(reaper), timeout=5)
        self.assertEqual(self.mgr._reapers, {})
        # A third call after the child is collected stays a no-op.
        self.mgr._kill_and_reap(proc)
        self.assertEqual(self.mgr._reapers, {})

    async def test_missing_binary_is_a_runtime_error(self) -> None:
        self.mgr = AuthManager(binary=str(self.root / "nope"), tmp_dir=self.tmp_dir)
        with self.assertRaisesRegex(RuntimeError, "not found"):
            await self.mgr.snapshot()


if __name__ == "__main__":
    unittest.main()
