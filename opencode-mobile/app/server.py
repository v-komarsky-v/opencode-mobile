"""Mobile-first Home Assistant Ingress web server & ACP WebSocket bridge."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web

from acp_client import ACPClient, _resolve_working_dir
from auth_manager import AuthManager, unavailable_state

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("opencode.server")

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"

# Gemini speech-to-text (``x-goog-api-key`` header auth; the key never leaves
# the add-on).  The preferred model is tried first and the previous generation
# only when the preferred one is unavailable (404, or a 400 that clearly says
# the model is not found); any other 400 is terminal and never retried.
GEMINI_TRANSCRIBE_MODELS = ("gemini-transcribe-1", "gemini-3.5-transcribe")
# One overall deadline across both attempts, not a fresh budget per attempt.
GEMINI_TRANSCRIBE_TIMEOUT_SECONDS = 60
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
ALLOWED_AUDIO_MIME_TYPES = frozenset(
    {
        "audio/webm",
        "audio/ogg",
        "audio/wav",
        "audio/mp3",
        "audio/m4a",
        "audio/aac",
        "audio/flac",
    }
)
# Decoded-size cap, far below the API's 20 MB inline limit.
MAX_TRANSCRIBE_AUDIO_BYTES = 8 * 1024 * 1024


class GeminiTranscribeError(Exception):
    """A public-safe transcription failure reason (never carries key/audio)."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def _load_gemini_api_key(options_path: Path | None = None) -> str:
    """Add-on option first (``/data/options.json``), env var as the fallback.

    The value is never logged.
    """
    path = Path(options_path) if options_path is not None else Path("/data/options.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing/unreadable options is "not configured"
        data = {}
    if isinstance(data, dict):
        value = str(data.get("gemini_api_key") or "").strip()
        if value:
            return value
    return os.environ.get("GEMINI_API_KEY", "").strip()


def _gemini_error_texts(payload: Any) -> list[str]:
    """Collect the human-readable strings from a Gemini error body.

    Defensive and bounded: the body shape is not trusted, nothing here is
    logged or echoed into an exception reason (callers match fixed needles
    only), and the walk stops after a small number of strings/depth.
    """
    texts: list[str] = []
    stack: list[tuple[Any, int]] = [(payload, 0)]
    while stack and len(texts) < 24:
        value, depth = stack.pop()
        if isinstance(value, str):
            texts.append(value)
        elif depth < 5 and isinstance(value, dict):
            stack.extend((item, depth + 1) for item in value.values())
        elif depth < 5 and isinstance(value, (list, tuple)):
            stack.extend((item, depth + 1) for item in value)
    return texts


def _is_model_unavailable_error(status: int, payload: Any) -> bool:
    """True when the error clearly means "this model does not exist here"."""
    if status == 404:
        return True
    if status != 400:
        return False
    haystack = " ".join(_gemini_error_texts(payload)).lower()
    needles = (
        "model_not_found",
        "model not found",
        "is not found for api version",
        "not found for api version",
        "is not supported",
        "not supported for generatecontent",
        "no longer available",
        "model is unavailable",
        "model unavailable",
    )
    return any(needle in haystack for needle in needles)


async def _read_gemini_error_payload(resp: Any) -> Any:
    """Best-effort error body; ``None`` when unreadable. Never raises."""
    try:
        return await resp.json()
    except Exception:  # noqa: BLE001 - error body is advisory only
        pass
    try:
        return {"message": (await resp.text())[:500]}
    except Exception:  # noqa: BLE001
        return None


def _remaining_transcribe_timeout(deadline: float) -> aiohttp.ClientTimeout:
    """The aiohttp timeout for the budget left until ``deadline`` (monotonic)."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GeminiTranscribeError("transcription timed out")
    return aiohttp.ClientTimeout(total=remaining)


def _extract_transcript(payload: Any) -> str:
    parts: list[str] = []
    try:
        candidates = payload.get("candidates") or []
        for cand in candidates:
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
    except AttributeError:
        return ""
    return "".join(parts).strip()


async def _gemini_transcribe(
    api_key: str,
    audio_b64: str,
    mime_type: str,
    *,
    session: Any = None,
) -> str:
    """Transcribe inline base64 audio via Gemini ``generateContent``.

    Injectable through ``session`` so tests never touch the network.  Raises
    :class:`GeminiTranscribeError` with a short public-safe reason on failure.
    """
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [{"inline_data": {"mime_type": mime_type, "data": audio_b64}}],
            }
        ],
        "generationConfig": {"audioTranscriptionConfig": {"mode": "SMART"}},
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    own_session = session is None
    if own_session:
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=GEMINI_TRANSCRIBE_TIMEOUT_SECONDS)
        )
    # One overall deadline: every attempt (including the fallback-model
    # retry) is given only the budget that remains, never a fresh 60 s.
    deadline = time.monotonic() + GEMINI_TRANSCRIBE_TIMEOUT_SECONDS
    try:
        for index, model in enumerate(GEMINI_TRANSCRIBE_MODELS):
            url = f"{GEMINI_API_BASE}/{model}:generateContent"
            timeout = _remaining_transcribe_timeout(deadline)
            try:
                async with session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
                    if resp.status == 200:
                        try:
                            data = await resp.json()
                        except Exception as exc:  # noqa: BLE001
                            raise GeminiTranscribeError("bad response from Gemini") from exc
                        text = _extract_transcript(data)
                        if not text:
                            raise GeminiTranscribeError("bad response from Gemini")
                        return text
                    if index < len(GEMINI_TRANSCRIBE_MODELS) - 1 and _is_model_unavailable_error(
                        resp.status, await _read_gemini_error_payload(resp)
                    ):
                        # Preferred model unavailable: retry once on the fallback.
                        continue
                    if resp.status == 429:
                        raise GeminiTranscribeError("quota exceeded (HTTP 429)", status=429)
                    raise GeminiTranscribeError(
                        f"HTTP {resp.status} from Gemini", status=resp.status
                    )
            except GeminiTranscribeError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, OSError) as exc:
                raise GeminiTranscribeError("network error") from exc
    finally:
        if own_session:
            await session.close()
    raise GeminiTranscribeError("transcription failed")


async def _default_transcriber(api_key: str, audio_b64: str, mime_type: str) -> str:
    return await _gemini_transcribe(api_key, audio_b64, mime_type)


def _compute_asset_version() -> str:
    h = hashlib.sha256()
    for name in ("app.js", "style.css"):
        p = STATIC_DIR / name
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


# Only the HA Supervisor ingress proxy (``172.30.32.2`` on the hassio add-on
# network) may talk to this server, plus loopback for local health checks and
# the aiohttp test client.  The server binds ``0.0.0.0`` so that ingress can
# reach it, which would otherwise let any other add-on container on that
# network drive the agent (with ``SUPERVISOR_TOKEN``) unauthenticated.
ALLOWED_REMOTE_ADDRS = frozenset({"172.30.32.2", "127.0.0.1", "::1"})
ALLOWED_INGRESS_REMOTES = ALLOWED_REMOTE_ADDRS
ALLOWED_REMOTE_IPS = ALLOWED_REMOTE_ADDRS


def _is_allowed_remote(remote: str | None) -> bool:
    return remote in ALLOWED_REMOTE_ADDRS


is_allowed_remote = _is_allowed_remote


@web.middleware
async def _ingress_source_middleware(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    if not _is_allowed_remote(request.remote):
        logger.warning("Rejected request from non-ingress remote %s", request.remote)
        return web.Response(status=403, text="Forbidden\n", content_type="text/plain")
    return await handler(request)


_ingress_guard_middleware = _ingress_source_middleware
ingress_source_middleware = _ingress_source_middleware

# Command types that can block for tens of seconds (transcription, a local CLI
# info command, provider-auth mutations, an ACP restart).  Running them inline
# would freeze every other command on the same WebSocket (Stop, model switch,
# sync, delete), so ``handle_ws`` runs them as tracked background tasks.
SLOW_WS_COMMANDS = frozenset(
    {
        "transcribe",
        "run_local_command",
        "auth_import",
        "auth_login_key",
        "auth_logout",
        "restart_acp",
    }
)
BACKGROUND_WS_COMMANDS = SLOW_WS_COMMANDS

AUTH_WS_COMMANDS = frozenset({"auth_import", "auth_login_key", "auth_logout"})

# The only request headers the ttyd terminal proxy forwards upstream.  An
# allowlist (not a blocklist) keeps HA ingress credentials — ``Cookie``,
# ``Authorization``, ``X-Remote-User-*``, ``X-Ingress-*`` — away from ttyd.
TERMINAL_FORWARD_HEADERS = frozenset(
    {
        "accept",
        "accept-language",
        "cache-control",
        "connection",
        "content-type",
        "if-modified-since",
        "if-none-match",
        "referer",
        "sec-websocket-extensions",
        "sec-websocket-key",
        "sec-websocket-protocol",
        "sec-websocket-version",
        "upgrade",
    }
)


def _terminal_forward_headers(headers: Any) -> dict[str, str]:
    return {
        k: v for k, v in headers.items() if k.lower() in TERMINAL_FORWARD_HEADERS
    }


_filter_terminal_forward_headers = _terminal_forward_headers
terminal_forward_headers = _terminal_forward_headers


@web.middleware
async def _no_cache_static_middleware(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    resp = await handler(request)
    if request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def create_app(
    acp: ACPClient | None = None,
    auth: AuthManager | None = None,
    ttyd_url: str | None = None,
    gemini_api_key: str | None = None,
    transcriber: Any = None,
) -> web.Application:
    work_dir = _resolve_working_dir(os.environ.get("WORK_DIR", "/homeassistant"))
    client = acp or ACPClient(cwd=work_dir)
    auth_mgr = auth or AuthManager()
    if ttyd_url is None:
        ttyd_url = os.environ.get("TTYD_UPSTREAM", "http://127.0.0.1:7682")
    terminal_upstream = ttyd_url.rstrip("/")

    app = web.Application(
        client_max_size=20 * 1024 * 1024,
        middlewares=[_ingress_source_middleware, _no_cache_static_middleware],
    )
    asset_version = _compute_asset_version()
    app["acp"] = client
    app["auth"] = auth_mgr
    # Serializes auth_* mutations across connections; other slow commands do
    # not hold it.
    app["auth_lock"] = asyncio.Lock()
    # ``None`` reads the add-on option (env fallback); an explicit "" stays
    # unconfigured.  Only the boolean is ever logged, never the key.
    resolved_key = _load_gemini_api_key() if gemini_api_key is None else gemini_api_key
    app["gemini_api_key"] = resolved_key
    app["transcriber"] = transcriber or _default_transcriber
    logger.info("Gemini transcription %s", "configured" if resolved_key else "not configured")
    app["ttyd_url"] = terminal_upstream
    app["websockets"] = set()
    app["http_client"] = None
    # One builder for every `state_sync`: the client announces new/loaded sessions
    # and post-restart state on its own, and those events must carry the same
    # fields as the ones the server sends.
    client.set_state_provider(
        lambda: _state_payload(client, auth_mgr, terminal_enabled=bool(terminal_upstream))
    )

    async def broadcast_all(payload: dict[str, Any]) -> None:
        for ws_conn in list(app["websockets"]):
            if not ws_conn.closed:
                try:
                    await ws_conn.send_json(payload)
                except Exception:
                    pass

    async def on_startup(app_inst: web.Application) -> None:
        app_inst["http_client"] = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)
        )
        # Try the initial ACP connection in the background so the UI loads
        # instantly even while the OpenCode CLI is still starting.
        async def _boot_acp() -> None:
            try:
                await client.start()
                if not client.active_session_id:
                    await client.new_session()
            except Exception as exc:
                logger.warning("Initial ACP boot deferred: %s", exc)

        app_inst["boot_task"] = asyncio.create_task(_boot_acp(), name="acp-boot")

    async def on_cleanup(app_inst: web.Application) -> None:
        boot_task = app_inst.get("boot_task")
        if boot_task and not boot_task.done():
            boot_task.cancel()
        for ws in list(app_inst["websockets"]):
            await ws.close(code=1001, message=b"Server shutting down")
        await client.stop()
        http_client: aiohttp.ClientSession | None = app_inst.get("http_client")
        if http_client and not http_client.closed:
            await http_client.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    # ------------------------------------------------------------------
    # Static UI & Health API
    # ------------------------------------------------------------------

    async def handle_index(_request: web.Request) -> web.StreamResponse:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace(
            'href="./static/style.css"',
            f'href="./static/style.css?v={asset_version}"',
        ).replace(
            'src="./static/app.js"',
            f'src="./static/app.js?v={asset_version}"',
        )
        return web.Response(
            text=html,
            content_type="text/html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "connected": client.connected,
                "agentInfo": client.agent_info,
                "workingDir": client.cwd,
                "sessionId": client.active_session_id,
                "terminalEnabled": bool(terminal_upstream),
            }
        )

    # ------------------------------------------------------------------
    # Chat WebSocket Endpoint (./ws)
    # ------------------------------------------------------------------

    async def handle_ws(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=20 * 1024 * 1024)
        await ws.prepare(request)
        app["websockets"].add(ws)

        async def send_json(payload: dict[str, Any]) -> None:
            if not ws.closed:
                try:
                    await ws.send_json(payload)
                except (ConnectionResetError, ConnectionError, RuntimeError):
                    pass

        unsubscribe = client.subscribe(send_json)

        # Slow commands run as tracked background tasks on this connection so
        # they cannot freeze prompt/cancel/set_config/sync processing.
        pending_tasks: set[asyncio.Task[Any]] = set()

        async def _run_slow_command(data: dict[str, Any]) -> None:
            try:
                await _dispatch_ws_command(
                    client,
                    auth_mgr,
                    broadcast_all,
                    send_json,
                    data,
                    terminal_enabled=bool(terminal_upstream),
                    gemini_api_key=app.get("gemini_api_key", ""),
                    transcriber=app.get("transcriber"),
                    auth_lock=app.get("auth_lock"),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - safety net; dispatch reports its own errors
                logger.warning("Slow WS command %s failed: %s", data.get("type"), exc)
                await send_json({"type": "error", "error": str(exc)})

        def _slow_task_done(task: asyncio.Task[Any]) -> None:
            pending_tasks.discard(task)
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.warning("Slow WS command task failed: %s", exc)

        try:
            # Ensure ACP is connected and has an active session on first connect
            if not client.connected:
                try:
                    await client.start()
                except Exception as exc:
                    await send_json({"type": "error", "error": str(exc)})
            if client.connected and not client.active_session_id:
                try:
                    await client.new_session()
                except Exception as exc:
                    await send_json({"type": "error", "error": str(exc)})

            snap = await _state_payload(client, auth_mgr)
            await send_json({"type": "state_sync", "state": snap})

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        await send_json({"type": "error", "error": "Invalid JSON message"})
                        continue
                    if isinstance(data, dict) and data.get("type") in SLOW_WS_COMMANDS:
                        task = asyncio.create_task(_run_slow_command(data))
                        pending_tasks.add(task)
                        task.add_done_callback(_slow_task_done)
                    else:
                        await _dispatch_ws_command(
                            client,
                            auth_mgr,
                            broadcast_all,
                            send_json,
                            data,
                            terminal_enabled=bool(terminal_upstream),
                            gemini_api_key=app.get("gemini_api_key", ""),
                            transcriber=app.get("transcriber"),
                            auth_lock=app.get("auth_lock"),
                        )
                elif msg.type == WSMsgType.ERROR:
                    logger.warning("WebSocket closed with error: %s", ws.exception())
        finally:
            for task in list(pending_tasks):
                task.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            pending_tasks.clear()
            unsubscribe()
            app["websockets"].discard(ws)

        return ws

    # ------------------------------------------------------------------
    # Reverse Proxy for Optional Terminal Tab (./terminal -> 127.0.0.1:7682)
    # ------------------------------------------------------------------

    async def handle_terminal_proxy(request: web.Request) -> web.StreamResponse:
        if not terminal_upstream:
            return web.Response(
                status=404,
                content_type="text/html",
                text=(
                    "<html><body style='font-family:system-ui;background:#0f1419;color:#e6edf3;padding:24px'>"
                    "<h3>Terminal tab is disabled</h3>"
                    "<p>Enable <code>enable_terminal_tab</code> in the add-on configuration to use it.</p></body></html>"
                ),
            )
        http_client: aiohttp.ClientSession = app["http_client"]
        tail = request.match_info.get("tail", "")
        target_path = f"/{tail}" if tail else "/"
        if request.query_string:
            target_path = f"{target_path}?{request.query_string}"
        target_url = f"{terminal_upstream}{target_path}"

        # WebSocket upgrade (ttyd uses subprotocol "tty")
        if request.headers.get("Upgrade", "").lower() == "websocket":
            requested_protos = [
                p.strip()
                for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",")
                if p.strip()
            ]
            protocols = tuple(requested_protos) if requested_protos else ("tty",)
            client_ws = web.WebSocketResponse(protocols=protocols, heartbeat=25.0)
            await client_ws.prepare(request)

            ws_url = target_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
            try:
                async with http_client.ws_connect(ws_url, protocols=protocols) as upstream_ws:
                    async def _client_to_upstream() -> None:
                        async for m in client_ws:
                            if m.type == WSMsgType.BINARY:
                                await upstream_ws.send_bytes(m.data)
                            elif m.type == WSMsgType.TEXT:
                                await upstream_ws.send_str(m.data)
                            elif m.type == WSMsgType.CLOSE:
                                await upstream_ws.close()
                                break

                    async def _upstream_to_client() -> None:
                        async for m in upstream_ws:
                            if m.type == WSMsgType.BINARY:
                                await client_ws.send_bytes(m.data)
                            elif m.type == WSMsgType.TEXT:
                                await client_ws.send_str(m.data)
                            elif m.type == WSMsgType.CLOSE:
                                await client_ws.close()
                                break

                    t1 = asyncio.create_task(_client_to_upstream())
                    t2 = asyncio.create_task(_upstream_to_client())
                    _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
            except Exception as exc:
                logger.warning("Terminal WebSocket proxy failed: %s", exc)
                if not client_ws.closed:
                    await client_ws.close(code=1011, message=b"Terminal unavailable")
            return client_ws

        # Standard HTTP request to ttyd
        try:
            body = await request.read()
            fwd_headers = _terminal_forward_headers(request.headers)
            async with http_client.request(
                request.method,
                target_url,
                headers=fwd_headers,
                data=body or None,
                allow_redirects=False,
            ) as resp:
                raw = await resp.read()
                resp_headers = {
                    k: v
                    for k, v in resp.headers.items()
                    if k.lower() not in ("content-encoding", "transfer-encoding", "content-length", "connection")
                }
                return web.Response(status=resp.status, body=raw, headers=resp_headers)
        except Exception as exc:
            logger.warning("Terminal HTTP proxy error: %s", exc)
            return web.Response(
                status=503,
                content_type="text/html",
                text=(
                    "<html><body style='font-family:system-ui;background:#0f1419;color:#e6edf3;padding:24px'>"
                    "<h3>Terminal is starting up…</h3>"
                    "<p>Wait a moment and tap Reload Terminal.</p></body></html>"
                ),
            )

    app.router.add_get("/", handle_index)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/ws", handle_ws)
    app.router.add_static("/static", STATIC_DIR, show_index=False)
    app.router.add_route("*", "/terminal", handle_terminal_proxy)
    app.router.add_route("*", "/terminal/{tail:.*}", handle_terminal_proxy)

    return app


async def _state_payload(
    client: ACPClient,
    auth_mgr: AuthManager,
    terminal_enabled: bool | None = None,
) -> dict[str, Any]:
    """The state a (re)connecting client needs, auth block included.

    `opencode auth list` runs a subprocess and can fail on its own (a missing CLI,
    a corrupt state directory).  That is not a reason to withhold the timeline, so
    the failure is reported *inside* the auth block — with AuthManager's fixed
    message, never CLI output — and the rest of the sync still goes out.  The block
    keeps its documented shape (`loggedIn`/`providers`) so the UI can render "not
    connected" plus the reason instead of guessing at a missing object.
    """
    state = client.snapshot()
    if terminal_enabled is None:
        # Direct callers (the `sync` command dispatch in tests and tooling)
        # have no app to ask; the web service sets TTYD_UPSTREAM="" when the
        # terminal tab is disabled, mirroring `create_app`'s own default.
        terminal_enabled = bool(os.environ.get("TTYD_UPSTREAM", "http://127.0.0.1:7682"))
    state["terminalEnabled"] = terminal_enabled
    try:
        state["auth"] = await auth_mgr.snapshot()
    except Exception as exc:  # noqa: BLE001 - the sync must survive any auth failure
        message = str(exc) or "Provider auth unavailable"
        logger.warning("Provider auth snapshot failed: %s", message)
        # One shape for "auth unreadable", shared with `AuthManager`: a failed read
        # after a committed change returns the same block from the manager itself.
        state["auth"] = unavailable_state(message)
    return state


async def _announce_auth_state(
    broadcast_all: Any,
    client: ACPClient,
    state: dict[str, Any],
    *,
    signed_in: bool,
) -> None:
    """Publish a post-`auth_*` snapshot to every connected client.

    On a sign-in the ACP client's gate is cleared *before* the broadcast: a client
    that re-syncs in response to `auth_state` then reads `authRequired: false` and
    the two views cannot disagree.  `send_prompt` never raises on `auth_required`,
    so this attribute plus the broadcast is the whole hand-off.

    The store changed under a running agent, so the client is told to restart —
    lazily, before the next prompt, never from here: `restart()` cancels turns and
    drops the cached sessions, which would be a hostile thing to do to a user who
    is reading (or watching) a conversation.
    """
    client.mark_credentials_changed()
    if signed_in:
        client.auth_required = False
    await broadcast_all({"type": "auth_state", **state})


async def _dispatch_ws_command(
    client: ACPClient,
    auth_mgr: AuthManager,
    broadcast_all: Any,
    send_json: Any,
    data: dict[str, Any],
    terminal_enabled: bool | None = None,
    gemini_api_key: str = "",
    transcriber: Any = None,
    auth_lock: asyncio.Lock | None = None,
    _auth_lock_held: bool = False,
) -> None:
    cmd = data.get("type")
    if cmd in AUTH_WS_COMMANDS and not _auth_lock_held:
        # Serialize credential-store mutations (import/login/logout) so
        # concurrent tasks on different connections cannot race AuthManager.
        # Other command types never take this lock.  Direct callers that pass
        # no lock share one kept on the manager itself.
        lock = auth_lock
        if lock is None:
            lock = getattr(auth_mgr, "_ws_auth_lock", None)
            if lock is None:
                lock = asyncio.Lock()
                try:
                    auth_mgr._ws_auth_lock = lock  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001 - a manager that refuses the attribute still gets this call's lock
                    pass
        async with lock:
            await _dispatch_ws_command(
                client,
                auth_mgr,
                broadcast_all,
                send_json,
                data,
                terminal_enabled=terminal_enabled,
                gemini_api_key=gemini_api_key,
                transcriber=transcriber,
                auth_lock=lock,
                _auth_lock_held=True,
            )
        return
    try:
        if cmd == "sync":
            await send_json(
                {
                    "type": "state_sync",
                    "state": await _state_payload(
                        client, auth_mgr, terminal_enabled=terminal_enabled
                    ),
                }
            )
        elif cmd == "auth_import":
            # The UI pastes the credentials document verbatim; AuthManager validates
            # (type, size, JSON shape) and its ValueError reaches the user as-is.
            payload = data.get("payload")
            if not isinstance(payload, str) or not payload:
                await send_json({"type": "error", "error": "Missing auth payload"})
                return
            logger.info("WS command auth_import")
            state = await auth_mgr.import_credentials(payload)
            await _announce_auth_state(broadcast_all, client, state, signed_in=True)
        elif cmd == "auth_login_key":
            provider = str(data.get("provider") or "").strip()
            key = data.get("key")
            if not provider:
                await send_json({"type": "error", "error": "Missing provider"})
                return
            if not isinstance(key, str) or not key:
                await send_json({"type": "error", "error": "Missing API key"})
                return
            logger.info("WS command auth_login_key provider=%s", provider)
            state = await auth_mgr.login_with_key(provider, key)
            await _announce_auth_state(broadcast_all, client, state, signed_in=True)
        elif cmd == "auth_logout":
            provider = str(data.get("provider") or "").strip()
            if not provider:
                await send_json({"type": "error", "error": "Missing provider"})
                return
            logger.info("WS command auth_logout provider=%s", provider)
            state = await auth_mgr.logout(provider)
            await _announce_auth_state(broadcast_all, client, state, signed_in=False)
        elif cmd == "list_sessions":
            sessions = await client.list_sessions()
            await send_json({"type": "sessions_list", "sessions": sessions})
        elif cmd == "new_session":
            await client.new_session(mode_id=data.get("modeId"))
        elif cmd == "load_session":
            sid = data.get("sessionId")
            if not sid:
                await send_json({"type": "error", "error": "Missing sessionId"})
                return
            await client.load_session(sid, title=data.get("title"))
        elif cmd == "delete_session":
            sid = str(data.get("sessionId") or "").strip()
            if not sid:
                await send_json({"type": "error", "error": "Missing sessionId"})
                return
            was_active = getattr(client, "active_session_id", None) == sid
            sessions = await client.delete_session(sid)
            deleted_payload: dict[str, Any] = {
                "type": "session_deleted",
                "sessionId": sid,
                "sessions": sessions,
            }
            if was_active:
                # The requesting browser clears its visible chat when the
                # deleted id is the one on screen and then applies this sync;
                # other clients get the same state from the broadcast the
                # deletion itself emits.
                deleted_payload["state"] = await _state_payload(
                    client, auth_mgr, terminal_enabled=terminal_enabled
                )
            await send_json(deleted_payload)
        elif cmd == "pin_session":
            sid = str(data.get("sessionId") or "").strip()
            if not sid:
                await send_json({"type": "error", "error": "Missing sessionId"})
                return
            pinned = bool(data.get("pinned", True))
            sessions = await client.pin_session(sid, pinned=pinned)
            await send_json({"type": "session_pinned", "sessionId": sid, "pinned": pinned, "sessions": sessions})
        elif cmd == "rename_session":
            sid = str(data.get("sessionId") or "").strip()
            if not sid:
                await send_json({"type": "error", "error": "Missing sessionId"})
                return
            new_title = str(data.get("title") or "")
            sessions = await client.rename_session(sid, title=new_title)
            await send_json({"type": "session_renamed", "sessionId": sid, "title": new_title.strip(), "sessions": sessions})
        elif cmd == "load_older_history":
            before_offset = int(data.get("beforeOffset") or 0)
            page = client.get_older_history(before_offset)
            await send_json({"type": "older_history", **page})
        elif cmd == "run_local_command":
            # Forwarded verbatim: the command allowlist lives in
            # ACPClient.run_cli_info, and its ValueError becomes a WS error through
            # the handler below rather than a second, drifting list here.
            sub = str(data.get("command") or "").strip()
            if not sub:
                await send_json({"type": "error", "error": "Missing command"})
                return
            result = await client.run_cli_info(sub)
            await send_json({"type": "local_command_result", **result})
        elif cmd == "transcribe":
            # Voice transcription: validated here, transcribed server-side so
            # the Gemini key never reaches the browser.  Every failure is the
            # plain WS `error` shape, tagged with ``command`` so the client
            # can tell a transcription failure from an unrelated error; the
            # UI then arms its Web Speech fallback for the next tap.
            async def _transcribe_error(reason: str) -> None:
                await send_json(
                    {
                        "type": "error",
                        "command": "transcribe",
                        "error": (
                            f"Gemini transcription unavailable: {reason}; "
                            "using browser recognition"
                        ),
                    }
                )

            raw_mime = data.get("mimeType") or data.get("mime_type") or ""
            mime_type = (
                str(raw_mime).split(";")[0].strip().lower()
                if isinstance(raw_mime, str)
                else ""
            )
            if mime_type not in ALLOWED_AUDIO_MIME_TYPES:
                await _transcribe_error(f"unsupported audio type {mime_type or '(none)'}")
                return
            audio = data.get("audio")
            if not isinstance(audio, str) or not audio.strip():
                await _transcribe_error("missing audio")
                return
            audio_b64 = "".join(audio.split())
            # Reject oversized payloads on encoded length before decoding.
            if len(audio_b64) > (MAX_TRANSCRIBE_AUDIO_BYTES * 4 // 3) + 4:
                await _transcribe_error(
                    f"audio too large (max {MAX_TRANSCRIBE_AUDIO_BYTES // (1024 * 1024)} MB)"
                )
                return
            try:
                decoded = base64.b64decode(audio_b64, validate=True)
            except ValueError:
                await _transcribe_error("invalid base64 audio")
                return
            if not decoded:
                await _transcribe_error("missing audio")
                return
            if len(decoded) > MAX_TRANSCRIBE_AUDIO_BYTES:
                await _transcribe_error(
                    f"audio too large (max {MAX_TRANSCRIBE_AUDIO_BYTES // (1024 * 1024)} MB)"
                )
                return
            if not gemini_api_key:
                await _transcribe_error("no Gemini API key configured")
                return
            call = transcriber or _default_transcriber
            try:
                text = await call(gemini_api_key, audio_b64, mime_type)
            except GeminiTranscribeError as exc:
                reason = exc.reason
                # Defence in depth: a reason must never carry the key or the
                # audio back to the client (or into any log derived from it).
                if gemini_api_key and gemini_api_key in reason:
                    reason = reason.replace(gemini_api_key, "***")
                if audio_b64 and audio_b64 in reason:
                    reason = reason.replace(audio_b64, "***")
                logger.warning("Transcription failed (%s)", type(exc).__name__)
                await _transcribe_error(reason)
                return
            except Exception as exc:  # noqa: BLE001 - never echo upstream detail
                logger.warning("Transcription failed (%s)", type(exc).__name__)
                await _transcribe_error("network error")
                return
            if not isinstance(text, str) or not text.strip():
                await _transcribe_error("empty transcription")
                return
            await send_json(
                {"type": "transcribe_result", "text": text.strip(), "engine": "gemini"}
            )
        elif cmd == "prompt":
            res = await client.send_prompt(
                text=str(data.get("text") or ""),
                images=data.get("images") or [],
            )
            if res.get("queued"):
                await send_json({"type": "prompt_queued", "id": res.get("id")})
        elif cmd == "remove_queued_prompt":
            await client.remove_queued_prompt(item_id=data.get("id"))
        elif cmd == "cancel":
            await client.cancel_turn()
        elif cmd == "permission_response":
            ok = await client.respond_permission(
                request_id=str(data.get("requestId") or ""),
                option_id=data.get("optionId"),
                cancelled=bool(data.get("cancelled", False)),
            )
            if not ok:
                await send_json({"type": "error", "error": "Permission request already resolved or expired"})
        elif cmd == "set_mode":
            await client.set_mode(str(data.get("modeId") or "default"))
        elif cmd == "set_config":
            await client.set_config_option(
                config_id=str(data.get("configId") or ""),
                value=str(data.get("value") or ""),
            )
        elif cmd == "restart_acp":
            await client.restart()
            await client.new_session()
        else:
            await send_json({"type": "error", "error": f"Unknown command: {cmd}"})
    except Exception as exc:
        logger.warning("WS command %s error: %s", cmd, exc)
        await send_json({"type": "error", "error": str(exc)})


def main() -> None:
    port = int(os.environ.get("PORT", "7681"))
    host = os.environ.get("HOST", "0.0.0.0")
    logger.info("Starting OpenCode Mobile web server on %s:%s", host, port)
    web.run_app(create_app(), host=host, port=port, access_log=None)


if __name__ == "__main__":
    main()
