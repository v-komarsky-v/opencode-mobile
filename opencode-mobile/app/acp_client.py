"""Async JSON-RPC 2.0 client for the OpenCode ACP agent (`opencode acp`)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, NoReturn

logger = logging.getLogger("opencode.acp")

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
_BEARER_TOKEN_RE = re.compile(r"(?i)(Bearer\s+)[^\s\"']+")

# Shown verbatim when the agent rejects a prompt because no provider is
# connected.  The user has to act on it, so it says where to act.
AUTH_REQUIRED_MESSAGE = "Authentication required: connect a provider in the app settings."

# The only CLI queries the app may run.  A data structure on purpose: the name
# arrives from the UI, and the arguments are the client's decision, not the
# caller's, so an unknown name cannot turn into an arbitrary command.
CLI_INFO_COMMANDS: dict[str, list[str]] = {
    "usage": [],  # answered from the ACP usage snapshot, never from the CLI
    "models": ["models"],
    "version": ["--version"],
}

CLI_INFO_TIMEOUT = 20.0

# Safety net for tombstones whose deletion was itself interrupted.  In the normal
# life cycle a tombstone is dropped as soon as nothing can act on the id
# (`_drop_settled_tombstones`), so this bound is only reached by leaked entries -
# which is why it can be small.  Eviction never takes an id that still has a live
# turn or an in-progress deletion, so the bound itself can never expose one.
DELETED_SESSIONS_LIMIT = 32

# Updates for a session id the client does not know yet are held while that id's
# `session/new` registration is in flight.  The bound keeps a registration that
# never answers from growing the buffer without limit.
HELD_SESSION_UPDATES_LIMIT = 256


class ACPError(RuntimeError):
    """A JSON-RPC error reply from the agent.

    The message is the agent's own text (the UI shows it), while ``code`` and
    ``method`` are what callers branch on: ``-32601`` selects the
    ``session/close`` fallback for deletion, and prose must not be parsed when
    the protocol already says "method not found".
    """

    def __init__(
        self,
        message: str,
        code: Any = None,
        method: str | None = None,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.method = method
        self.data = data


def _redact_secrets(text: str) -> str:
    """Mask bearer tokens and the Supervisor token in text about to be logged
    or sent to a client.  Agent output is untrusted input: a stderr/stdout
    line can echo either secret verbatim, and the log is shipped off-box."""
    redacted = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", text)
    supervisor_token = os.environ.get("SUPERVISOR_TOKEN", "")
    if supervisor_token:
        redacted = redacted.replace(supervisor_token, "[REDACTED]")
    return redacted


def _is_auth_required(exc: BaseException) -> bool:
    """True when the agent refused a request because no provider is connected.

    OpenCode reports it as a JSON-RPC error whose message contains
    ``auth_required``; that marker is the stable part, so it is what is matched.
    """
    return "auth_required" in str(exc).lower()


def _is_method_not_found(exc: BaseException) -> bool:
    """True when the agent does not implement the method that was called."""
    return isinstance(exc, ACPError) and (
        exc.code == -32601 or "method not found" in str(exc).lower()
    )


# Bounds to prevent oversized WebSocket frames (HA Ingress ~4 MiB proxy limit)
# and mobile WebView freezes when resuming a large CLI transcript.
MAX_FIELD_CHARS = 8_000
MAX_TEXT_ITEM_CHARS = 64_000
MAX_TIMELINE_ITEMS = 600
INITIAL_SYNC_MAX_ITEMS = 80
INITIAL_SYNC_MAX_BYTES = 900_000
HISTORY_PAGE_MAX_ITEMS = 60
HISTORY_PAGE_MAX_BYTES = 500_000


def _resolve_working_dir(cwd: str | None, fallback: str = "/homeassistant") -> str:
    """Return an absolute, existing directory to hand to the ACP agent as its cwd.

    The ACP handshake fails outright when the agent cannot start in the requested
    directory, so a stale app option must never reach the subprocess: an empty,
    relative or missing ``cwd`` falls back to ``fallback``, and to ``/`` when the
    fallback is unusable too.
    """
    candidate = str(cwd or "").strip()
    if candidate and os.path.isabs(candidate) and os.path.isdir(candidate):
        return candidate
    alternative = str(fallback or "").strip()
    if alternative and os.path.isabs(alternative) and os.path.isdir(alternative):
        return alternative
    return "/"


# The donor CLI's permission-skipping flag. OpenCode has no equivalent switch and the
# add-on must never run unattended without approvals, so it is stripped from any
# configured command instead of being honoured.
_LEGACY_DANGEROUS_FLAG = "--dangerously-skip-permissions"


def _strip_legacy_flags(args: list[str]) -> list[str]:
    """Drop the donor CLI's permission-skipping flag from a configured command.

    Only that exact flag is removed: any other ``--dangerously...`` argument is
    left untouched, so an unrelated configured command is never silently altered.
    """
    return [arg for arg in args if arg != _LEGACY_DANGEROUS_FLAG]


def _truncate_str(text: str, limit: int = MAX_FIELD_CHARS) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n… (truncated {omitted:,} chars)"


def _derive_config_selector(
    config_options: Any,
    option_id: str,
    current_key: str,
    available_key: str,
) -> dict[str, Any]:
    """Flatten one ACP ``configOptions`` entry into the UI's selector shape.

    OpenCode reports ``{"id", "name", "currentValue", "options": [{"value",
    "name"}]}``; the mobile UI wants ``{currentKey: str, availableKey: [{id,
    name}]}``.  The helper is total on purpose: a missing option, an omitted
    ``options`` key or a malformed entry yields the empty selector instead of
    raising, because the agent decides per model which selectors exist (a model
    with no variants has no ``effort`` at all).  An option with choices but no
    ``currentValue`` also yields the empty selector: rendering its first choice
    as selected would be a lie and a later change would write a value the user
    never picked.
    """
    empty: dict[str, Any] = {current_key: "", available_key: []}
    if not isinstance(config_options, list):
        return empty
    for opt in config_options:
        if not isinstance(opt, dict) or opt.get("id") != option_id:
            continue
        current = opt.get("currentValue")
        if current is None or not str(current).strip():
            return empty
        choices: list[dict[str, str]] = []
        raw_options = opt.get("options")
        if isinstance(raw_options, list):
            for choice in raw_options:
                if not isinstance(choice, dict):
                    continue
                value = choice.get("value")
                if value is None:
                    continue
                choices.append({"id": str(value), "name": str(choice.get("name") or value)})
        return {
            current_key: str(current),
            available_key: choices,
        }
    return empty


def _compact_value(val: Any, limit: int = MAX_FIELD_CHARS, depth: int = 0) -> Any:
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return _truncate_str(val, limit)
    if depth >= 4:
        return _truncate_str(str(val), limit)
    if isinstance(val, list):
        max_len = 50
        items = [_compact_value(v, limit, depth + 1) for v in val[:max_len]]
        if len(val) > max_len:
            items.append(f"… ({len(val) - max_len} more items omitted)")
        return items
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= 40:
                out["_truncated"] = f"{len(val) - 40} more keys omitted"
                break
            out[str(k)] = _compact_value(v, limit, depth + 1)
        return out
    return _truncate_str(str(val), limit)


@dataclass
class PendingPermission:
    request_id: str
    rpc_id: Any
    session_id: str
    params: dict[str, Any]
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "requestId": self.request_id,
            "sessionId": self.session_id,
            "toolCall": self.params.get("toolCall") or {},
            "options": self.params.get("options") or [],
            "createdAt": self.created_at,
        }


@dataclass
class SessionState:
    session_id: str
    title: str = "New Chat"
    timeline: list[dict[str, Any]] = field(default_factory=list)
    tool_call_index: dict[str, dict[str, Any]] = field(default_factory=dict)
    steps_tool_call_ids: set[str] = field(default_factory=set)
    answered_ask_ids: set[str] = field(default_factory=set)
    queued_prompts: list[dict[str, Any]] = field(default_factory=list)
    background_activities: dict[str, dict[str, Any]] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    modes: dict[str, Any] = field(default_factory=dict)
    models: dict[str, Any] = field(default_factory=dict)
    config_options: list[dict[str, Any]] = field(default_factory=list)
    last_accessed: float = field(default_factory=time.time)


MAX_CACHED_IDLE_SESSIONS = 5


class ACPClient:
    """Manages a persistent `opencode acp` subprocess and bridges ACP events."""

    def __init__(
        self,
        cwd: str = "/homeassistant",
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
        meta_path: str | Path | None = None,
    ) -> None:
        self.cwd = _resolve_working_dir(cwd)
        self.command = (
            _strip_legacy_flags(command) if command is not None else self._default_base_command()
        )
        self.env = env
        self.meta_path: Path = self._resolve_meta_path(meta_path)
        self._session_meta: dict[str, dict[str, Any]] = self._load_session_meta()

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()

        self._next_id = 1
        self._pending_requests: dict[Any, asyncio.Future[dict[str, Any]]] = {}
        self._pending_permissions: dict[str, PendingPermission] = {}
        self._subscribers: set[EventCallback] = set()

        # Runtime state synced to reconnecting mobile clients
        self.connected = False
        self.agent_info: dict[str, Any] = {}
        self.agent_capabilities: dict[str, Any] = {}
        self.auth_methods: list[dict[str, Any]] = []
        self.active_session_id: str | None = None
        self.session_title: str = ""
        self.modes: dict[str, Any] = {}
        self.models: dict[str, Any] = {}
        self.config_options: list[dict[str, Any]] = []
        self.available_commands: list[dict[str, Any]] = []
        self.usage: dict[str, Any] = {}
        self.auth_required: bool = False
        # Set when the credential store changed under this process.  This is the
        # mechanism, not insurance: `opencode auth ...` runs as a separate process,
        # its in-process "credential updated" event cannot reach this one, so a
        # running agent really can keep rejecting prompts after the user connected
        # a provider - only a new process is guaranteed to read the store.
        # Ownership: `restart_if_credentials_changed` is the only code that clears
        # it, and only for the change it is about to apply.  `start()` deliberately
        # leaves it alone - a write can land while a restart is starting, and a
        # handshake that cleared the flag would swallow that write.
        self.credentials_changed: bool = False
        # Builder for every `state_sync` this client emits; the add-on installs
        # `server._state_payload` so all syncs share one shape (see
        # `set_state_provider`).
        self._state_provider: Callable[[], Awaitable[dict[str, Any]]] | None = None
        self.last_error: str | None = None

        # Per-session live state cache so background sessions keep updating without
        # triggering `session/load` (which restarts the agent's active run).
        self._default_state = SessionState(session_id="")
        self._session_states: dict[str, SessionState] = {}
        self._loading_session_id: str | None = None
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        self._unread_sessions: set[str] = set()
        self._awaiting_input_sessions: set[str] = set()
        # Sessions being deleted.  An in-flight turn keeps running after its
        # session is gone, so every completion path consults this set before it
        # touches session state or broadcasts: what is deleted stays deleted.
        # A tombstone is dropped as soon as nothing can act on the id any more
        # (`_drop_settled_tombstones`); `_deleted_order`/`DELETED_SESSIONS_LIMIT`
        # are only a safety net for ids whose delete itself was interrupted.
        self._deleted_sessions: set[str] = set()
        self._deleted_order: deque[str] = deque()
        # Ids whose `delete_session` is inside its critical section.  This is an
        # explicit marker, not something inferred from the tombstone: it is what
        # stops `load_session` from forgetting a deletion that is waiting for the
        # session lock, and what keeps the pruner away from the id.
        self._deleting_sessions: set[str] = set()
        # Registration barrier for `session/new` (see `_new_session_locked`): the
        # number of registrations in flight, and the updates held back for ids
        # that are not registered yet.  Held updates are flushed, in order, by the
        # registering caller once its state exists.
        self._registrations_in_flight = 0
        self._held_session_updates: deque[dict[str, Any]] = deque()
        self._flushing_held_updates = False
        # Sessions whose prompt was rejected for missing credentials.  The
        # public flag below is client-wide (credentials belong to the provider),
        # and this set is what decides when that flag may be cleared again.
        self._auth_failed_sessions: set[str] = set()

    def _waiting_session_ids(self) -> list[str]:
        ids: list[str] = []
        for p in self._pending_permissions.values():
            sid = p.session_id
            if sid and sid not in ids:
                ids.append(sid)
        for sid in self._awaiting_input_sessions:
            if sid and sid not in ids:
                ids.append(sid)
        return ids

    def _session_status_payload(self) -> dict[str, Any]:
        # Deleted ids are filtered out even while their turn is still unwinding: a
        # status event must never name a session the user just deleted.
        def visible(ids: list[str]) -> list[str]:
            return [sid for sid in ids if sid not in self._deleted_sessions]

        return {
            "runningSessionIds": visible(list(self._running_tasks.keys())),
            "waitingSessionIds": visible(self._waiting_session_ids()),
            "unreadSessionIds": visible(list(self._unread_sessions)),
        }

    def _mark_asks_answered(self, st: SessionState) -> None:
        for item in st.timeline:
            if (
                item.get("type") == "tool_call"
                and "ask_question" in str(item.get("name") or "").lower()
                and item.get("toolCallId")
            ):
                st.answered_ask_ids.add(str(item["toolCallId"]))

    @staticmethod
    def _serialize_queue(st: SessionState) -> list[dict[str, Any]]:
        return [
            {
                "id": q["id"],
                "text": q.get("text") or "",
                "imageCount": len(q.get("images") or []),
            }
            for q in st.queued_prompts
        ]

    @staticmethod
    def _extract_tool_output_text(item: dict[str, Any]) -> str:
        parts: list[str] = []
        raw_out = item.get("rawOutput")
        if isinstance(raw_out, str):
            parts.append(raw_out)
        elif raw_out is not None:
            parts.append(str(raw_out))
        for blk in item.get("content") or []:
            if isinstance(blk, dict):
                if isinstance(blk.get("text"), str):
                    parts.append(blk["text"])
                inner = blk.get("content")
                if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                    parts.append(inner["text"])
        return "\n".join(parts)

    def _track_background_activity(self, st: SessionState, item: dict[str, Any]) -> bool:
        """Detect background tasks, timers, and subagents from tool calls. Returns True if changed."""
        tc_name = str(item.get("name") or "").lower()
        tc_id = str(item.get("toolCallId") or "")
        args = item.get("args") if isinstance(item.get("args"), dict) else {}
        out_text = self._extract_tool_output_text(item)
        changed = False

        if "schedule" in tc_name and not args.get("IsDaemon"):
            dur = args.get("DurationSeconds")
            cron = args.get("CronExpression")
            prompt_hint = str(args.get("Prompt") or "").strip().splitlines()[0][:60] if args.get("Prompt") else ""
            if dur:
                try:
                    secs = int(dur)
                except (TypeError, ValueError):
                    secs = 0
                label = f"Timer ({secs}s)" + (f": {prompt_hint}" if prompt_hint else "")
                entry: dict[str, Any] = {
                    "id": tc_id or f"timer-{int(time.time())}",
                    "kind": "timer",
                    "label": label,
                    "startedAt": time.time(),
                    "fireAt": time.time() + secs if secs > 0 else None,
                }
            else:
                label = f"Schedule ({cron or 'cron'})" + (f": {prompt_hint}" if prompt_hint else "")
                entry = {
                    "id": tc_id or f"cron-{int(time.time())}",
                    "kind": "timer",
                    "label": label,
                    "startedAt": time.time(),
                    "fireAt": None,
                }
            if st.background_activities.get(entry["id"]) != entry:
                # Preserve original fireAt if already tracked on a tool_call_update
                if entry["id"] in st.background_activities:
                    entry["startedAt"] = st.background_activities[entry["id"]].get("startedAt", entry["startedAt"])
                    entry["fireAt"] = st.background_activities[entry["id"]].get("fireAt", entry["fireAt"])
                st.background_activities[entry["id"]] = entry
                changed = True

        elif "invoke_subagent" in tc_name:
            role = str(args.get("Role") or args.get("TypeName") or "Subagent").strip()
            conv_match = re.search(r'"conversationId"\s*:\s*"([^"]+)"', out_text)
            act_id = conv_match.group(1) if conv_match else (tc_id or f"sub-{role}")
            # Migrate temporary tc_id key once conversationId appears in output
            if conv_match and tc_id and tc_id in st.background_activities and act_id != tc_id:
                st.background_activities.pop(tc_id, None)
            entry = {
                "id": act_id,
                "kind": "subagent",
                "label": f"Subagent: {role}",
                "startedAt": st.background_activities.get(act_id, {}).get("startedAt", time.time()),
                "fireAt": None,
            }
            if st.background_activities.get(act_id) != entry:
                st.background_activities[act_id] = entry
                changed = True

        elif "run_command" in tc_name and "running as a background task" in out_text.lower():
            task_match = re.search(r"task id:\s*([^\s\n]+)", out_text, re.IGNORECASE)
            act_id = task_match.group(1) if task_match else (tc_id or f"task-{int(time.time())}")
            summary = str(args.get("toolSummary") or item.get("title") or "Background command").strip()[:70]
            entry = {
                "id": act_id,
                "kind": "task",
                "label": summary,
                "startedAt": st.background_activities.get(act_id, {}).get("startedAt", time.time()),
                "fireAt": None,
            }
            if st.background_activities.get(act_id) != entry:
                st.background_activities[act_id] = entry
                changed = True

        elif "manage_task" in tc_name and str(args.get("Action") or "").lower() == "kill":
            tid = str(args.get("TaskId") or "")
            if tid and tid in st.background_activities:
                st.background_activities.pop(tid, None)
                changed = True

        elif "manage_subagents" in tc_name:
            action = str(args.get("Action") or "").lower()
            if action == "kill_all":
                before = len(st.background_activities)
                st.background_activities = {
                    k: v for k, v in st.background_activities.items() if v.get("kind") != "subagent"
                }
                changed = len(st.background_activities) != before
            elif action == "kill":
                for cid in args.get("ConversationIds") or []:
                    if str(cid) in st.background_activities:
                        st.background_activities.pop(str(cid), None)
                        changed = True

        return changed

    async def _broadcast_session_statuses(self) -> None:
        await self._broadcast({"type": "running_sessions", **self._session_status_payload()})

    def _active_state(self) -> SessionState:
        if self.active_session_id and self.active_session_id in self._session_states:
            return self._session_states[self.active_session_id]
        return self._default_state

    @property
    def timeline(self) -> list[dict[str, Any]]:
        return self._active_state().timeline

    @property
    def is_running(self) -> bool:
        return bool(self.active_session_id and self.active_session_id in self._running_tasks)

    @property
    def has_any_running(self) -> bool:
        return bool(self._running_tasks)

    def _prune_session_states(self) -> None:
        idle = [
            (st.last_accessed, sid)
            for sid, st in self._session_states.items()
            if sid != self.active_session_id and sid not in self._running_tasks
        ]
        if len(idle) <= MAX_CACHED_IDLE_SESSIONS:
            return
        idle.sort()
        for _, old_sid in idle[: len(idle) - MAX_CACHED_IDLE_SESSIONS]:
            self._session_states.pop(old_sid, None)

    @staticmethod
    def _resolve_meta_path(meta_path: str | Path | None) -> Path:
        if meta_path is not None:
            return Path(meta_path)
        env_path = os.environ.get("OPENCODE_SESSION_META_PATH", "").strip()
        if env_path:
            return Path(env_path)
        data_dir = Path("/data")
        if data_dir.is_dir() and os.access(data_dir, os.W_OK):
            return data_dir / "session_meta.json"
        return Path.home() / ".config" / "opencode-mobile" / "session_meta.json"

    def _load_session_meta(self) -> dict[str, dict[str, Any]]:
        try:
            if self.meta_path.is_file():
                loaded = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return {
                        str(k): dict(v)
                        for k, v in loaded.items()
                        if isinstance(v, dict)
                    }
        except Exception as exc:
            logger.warning("Failed reading session metadata %s: %s", self.meta_path, exc)
        return {}

    def _save_session_meta(self) -> None:
        try:
            self.meta_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.meta_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._session_meta, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.meta_path)
        except Exception as exc:
            logger.warning("Failed saving session metadata %s: %s", self.meta_path, exc)

    def _custom_title(self, session_id: str | None) -> str | None:
        if not session_id:
            return None
        meta = self._session_meta.get(session_id)
        if not meta:
            return None
        title = str(meta.get("title") or "").strip()
        return title or None

    def _enrich_sessions(self, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        for s in sessions:
            item = dict(s)
            sid = str(item.get("sessionId") or "")
            meta = self._session_meta.get(sid) or {}
            if meta.get("deleted") is True and sid != self.active_session_id and sid not in self._running_tasks:
                continue
            custom_title = str(meta.get("title") or "").strip()
            if custom_title:
                item["title"] = custom_title
            item["pinned"] = bool(meta.get("pinned", False))
            enriched.append(item)
        enriched.sort(key=lambda s: 0 if s.get("pinned") else 1)
        return enriched

    @staticmethod
    def _default_base_command() -> list[str]:
        """Command that starts the ACP agent on stdio.

        ``OPENCODE_ACP_CMD`` overrides it (shell-quoted, so an absolute path or
        extra args are allowed); the default matches the CLI the add-on image
        installs.
        """
        raw = os.environ.get("OPENCODE_ACP_CMD", "").strip()
        args = shlex.split(raw) if raw else ["opencode", "acp"]
        return _strip_legacy_flags(args)

    async def run_cli_info(
        self,
        name: str,
        cli_prefix: list[str] | None = None,
    ) -> dict[str, Any]:
        """Answer one of the app's fixed slash commands.

        ``usage`` comes from the ACP ``usage_update`` snapshot and never spawns
        a process; ``models``/``version`` run the CLI with a timeout.  The
        command name is checked against :data:`CLI_INFO_COMMANDS` before
        anything is executed, so an unknown name cannot reach a subprocess.
        ``cli_prefix`` overrides the CLI binary and is a test seam.
        """
        cmd_key = (name or "").strip().lower()
        args = CLI_INFO_COMMANDS.get(cmd_key)
        if args is None:
            raise ValueError(f"Unsupported CLI info command: {name}")

        if cmd_key == "usage":
            return {"command": cmd_key, "data": {"session": dict(self.usage)}, "text": ""}

        prefix = list(cli_prefix) if cli_prefix is not None else list(self.command[:1])
        full_cmd = [*prefix, *args]

        proc_env = os.environ.copy()
        if self.env:
            proc_env.update(self.env)

        try:
            proc = await asyncio.create_subprocess_exec(
                *full_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"CLI binary not found: {full_cmd[0]}") from exc
        except OSError as exc:
            raise RuntimeError(f"Failed to run /{cmd_key}: {exc}") from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=CLI_INFO_TIMEOUT
            )
        except asyncio.TimeoutError as exc:
            # Kill the child so a hung CLI cannot linger, and report the timeout
            # without its partial output: that is where a token would leak.
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise RuntimeError(f"Timed out running /{cmd_key}") from exc

        stdout_text = _redact_secrets(stdout_b.decode("utf-8", errors="replace").strip())
        stderr_text = _redact_secrets(stderr_b.decode("utf-8", errors="replace").strip())
        if proc.returncode != 0:
            raise RuntimeError(stderr_text or stdout_text or f"/{cmd_key} failed (exit {proc.returncode})")

        return {"command": cmd_key, "data": None, "text": _truncate_str(stdout_text, 12_000)}

    def subscribe(self, callback: EventCallback) -> Callable[[], None]:
        self._subscribers.add(callback)

        def unsubscribe() -> None:
            self._subscribers.discard(callback)

        return unsubscribe

    def set_state_provider(
        self, provider: Callable[[], Awaitable[dict[str, Any]]] | None
    ) -> None:
        """Install the builder used for every `state_sync` this client emits.

        `state_sync` has exactly one shape, and only the add-on can build it: this
        client knows the session and chat state, but provider credentials belong to
        `server._state_payload`.  Every sync a client announces on its own — a new
        session, a loaded one, the post-restart announcement — therefore asks the
        provider instead of sending `snapshot()` alone, so a consumer never has to
        special-case a variant that is missing a field.

        Without a provider (a bare client in a test, or a caller that only wants
        the ACP half) the event falls back to `snapshot()`.
        """
        self._state_provider = provider

    async def _broadcast_state_sync(self) -> dict[str, Any]:
        """Broadcast `state_sync` built by the installed provider; return its state.

        Callers that used to `return self.snapshot()` return this instead, so the
        snapshot a caller gets is the one subscribers saw.
        """
        if self._state_provider is None:
            state = self.snapshot()
        else:
            state = await self._state_provider()
        await self._broadcast({"type": "state_sync", "state": state})
        return state

    async def _broadcast(self, event: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        dead: list[EventCallback] = []
        for cb in list(self._subscribers):
            try:
                await cb(event)
            except Exception:
                logger.exception("Subscriber callback failed")
                dead.append(cb)
        for cb in dead:
            self._subscribers.discard(cb)

    async def start(self) -> dict[str, Any]:
        """Spawn `opencode acp` and perform the ACP initialize handshake."""
        async with self._start_lock:
            if self.connected and self._proc and self._proc.returncode is None:
                return {"agentInfo": self.agent_info, "connected": True}

            await self._cleanup_process()
            self.last_error = None

            proc_env = os.environ.copy()
            if self.env:
                proc_env.update(self.env)

            logger.info("Starting ACP subprocess: %s (cwd=%s)", self.command, self.cwd)
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *self.command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self.cwd,
                    env=proc_env,
                    limit=16 * 1024 * 1024,  # 16 MiB line buffer for large diffs/tool outputs
                )
            except FileNotFoundError as exc:
                # User-facing text is fixed (the add-on instructs users to install
                # `opencode`); the configured command is logged for diagnosis only.
                self.last_error = (
                    "OpenCode CLI not found (opencode). "
                    "Open the Terminal tab to install or sign in."
                )
                logger.info("Configured ACP command was not found: %s", self.command)
                await self._broadcast({"type": "status", "connected": False, "error": self.last_error})
                raise RuntimeError(self.last_error) from exc

            self._reader_task = asyncio.create_task(self._read_stdout(), name="acp-stdout")
            self._stderr_task = asyncio.create_task(self._read_stderr(), name="acp-stderr")

            try:
                init_res = await self._request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {
                            "fs": {"readTextFile": False, "writeTextFile": False},
                            "terminal": False,
                        },
                        "clientInfo": {
                            "name": "OpenCode Mobile HA",
                            "version": "1.0.0",
                        },
                    },
                    timeout=20.0,
                )
            except Exception as exc:
                self.last_error = f"ACP initialize failed: {exc}"
                await self._cleanup_process()
                raise

            self.agent_info = init_res.get("agentInfo") or {}
            self.agent_capabilities = init_res.get("agentCapabilities") or {}
            self.auth_methods = init_res.get("authMethods") or []
            self.connected = True
            self.auth_required = False
            # `credentials_changed` is deliberately not touched here: the flag's
            # owner is the restart path, and a credential write can land while this
            # handshake is in flight (the process may have read the store before
            # it).  Clearing it here would silently discard that write.
            # A fresh handshake is a fresh credential state: whatever a previous
            # process reported is no longer evidence.
            self._auth_failed_sessions.clear()
            logger.info("Connected to %s %s", self.agent_info.get("name"), self.agent_info.get("version"))
            await self._broadcast(
                {
                    "type": "status",
                    "connected": True,
                    "agentInfo": self.agent_info,
                }
            )
            return init_res

    async def stop(self) -> None:
        await self._cleanup_process()

    async def restart(self) -> dict[str, Any]:
        await self._cleanup_process()
        self.active_session_id = None
        self._session_states.clear()
        self._default_state = SessionState(session_id="")
        self._pending_permissions.clear()
        return await self.start()

    async def _cleanup_process(self) -> None:
        self.connected = False
        self._loading_session_id = None
        for task in list(self._running_tasks.values()):
            if not task.done():
                task.cancel()
        self._running_tasks.clear()
        self._unread_sessions.clear()
        self._awaiting_input_sessions.clear()
        self._session_states.clear()

        for fut in self._pending_requests.values():
            if not fut.done():
                fut.set_exception(ConnectionError("ACP process closed"))
        self._pending_requests.clear()

        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        self._reader_task = None
        self._stderr_task = None

        if self._proc:
            proc = self._proc
            self._proc = None
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    async def _write_json(self, payload: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin or self._proc.returncode is not None:
            raise ConnectionError("ACP subprocess is not running")
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = 60.0,
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_requests[req_id] = fut

        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params

        try:
            await self._write_json(msg)
            if timeout is not None:
                return await asyncio.wait_for(fut, timeout=timeout)
            return await fut
        except ACPError as exc:
            # The reader only sees the JSON-RPC id; the method is what callers
            # need to know (a `-32601` on `session/delete` means "use close").
            if exc.method is None:
                exc.method = method
            raise
        finally:
            # `finally`, not `except Exception`: a cancelled turn raises
            # `CancelledError`, which is a `BaseException`, and its request entry
            # would otherwise stay registered for the life of the process.  The
            # pop is idempotent - `_handle_incoming` already removed it when the
            # reply arrived.
            self._pending_requests.pop(req_id, None)

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        await self._write_json(msg)

    async def _read_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.debug("[opencode acp stderr] %s", _redact_secrets(text))
                    low = text.lower()
                    if "authentication required" in low or "not authenticated" in low or "sign in" in low:
                        self.auth_required = True
                        # Never forward raw agent stderr to clients: it can
                        # carry credentials.  The fixed sentence is the one
                        # every other auth path already sends.
                        await self._broadcast(
                            {"type": "auth_required", "message": AUTH_REQUIRED_MESSAGE}
                        )
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Error reading ACP stderr")

    async def _read_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    logger.warning(
                        "Non-JSON line from ACP stdout: %s", _redact_secrets(text[:200])
                    )
                    continue
                await self._handle_incoming(msg)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Error reading ACP stdout")
        finally:
            was_connected = self.connected
            self.connected = False
            self._running_tasks.clear()
            for fut in self._pending_requests.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("ACP subprocess exited"))
            self._pending_requests.clear()
            if was_connected:
                logger.warning("ACP subprocess exited unexpectedly")
                await self._broadcast(
                    {
                        "type": "status",
                        "connected": False,
                        "error": "OpenCode ACP process exited. Tap Reconnect to restart.",
                    }
                )

    async def _handle_incoming(self, msg: dict[str, Any]) -> None:
        # 1. Server-initiated RPC request (has both id and method)
        if "id" in msg and "method" in msg:
            method = msg["method"]
            rpc_id = msg["id"]
            params = msg.get("params") or {}
            if method == "session/request_permission":
                await self._handle_permission_request(rpc_id, params)
            else:
                logger.warning("Unsupported server RPC request: %s", method)
                await self._write_json(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {"code": -32601, "message": f"Method not supported: {method}"},
                    }
                )
            return

        # 2. Response to our outgoing request
        if "id" in msg:
            req_id = msg["id"]
            fut = self._pending_requests.pop(req_id, None)
            if fut and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    err_code = err.get("code") if isinstance(err, dict) else None
                    if err_code == -32000 or "auth" in err_msg.lower() or "login" in err_msg.lower():
                        self.auth_required = True
                    fut.set_exception(
                        ACPError(
                            err_msg,
                            code=err_code,
                            data=err.get("data") if isinstance(err, dict) else None,
                        )
                    )
                else:
                    fut.set_result(msg.get("result") or {})
            return

        # 3. Server notification
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "session/update":
            if self._must_hold_session_update(params):
                self._hold_session_update(params)
            else:
                await self._handle_session_update(params)

    async def _handle_permission_request(self, rpc_id: Any, params: dict[str, Any]) -> None:
        req_id = str(uuid.uuid4())
        session_id = params.get("sessionId") or self.active_session_id or ""
        if session_id and session_id in self._deleted_sessions:
            # A request that arrives while its session is being deleted would
            # otherwise surface as a waiting session the user can no longer see.
            await self._write_json(
                {"jsonrpc": "2.0", "id": rpc_id, "result": {"outcome": {"outcome": "cancelled"}}}
            )
            return
        perm = PendingPermission(
            request_id=req_id,
            rpc_id=rpc_id,
            session_id=session_id,
            params=params,
        )
        self._pending_permissions[req_id] = perm
        if not session_id or session_id == self.active_session_id:
            await self._broadcast({"type": "permission_request", "permission": perm.to_dict()})
        await self._broadcast_session_statuses()

    async def respond_permission(
        self,
        request_id: str,
        option_id: str | None = None,
        cancelled: bool = False,
    ) -> bool:
        perm = self._pending_permissions.pop(request_id, None)
        if not perm:
            return False

        if cancelled or not option_id:
            result = {"outcome": {"outcome": "cancelled"}}
        else:
            result = {"outcome": {"outcome": "selected", "optionId": option_id}}

        await self._write_json({"jsonrpc": "2.0", "id": perm.rpc_id, "result": result})
        await self._broadcast(
            {
                "type": "permission_resolved",
                "requestId": request_id,
                "optionId": option_id,
                "cancelled": cancelled,
            }
        )
        await self._broadcast_session_statuses()
        return True

    def _must_hold_session_update(self, params: dict[str, Any]) -> bool:
        """Whether an update has to wait behind an in-flight registration.

        Held updates keep their arrival order: once anything is held, every later
        update waits too, so a flush can never be overtaken.  Otherwise only an
        update for an id that is not registered yet waits, and only while a
        registration is running - the id can then only be the one being registered.
        """
        if self._held_session_updates or self._flushing_held_updates:
            return True
        if not self._registrations_in_flight or "sessionId" not in params:
            return False
        raw_session_id = params["sessionId"]
        if not isinstance(raw_session_id, str):
            return False
        return raw_session_id not in self._session_states and raw_session_id not in self._deleted_sessions

    def _hold_session_update(self, params: dict[str, Any]) -> None:
        if len(self._held_session_updates) >= HELD_SESSION_UPDATES_LIMIT:
            logger.warning("Held session update buffer full; dropping an update")
            return
        self._held_session_updates.append(params)

    async def _flush_held_session_updates(self) -> None:
        """Route every held update, in order, through the normal handler.

        Runs only after the registration it waited for has finished, on success
        and on failure alike, so nothing stays held past its registration.  The
        buffer is always empty when this returns, so a failed or cancelled
        registration cannot leave updates behind.
        """
        if self._flushing_held_updates:
            return
        self._flushing_held_updates = True
        try:
            while self._held_session_updates:
                params = self._held_session_updates.popleft()
                try:
                    await self._handle_session_update(params)
                except Exception:
                    logger.exception("Failed to route a held session update")
        finally:
            self._flushing_held_updates = False
            self._held_session_updates.clear()

    async def _handle_session_update(self, params: dict[str, Any]) -> None:
        """Route one agent update to the state it belongs to.

        The routing is exhaustive on purpose: an update is only ever applied to
        the session it names.  Falling back to the active/default state for an
        unknown id would let a late event of a deleted session appear in a fresh
        chat - and would make the deletion tombstone a permanent receipt instead
        of a short-lived one.

        Only an absent ``sessionId`` means "the session on screen".  A present
        value that is not a non-blank string names no session at all, so it is
        dropped rather than sent to the active chat.
        """
        registered = False
        if "sessionId" not in params:
            # Agents that omit the id are talking about the session on screen.
            session_id = self.active_session_id
            st = self._active_state()
            registered = bool(session_id) and session_id in self._session_states
        else:
            raw_session_id = params["sessionId"]
            if not isinstance(raw_session_id, str) or not raw_session_id.strip():
                return
            if raw_session_id in self._deleted_sessions:
                # Being deleted (or already deleted): never repopulate its state.
                return
            if raw_session_id in self._session_states:
                session_id = raw_session_id
                st = self._session_states[session_id]
                registered = True
            elif raw_session_id == self.active_session_id:
                session_id = raw_session_id
                st = self._active_state()
            else:
                # A session this client has never heard of: drop the update.
                return

        is_active = (not self.active_session_id) or (session_id == self.active_session_id)
        should_broadcast = is_active and (self._loading_session_id != session_id)

        def gone() -> bool:
            # Re-checked after every await below: `should_broadcast` was
            # computed before any suspension, and a deletion completing while
            # this handler is parked in a subscriber send must not let the
            # handler resume into a mutation or broadcast for that session.
            # The tombstone alone is not enough: it is dropped as soon as the
            # deletion settles, which can be before this handler resumes.  A
            # registered session whose state object is no longer the one in
            # the map has been deleted (or replaced) underneath us.
            if not session_id:
                return False
            if session_id in self._deleted_sessions:
                return True
            return registered and self._session_states.get(session_id) is not st

        update = params.get("update") or {}
        kind = update.get("sessionUpdate")

        if kind == "current_mode_update":
            mode_id = update.get("currentModeId")
            if mode_id:
                st.modes["currentModeId"] = mode_id
                if is_active:
                    self.modes["currentModeId"] = mode_id
            if is_active and not gone():
                await self._broadcast({"type": "mode_update", "currentModeId": mode_id, "modes": self.modes})
            return

        if kind == "config_option_update":
            opts = update.get("configOptions")
            if isinstance(opts, list):
                self._store_config_options(opts, st, publish=is_active)
            if is_active and not gone():
                await self._broadcast({"type": "config_update", "configOptions": self.config_options})
            return

        if kind == "available_commands_update":
            cmds = update.get("availableCommands")
            if isinstance(cmds, list):
                self.available_commands = cmds
            if is_active and not gone():
                await self._broadcast({"type": "commands_update", "commands": self.available_commands})
            return

        if kind == "usage_update":
            # Keep every field the agent sends (`used`, `size`, `cost`, …) rather
            # than hard-coding the donor's two keys.
            usage_obj = {
                key: value for key, value in update.items() if key != "sessionUpdate"
            }
            usage_obj.setdefault("used", 0)
            usage_obj.setdefault("size", 0)
            st.usage = usage_obj
            if is_active and not gone():
                self.usage = usage_obj
                await self._broadcast({"type": "usage_update", "usage": self.usage})
            return

        if kind == "session_info_update":
            custom = self._custom_title(session_id)
            if custom:
                st.title = custom
                if is_active:
                    self.session_title = custom
            elif "title" in update and update["title"]:
                st.title = update["title"]
                if is_active:
                    self.session_title = update["title"]
            if is_active and not gone():
                await self._broadcast({"type": "session_info", "title": self.session_title, "sessionId": session_id})
            return

        # Timeline content events (always accumulated into per-session state,
        # only streamed live to WS clients when viewing that session)
        if kind == "user_message_chunk":
            content = update.get("content") or {}
            text = content.get("text", "") if content.get("type") == "text" else ""
            if text:
                self._mark_asks_answered(st)
                if session_id:
                    self._awaiting_input_sessions.discard(session_id)
                self._append_text_item("user", text, state=st)
                if should_broadcast and not gone():
                    await self._broadcast({"type": "user_chunk", "text": text})
            return

        if kind == "agent_thought_chunk":
            content = update.get("content") or {}
            text = content.get("text", "") if content.get("type") == "text" else ""
            if text:
                self._append_text_item("thought", text, state=st)
                if should_broadcast and not gone():
                    await self._broadcast({"type": "thought_chunk", "text": text})
            return

        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            text = content.get("text", "") if content.get("type") == "text" else ""
            if text:
                self._append_text_item("assistant", text, state=st)
                if should_broadcast and not gone():
                    await self._broadcast({"type": "assistant_chunk", "text": text})
            return

        if kind in ("tool_call", "tool_call_update"):
            is_steps, step_entries = self._extract_steps_update(update, state=st)
            if is_steps:
                if step_entries:
                    compacted = self._upsert_plan(step_entries, state=st)
                    if should_broadcast and not gone():
                        await self._broadcast({"type": "plan_update", "entries": compacted})
                return
            item = self._upsert_tool_call(update, state=st)
            tc_name = str(item.get("name") or "").lower()
            tc_id = str(item.get("toolCallId") or "")
            if "ask_question" in tc_name:
                if session_id and kind == "tool_call" and tc_id not in st.answered_ask_ids:
                    self._awaiting_input_sessions.add(session_id)
                    if self._loading_session_id != session_id:
                        await self._broadcast_session_statuses()
                        if gone():
                            return
            elif session_id and session_id in self._awaiting_input_sessions:
                self._mark_asks_answered(st)
                self._awaiting_input_sessions.discard(session_id)
                if self._loading_session_id != session_id:
                    await self._broadcast_session_statuses()
                    if gone():
                        return
            if (
                not gone()
                and self._loading_session_id != session_id
                and self._track_background_activity(st, item)
            ):
                if is_active and not gone():
                    await self._broadcast(
                        {
                            "type": "background_update",
                            "sessionId": session_id,
                            "backgroundActivities": list(st.background_activities.values()),
                        }
                    )
                    if gone():
                        return
            if should_broadcast and not gone():
                await self._broadcast({"type": "tool_call", "toolCall": item})
            return

        if kind == "plan":
            entries = update.get("entries") or []
            compacted = self._upsert_plan(entries, state=st)
            if should_broadcast and not gone():
                await self._broadcast({"type": "plan_update", "entries": compacted})
            return

    def _trim_timeline(self, state: SessionState | None = None) -> None:
        st = state or self._active_state()
        if len(st.timeline) <= MAX_TIMELINE_ITEMS:
            return
        del st.timeline[:-MAX_TIMELINE_ITEMS]
        st.tool_call_index = {
            item["toolCallId"]: item
            for item in st.timeline
            if item.get("type") == "tool_call" and item.get("toolCallId")
        }

    def _append_text_item(self, role: str, text: str, state: SessionState | None = None) -> None:
        st = state or self._active_state()
        if st.timeline and st.timeline[-1].get("type") == role:
            combined = st.timeline[-1]["text"] + text
            if len(combined) > MAX_TEXT_ITEM_CHARS:
                combined = _truncate_str(combined, MAX_TEXT_ITEM_CHARS)
            st.timeline[-1]["text"] = combined
        else:
            st.timeline.append({"type": role, "text": _truncate_str(text, MAX_TEXT_ITEM_CHARS)})
            self._trim_timeline(st)

    def _extract_steps_update(
        self,
        update: dict[str, Any],
        state: SessionState | None = None,
    ) -> tuple[bool, list[dict[str, Any]] | None]:
        st = state or self._active_state()
        tc_id = str(update.get("toolCallId") or "")
        name = str(update.get("name") or "").lower()
        title = str(update.get("title") or "").lower()

        raw_args = update.get("args") or update.get("rawInput")
        parsed_args: dict[str, Any] | None = None
        if isinstance(raw_args, dict):
            parsed_args = raw_args
        elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
            try:
                loaded = json.loads(raw_args)
                if isinstance(loaded, dict):
                    parsed_args = loaded
            except json.JSONDecodeError:
                parsed_args = None

        steps_list = parsed_args.get("steps") if isinstance(parsed_args, dict) else None
        has_valid_steps = (
            isinstance(steps_list, list)
            and len(steps_list) > 0
            and all(isinstance(s, dict) and "title" in s for s in steps_list)
        )
        is_steps = (
            (tc_id and tc_id in st.steps_tool_call_ids)
            or "update_steps" in name
            or "update_steps" in title
            or has_valid_steps
        )
        if not is_steps:
            return False, None

        if tc_id:
            st.steps_tool_call_ids.add(tc_id)

        if not has_valid_steps:
            return True, None

        status_map = {
            "done": "completed",
            "completed": "completed",
            "in_progress": "in_progress",
            "pending": "pending",
            "skipped": "skipped",
            "failed": "failed",
        }
        entries: list[dict[str, Any]] = []
        for s in steps_list:
            raw_status = str(s.get("status") or "pending").lower()
            entries.append(
                {
                    "content": str(s.get("title") or ""),
                    "status": status_map.get(raw_status, "pending"),
                }
            )
        return True, entries

    def _upsert_plan(
        self,
        entries: list[dict[str, Any]],
        state: SessionState | None = None,
    ) -> list[dict[str, Any]]:
        st = state or self._active_state()
        compacted = _compact_value(entries, limit=2_000)
        for item in reversed(st.timeline):
            if item.get("type") == "user":
                break
            if item.get("type") == "plan":
                item["entries"] = compacted
                return compacted
        st.timeline.append({"type": "plan", "entries": compacted})
        self._trim_timeline(st)
        return compacted

    def _upsert_tool_call(
        self,
        update: dict[str, Any],
        state: SessionState | None = None,
    ) -> dict[str, Any]:
        st = state or self._active_state()
        tc_id = update.get("toolCallId") or str(uuid.uuid4())
        existing = st.tool_call_index.get(tc_id)

        if existing is None:
            existing = {
                "type": "tool_call",
                "toolCallId": tc_id,
                "name": update.get("name") or "",
                "title": _truncate_str(str(update.get("title") or update.get("name") or "Tool call"), 500),
                "kind": update.get("kind") or "other",
                "status": update.get("status") or "in_progress",
                "args": _compact_value(update.get("args") or update.get("rawInput") or {}),
                "content": _compact_value(update.get("content") or []),
                "locations": _compact_value(update.get("locations") or [], limit=500),
                "rawOutput": _compact_value(update.get("rawOutput")),
            }
            st.timeline.append(existing)
            st.tool_call_index[tc_id] = existing
            self._trim_timeline(st)
        else:
            for field_name in ("name", "kind", "status"):
                if update.get(field_name):
                    existing[field_name] = update[field_name]
            if update.get("title"):
                existing["title"] = _truncate_str(str(update["title"]), 500)
            if update.get("args") or update.get("rawInput"):
                existing["args"] = _compact_value(update.get("args") or update.get("rawInput"))
            if update.get("content"):
                existing["content"] = _compact_value(update["content"])
            if update.get("locations"):
                existing["locations"] = _compact_value(update["locations"], limit=500)
            if "rawOutput" in update and update["rawOutput"] is not None:
                existing["rawOutput"] = _compact_value(update["rawOutput"])
        return existing

    # ------------------------------------------------------------------
    # High-level session operations
    # ------------------------------------------------------------------

    async def ensure_connected(self) -> None:
        if not self.connected or not self._proc or self._proc.returncode is not None:
            await self.start()

    def mark_credentials_changed(self) -> None:
        """Record that the credential store changed under the running process.

        ``opencode auth ...`` runs as its own process, so a provider the user just
        connected (or disconnected) is invisible to an agent that is already
        running: it can keep answering ``auth_required`` while the store says
        otherwise.  Only a new process is guaranteed to read the store.

        The restart that applies this is *deferred*, not immediate — see
        :meth:`restart_if_credentials_changed` — because it is destructive.  It is
        safe to call this at any moment, including while a restart is starting:
        :meth:`restart_if_credentials_changed` consumes only the change it is
        about to apply, so a later call always buys another restart.
        """
        self.credentials_changed = True

    async def restart_if_credentials_changed(self) -> bool:
        """Restart before the next prompt if the store moved while nothing runs.

        Returns True when a restart happened.  Called at the top of
        :meth:`send_prompt`, which is the one place a stale process would fail in
        the user's face, and runs *before* the connection and session work so the
        prompt that triggers the restart also runs against the fresh process.

        Deferred rather than eager on purpose: :meth:`restart` cancels turns in
        flight and throws away ``active_session_id`` plus every cached session
        state.  While a turn runs the flag is left set and this is a no-op; the
        next prompt after that turn performs the restart.

        Ownership: this method is the flag's only consumer.  It clears the flag
        *before* restarting, for the change it is about to apply, and nothing else
        clears it — not :meth:`start`, not :meth:`restart`.  A write that lands
        while the restart's handshake is in flight therefore stays pending and buys
        one more restart before the next prompt, which matters because the process
        being started may have read the store before that write existed.

        Serialization: the check-and-restart runs under ``_session_lock``, the
        same lock ``new_session``, ``load_session`` and ``delete_session`` take,
        so two prompts arriving together cannot restart twice and a restart cannot
        interleave with a session being created or loaded.  The ``has_any_running``
        re-check and the call to :meth:`restart` have no suspension point between
        them (``_cleanup_process`` cancels the turn tasks before its first
        ``await``), so no turn can be started in the window and then cancelled.
        """
        if not self.credentials_changed or self.has_any_running:
            return False
        async with self._session_lock:
            # Re-checked under the lock: the caller that held it may already have
            # restarted, and a turn may have started while this one waited.
            if not self.credentials_changed or self.has_any_running:
                return False
            # Consume exactly the change this restart answers.  Anything marked
            # from here on belongs to the *next* prompt: the handshake below may
            # read a store state older than that write.
            self.credentials_changed = False
            await self.restart()
            # `restart()` dropped the session state, so everything a client holds
            # is stale.  Announce what a fresh connect would see; the state sync
            # goes out inside the lock (as
            # `_new_session_locked` does) so it cannot overtake the sync of a
            # session created by a concurrent caller.  It is built by the same
            # provider the server uses, so it carries `auth` like every other sync.
            await self._broadcast_state_sync()
            return True

    async def list_sessions(self) -> list[dict[str, Any]]:
        await self.ensure_connected()
        res = await self._request("session/list", {"cwd": self.cwd}, timeout=20.0)
        return self._enrich_sessions(res.get("sessions") or [])

    async def pin_session(self, session_id: str, pinned: bool) -> list[dict[str, Any]]:
        sid = (session_id or "").strip()
        if not _SESSION_ID_RE.match(sid):
            raise ValueError("Invalid session ID")

        meta = dict(self._session_meta.get(sid) or {})
        if pinned:
            meta["pinned"] = True
        else:
            meta.pop("pinned", None)
        if meta:
            self._session_meta[sid] = meta
        else:
            self._session_meta.pop(sid, None)
        self._save_session_meta()

        sessions = await self.list_sessions()
        await self._broadcast({"type": "sessions_list", "sessions": sessions})
        return sessions

    async def rename_session(self, session_id: str, title: str) -> list[dict[str, Any]]:
        sid = (session_id or "").strip()
        if not _SESSION_ID_RE.match(sid):
            raise ValueError("Invalid session ID")

        clean_title = " ".join((title or "").split())[:120]
        meta = dict(self._session_meta.get(sid) or {})
        if clean_title:
            meta["title"] = clean_title
        else:
            meta.pop("title", None)
        if meta:
            self._session_meta[sid] = meta
        else:
            self._session_meta.pop(sid, None)
        self._save_session_meta()

        sessions = await self.list_sessions()
        effective_title = clean_title
        if not effective_title:
            for s in sessions:
                if s.get("sessionId") == sid and s.get("title"):
                    effective_title = str(s["title"])
                    break
        if sid in self._session_states and effective_title:
            self._session_states[sid].title = effective_title
        if sid == self.active_session_id and effective_title:
            self.session_title = effective_title
            await self._broadcast({"type": "session_info", "title": effective_title, "sessionId": sid})
        await self._broadcast({"type": "sessions_list", "sessions": sessions})
        return sessions

    async def new_session(self, mode_id: str | None = None) -> dict[str, Any]:
        async with self._session_lock:
            return await self._new_session_locked(mode_id=mode_id)

    async def _new_session_locked(self, mode_id: str | None = None) -> dict[str, Any]:
        await self.ensure_connected()

        # Keep any in-flight turns on previous sessions running in the background
        # The id is only known from the reply, so updates for an unknown id are
        # held from the moment the request is sent until the state is registered
        # (`_flush_held_session_updates` routes them then, on every exit path).
        self._registrations_in_flight += 1
        try:
            res = await self._request(
                "session/new",
                {"cwd": self.cwd, "mcpServers": []},
                timeout=30.0,
            )
            new_sid = res.get("sessionId")
            if new_sid:
                st = SessionState(session_id=new_sid, title="New Chat")
                self._session_states[new_sid] = st
                self.active_session_id = new_sid
                # A session id handed out again by the agent is a session again.
                self._forget_deleted_session(new_sid)
        finally:
            self._registrations_in_flight -= 1
            await self._flush_held_session_updates()
        self.usage = {}
        self.session_title = "New Chat"
        self._apply_session_metadata(res, fallback_session_id=new_sid)
        self._prune_session_states()

        desired_mode = mode_id
        if desired_mode and desired_mode != self.modes.get("currentModeId"):
            avail = {m.get("id") for m in self.modes.get("availableModes", [])}
            if desired_mode in avail:
                try:
                    await self.set_mode(desired_mode)
                except Exception:
                    logger.warning("Failed to apply requested mode %s", desired_mode)

        return await self._broadcast_state_sync()

    def _mark_session_deleted(self, sid: str) -> None:
        """Tombstone ``sid`` and prune, never evicting something still live."""
        if sid in self._deleted_sessions:
            return
        self._deleted_sessions.add(sid)
        self._deleted_order.append(sid)
        self._prune_deleted_sessions()

    def _prune_deleted_sessions(self) -> None:
        """Keep the tombstone set bounded without evicting a live one.

        The bound is only a safety net (a tombstone normally disappears in
        ``_drop_settled_tombstones``); it may never remove an id that a turn or a
        deletion can still act on, so the oldest *evictable* entry is taken and
        the walk stops when nothing qualifies.
        """
        while len(self._deleted_sessions) > DELETED_SESSIONS_LIMIT:
            victim = next(
                (
                    index
                    for index, other in enumerate(self._deleted_order)
                    if other not in self._deleting_sessions and other not in self._running_tasks
                ),
                None,
            )
            if victim is None:
                return  # everything left is still actionable
            evicted = self._deleted_order[victim]
            del self._deleted_order[victim]
            self._deleted_sessions.discard(evicted)

    def _forget_deleted_session(self, sid: str) -> None:
        """Make ``sid`` a normal session again (it was created or re-opened).

        A tombstone may only be forgotten by a caller that holds the session lock
        and knows no deletion is in flight for the id - ``new_session``,
        ``load_session``, or the code that owns the deletion.  While
        ``_deleting_sessions`` contains the id that marker is authoritative, so a
        ``load_session`` that was already inside the lock cannot erase a deletion
        that is waiting for it.
        """
        if sid in self._deleting_sessions:
            return
        self._deleted_sessions.discard(sid)
        # Keep one entry per id in the eviction order: a stale duplicate would
        # evict the tombstone that a later deletion re-created.
        try:
            self._deleted_order.remove(sid)
        except ValueError:
            pass

    def _drop_settled_tombstones(self) -> None:
        """Forget every tombstone that can no longer matter.

        A tombstone is only load-bearing while a turn or a deletion for the id is
        still in flight; once neither exists nothing can act on that id any more,
        and a late agent event for it is dropped by ``_handle_session_update``
        (which never routes an update for an unknown session into the active
        state).  So the tombstone is a short-lived receipt, and the bound below is
        a safety net rather than the normal way out.
        """
        for sid in list(self._deleted_sessions):
            if sid in self._running_tasks or sid in self._deleting_sessions:
                continue
            self._forget_deleted_session(sid)

    async def _delete_on_agent(self, sid: str) -> None:
        """Delete ``sid`` in the agent's store, closing it when unsupported.

        An agent without ``session/delete`` answers ``-32601``; ``session/close``
        at least ends the live session.  Every failure here is logged and
        swallowed: deletion must never leave the client's own state stale, so
        the caller always gets to clear it and return the remaining sessions.
        """
        try:
            await self._request("session/delete", {"sessionId": sid}, timeout=20.0)
            return
        except ACPError as exc:
            if not _is_method_not_found(exc):
                logger.warning("session/delete failed for %s: %s", sid, exc)
                return
            logger.debug("Agent has no session/delete; closing %s instead", sid)
        except Exception as exc:
            logger.warning("session/delete failed for %s: %s", sid, exc)
            return

        try:
            await self._request("session/close", {"sessionId": sid}, timeout=10.0)
        except Exception as exc:
            logger.warning("session/close failed for %s: %s", sid, exc)

    async def delete_session(self, session_id: str) -> list[dict[str, Any]]:
        sid = (session_id or "").strip()
        if not _SESSION_ID_RE.match(sid):
            raise ValueError("Invalid session ID")

        # Invariant: the marker is set on the line below and cleared in the
        # `finally` of the same `try`, and nothing between the two can escape the
        # `try`.  So no exception - not even one raised while tombstoning - can
        # leave the id marked as being deleted forever.
        self._deleting_sessions.add(sid)
        try:
            # Tombstone before the lock and before `ensure_connected()`: any
            # suspension here is a window in which an in-flight turn could finish
            # and act on the session.  Every completion path of that turn consults
            # this set, so a late success, error or cancellation cannot add the
            # session back to `_unread_sessions`, broadcast chat/status events for
            # it, start another turn for it, or leave it in `_running_tasks`.
            self._mark_session_deleted(sid)
            async with self._session_lock:
                # Re-assert: whatever ran under the lock while this deletion was
                # queued (a load of the same id) may have rewritten the marker.
                self._deleted_sessions.add(sid)
                await self.ensure_connected()
                deleting_active = sid == self.active_session_id

                task = self._running_tasks.get(sid)
                if task is not None:
                    # Ask the agent to stop the turn, then stop waiting for it
                    # locally.  The turn stays tracked - it retires itself in its
                    # own done callback - so the id is never both untracked and
                    # unprotected, and the task is not awaited: its handler
                    # broadcasts to WebSocket clients, and this coroutine is called
                    # from the very loop that would have to deliver those messages.
                    await self.cancel_turn(session_id=sid)
                    task.cancel()

                # Agent-side next, so the store no longer holds the session when
                # the list is reconciled below.
                await self._delete_on_agent(sid)

                st = self._session_states.pop(sid, None)
                if st is not None:
                    # A finishing turn may still hold this object; emptying its
                    # queue means a stale reference cannot dispatch a message for
                    # a session that no longer exists.
                    st.queued_prompts.clear()
                    st.background_activities.clear()
                self._unread_sessions.discard(sid)
                self._awaiting_input_sessions.discard(sid)
                if sid in self._session_meta:
                    self._session_meta.pop(sid, None)
                    self._save_session_meta()
                if deleting_active:
                    self.active_session_id = None
                    self.usage = {}
                    self.session_title = "New Chat"

                # A deleted session can never recover its credentials, so it must
                # not keep the sign-in banner alive.
                await self._note_auth_recovered(sid)
                await self._broadcast_session_statuses()

                res_list = await self._request("session/list", {"cwd": self.cwd}, timeout=20.0)
                raw_sessions = res_list.get("sessions") or []

                # If the agent still reports a ghost entry (delete unsupported or
                # refused), persist a tombstone so it disappears immediately and
                # never resurrects across restarts.
                if any(s.get("sessionId") == sid for s in raw_sessions):
                    self._session_meta[sid] = {"deleted": True}
                    self._save_session_meta()
                elif sid in self._session_meta:
                    self._session_meta.pop(sid, None)
                    self._save_session_meta()

                sessions = self._enrich_sessions(raw_sessions)
                await self._broadcast({"type": "sessions_list", "sessions": sessions})
                if deleting_active:
                    # The browser keeps its own copy of the chat on screen:
                    # clearing `active_session_id` here is not visible there,
                    # and a deleted running turn never emits `turn_end`, so
                    # without this sync the UI would keep showing the dead
                    # conversation (possibly in its running state) forever.
                    await self._broadcast_state_sync()
                return sessions
        finally:
            self._deleting_sessions.discard(sid)
            # The id stops being actionable here unless a turn is still unwinding;
            # that turn's own retirement drops the tombstone then.
            self._drop_settled_tombstones()

    async def load_session(self, session_id: str, title: str | None = None) -> dict[str, Any]:
        async with self._session_lock:
            await self.ensure_connected()
            self._unread_sessions.discard(session_id)
            # Loading a session makes it a live session again, whatever an earlier
            # deletion left behind.
            self._forget_deleted_session(session_id)

            # If this session is already warm in memory (especially if currently running!),
            # switch straight to its live state WITHOUT calling `session/load` on ACP,
            # because the agent's `session/load` would restart an active run.
            existing = self._session_states.get(session_id)
            custom_title = self._custom_title(session_id)
            if existing is not None:
                existing.last_accessed = time.time()
                if custom_title:
                    existing.title = custom_title
                elif title and existing.title in ("", "New Chat", "Conversation"):
                    existing.title = title
                self.active_session_id = session_id
                self.session_title = existing.title or title or "Conversation"
                self.usage = existing.usage
                if existing.modes:
                    self.modes = existing.modes
                if existing.models:
                    self.models = existing.models
                if existing.config_options:
                    self.config_options = existing.config_options
                self._prune_session_states()
                return await self._broadcast_state_sync()

            # Remember the session on screen: the failed-load path below must
            # put it back.  Switching first and only dropping the new state on
            # failure left `active_session_id` naming a session that does not
            # exist, so the next prompt targeted a dead id.
            previous_active = self.active_session_id
            previous_title = self.session_title
            previous_usage = self.usage
            previous_modes = self.modes
            previous_models = self.models
            previous_config_options = self.config_options

            st = SessionState(session_id=session_id, title=custom_title or title or "Conversation")
            self._session_states[session_id] = st
            self.active_session_id = session_id
            self.session_title = st.title
            self.usage = {}
            self._loading_session_id = session_id
            try:
                res = await self._request(
                    "session/load",
                    {"sessionId": session_id, "cwd": self.cwd, "mcpServers": []},
                    timeout=90.0,
                )
                self._apply_session_metadata(res, fallback_session_id=session_id)
            except Exception as exc:
                self._session_states.pop(session_id, None)
                self.active_session_id = previous_active
                self.session_title = previous_title
                self.usage = previous_usage
                self.modes = previous_modes
                self.models = previous_models
                self.config_options = previous_config_options
                try:
                    await self._broadcast_state_sync()
                except Exception:
                    logger.exception("Failed to broadcast the restored state after a failed load")
                raise exc
            finally:
                self._loading_session_id = None

            self._prune_session_states()
            return await self._broadcast_state_sync()

    @staticmethod
    def _derive_modes(config_options: list[dict[str, Any]]) -> dict[str, Any]:
        """Return ``{"currentModeId", "availableModes"}`` from ``configOptions``."""
        return _derive_config_selector(
            config_options, "mode", "currentModeId", "availableModes"
        )

    @staticmethod
    def _derive_models(config_options: list[dict[str, Any]]) -> dict[str, Any]:
        """Return ``{"currentModelId", "availableModels"}`` from ``configOptions``."""
        return _derive_config_selector(
            config_options, "model", "currentModelId", "availableModels"
        )

    def _store_config_options(
        self,
        config_options: list[dict[str, Any]],
        st: SessionState | None = None,
        publish: bool = True,
    ) -> None:
        """Cache a ``configOptions`` array and re-derive the selectors from it.

        ``publish`` is False for background sessions: their cache must stay in
        sync without replacing the active session's selectors.
        """
        modes = self._derive_modes(config_options)
        models = self._derive_models(config_options)
        if st is not None:
            st.config_options = config_options
            st.modes = modes
            st.models = models
        if publish:
            self.config_options = config_options
            self.modes = modes
            self.models = models

    def _apply_session_metadata(
        self,
        res: dict[str, Any],
        fallback_session_id: str | None = None,
    ) -> None:
        sid = res.get("sessionId") or fallback_session_id
        self.active_session_id = sid
        st = self._session_states.get(sid) if sid else None
        if "modes" in res and isinstance(res["modes"], dict):
            self.modes = res["modes"]
            if st is not None:
                st.modes = res["modes"]
        if "models" in res and isinstance(res["models"], dict):
            self.models = res["models"]
            if st is not None:
                st.models = res["models"]
        if "configOptions" in res and isinstance(res["configOptions"], list):
            self._store_config_options(res["configOptions"], st)
        # A session is active again, so a late update for some other (deleted) id
        # can no longer land in the default state: drop the tombstones that were
        # only kept for that.
        self._drop_settled_tombstones()

    async def set_mode(self, mode_id: str) -> dict[str, Any]:
        """Select a mode.

        OpenCode has no ``session/set_mode``: the mode is an ordinary config
        option, so this is only a named delegation.
        """
        return await self.set_config_option("mode", mode_id)

    async def set_config_option(self, config_id: str, value: str) -> dict[str, Any]:
        await self.ensure_connected()
        if not self.active_session_id:
            raise RuntimeError("No active session")
        res = await self._request(
            "session/set_config_option",
            {"sessionId": self.active_session_id, "configId": config_id, "value": value},
            timeout=15.0,
        )
        # The agent answers with the full updated options array; accept both the
        # current `{configOptions: [...]}` envelope and a bare array.
        opts = res if isinstance(res, list) else res.get("configOptions")
        if isinstance(opts, list):
            st = self._session_states.get(self.active_session_id)
            self._store_config_options(opts, st)
            await self._broadcast({"type": "config_update", "configOptions": self.config_options})
        return res

    async def _set_auth_required(self, required: bool, message: str = "") -> None:
        """Set the client-wide sign-in flag and tell connected clients.

        The event carries the same value ``snapshot()["authRequired"]`` reads and
        both are written here, in one place, so the broadcast and the snapshot
        cannot disagree.  The flag is **client-wide**, not per-session:
        credentials belong to the provider, and the UI has exactly one banner for
        them.  Which sessions are responsible is tracked separately so the flag
        is not cleared by a success somewhere else (see
        :meth:`_note_auth_recovered`).
        """
        self.auth_required = required
        await self._broadcast(
            {"type": "auth_required", "authRequired": required, "message": message}
        )

    async def _note_auth_recovered(self, sid: str) -> None:
        """Forget one session's credential failure and clear the flag when safe.

        Called when ``session/prompt`` succeeds for ``sid`` and when ``sid`` is
        deleted (a deleted session can never recover its credentials).  The flag
        is only dropped once no other session is still reporting the same
        failure, so a success elsewhere cannot hide an outstanding one.
        """
        self._auth_failed_sessions.discard(sid)
        if self._auth_failed_sessions or not self.auth_required:
            return
        await self._set_auth_required(False)

    def _raise_prompt_failure(self, exc: BaseException) -> NoReturn:
        """Report a failed ``session/prompt`` in the terms the user can act on.

        A missing provider is not a chat error the user can ignore: it sets the
        sign-in flag and becomes one fixed sentence, with the agent's original
        error kept as the cause.  Anything else propagates untouched, so a spent
        quota still shows the agent's own message and never asks for a login.
        """
        if _is_auth_required(exc):
            self.auth_required = True
            raise RuntimeError(AUTH_REQUIRED_MESSAGE) from exc
        raise exc

    async def send_prompt(
        self,
        text: str,
        images: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        # A credential change since the last prompt means the running process may
        # be blind to the provider the user just connected; restart first (it is a
        # no-op when nothing changed, and while a turn is still running).
        await self.restart_if_credentials_changed()
        await self.ensure_connected()
        if not self.active_session_id:
            await self.new_session()

        sid = self.active_session_id
        assert sid is not None
        clean_images = [img for img in (images or []) if img.get("data")]
        if not text and not clean_images:
            return {"queued": False}

        st = self._session_states.setdefault(
            sid, SessionState(session_id=sid, title=self.session_title or "New Chat")
        )
        st.last_accessed = time.time()

        # If this session is already processing a turn, queue the follow-up message
        if sid in self._running_tasks:
            entry = {
                "id": str(uuid.uuid4()),
                "text": text,
                "images": clean_images,
            }
            st.queued_prompts.append(entry)
            serialized = self._serialize_queue(st)
            if sid == self.active_session_id:
                await self._broadcast({"type": "queue_update", "sessionId": sid, "queuedPrompts": serialized})
            return {"queued": True, "id": entry["id"], "queuedPrompts": serialized}

        await self._start_turn_for_session(sid, text, clean_images)
        return {"queued": False}

    async def remove_queued_prompt(
        self,
        item_id: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        target_sid = session_id or self.active_session_id
        if not target_sid or target_sid not in self._session_states:
            return []
        st = self._session_states[target_sid]
        if item_id:
            st.queued_prompts = [q for q in st.queued_prompts if q.get("id") != item_id]
        else:
            st.queued_prompts.clear()
        serialized = self._serialize_queue(st)
        if target_sid == self.active_session_id:
            await self._broadcast({"type": "queue_update", "sessionId": target_sid, "queuedPrompts": serialized})
        return serialized

    async def _start_turn_for_session(
        self,
        sid: str,
        text: str,
        images: list[dict[str, str]] | None = None,
    ) -> None:
        if sid in self._deleted_sessions:
            # Never start a turn for a dead session, whichever path asked for it
            # (`send_prompt`, or a finishing turn dispatching its queue).
            return
        blocks: list[dict[str, Any]] = []
        if text:
            blocks.append({"type": "text", "text": text})
        for img in images or []:
            data = img.get("data")
            mime = img.get("mimeType") or "image/jpeg"
            if data:
                blocks.append({"type": "image", "mimeType": mime, "data": data})
        if not blocks:
            return

        st = self._session_states.setdefault(
            sid, SessionState(session_id=sid, title=self.session_title or "New Chat")
        )
        st.last_accessed = time.time()
        self._mark_asks_answered(st)
        st.background_activities.clear()
        self._unread_sessions.discard(sid)
        self._awaiting_input_sessions.discard(sid)

        # Record user turn immediately in timeline and notify clients
        user_item: dict[str, Any] = {"type": "user", "text": text}
        if images:
            user_item["images"] = [
                {"mimeType": img.get("mimeType", "image/jpeg"), "name": img.get("name", "image")}
                for img in images
            ]
        st.timeline.append(user_item)
        self._trim_timeline(st)

        async def _run_turn() -> None:
            task = asyncio.current_task()

            def gone() -> bool:
                return sid in self._deleted_sessions

            async def emit(payload: dict[str, Any]) -> bool:
                """Broadcast a session-scoped event unless the session is deleted.

                Returns False when the session is gone - before the event or while
                it was being sent - so a caller can stop instead of publishing
                events for a session that no longer exists.
                """
                if gone():
                    return False
                await self._broadcast(payload)
                return not gone()

            try:
                try:
                    res = await self._request(
                        "session/prompt",
                        {"sessionId": sid, "prompt": blocks},
                        timeout=None,
                    )
                except RuntimeError as exc:
                    # Turn a missing provider into the sign-in flag plus one
                    # actionable sentence; everything else keeps its own text.
                    self._raise_prompt_failure(exc)
                st.background_activities.clear()
                if gone():
                    # The session was deleted while this turn was in flight: a
                    # late completion must not resurrect its state or its chat.
                    return
                # A prompt went through, so the provider accepts credentials
                # again; drop this session's sign-in failure.
                await self._note_auth_recovered(sid)
                if gone():
                    return
                stop_reason = res.get("stopReason", "end_turn")

                # The prompt result is where the final token counts live
                # (`usage.inputTokens` and friends); the `usage_update`
                # notification only carries the context object (`used`/`size`).
                # Merge the counts in before anything else reads the usage -
                # a queued turn dispatched below or the `/usage` command -
                # preserving the context fields the indicator is built from.
                final_usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
                token_fields: dict[str, Any] = {}
                for source in (final_usage, res):
                    for key in (
                        "inputTokens",
                        "outputTokens",
                        "thoughtTokens",
                        "cachedReadTokens",
                        "cachedWriteTokens",
                        "totalTokens",
                    ):
                        value = source.get(key)
                        if (
                            key not in token_fields
                            and isinstance(value, (int, float))
                            and not isinstance(value, bool)
                        ):
                            token_fields[key] = value
                if token_fields:
                    st.usage = {**(st.usage or {}), **token_fields}
                    if sid == self.active_session_id:
                        self.usage = st.usage
                        if not await emit(
                            {"type": "usage_update", "usage": dict(st.usage)}
                        ):
                            return

                # Automatically dispatch next queued prompt if turn completed normally
                if stop_reason != "cancelled" and st.queued_prompts and self.connected:
                    next_q = st.queued_prompts.pop(0)
                    if sid == self.active_session_id:
                        if not await emit(
                            {
                                "type": "queue_update",
                                "sessionId": sid,
                                "queuedPrompts": self._serialize_queue(st),
                            }
                        ):
                            return
                    if gone():
                        return
                    await self._start_turn_for_session(
                        sid,
                        str(next_q.get("text") or ""),
                        next_q.get("images") or [],
                    )
                    return

                if gone():
                    return
                if sid != self.active_session_id and sid not in self._awaiting_input_sessions:
                    self._unread_sessions.add(sid)
                if sid == self.active_session_id:
                    if not await emit(
                        {"type": "background_update", "sessionId": sid, "backgroundActivities": []}
                    ):
                        return
                    await emit(
                        {
                            "type": "turn_end",
                            "sessionId": sid,
                            "stopReason": stop_reason,
                            "usage": dict(st.usage) if st.usage else res.get("usage"),
                        }
                    )
            except asyncio.CancelledError:
                st.background_activities.clear()
                if gone():
                    return
                if not await emit(
                    {"type": "background_update", "sessionId": sid, "backgroundActivities": []}
                ):
                    return
                await emit({"type": "turn_end", "sessionId": sid, "stopReason": "cancelled"})
            except Exception as exc:
                st.background_activities.clear()
                if gone():
                    # The deletion already cleared this session; a failure that
                    # arrives afterwards is not the user's problem and must not
                    # raise the sign-in banner or unread state.
                    return
                if sid != self.active_session_id:
                    self._unread_sessions.add(sid)
                err_text = str(exc)
                logger.warning("Prompt failed on session %s: %s", sid, err_text)
                if _is_auth_required(exc):
                    self._auth_failed_sessions.add(sid)
                    await self._set_auth_required(True, err_text)
                if sid == self.active_session_id:
                    if not await emit(
                        {"type": "background_update", "sessionId": sid, "backgroundActivities": []}
                    ):
                        return
                    await emit({"type": "turn_error", "sessionId": sid, "error": err_text})
            finally:
                # The turn stays registered for its whole life, so a deletion
                # arriving in the post-completion awaits above still finds it and
                # cancels it, instead of the turn drifting on untracked and
                # dispatching its queue for a session that is being deleted.
                # Only our own entry is popped: a queued turn may have replaced
                # it with a new task.
                if self._running_tasks.get(sid) is task:
                    self._running_tasks.pop(sid, None)
                # Nothing can act on this id any more: drop its tombstone (a
                # deletion still in flight keeps it and drops it when it ends).
                self._drop_settled_tombstones()

        def _retire_turn(finished: asyncio.Task[None]) -> None:
            """Retire a finished turn, including one cancelled before it ever ran.

            A task cancelled before its first step never enters `_run_turn` at all,
            so a `finally` inside it cannot clean up; the done callback always
            runs.  The pop happens before the status broadcast is scheduled, so
            the payload can never name a finished or deleted session.
            """
            if self._running_tasks.get(sid) is finished:
                self._running_tasks.pop(sid, None)
            self._drop_settled_tombstones()
            try:
                asyncio.get_running_loop().create_task(self._broadcast_session_statuses())
            except RuntimeError:  # loop is shutting down
                pass

        task = asyncio.create_task(_run_turn(), name=f"acp-prompt-{sid[:8]}")
        self._running_tasks[sid] = task
        task.add_done_callback(_retire_turn)
        if sid == self.active_session_id and sid not in self._deleted_sessions:
            await self._broadcast({"type": "turn_start", "sessionId": sid, "userItem": user_item})
            # The delete may have landed while `turn_start` was being sent: do not
            # keep announcing a session that is gone.
            if sid in self._deleted_sessions:
                return
        if sid not in self._deleted_sessions:
            await self._broadcast_session_statuses()

    async def cancel_turn(self, session_id: str | None = None) -> None:
        target_sid = session_id or self.active_session_id
        if not target_sid or not self.connected:
            return
        # Cancel any pending permissions for this session so the turn can unwind immediately
        for req_id, perm in list(self._pending_permissions.items()):
            if perm.session_id == target_sid or not perm.session_id:
                try:
                    await self.respond_permission(req_id, cancelled=True)
                except Exception:
                    pass
        try:
            await self._notify("session/cancel", {"sessionId": target_sid})
        except Exception:
            logger.exception("Failed sending session/cancel")

    def _window_timeline(
        self,
        end_index: int | None = None,
        max_items: int = INITIAL_SYNC_MAX_ITEMS,
        max_bytes: int = INITIAL_SYNC_MAX_BYTES,
    ) -> tuple[list[dict[str, Any]], int]:
        total = len(self.timeline)
        end = total if end_index is None else max(0, min(end_index, total))
        if end == 0:
            return [], 0

        selected: list[dict[str, Any]] = []
        used_bytes = 0
        start = end

        while start > 0 and len(selected) < max_items:
            item = self.timeline[start - 1]
            item_bytes = len(json.dumps(item, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            if selected and used_bytes + item_bytes > max_bytes:
                break
            selected.append(item)
            used_bytes += item_bytes
            start -= 1

        selected.reverse()
        return selected, start

    def get_older_history(self, before_offset: int) -> dict[str, Any]:
        items, new_offset = self._window_timeline(
            end_index=before_offset,
            max_items=HISTORY_PAGE_MAX_ITEMS,
            max_bytes=HISTORY_PAGE_MAX_BYTES,
        )
        return {
            "items": items,
            "timelineOffset": new_offset,
            "timelineTotal": len(self.timeline),
        }

    def snapshot(self) -> dict[str, Any]:
        window, offset = self._window_timeline()
        return {
            "connected": self.connected,
            "agentInfo": self.agent_info,
            "workingDir": self.cwd,
            "sessionId": self.active_session_id,
            "title": self.session_title,
            "modes": self.modes,
            "models": self.models,
            "configOptions": self.config_options,
            "availableCommands": self.available_commands,
            "usage": self.usage,
            "isRunning": self.is_running,
            **self._session_status_payload(),
            "authRequired": self.auth_required,
            "lastError": self.last_error,
            "timeline": window,
            "timelineOffset": offset,
            "timelineTotal": len(self.timeline),
            "queuedPrompts": self._serialize_queue(self._active_state()),
            "backgroundActivities": list(self._active_state().background_activities.values()),
            "pendingPermissions": [
                p.to_dict()
                for p in self._pending_permissions.values()
                if not p.session_id or p.session_id == self.active_session_id
            ],
        }
