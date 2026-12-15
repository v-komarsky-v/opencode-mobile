"""Reusable fake ACP agent for the test suite.

The agent is a real program, not a mock: ``make_fake_acp`` writes it next to the
test's temporary directory and returns the command + env needed to spawn it, so
tests exercise the actual JSON-RPC 2.0 over stdio transport (framing, ids,
notifications, error replies) of :class:`acp_client.ACPClient`.

Every request the agent receives is recorded as
``$FAKE_ACP_RECORD/<method>.json`` with ``/`` replaced by ``_`` (for example
``session/new`` becomes ``session_new.json``).  The recorded file holds the
request ``params`` verbatim, which lets a test assert what the client actually
put on the wire instead of what it *intended* to send.

Usage::

    cmd, env = make_fake_acp(tmp_path)
    client = ACPClient(cwd=tmp_path, command=cmd, env=env)
    await client.start()
    record = json.loads((tmp_path / "initialize.json").read_text())

Modes
-----
``mode`` selects a "profile" of the fake agent:

``ok``
    Every method succeeds (default).  ``session/new`` and ``session/load``
    return OpenCode's real ``configOptions``: ``model``, ``effort`` and
    ``mode``.
``no_effort``
    The same session, minus the ``effort`` option - a model with no variants,
    as OpenCode reports it.
``no_delete``
    ``session/delete`` answers ``-32601 Method not found`` (agent without
    session-delete support); ``session/close`` still works, so a client can
    fall back to it.
``no_delete_no_close``
    Both ``session/delete`` and ``session/close`` answer ``-32601``: the
    worst case for a client that still has to drop the session locally.
``auth_error``
    ``session/prompt`` answers ``-32000 auth_required``.
``model_limit``
    ``session/prompt`` answers ``-32603 model rate limit exceeded`` - an error
    that must *not* be mistaken for a missing credential.
``auth_then_ok``
    The first ``session/prompt`` answers ``auth_required``, every later one
    succeeds: a repaired provider, without a reconnect.
``hang_prompt``
    ``session/prompt`` streams one chunk and never answers, so the turn stays in
    flight for as long as the client keeps waiting.  The main loop keeps reading,
    so ``session/cancel`` is still received and recorded.
``load_error``
    ``session/load`` answers ``-32603``: a session that cannot be loaded, for
    clients that must not leave it active.

``session/delete`` is stateful: after it succeeds, ``session/list`` no longer
returns that session, exactly as the real agent behaves.  In ``no_delete`` /
``no_delete_no_close`` the session stays listed, which is what a client has to
reconcile with a local tombstone.

**Where a later task adds a mode.**  Inside :data:`FAKE_ACP_SERVER` there are
two orthogonal extension points:

* ``OVERRIDES`` changes what a *method* answers.  A new mode is one entry
  mapping a mode name to ``{method: handler}``, and the handler itself is one
  small function next to the default handlers (``respond`` / ``session/new`` /
  ``error_auth_required`` and friends).  Anything not overridden falls through
  to the ``HANDLERS`` table, so a mode cannot accidentally break unrelated
  methods.
* ``OMIT_OPTIONS`` changes the shape of the ``configOptions`` array that every
  config-related reply carries.  A mode that hides one option is one entry
  mapping a mode name to a set of option ids, for example ``"no_effort":
  {"effort"}``.  It applies to ``session/new``, ``session/load`` and
  ``session/set_config_option`` at once, so a mode behaves consistently on
  every path a task can take.

``session/prompt`` emitting ``usage_update`` needs no mode at all - the default
``ok`` profile already streams it, including the ``cost`` field.
"""

from __future__ import annotations

import sys
from pathlib import Path

