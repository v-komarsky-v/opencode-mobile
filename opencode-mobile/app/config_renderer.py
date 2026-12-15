"""Render the global OpenCode configuration from the add-on options.

OpenCode reads ``$HOME/.config/opencode/opencode.json`` for every session, so
this module owns one file under ``/data/home``: the default model, the tool
permission policy, and the Home Assistant MCP server the add-on exposes to the
agent.  It is a *merge*, not a template — anything the user added by hand (a
theme, a custom provider, their own MCP servers) survives a re-render, which is
what makes it safe to run on every start.

Three rules shape the code:

* The caller's mapping is never touched: :func:`render_config` deep-copies it,
  so a caller that keeps rendering after a failure still sees what it passed in.
* The user's existing file is never destroyed on a failure path.  A file whose
  *contents* are unusable is moved onto a backup name that was *reserved
  exclusively* first (``.bak``, ``.bak.1`` … ``.bak.9``, then a microsecond UTC
  timestamp) — never over an older backup, never deleted — and rendering
  continues from ``{}``.  A file that cannot be read at all (permissions, an I/O
  error, a directory in its place) or that cannot be moved aside raises
  :class:`ConfigError`: there is no copy of it, so the renderer stops instead of
  letting the atomic replace overwrite it.
* The Supervisor token is a *literal placeholder*
  (``Bearer {env:SUPERVISOR_TOKEN}``).  OpenCode substitutes it in-process, from
  the environment the Supervisor injects into every service.  Expanding it here
  would write a live token into a file that outlives the boot and is mirrored by
  the backup system.
* Writes are atomic and private: a temporary file next to the target, created
  ``0600`` by ``os.open`` (never chmod-after-write, so the window between create
  and chmod cannot leak it), then ``os.replace``.  A crash mid-write leaves the
  previous configuration intact rather than a truncated file the CLI cannot
  parse.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import logging
import os
import sys
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("opencode.config")

# `opencode/<model>` is the provider-qualified id the CLI expects.  The free tier
# is the default because it needs no credentials; a user who signs in and picks
# another model keeps it (see `render_config`).
DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"

# Home Assistant's Supervisor exposes its MCP endpoint on the internal network;
# the agent reaches it from inside the add-on container.
MCP_URL = "http://supervisor/core/api/mcp"

SCHEMA_URL = "https://opencode.ai/config.json"
HA_SERVER_NAME = "homeassistant"

PERMISSION_MODES = ("ask", "allow")

# Tool permissions per mode.  The asymmetry is intentional and specified: "ask"
# additionally allows `webfetch` (read-only network access the agent needs to be
# useful), while "allow" has no `webfetch` key at all.  Do not "fix" it.
_PERMISSIONS: dict[str, dict[str, str]] = {
    "ask": {"edit": "ask", "bash": "ask", "webfetch": "allow"},
    "allow": {"edit": "allow", "bash": "allow"},
}

# The token is resolved by OpenCode at runtime; this module must never read it.
SUPERVISOR_TOKEN_REF = "Bearer {env:SUPERVISOR_TOKEN}"

# Exit statuses of `main`.  `EXIT_UNUSABLE_CONFIG` is distinct from a usage error
# (2) and a write error (1) because it means "nothing was written; the file on
# disk is exactly what the user left there" — Task 10's acceptance run asserts on
# it.
EXIT_OK = 0
EXIT_WRITE_FAILED = 1
EXIT_USAGE = 2
EXIT_UNUSABLE_CONFIG = 3


class ConfigError(RuntimeError):
    """An existing configuration must not be replaced.

    Raised when the file exists but cannot be read, or when it cannot be moved to
    a backup.  Both cases mean there is no copy of the user's data, so rendering
    stops: the atomic replace would destroy the only one there is.
    """


# How many `.bak` names are tried before the timestamp fallback: `.bak`,
# `.bak.1` … `.bak.9`.  Ten covers any plausible run of unusable configurations
# (at most one broken file per boot), keeps the directory legible, and costs at
# most ten exclusive creates.  It is a naming preference, not a safety limit:
# beyond it a timestamp is tried, and if that is taken too (see
# BACKUP_COLLISION_ATTEMPTS) rendering fails with a ConfigError naming the
# directory — a reported dead end, never an endless search.
BACKUP_NAME_ATTEMPTS = 10

# Suffixed variants of one timestamped name: `base`, `base.1` … `base.4`.  Five
# collisions inside the same microsecond mean the clock is not advancing or
# something is reserving that exact name faster than we write; both are worth a
# clear error naming the directory, not an unbounded loop.  The bound is
# generous: a genuine clash needs another process to reserve five names whose
# stamp matches ours to the microsecond.
BACKUP_COLLISION_ATTEMPTS = 5

# What `main` reports on stdout: exactly one line of JSON,
# `{"disposition": "<code>", "backup": "<path>" | null}`, with every log line and
# error message on stderr.  The bash wrapper decodes it into NUL-separated fields
# instead of guessing what happened; the codes are the contract between the two
# files, not private.  A path is data, not a token: it may contain spaces, quotes
# or newlines and the line stays a single physical line because `json.dumps`
# escapes them.
DISPOSITION_RENDERED = "rendered"
DISPOSITION_RENDERED_AFTER_QUARANTINE = "rendered-after-quarantine"
DISPOSITION_FAILED_UNTOUCHED = "failed-untouched"
DISPOSITION_FAILED_AFTER_QUARANTINE = "failed-after-quarantine"


_TRUE_VALUES = frozenset({"true", "1", "yes"})
_FALSE_VALUES = frozenset({"false", "0", "no"})


def parse_bool(value: object) -> bool:
    """Interpret an option value that arrived as a string.

    ``bashio::config`` hands booleans over as ``"true"``/``"false"`` text, and an
    operator editing a script may well write ``1`` or ``yes``.  Anything else is
    an error: guessing would either wire an MCP server the user disabled or drop
    the one they enabled, and both failures are invisible until the agent
    misbehaves.
    """
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise ValueError(f"expected true or false, got {value!r}")


def render_config(
    existing: dict[str, Any] | None,
    *,
    permission_mode: str = "ask",
    enable_ha_mcp: bool = True,
) -> dict[str, Any]:
    """Return ``existing`` merged with the add-on's settings, as a new mapping.

    Keys this module owns (``$schema``, ``permission``, the ``homeassistant`` MCP
    server) are overwritten; ``model`` is only filled in when the user has not
    chosen one; everything else is carried over untouched.
    """
    if permission_mode not in _PERMISSIONS:
        # Not a silent fallback: an unknown mode is a configuration error, and
        # treating it as "allow" would drop the prompt the user asked for.
        raise ValueError(
            f"permission_mode must be one of {', '.join(PERMISSION_MODES)}, got {permission_mode!r}"
        )
    if not isinstance(enable_ha_mcp, bool):
        raise ValueError(f"enable_ha_mcp must be a bool, got {type(enable_ha_mcp).__name__}")

    if isinstance(existing, dict):
        # Deep copy: `mcp.servers` is nested two levels down and both levels are
        # mutated below, so a shallow copy would still edit the caller's mapping.
        config: dict[str, Any] = copy.deepcopy(existing)
    else:
        if existing is not None:
            logger.warning("ignoring existing configuration of type %s", type(existing).__name__)
        config = {}

    config["$schema"] = SCHEMA_URL

    model = config.get("model")
    if not isinstance(model, str) or not model.strip():
        # A hand-edited `"model": null` must not reach the CLI as a null model.
        config["model"] = DEFAULT_MODEL

    config["permission"] = dict(_PERMISSIONS[permission_mode])

    # `mcp.servers` is the shape OpenCode reads.  A section of the wrong type is
    # replaced rather than merged into: a string cannot hold server objects.
    mcp = config.get("mcp")
    if not isinstance(mcp, dict):
        mcp = {}
    config["mcp"] = mcp
    servers = mcp.get("servers")
    if not isinstance(servers, dict):
        servers = {}
    mcp["servers"] = servers

    if enable_ha_mcp:
        servers[HA_SERVER_NAME] = {
            "type": "remote",
            "url": MCP_URL,
            # The Supervisor already authenticates the add-on; an OAuth flow
            # against its internal endpoint would only fail.
            "oauth": False,
            "headers": {"Authorization": SUPERVISOR_TOKEN_REF},
        }
    else:
        # Only our own server goes: a user-registered server is theirs to keep,
        # and an emptied `servers` stays an empty object (deleting `mcp` would
        # also drop keys a future version may store there).
        servers.pop(HA_SERVER_NAME, None)

    return config


def load_json(path: Path) -> dict[str, Any]:
    """Read an existing configuration, quarantining a file that cannot be used.

    Thin wrapper over :func:`_read_config` for callers that only need the mapping;
    the renderer itself keeps the backup path so it can report where the previous
    file went.

    A missing file is not an error (first boot): ``{}`` is returned and nothing is
    created.  A file whose *contents* are unusable — not UTF-8, not JSON, or JSON
    that is not an object — is moved to an exclusively reserved backup name (see
    :func:`_reserve_backup`), never deleted and never over an older backup, and
    ``{}`` is returned so rendering can continue.

    A file that exists but cannot be read — permissions, an I/O error, a directory
    in its place — raises :class:`ConfigError`.  The renderer must not continue:
    it has no copy of that file, and the atomic replace would silently destroy it.
    The same applies when an unusable file cannot be moved to a backup.
    """
    return _read_config(path)[0]


def _read_config(path: Path) -> tuple[dict[str, Any], Path | None]:
    """Return ``(configuration, quarantine_path)``.

    ``quarantine_path`` is the backup the previous file was moved to, or ``None``
    when no move happened.  The caller needs it: if the subsequent write fails, the
    operator has to be told where their file is.
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except UnicodeDecodeError:
        return {}, _quarantine(path, "not UTF-8")
    except OSError as exc:
        # "Unable to read" is not "empty": abort rather than overwrite a file the
        # renderer cannot see.  `strerror` is the reason without the errno noise.
        raise ConfigError(
            f"{path} exists but cannot be read: {exc.strerror or exc}"
        ) from exc

    try:
        document = json.loads(raw)
    except ValueError:
        return {}, _quarantine(path, "not valid JSON")
    if not isinstance(document, dict):
        # A list or a scalar parses fine but is not a configuration; keeping it
        # would make the CLI reject the file the add-on just wrote.
        return {}, _quarantine(path, f"a JSON {type(document).__name__}, not an object")
    return document, None


