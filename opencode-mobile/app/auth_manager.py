"""Credential management through the OpenCode CLI (`opencode auth ...`).

The ACP client talks to `opencode acp` and only learns that credentials are
*missing*; this module owns the credentials themselves, through the four CLI
verbs the add-on needs: `auth list`, `auth import`, `auth login --method key`
and `auth logout`.  Both sides stay separate on purpose — the ACP client never
sees a key, and this module never speaks JSON-RPC.

Three rules drive the implementation:

* The credential arrives as JSON and reaches `opencode auth import` as a
  ``0600`` file under ``tmp_dir``, removed in a ``finally`` whatever happens.
* The CLI runs with ``HOME`` pinned to :data:`DEFAULT_HOME`, so the container's
  (or the supervisor's) ``HOME`` cannot decide where the CLI keeps its state.
* An exception message is **fixed text**: ``opencode auth <action> failed``
  (or ``… timed out``), because the caller shows it in the UI and CLI output is
  the one thing that can quote a token it read from the file.  The diagnostics
  an operator needs go to the add-on log instead, with the payload, every string
  value inside it, the key and any bearer token replaced by ``[REDACTED]``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any, Sequence

# Reused rather than copied: one masking rule for both processes means a fix (or
# a new token shape) cannot land in the ACP client while the auth path keeps
# redacting the old one.  Importing the module costs only stdlib imports.
from acp_client import _BEARER_TOKEN_RE

logger = logging.getLogger("opencode.auth")

DEFAULT_HOME = "/data/home"
DEFAULT_TMP_DIR = "/data/tmp"
DEFAULT_TIMEOUT = 30.0

# `opencode auth import` is a JSON file; 256 KiB is far above a real credentials
# file and small enough that an accidental upload cannot be copied around.
MAX_PAYLOAD_BYTES = 262_144

# What an integration id may look like.  The value is interpolated into an argv
# entry and the CLI turns it into a path in its state directory, so anything
# outside this set (`../`, a leading dash, a slash, an empty string) is rejected
# before a process exists.
PROVIDER_ID_PATTERN = r"[a-z0-9][a-z0-9-]{1,63}"
_PROVIDER_ID_RE = re.compile(PROVIDER_ID_PATTERN)

# A provider key goes into argv as `key=<key>`; printable ASCII without spaces
# is what every provider issues and it keeps the argument unambiguous.
_API_KEY_RE = re.compile(r"[\x21-\x7e]{1,4096}")

LIST_FAILED = "opencode auth list failed"
# Enough CLI diagnostics to explain a failure, not enough to echo a file.
_ERROR_DETAIL_LIMIT = 600


def unavailable_state(reason: str) -> dict[str, Any]:
    """The auth block when the provider list cannot be read.

    One shape for "auth unreadable", used by :meth:`AuthManager.snapshot`’s
    callers on the add-on side and by the post-change read below: `loggedIn` and
    `providers` keep the fields a success carries (so a consumer never has to
    branch on the shape) and `error` says why.  ``loggedIn`` is false because
    nothing is known, not because nothing is connected, which is why `error` has
    to travel with it.
    """
    return {"loggedIn": False, "providers": [], "error": reason}


class AuthManager:
    """The add-on's view of the credentials `opencode` holds.

    ``env`` is merged *last* into the child environment, which is what lets the
    add-on point the CLI at its own configuration; ``binary`` and ``tmp_dir``
    are seams for tests and for a CLI installed outside ``$PATH``.

    A child that has to be stopped — a timeout, or a caller that was cancelled —
    is killed by the caller and reaped by a task the manager owns, so cancelling
    the caller again cannot interrupt the reap.
    """

    def __init__(
        self,
        binary: str = "opencode",
        env: dict[str, str] | None = None,
        tmp_dir: Path | str = DEFAULT_TMP_DIR,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.binary = binary
        self.env = dict(env or {})
        self.tmp_dir = Path(tmp_dir)
        self.timeout = timeout
        # Children that have been killed and are being reaped by a task of their
        # own.  The map is the reference that keeps those tasks alive (a task with
        # no other owner can be collected before its first step) and the done
        # callback empties it, so it stays bounded.  See `_kill_and_reap`.
        self._reapers: dict[asyncio.subprocess.Process, asyncio.Task[int]] = {}

    # ---------------------------------------------------------------- public

    async def snapshot(self) -> dict[str, Any]:
        """Report which providers the CLI is connected to.

        ``loggedIn`` is true when any provider has a connection: that is the
        only state the chat screen needs to decide whether to show the
        "connect a provider" prompt.
        """
        raw = await self._run_auth("list", ["--format", "json"])
        try:
            parsed = json.loads(raw)
        except ValueError:
            logger.error("opencode auth list returned no JSON: %r", self._scrub(raw, ())[:200])
            raise RuntimeError(LIST_FAILED) from None
        if not isinstance(parsed, list):
            logger.error(
                "opencode auth list returned %s, not a list: %r",
                type(parsed).__name__,
                self._scrub(raw, ())[:200],
            )
            raise RuntimeError(LIST_FAILED)
        return self._normalise(parsed)

    async def import_credentials(self, payload: str) -> dict[str, Any]:
        """Hand a credentials JSON document to `opencode auth import`.

        The payload is validated *before* anything is written, so a bad document
        cannot leave a file behind, and the file is removed on the success and
        the failure path alike.
        """
        parsed = self._validate_payload(payload)
        # A CLI that rejects a document tends to quote the token or field value it
        # disliked, not the whole file, so the log scrubber gets every string the
        # document contains rather than just the document itself.
        secrets = (payload, *self._credential_values(parsed))
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        path = self.tmp_dir / f"auth-{uuid.uuid4().hex}.json"
        # O_CREAT on a 0600 descriptor, then chmod: the file is never readable by
        # anyone else even for the instant between create and chmod, whatever
        # the umask is.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.chmod(path, 0o600)
            await self._run_auth("import", [str(path)], secrets=secrets)
        finally:
            path.unlink(missing_ok=True)
        return await self._snapshot_after_change()

    async def login_with_key(self, provider: str, key: str) -> dict[str, Any]:
        """Connect ``provider`` with an API key, non-interactively."""
        provider = self._validate_provider(provider)
        if not isinstance(key, str) or not _API_KEY_RE.fullmatch(key):
            raise ValueError("Invalid API key")
        await self._run_auth(
            "login",
            [provider, "--method", "key", "--answer", f"key={key}"],
            secrets=(key,),
        )
        return await self._snapshot_after_change()

    async def logout(self, provider: str) -> dict[str, Any]:
        """Disconnect ``provider``; a CLI refusal surfaces as ``RuntimeError``."""
        provider = self._validate_provider(provider)
        await self._run_auth("logout", [provider])
        return await self._snapshot_after_change()

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _validate_provider(provider: str) -> str:
        if not isinstance(provider, str) or not _PROVIDER_ID_RE.fullmatch(provider):
            raise ValueError("Invalid provider id")
        return provider

    @staticmethod
    def _validate_payload(payload: str) -> Any:
        if not isinstance(payload, str):
            raise ValueError("Invalid auth JSON")
        # Size first: a 400 KB string must not be handed to json.loads at all.
        if len(payload.encode("utf-8", errors="replace")) > MAX_PAYLOAD_BYTES:
            raise ValueError("Auth payload too large")
        try:
            parsed = json.loads(payload)
        except ValueError:
            raise ValueError("Invalid auth JSON") from None
        if not isinstance(parsed, (list, dict)):
            raise ValueError("Invalid auth JSON")
        return parsed

    @staticmethod
    def _credential_values(parsed: Any) -> tuple[str, ...]:
        """Every string inside a credentials document, longest first.

        Longest first so a value that contains another is replaced whole before
        the shorter one can split it.
        """
        found: set[str] = set()
        stack: list[Any] = [parsed]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, str) and item.strip():
                found.add(item)
        return tuple(sorted(found, key=len, reverse=True))

    @staticmethod
    def _normalise(parsed: list[Any]) -> dict[str, Any]:
        """Turn the CLI's list into the shape the UI consumes.

        An entry without a usable id, a connection that is not an object, or a
        field whose shape is wrong is invalid output rather than something to
        skip: silently dropping a provider would show the user "not signed in"
        while the CLI is signed in.  A *missing* ``connections`` field is not
        malformed (some CLI builds omit it for an unconnected provider), but a
        present non-list value is.
        """
        providers: list[dict[str, Any]] = []
        for entry in parsed:
            if not isinstance(entry, dict):
                raise RuntimeError(LIST_FAILED)
            provider_id = entry.get("id")
            if not isinstance(provider_id, str) or not provider_id:
                raise RuntimeError(LIST_FAILED)
            if "connections" in entry:
                raw_connections = entry["connections"]
                if not isinstance(raw_connections, list):
                    raise RuntimeError(LIST_FAILED)
            else:
                raw_connections = []
            connections: list[dict[str, str]] = []
            for connection in raw_connections:
                if not isinstance(connection, dict):
                    raise RuntimeError(LIST_FAILED)
                connections.append(
                    {
                        "label": str(connection.get("label") or ""),
                        "method": str(connection.get("method") or ""),
                    }
                )
            providers.append(
                {
                    "id": provider_id,
                    "name": str(entry.get("name") or provider_id),
                    "connections": connections,
                }
            )
        return {"loggedIn": any(p["connections"] for p in providers), "providers": providers}

    @staticmethod
    def _scrub(text: str, secrets: Sequence[str]) -> str:
        """Mask bearer tokens, then every literal secret this call carried."""
        text = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", text)
        for secret in sorted(secrets, key=len, reverse=True):
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return text.strip()

    def _kill_and_reap(self, proc: asyncio.subprocess.Process) -> None:
        """Kill the child now and hand its reaping to a task the caller does not own.

        Used by the timeout and the cancellation path, where awaiting is unsafe:
        a second cancellation of the caller would abort an ``await proc.wait()``
        and leave the reaping to whoever else happens to notice.  Here the caller
        only kills (synchronous) and returns; the reaper is an ordinary loop task
        with no parent task of ours, so no amount of cancellation of the caller
        can reach it.

        Idempotent for one process: an already-collected child returns
        immediately, and a child that already has a pending reaper is not given a
        second one.  ``self._reapers`` is the only reference that keeps the task
        alive until it runs; the done callback drops it, so the map is empty again
        once the child is gone and cannot grow with the process's lifetime.
        """
        if proc.returncode is not None:
            return  # already dead and collected: kill and wait are both moot
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        if proc in self._reapers:
            return

        reaper = asyncio.ensure_future(proc.wait())
        self._reapers[proc] = reaper

        def _forget(finished: asyncio.Task[int]) -> None:
            # Only this process's own reaper may remove the entry: a completed
            # reaper never replaces a newer one (see the guard above).
            if self._reapers.get(proc) is finished:
                self._reapers.pop(proc, None)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                logger.error("reaping an opencode child failed: %r", error)

        reaper.add_done_callback(_forget)

    async def _snapshot_after_change(self) -> dict[str, Any]:
        """Read the provider list after a committed credential change.

        The mutation already succeeded, so a failure here is a *read* problem: it
        must not turn a committed sign-in into a user-visible error, and it must
        not stop the caller from marking the credentials for an ACP restart.  So
        the degraded block is returned instead, in the one shape that means "auth
        unreadable" (see :func:`unavailable_state`), and the CLI’s own words go to
        the add-on log rather than into the message.
        """
        try:
            return await self.snapshot()
        except Exception as exc:
            reason = str(exc) or LIST_FAILED
            logger.error("provider listing failed after a committed change: %s", reason)
            return unavailable_state(reason)

    async def _run_auth(
        self,
        action: str,
        args: Sequence[str] = (),
        *,
        secrets: Sequence[str] = (),
    ) -> str:
        """Run one `opencode auth <action>` and return its stdout.

        ``secrets`` is what this particular call must never echo: the credentials
        payload plus its field values for an import, the key for a login.  The
        raised message is fixed text — see the module docstring — while the CLI's
        own words go to the log with those secrets masked.
        """
        # `self.env` last: the add-on decides where the CLI keeps its state.
        env = os.environ | {"HOME": DEFAULT_HOME} | self.env
        command = [self.binary, "auth", action, *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                # The credentials arrive as a file argument.  If a CLI ever tried
                # to read stdin instead, it must hit EOF rather than the server's
                # stdin and hang until the timeout.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"opencode auth {action} failed: {self.binary} not found") from exc
        except OSError as exc:
            raise RuntimeError(f"opencode auth {action} failed: {exc}") from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            # Same reasoning as the ACP client: kill the child and report the
            # timeout without any captured output, which is where a key sits.
            # The reaping is handed to its own task - this one may already be on
            # its way out, and a caller that is being cancelled cannot be made to
            # await anything.
            self._kill_and_reap(proc)
            logger.error("opencode auth %s timed out after %ss", action, self.timeout)
            raise RuntimeError(f"opencode auth {action} timed out") from exc
        except asyncio.CancelledError:
            # The caller went away (a WebSocket disconnect cancels the command
            # task).  Kill now, hand the reaping to a task the caller does not own
            # and return: a second cancellation of this task must not be able to
            # abort the reap.  `import_credentials`'s finally still removes the
            # payload file.
            self._kill_and_reap(proc)
            raise

        stdout_text = stdout_b.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            stderr_text = stderr_b.decode("utf-8", errors="replace")
            detail = self._scrub(stderr_text or stdout_text, secrets)
            if len(detail) > _ERROR_DETAIL_LIMIT:
                detail = detail[:_ERROR_DETAIL_LIMIT] + "…"
            if detail:
                logger.error(
                    "opencode auth %s failed (exit %s): %s", action, proc.returncode, detail
                )
            else:
                logger.error("opencode auth %s failed (exit %s)", action, proc.returncode)
            # Fixed text on purpose: this string is shown to the user, and CLI
            # output can quote a credential it read from the file.
            raise RuntimeError(f"opencode auth {action} failed")
        return stdout_text