# The agent program.  It deliberately has no dependencies beyond the standard
# library so it can be spawned with the same interpreter as the test run.
FAKE_ACP_SERVER = r'''
"""Fake ACP agent: newline-delimited JSON-RPC 2.0 on stdin/stdout."""

import json
import os
import sys
from pathlib import Path

RECORD_DIR = Path(os.environ["FAKE_ACP_RECORD"])
MODE = os.environ.get("FAKE_ACP_MODE", "ok")

MODEL_CURRENT = "opencode/deepseek-v4.1-flash-free"
EFFORT_CURRENT = "default"
MODE_CURRENT = "build"
SESSION_ID = "sess-1"

# The shape OpenCode reports for `session/new` / `session/load`: a list of
# selectors, each with its own id, display name, current value and choices.
CONFIG_OPTIONS = [
    {
        "id": "model",
        "name": "Model",
        "currentValue": MODEL_CURRENT,
        "options": [
            {"value": MODEL_CURRENT, "name": "DeepSeek V4.1 Flash (free)"},
            {"value": "opencode/grok-code", "name": "Grok Code"},
            {"value": "opencode/other-free", "name": "Other (free)"},
            {"value": "opencode-go/qwen3-coder", "name": "Qwen3 Coder"},
        ],
    },
    {
        "id": "effort",
        "name": "Effort",
        "currentValue": EFFORT_CURRENT,
        "options": [
            {"value": "low", "name": "Low"},
            {"value": "high", "name": "High"},
            {"value": "max", "name": "Max"},
            {"value": "default", "name": "Default"},
        ],
    },
    {
        "id": "mode",
        "name": "Mode",
        "currentValue": MODE_CURRENT,
        "options": [
            {"value": "build", "name": "Build"},
            {"value": "plan", "name": "Plan"},
        ],
    },
]

# Modes that hide config options instead of overriding a method.  This is how a
# model with no variants looks: no `effort` selector at all.
OMIT_OPTIONS = {
    "no_effort": {"effort"},
}

# Mutable current values, as the agent would persist them across requests.
_CURRENT = {opt["id"]: opt["currentValue"] for opt in CONFIG_OPTIONS}

# Sessions deleted through `session/delete`.  The real agent drops them from its
# store, so `session/list` must stop reporting them.
DELETED: set[str] = set()

# Prompts received in this process, for modes that change behaviour between
# turns (`auth_then_ok`).
PROMPT_COUNT = {"n": 0}


def config_options():
    """Return the session's ``configOptions`` for the active mode."""
    omitted = OMIT_OPTIONS.get(MODE, set())
    result = []
    for opt in CONFIG_OPTIONS:
        if opt["id"] in omitted:
            continue
        clone = dict(opt)
        clone["options"] = [dict(choice) for choice in opt["options"]]
        clone["currentValue"] = _CURRENT.get(opt["id"], opt["currentValue"])
        result.append(clone)
    return result


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def respond(mid, result):
    send({"jsonrpc": "2.0", "id": mid, "result": result})


def notify(method, params):
    send({"jsonrpc": "2.0", "method": method, "params": params})


def record(method, params):
    if not method:
        return
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    name = method.replace("/", "_")
    payload = json.dumps(params if params is not None else {}, indent=2) + "\n"
    (RECORD_DIR / (name + ".json")).write_text(payload, encoding="utf-8")


# --- shared error handlers -------------------------------------------------
def error_method_not_found(mid, msg):
    send({"jsonrpc": "2.0", "id": mid,
          "error": {"code": -32601, "message": "Method not found"}})


def error_auth_required(mid, msg):
    send({"jsonrpc": "2.0", "id": mid,
          "error": {"code": -32000, "message": "auth_required"}})


def error_model_limit(mid, msg):
    send({"jsonrpc": "2.0", "id": mid,
          "error": {"code": -32603, "message": "model rate limit exceeded"}})


def error_load_failed(mid, msg):
    send({"jsonrpc": "2.0", "id": mid,
          "error": {"code": -32603, "message": "session load failed"}})


# --- default handlers ------------------------------------------------------
def initialize(mid, msg):
    respond(mid, {
        "protocolVersion": 1,
        "agentInfo": {"name": "Fake OpenCode ACP", "version": "0.1.0"},
        "agentCapabilities": {
            "loadSession": True,
            "sessionCapabilities": {"close": {}, "delete": {}, "list": {}},
        },
    })


def session_new(mid, msg):
    # A brand-new session with this id exists again, so it is no longer deleted.
    DELETED.discard(SESSION_ID)
    respond(mid, {"sessionId": SESSION_ID, "configOptions": config_options()})
    notify("session/update", {
        "sessionId": SESSION_ID,
        "update": {
            "sessionUpdate": "available_commands_update",
            "availableCommands": [
                {"name": "compact", "description": "Compact context"},
            ],
        },
    })


def session_load(mid, msg):
    sid = (msg.get("params") or {}).get("sessionId") or SESSION_ID
    respond(mid, {"sessionId": sid, "configOptions": config_options()})
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Welcome back."},
        },
    })


def session_list(mid, msg):
    respond(mid, {"sessions": [{
        "sessionId": SESSION_ID,
        "title": "Kitchen Lights",
        "updatedAt": "2026-12-14T06:00:00Z",
    }] if SESSION_ID not in DELETED else []})


def session_delete(mid, msg):
    DELETED.add((msg.get("params") or {}).get("sessionId") or SESSION_ID)
    respond(mid, {})


def session_close(mid, msg):
    respond(mid, {})


def session_set_config_option(mid, msg):
    """Apply one option change and answer with the full updated array.

    The real agent has no ``session/set_mode``: the mode is just the ``mode``
    config option, so this method is the only mutator.  Unknown option ids are
    rejected the way the real agent rejects them.
    """
    params = msg.get("params") or {}
    config_id = params.get("configId") or params.get("configOptionId")
    if config_id not in _CURRENT or config_id in OMIT_OPTIONS.get(MODE, set()):
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32602, "message": "Invalid params: unknown config id"}})
        return
    _CURRENT[config_id] = params.get("value")
    respond(mid, {"configOptions": config_options()})


def session_prompt(mid, msg):
    sid = (msg.get("params") or {}).get("sessionId") or SESSION_ID
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Kitchen light is on."},
        },
    })
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "usage_update",
            "used": 1200,
            "size": 200000,
            "cost": 0.0012,
        },
    })
    respond(mid, {
        "stopReason": "end_turn",
        "usage": {
            "inputTokens": 321,
            "outputTokens": 54,
            "thoughtTokens": 12,
            "cachedReadTokens": 900,
            "cachedWriteTokens": 7,
        },
    })


def session_prompt_hang(mid, msg):
    """Stream one chunk and never answer: the turn stays in flight.

    Leaving the request pending on purpose is what lets a test delete the
    session underneath a running turn; the main loop keeps reading, so the
    client's `session/cancel` notification still arrives and is recorded.
    """
    sid = (msg.get("params") or {}).get("sessionId") or SESSION_ID
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Working…"},
        },
    })


def session_prompt_auth_then_ok(mid, msg):
    """Fail the first prompt for missing credentials, then behave normally."""
    PROMPT_COUNT["n"] += 1
    if PROMPT_COUNT["n"] == 1:
        error_auth_required(mid, msg)
        return
    session_prompt(mid, msg)


HANDLERS = {
    "initialize": initialize,
    "session/new": session_new,
    "session/load": session_load,
    "session/list": session_list,
    "session/delete": session_delete,
    "session/close": session_close,
    "session/set_config_option": session_set_config_option,
    "session/prompt": session_prompt,
}

# --- mode dispatch ---------------------------------------------------------
# One entry per non-default mode: mode name -> {method: handler}.  Methods that
# are not listed here use HANDLERS, so modes stay small and orthogonal.
OVERRIDES = {
    "no_delete": {"session/delete": error_method_not_found},
    "no_delete_no_close": {
        "session/delete": error_method_not_found,
        "session/close": error_method_not_found,
    },
    "auth_error": {"session/prompt": error_auth_required},
    "model_limit": {"session/prompt": error_model_limit},
    "auth_then_ok": {"session/prompt": session_prompt_auth_then_ok},
    "hang_prompt": {"session/prompt": session_prompt_hang},
    "load_error": {"session/load": error_load_failed},
}


def main():
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        mid = msg.get("id")
        method = msg.get("method") or ""
        record(method, msg.get("params"))

        handler = OVERRIDES.get(MODE, {}).get(method) or HANDLERS.get(method)
        if handler is None:
            if mid is not None:
                error_method_not_found(mid, msg)
            continue
        handler(mid, msg)


if __name__ == "__main__":
    main()
'''


def make_fake_acp(tmp_path: Path, mode: str = "ok") -> tuple[list[str], dict[str, str]]:
    """Write the fake ACP server to ``tmp_path`` and return ``(command, env)``.

    The returned env carries ``FAKE_ACP_RECORD`` (the recording directory, which
    is ``tmp_path`` itself) and ``FAKE_ACP_MODE``.  An unknown ``mode`` behaves
    like ``"ok"`` because the agent ignores override tables it has no key for.
    """
    tmp_path = Path(tmp_path)
    script = tmp_path / "fake_acp_server.py"
    script.write_text(FAKE_ACP_SERVER, encoding="utf-8")
    env = {
        "FAKE_ACP_RECORD": str(tmp_path),
        "FAKE_ACP_MODE": mode,
    }
    return [sys.executable, "-u", str(script)], env