def _reserve_backup(path: Path) -> Path:
    """Reserve a backup name for ``path`` exclusively and return it.

    The name is *created* with ``O_CREAT|O_EXCL`` before anything is moved onto it,
    so no second renderer can choose the same name in the window between the choice
    and the rename: a name that exists is already owned (by us or by an earlier
    backup), and the loop simply tries the next one.  An ``os.path.exists`` check
    followed by a rename would leave exactly that window, and the loser would move
    a freshly rendered configuration over the winner's backup.

    The search is bounded at both steps: ``.bak``, ``.bak.1`` …
    ``.bak.BACKUP_NAME_ATTEMPTS-1``, then a UTC timestamp with microseconds and at
    most ``BACKUP_COLLISION_ATTEMPTS`` suffixed variants of it.  Exhausting either
    sequence is reported as :class:`ConfigError` naming the directory, never looped
    on: a clock that does not advance (or something racing us inside one
    microsecond) is a situation to explain, not to spin on.  Every attempt is an
    exclusive create, so nothing is ever clobbered.
    """
    for index in range(BACKUP_NAME_ATTEMPTS):
        name = f"{path.name}.bak" if index == 0 else f"{path.name}.bak.{index}"
        candidate = path.with_name(name)
        if _reserve_file(candidate):
            return candidate

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S.%f")
    base = f"{path.name}.bak.{stamp}"
    for suffix in range(BACKUP_COLLISION_ATTEMPTS):
        candidate = path.with_name(base if suffix == 0 else f"{base}.{suffix}")
        if _reserve_file(candidate):
            return candidate
    raise ConfigError(
        f"{path.parent} has no free backup name for {path.name}: "
        f"{BACKUP_NAME_ATTEMPTS} sequential names and {BACKUP_COLLISION_ATTEMPTS} "
        f"variants of {base} are all taken; move some backups out of that directory"
    )


def _reserve_file(candidate: Path) -> bool:
    """Create ``candidate`` exclusively; ``False`` when the name is already taken."""
    try:
        fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _discard_reservation(backup: Path) -> None:
    """Remove a reservation that never received the file.

    Only an empty file is removed: if the move somehow delivered content, that is
    user data and this function leaves it alone.  Best-effort — a failure here
    must not mask the error the caller is about to raise.
    """
    with contextlib.suppress(OSError):
        if backup.stat().st_size == 0:
            os.unlink(backup)


def _quarantine(path: Path, reason: str) -> Path:
    """Move an unusable file to a reserved backup name and return that path."""
    try:
        backup = _reserve_backup(path)
    except OSError as exc:
        raise ConfigError(
            f"{path} is unusable ({reason}) but no backup name could be reserved: {exc.strerror or exc}"
        ) from exc
    try:
        # The destination is our own empty reservation, so this rename cannot
        # overwrite anybody else's backup.
        os.replace(path, backup)
    except OSError as exc:
        # A crash here must not litter zero-byte `.bak` files that look like
        # backups of nothing.
        _discard_reservation(backup)
        raise ConfigError(
            f"{path} is unusable ({reason}) but could not be backed up: {exc.strerror or exc}"
        ) from exc
    logger.warning("%s is unusable (%s); moved it to %s", path, reason, backup.name)
    return backup


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` as JSON to ``path`` atomically and privately.

    The temporary file is created in the *same directory* — ``os.replace`` is only
    atomic within one filesystem — with mode ``0600`` passed to ``os.open``, so the
    file is never world-readable, not even between creation and a chmod.  A
    failure at any point removes the temporary file and leaves the target as it
    was.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    fd, tmp_path = _create_private_temp(path.parent, path.name)
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            # `fdopen` did not take ownership of the descriptor.
            os.close(fd)
            raise
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        # Covers a failed write, a failed fsync and a failed rename alike; the
        # caller sees the original exception.
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _create_private_temp(directory: Path, name: str) -> tuple[int, Path]:
    """Create an exclusive ``0600`` file next to ``name`` and return its descriptor."""
    for _ in range(10):
        candidate = directory / f".{name}.{uuid.uuid4().hex}.tmp"
        try:
            return os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), candidate
        except FileExistsError:
            # A UUID collision is far-fetched, but trying again is free.
            continue
    raise OSError(f"could not create a temporary file in {directory}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="render-opencode-config",
        description="Render the global OpenCode configuration from the add-on options.",
    )
    parser.add_argument("--path", required=True, help="opencode.json to write")
    parser.add_argument(
        "--permission-mode",
        default="ask",
        choices=list(PERMISSION_MODES),
        help="tool permission policy (default: ask)",
    )
    parser.add_argument(
        "--ha-mcp",
        default=True,
        type=_ha_mcp_arg,
        dest="ha_mcp",
        metavar="true|false",
        help="expose the Home Assistant MCP server (default: true)",
    )
    return parser


def _ha_mcp_arg(value: str) -> bool:
    """argparse adapter: a bad value becomes a usage error, not a traceback."""
    try:
        return parse_bool(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _print_disposition(code: str, backup: Path | None) -> None:
    """Report what happened on stdout as one line of JSON, and nothing else.

    Shape: ``{"disposition": "<code>", "backup": "<path>" | null}``.  JSON because
    the wrapper must not split a path on whitespace: a path can legally contain
    spaces, and the previous ``key=value`` line truncated it.  stdout carries only
    this line (logs and error text go to stderr), so a log line can never corrupt
    the contract.  ``cont-init`` cannot know whether the previous file was left in
    place or moved to a backup, so it must not guess; it reads this instead.
    """
    print(json.dumps({"disposition": code, "backup": str(backup) if backup is not None else None}))


def main(argv: Sequence[str] | None = None) -> int:
    """Render the configuration and return the process status.

    Kept free of ``sys.exit`` so the entry point is testable as a function; the
    script wrapper relies on the exit status.  Every terminating path except
    ``--help`` also prints one JSON disposition line (see
    :func:`_print_disposition`) naming the backup when one was involved.
    """
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        # argparse reports usage errors (and `--help`) by exiting; returning the
        # status keeps this callable from inside a process that must not die.
        if exc.code is None or exc.code == 0:
            return EXIT_OK
        _print_disposition(DISPOSITION_FAILED_UNTOUCHED, None)
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE

    path = Path(args.path)
    backup: Path | None = None
    try:
        # `_read_config` returns `{}` for a missing file, quarantines one whose
        # contents are unusable (reporting where it went), and raises ConfigError
        # for one it cannot read or move aside — in that last case nothing below
        # runs and nothing is written.
        existing, backup = _read_config(path)
        config = render_config(
            existing,
            permission_mode=args.permission_mode,
            enable_ha_mcp=args.ha_mcp,
        )
    except ConfigError as exc:
        # Fixed, traceback-free message: the path and the reason, then what the
        # operator's file looks like now.  Exit status 3 is "left untouched": the
        # quarantine itself removes its reservation when the move fails.
        print(f"render-opencode-config: {exc}; nothing was written", file=sys.stderr)
        _print_disposition(DISPOSITION_FAILED_UNTOUCHED, None)
        return EXIT_UNUSABLE_CONFIG
    except ValueError as exc:
        print(f"render-opencode-config: {exc}", file=sys.stderr)
        _print_disposition(DISPOSITION_FAILED_UNTOUCHED, None)
        return EXIT_USAGE

    try:
        write_json_atomic(path, config)
    except OSError as exc:
        logger.error("could not write %s: %s", path, exc)
        # If the old file was already quarantined, "left unchanged" would be a
        # lie: the operator has to be pointed at the backup that holds it.
        _print_disposition(
            DISPOSITION_FAILED_AFTER_QUARANTINE if backup else DISPOSITION_FAILED_UNTOUCHED,
            backup,
        )
        return EXIT_WRITE_FAILED

    _print_disposition(
        DISPOSITION_RENDERED_AFTER_QUARANTINE if backup else DISPOSITION_RENDERED,
        backup,
    )
    logger.info(
        "rendered %s (model %s, permission %s, Home Assistant MCP %s)",
        path,
        config.get("model"),
        args.permission_mode,
        "enabled" if args.ha_mcp else "disabled",
    )
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - exercised through the script
    sys.exit(main())
