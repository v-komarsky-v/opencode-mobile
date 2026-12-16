"""Manifest, packaging, script syntax and frontend-invariant tests."""

from __future__ import annotations

import json
import os
import py_compile
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "opencode-mobile"

# Runs the shipped sign-in handlers in Node against a fake `els`/`state`/`sendWS`
# so the assertions are about behaviour — what the field holds *when the message
# leaves* and after the handler returns — not about the text of the source.  Same
# approach as the `populateSelect` harness in `test_config_options.py`.
_SECRET_CLEARING_HARNESS = r"""
const vm = require("vm");
const fnSrc = __FN__;

function classList() {
  const names = new Set();
  return {
    add: (name) => names.add(name),
    remove: (name) => names.delete(name),
    contains: (name) => names.has(name),
  };
}

const els = {
  authModal: { classList: classList() },
  authError: { textContent: "", classList: { toggle() {} } },
  authJsonInput: { value: "" },
  authProviderSelect: { value: "opencode" },
  authKeyInput: { value: "" },
};
const state = { authAction: null };
const sent = [];
const keyAtSend = [];
function sendWS(message) {
  // Snapshot the field at the instant the handler sends: "cleared afterwards"
  // and "cleared before sending" produce the same final state, and only this
  // reading tells them apart.
  keyAtSend.push(els.authKeyInput.value);
  sent.push(message);
  return true;
}
function showAuthError(text) {
  els.authError.textContent = text || "";
}

const ctx = { els, state, sendWS, showAuthError };
vm.createContext(ctx);
const api = vm.runInContext(
  fnSrc + "\n;({ submitProviderKey, closeAuthModal });",
  ctx
);

// (a) The key is cleared *after* it was sent: the field still held it when
// `sendWS` ran, and it is empty once the handler returned.  The JSON document
// is not cleared here - only closing the dialog wipes it.
els.authKeyInput.value = "  sk-live-secret  ";
els.authJsonInput.value = '{"opencode":{"type":"api","key":"sk-json-secret"}}';
api.submitProviderKey();
const afterSend = {
  keyField: els.authKeyInput.value,
  keyAtSend: keyAtSend[0],
  jsonField: els.authJsonInput.value,
  wire: sent.map((m) => ({ type: m.type, provider: m.provider, key: m.key })),
};

// (b) Closing the dialog clears both secret fields.
api.closeAuthModal();
const afterClose = {
  keyField: els.authKeyInput.value,
  jsonField: els.authJsonInput.value,
  hidden: els.authModal.classList.contains("hidden"),
};

console.log(JSON.stringify({ afterSend, afterClose }));
"""


def _extract_js_function(source: str, name: str) -> str:
    """Return ``function name(...) { ... }`` from ``source``."""
    start = source.find(f"function {name}(")
    if start < 0:
        raise AssertionError(f"function {name} not found in app.js")
    brace = source.find("{", start)
    depth = 0
    for index in range(brace, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unbalanced braces after function {name}")


class TestAddonPackaging(unittest.TestCase):
    def test_repository_yaml(self) -> None:
        data = yaml.safe_load((ROOT / "repository.yaml").read_text(encoding="utf-8"))
        self.assertEqual(data["url"], "https://github.com/v-komarsky-v/opencode-mobile")
        self.assertTrue(data["name"] and data["maintainer"])

    def test_config_yaml(self) -> None:
        cfg = yaml.safe_load((ADDON / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["slug"], "opencode_mobile")
        self.assertEqual(cfg["name"], "OpenCode Mobile")
        self.assertEqual(cfg["version"], "0.1.2")
        self.assertEqual(cfg["image"], "ghcr.io/v-komarsky-v/opencode-mobile-{arch}")
        self.assertEqual(cfg["ingress_port"], 7681)
        self.assertEqual(cfg["panel_title"], "OpenCode")
        self.assertEqual(cfg["panel_icon"], "mdi:robot-outline")
        self.assertEqual(set(cfg["arch"]), {"amd64", "aarch64"})
        self.assertEqual(
            set(cfg["options"]),
            {
                "working_directory",
                "permission_mode",
                "enable_ha_mcp",
                "enable_terminal_tab",
                "gemini_api_key",
            },
        )
        self.assertEqual(set(cfg["options"]), set(cfg["schema"]))

        trans = yaml.safe_load((ADDON / "translations" / "en.yaml").read_text(encoding="utf-8"))
        self.assertEqual(set(trans["configuration"]), set(cfg["options"]))

    def test_config_yaml_runtime_flags_and_defaults(self) -> None:
        cfg = yaml.safe_load((ADDON / "config.yaml").read_text(encoding="utf-8"))
        self.assertIs(cfg["ingress"], True)
        self.assertIs(cfg["init"], False)
        self.assertEqual(cfg["startup"], "services")
        self.assertEqual(cfg["boot"], "auto")
        self.assertIs(cfg["homeassistant_api"], True)
        self.assertIs(cfg["hassio_api"], True)
        self.assertEqual(cfg["hassio_role"], "manager")
        self.assertEqual(
            set(cfg["map"]),
            {
                "homeassistant_config:rw",
                "app_config:rw",
                "share:rw",
                "ssl:ro",
                "backup:rw",
            },
        )

        self.assertEqual(cfg["options"]["working_directory"], "/homeassistant")
        self.assertEqual(cfg["options"]["permission_mode"], "ask")
        self.assertIs(cfg["options"]["enable_ha_mcp"], True)
        self.assertIs(cfg["options"]["enable_terminal_tab"], True)
        self.assertEqual(cfg["options"]["gemini_api_key"], "")

        schema = cfg["schema"]
        self.assertEqual(schema["working_directory"], "str")
        self.assertEqual(schema["permission_mode"], "list(ask|allow)")
        self.assertEqual(schema["enable_ha_mcp"], "bool")
        self.assertEqual(schema["enable_terminal_tab"], "bool")
        self.assertEqual(schema["gemini_api_key"], "str")

    def test_python_files_compile(self) -> None:
        for py_file in (ADDON / "app").glob("*.py"):
            py_compile.compile(str(py_file), doraise=True)

    def test_frontend_uses_ingress_safe_relative_urls(self) -> None:
        html = (ADDON / "app/static/index.html").read_text(encoding="utf-8")
        js = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        self.assertIn('href="./static/style.css"', html)
        self.assertIn('src="./static/app.js"', html)
        self.assertNotIn('href="/static/', html)
        self.assertNotIn('src="/static/', html)
        self.assertIn('new URL("./ws", window.location.href)', js)
        self.assertIn("./terminal/", js)
        self.assertIsNone(re.search(r"https?://cdn\.", html))

    def test_frontend_auth_and_effort(self) -> None:
        html = (ADDON / "app/static/index.html").read_text(encoding="utf-8")
        js = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        for element_id in (
            "auth-json-input",
            "btn-import-auth",
            "auth-provider-select",
            "auth-key-input",
            "btn-key-login",
            "auth-status-list",
            "btn-auth-logout",
            "auth-error",
        ):
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn('id === "effort" || c.id === "thought_level"', js)
        self.assertIn('type: "auth_import"', js)
        self.assertIn('type: "auth_login_key"', js)
        self.assertIn('type: "auth_logout"', js)
        self.assertIn("configId: thinkOpt.id", js)
        # The key field is a secret: it must be wiped once it has been sent.
        self.assertIn('els.authKeyInput.value = ""', js)
        self.assertIn("No provider connected", js)
        # The Providers block of /usage reads the auth snapshot, never a
        # `providers` key on the usage payload (there is none).
        self.assertIn("state.auth", js)
        self.assertNotIn("data.providers", js)
        # The donor's Google device-code commands are gone from the server.
        self.assertNotIn('type: "start_login"', js)
        self.assertNotIn("Turbo", html + js)
        self.assertNotIn("Antigravity", html + js)
        self.assertIn("OpenCode", html)

    def test_frontend_voice_input(self) -> None:
        html = (ADDON / "app/static/index.html").read_text(encoding="utf-8")
        js = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        self.assertIn('id="btn-voice"', html)
        self.assertIn('btnVoice: $("btn-voice")', js)
        # Web Speech API with vendor prefix fallback, interim results live into
        # the prompt field, language from the browser (ru-RU default).
        self.assertIn("window.SpeechRecognition || window.webkitSpeechRecognition", js)
        self.assertIn('navigator.language || "ru-RU"', js)
        self.assertIn("interimResults = true", js)
        self.assertIn("Voice input is not supported in this browser", js)
        # Gemini path first: MediaRecorder audio is sent to the server, which
        # holds the key; Web Speech remains the fallback (`startBrowserVoice`).
        self.assertIn("function startBrowserVoice(", js)
        self.assertIn("getUserMedia", js)
        self.assertIn("MediaRecorder", js)
        self.assertIn("audio/webm;codecs=opus", js)
        self.assertIn('type: "transcribe"', js)
        self.assertIn('case "transcribe_result":', js)

    def test_frontend_has_no_donor_vocabulary(self) -> None:
        # "gemini"/"google" left this list in 0.1.2: Gemini is the intentional
        # transcription engine name in the UI now, not donor vocabulary.
        for name in ("index.html", "app.js", "style.css"):
            text = (ADDON / "app/static" / name).read_text(encoding="utf-8").lower()
            for word in ("antigravity", "agy", "turbo"):
                self.assertNotIn(word, text, f"{name} still says {word!r}")

    def test_info_modal_offers_only_supported_commands(self) -> None:
        js = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        for command in ("usage", "models", "version", "help"):
            self.assertIn(f'{{ name: "{command}"', js)
        for removed in ("mcp", "plugins", "changelog"):
            self.assertNotIn(f'{{ name: "{removed}"', js)

    def test_js_syntax_with_node(self) -> None:
        for js_file in [ADDON / "app/static/app.js", ADDON / "rootfs/usr/share/ttyd/link-fix.js"]:
            res = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"JS syntax error in {js_file}: {res.stderr}")

    def test_dockerignore_excludes_bytecode_and_caches(self) -> None:
        ignore = (ADDON / ".dockerignore").read_text(encoding="utf-8")
        self.assertIn("**/__pycache__/", ignore)
        self.assertIn("*.py[cod]", ignore)

    def test_dockerfile_installs_pinned_opencode(self) -> None:
        df = (ADDON / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG OPENCODE_VERSION=2.5.1", df)
        self.assertIn("opencode-linux-${OC_ARCH}.tar.gz", df)
        self.assertIn("/usr/local/bin/opencode", df)
        for forbidden in ("agy", "harness", "dangerously-skip-permissions", "antigravity"):
            self.assertNotIn(forbidden, df.lower())

    def test_rootfs_scripts(self) -> None:
        scripts = [
            ADDON / "rootfs/etc/cont-init.d/00-setup-opencode.sh",
            ADDON / "rootfs/etc/services.d/web/run",
            ADDON / "rootfs/etc/services.d/web/finish",
            ADDON / "rootfs/etc/services.d/ttyd/run",
            ADDON / "rootfs/etc/services.d/ttyd/finish",
            ADDON / "rootfs/usr/local/bin/prepare-ttyd-ui",
            ADDON / "rootfs/usr/local/bin/terminal-entrypoint",
        ]
        for script in scripts:
            self.assertTrue(script.is_file(), f"Missing {script}")
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Syntax error in {script}: {res.stderr}")

        self.assertFalse((ADDON / "rootfs/etc/cont-init.d/00-setup-antigravity.sh").exists())
        self.assertNotIn("agy", (ADDON / "rootfs/etc/cont-init.d/00-setup-opencode.sh").read_text().lower())
        for rel in ("etc/services.d/web/run", "etc/services.d/ttyd/run"):
            text = (ADDON / "rootfs" / rel).read_text(encoding="utf-8")
            self.assertIn("HOME=/data/home", text)

    def test_render_script_exists(self) -> None:
        script = ADDON / "rootfs/usr/local/bin/render-opencode-config"
        self.assertTrue(script.is_file(), f"Missing {script}")
        self.assertIn("config_renderer.py", script.read_text(encoding="utf-8"))
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_cont_init_does_not_guess_the_render_failure_state(self) -> None:
        """The renderer reports the exact outcome (file untouched, or moved to a
        named backup); cont-init must not restate or contradict it."""
        text = (ADDON / "rootfs/etc/cont-init.d/00-setup-opencode.sh").read_text(encoding="utf-8")
        self.assertIn("if ! render-opencode-config; then", text)
        block = text.split("if ! render-opencode-config; then", 1)[1].split("\nfi\n", 1)[0]
        self.assertIn("was not rendered", block)
        for claim in (
            "left unchanged",
            "left untouched",
            "not modified",
            "moved to",
            "MCP",
            "model",
        ):
            self.assertNotIn(claim, block)

    def test_render_script_reports_dispositions(self) -> None:
        script = (ADDON / "rootfs/usr/local/bin/render-opencode-config").read_text(encoding="utf-8")
        for token in (
            "readarray -t -d ''",
            "failed-untouched",
            "failed-after-quarantine",
            "${RENDER_BACKUP}",
            "may or may not have been rendered",
            '"disposition"',
        ):
            self.assertIn(token, script)
        # The header and the parsing must document the JSON contract, not the
        # retired `disposition=<code> backup=<path>` line.
        self.assertNotIn("disposition=<", script)

    def test_cont_init_never_persists_supervisor_token(self) -> None:
        """The Supervisor injects the token into the container env; the profile is
        world-readable and must never carry it."""
        text = (ADDON / "rootfs/etc/cont-init.d/00-setup-opencode.sh").read_text(encoding="utf-8")
        self.assertNotIn("SUPERVISOR_TOKEN", text)
        self.assertNotIn("HASSIO_TOKEN", text)

    def test_cont_init_escapes_generated_profile_values(self) -> None:
        text = (ADDON / "rootfs/etc/cont-init.d/00-setup-opencode.sh").read_text(encoding="utf-8")
        self.assertIn("printf '%q'", text)
        profile = text.split("/etc/profile.d/opencode-mobile.sh", 1)[1]
        self.assertIn("export HOME=/data/home", profile)
        # Config values must be shell-escaped, never spliced into "${...}" literals.
        self.assertNotRegex(profile, r'export\s+\w+="\$\{')


class TestSecretFields(unittest.TestCase):
    """The credential fields are wiped by the handlers, not by the source text.

    A source-string check ("the assignment exists") would pass on code that
    assigns the empty string *before* the send, or in a branch that never runs.
    This runs `submitProviderKey` and `closeAuthModal` themselves.
    """

    def _run(self) -> dict[str, dict]:
        source = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        functions = "\n".join(
            _extract_js_function(source, name) for name in ("submitProviderKey", "closeAuthModal")
        )
        script = _SECRET_CLEARING_HARNESS.replace("__FN__", json.dumps(functions))
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_key_is_cleared_after_it_is_sent(self) -> None:
        results = self._run()

        # The trimmed key really left over the wire — otherwise "cleared" would
        # be satisfied by a handler that silently drops the key instead.
        self.assertEqual(
            results["afterSend"]["wire"],
            [{"type": "auth_login_key", "provider": "opencode", "key": "sk-live-secret"}],
        )
        # The field still held the secret while the message was being sent, so
        # the wipe happened *after* the send.  A wipe moved above `sendWS`
        # clears the field first and fails here.
        self.assertEqual(results["afterSend"]["keyAtSend"], "  sk-live-secret  ")
        self.assertEqual(results["afterSend"]["keyField"], "")
        # Only the key field: the import document stays until the dialog closes.
        self.assertEqual(
            results["afterSend"]["jsonField"],
            '{"opencode":{"type":"api","key":"sk-json-secret"}}',
        )

    def test_closing_the_dialog_clears_both_secret_fields(self) -> None:
        results = self._run()

        self.assertEqual(results["afterClose"], {"keyField": "", "jsonField": "", "hidden": True})

    def test_import_json_is_cleared_after_it_is_sent(self) -> None:
        source = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        fn_src = _extract_js_function(source, "submitAuthImport")
        harness = r"""
const vm = require("vm");
const fnSrc = __FN__;
const els = { authJsonInput: { value: "" }, authError: { textContent: "" } };
const state = { authAction: null };
const sent = [];
const jsonAtSend = [];
function sendWS(message) {
  jsonAtSend.push(els.authJsonInput.value);
  sent.push(message);
  return true;
}
function showAuthError(text) { els.authError.textContent = text || ""; }
const ctx = { els, state, sendWS, showAuthError };
vm.createContext(ctx);
const api = vm.runInContext(fnSrc + "\n;({ submitAuthImport });", ctx);
els.authJsonInput.value = '  {"opencode":{"type":"api","key":"sk-json-secret"}}  ';
api.submitAuthImport();
console.log(JSON.stringify({
  jsonAtSend, afterSend: els.authJsonInput.value,
  wire: sent.map((m) => ({ type: m.type, payload: m.payload })),
}));
"""
        script = harness.replace("__FN__", json.dumps(fn_src))
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = json.loads(proc.stdout)

        # The document really left over the wire, and the field still held it
        # while `sendWS` ran: the wipe happened after the send, as it does
        # for the API-key field.
        self.assertEqual(
            results["wire"],
            [{"type": "auth_import", "payload": '{"opencode":{"type":"api","key":"sk-json-secret"}}'}],
        )
        self.assertEqual(
            results["jsonAtSend"],
            ['  {"opencode":{"type":"api","key":"sk-json-secret"}}  '],
        )
        self.assertEqual(results["afterSend"], "")


def _slice_js_function(source: str, start_marker: str, end_marker: str) -> str:
    """Return ``source[start_marker:end_marker]`` (a whole top-level function)."""
    start = source.find(start_marker)
    assert start >= 0, f"start marker {start_marker!r} not found"
    end = source.find(end_marker, start)
    assert end > start, f"end marker {end_marker!r} not found after {start_marker!r}"
    return source[start:end]


_EVENT_HANDLING_HARNESS = r"""
const vm = require("vm");
const fnSrc = __FN__;

function makeEl() {
  const names = new Set();
  return {
    children: [], className: "", textContent: "",
    classList: {
      add: (n) => names.add(n),
      remove: (n) => names.delete(n),
      contains: (n) => names.has(n),
      toggle: (n, force) => { if (force === undefined ? !names.has(n) : force) names.add(n); else names.delete(n); },
    },
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { this.children.push(...cs); },
  };
}
function serialize(el) {
  let out = el.textContent || "";
  for (const c of el.children || []) out += " | " + serialize(c);
  return out;
}
const noop = () => {};
const els = {
  chatTitle: makeEl(), agentVersion: makeEl(),
  btnOpenTerminal: makeEl(), terminalView: makeEl(),
};
const state = {
  wsConnected: true, sessionId: null, title: "", isRunning: false,
  modes: {}, configOptions: [], availableCommands: [], usage: {},
  timeline: [], timelineOffset: 0, timelineTotal: 0,
  queuedPrompts: [], backgroundActivities: [], pendingPermissions: [],
  sessions: [], deletingSessionId: null, authAction: null,
  auth: { loggedIn: false, providers: [] }, connectionError: "",
};
const sent = [];
function sendWS(m) { sent.push(m); return true; }

const ctx = {
  els, state, sendWS, document: { createElement: () => makeEl() },
  setConnStatus: noop, refreshBanner: noop, setAuth: noop, showBanner: noop,
  appendTimelineText: noop, upsertToolCall: noop, upsertPlan: noop,
  renderPermissions: noop, scrollToBottom: noop, updateBackgroundRunningBadge: noop,
  closeAuthModal: noop, showAuthError: noop, clearDeleteConfirm: noop,
  renderControls: noop, renderUsage: noop, renderTimeline: noop,
  renderQueue: noop, renderBackgroundActivities: noop, renderSessions: noop,
  updateRunningUI: noop, clearSessionRowStates: noop, showToast: noop,
  closeTerminalView: () => els.terminalView.classList.add("hidden"),
  providerHasConnections: () => false,
};
vm.createContext(ctx);
const api = vm.runInContext(
  fnSrc + "\n;({ handleServerEvent, renderSessionUsage });", ctx);

// (a) The usage panel renders the merged token counts, not dashes.
const usageText = serialize(api.renderSessionUsage({
  inputTokens: 321, outputTokens: 54, thoughtTokens: 12,
  cachedReadTokens: 900, cachedWriteTokens: 7, used: 1200, size: 200000,
}));

// (b) A `turn_end` carrying usage merges it into the panel state.
state.usage = { used: 1200, size: 200000 };
state.isRunning = true;
api.handleServerEvent({ type: "turn_end", sessionId: "sess-1",
  usage: { inputTokens: 321, cachedReadTokens: 900 } });
const afterTurnEnd = { usage: state.usage, isRunning: state.isRunning };

// (c) Deleting the session on screen resets the visible chat, then the sync
// state carried by the message is applied.
state.sessionId = "sess-1";
state.timeline = [{ type: "user", text: "hi" }];
state.isRunning = true;
api.handleServerEvent({ type: "session_deleted", sessionId: "sess-1", sessions: [],
  state: { sessionId: null, title: "New Chat", isRunning: false, timeline: [],
    usage: {}, modes: {}, configOptions: [], availableCommands: [],
    queuedPrompts: [], backgroundActivities: [], pendingPermissions: [],
    runningSessionIds: [], waitingSessionIds: [], unreadSessionIds: [] } });
const afterDeleteActive = {
  sessionId: state.sessionId, timeline: state.timeline, isRunning: state.isRunning,
};

// (d) Deleting some other session leaves the visible chat alone.
state.sessionId = "sess-9";
state.timeline = [{ type: "user", text: "keep me" }];
state.isRunning = true;
api.handleServerEvent({ type: "session_deleted", sessionId: "sess-1", sessions: [] });
const afterDeleteOther = {
  sessionId: state.sessionId, timeline: state.timeline, isRunning: state.isRunning,
};

// (e) A sync with the terminal disabled hides its control (and closes an
// open terminal view).
state.terminalEnabled = true;
els.btnOpenTerminal.classList.remove("hidden");
els.terminalView.classList.remove("hidden");
api.handleServerEvent({ type: "state_sync", state: {
  connected: true, sessionId: "sess-9", title: "Chat", isRunning: false,
  terminalEnabled: false, timeline: [], usage: {},
} });
const afterTerminalSync = {
  terminalEnabled: state.terminalEnabled,
  buttonHidden: els.btnOpenTerminal.classList.contains("hidden"),
  terminalHidden: els.terminalView.classList.contains("hidden"),
};

console.log(JSON.stringify({ usageText, afterTurnEnd, afterDeleteActive, afterDeleteOther, afterTerminalSync }));
"""


class TestFrontendSessionResetAndUsage(unittest.TestCase):
    """`session_deleted` and `turn_end` handling, run in Node against stubs."""

    def _run(self) -> dict:
        source = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        functions = "\n".join(
            [
                _slice_js_function(source, "function handleServerEvent(", "\n  function applyStateSync"),
                _slice_js_function(source, "function applyStateSync(", "\n  function appendTimelineText"),
                _slice_js_function(source, "function renderSessionUsage(", "\n  function renderHelpModal"),
            ]
        )
        script = _EVENT_HANDLING_HARNESS.replace("__FN__", json.dumps(functions))
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_usage_panel_shows_token_numbers_not_dashes(self) -> None:
        results = self._run()
        text = results["usageText"]
        for number in ("321", "54", "12", "900", "7"):
            self.assertIn(number, text)
        self.assertNotIn("—", text)

    def test_turn_end_merges_usage_into_panel_state(self) -> None:
        results = self._run()
        self.assertEqual(results["afterTurnEnd"]["usage"]["inputTokens"], 321)
        self.assertEqual(results["afterTurnEnd"]["usage"]["cachedReadTokens"], 900)
        self.assertEqual(results["afterTurnEnd"]["usage"]["used"], 1200)
        self.assertFalse(results["afterTurnEnd"]["isRunning"])

    def test_deleting_the_active_session_resets_the_visible_chat(self) -> None:
        results = self._run()
        self.assertEqual(
            results["afterDeleteActive"],
            {"sessionId": None, "timeline": [], "isRunning": False},
        )

    def test_deleting_another_session_leaves_the_visible_chat(self) -> None:
        results = self._run()
        self.assertEqual(results["afterDeleteOther"]["sessionId"], "sess-9")
        self.assertEqual(results["afterDeleteOther"]["timeline"], [{"type": "user", "text": "keep me"}])
        self.assertTrue(results["afterDeleteOther"]["isRunning"])

    def test_a_sync_with_the_terminal_disabled_hides_its_control(self) -> None:
        results = self._run()
        self.assertEqual(
            results["afterTerminalSync"],
            {"terminalEnabled": False, "buttonHidden": True, "terminalHidden": True},
        )


_TRANSCRIBE_HANDLER_HARNESS = r"""
const vm = require("vm");
const fnSrc = __FN__;
const noop = () => {};
function makeEl() {
  const names = new Set();
  return {
    children: [], className: "", textContent: "", value: "",
    classList: {
      add: (n) => names.add(n), remove: (n) => names.delete(n),
      contains: (n) => names.has(n),
      toggle: (n, force) => { if (force === undefined ? !names.has(n) : force) names.add(n); else names.delete(n); },
    },
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { this.children.push(...cs); },
  };
}
const els = {
  chatTitle: makeEl(), agentVersion: makeEl(), btnOpenTerminal: makeEl(),
  terminalView: makeEl(), promptInput: makeEl(), messagesScroll: makeEl(),
};
const state = {
  wsConnected: true, sessionId: null, isRunning: false, timeline: [],
  queuedPrompts: [], backgroundActivities: [], pendingPermissions: [],
  deletingSessionId: null, loadingOlderHistory: false, authAction: null,
  pendingTranscribe: false,
};
const calls = { autoResize: 0, updateSend: 0, browserVoice: 0, toasts: [] };
function sendWS() { return true; }
const ctx = {
  els, state, sendWS,
  document: { createElement: () => makeEl() },
  setConnStatus: noop, refreshBanner: noop, setAuth: noop, showBanner: noop,
  appendTimelineText: noop, upsertToolCall: noop, upsertPlan: noop,
  renderPermissions: noop, scrollToBottom: noop, updateBackgroundRunningBadge: noop,
  closeAuthModal: noop, showAuthError: noop, clearDeleteConfirm: noop,
  renderControls: noop, renderUsage: noop, renderTimeline: noop,
  renderQueue: noop, renderBackgroundActivities: noop, renderSessions: noop,
  updateRunningUI: noop, clearSessionRowStates: noop, renderLocalCommandResult: noop,
  applyStateSync: noop, isAuthModalOpen: () => false,
  providerHasConnections: () => false,
  showToast: (m) => calls.toasts.push(m),
  autoResizeInput: () => { calls.autoResize += 1; },
  updateSendEnabled: () => { calls.updateSend += 1; },
  startBrowserVoice: () => { calls.browserVoice += 1; return true; },
};
vm.createContext(ctx);
const api = vm.runInContext(fnSrc + "\n;({ handleServerEvent });", ctx);

// (a) A Gemini result appends to the existing prompt text with a space.
els.promptInput.value = "hello";
state.pendingTranscribe = true;
api.handleServerEvent({ type: "transcribe_result", text: "brave world", engine: "gemini" });
const afterResult = {
  value: els.promptInput.value, pending: state.pendingTranscribe,
  autoResize: calls.autoResize, updateSend: calls.updateSend,
  toasts: calls.toasts.slice(),
};

// (b) A transcription error falls back to browser recognition exactly once.
calls.toasts.length = 0;
state.pendingTranscribe = true;
api.handleServerEvent({ type: "error",
  error: "Gemini transcription unavailable: quota; using browser recognition" });
const afterError = {
  pending: state.pendingTranscribe, browserVoice: calls.browserVoice,
  toasts: calls.toasts.slice(),
};

// (c) An unrelated error (no pending transcription) does not start the browser path.
api.handleServerEvent({ type: "error", error: "something else" });
const afterOther = { browserVoice: calls.browserVoice };

console.log(JSON.stringify({ afterResult, afterError, afterOther }));
"""


class TestFrontendGeminiTranscribeHandler(unittest.TestCase):
    """`transcribe_result` / transcription-error handling, run in Node.

    The real `handleServerEvent` runs against stubs; the MediaRecorder
    recording start itself is covered by the source assertions in
    `test_frontend_voice_input`.
    """

    def _run(self) -> dict:
        source = (ADDON / "app/static/app.js").read_text(encoding="utf-8")
        fn_src = _slice_js_function(
            source, "function handleServerEvent(", "\n  function applyStateSync"
        )
        script = _TRANSCRIBE_HANDLER_HARNESS.replace("__FN__", json.dumps(fn_src))
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_result_appends_to_existing_prompt_text(self) -> None:
        results = self._run()
        self.assertEqual(results["afterResult"]["value"], "hello brave world")
        self.assertFalse(results["afterResult"]["pending"])
        self.assertEqual(results["afterResult"]["autoResize"], 1)
        self.assertEqual(results["afterResult"]["updateSend"], 1)
        self.assertIn("Transcribed with Gemini", results["afterResult"]["toasts"])

    def test_transcription_error_falls_back_to_browser_voice_once(self) -> None:
        results = self._run()
        self.assertFalse(results["afterError"]["pending"])
        self.assertEqual(results["afterError"]["browserVoice"], 1)
        self.assertEqual(results["afterOther"]["browserVoice"], 1)


class TestContInitAuthSummary(unittest.TestCase):
    """The boot log counts signed-in connections, not provider entries."""

    def _run_snippet(self, payload: object) -> str:
        text = (ADDON / "rootfs/etc/cont-init.d/00-setup-opencode.sh").read_text(
            encoding="utf-8"
        )
        start = text.index("<<'PY'\n") + len("<<'PY'\n")
        end = text.index("\nPY\n", start)
        snippet = text[start:end]
        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "auth.json"
            auth_path.write_text(json.dumps(payload), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-", str(auth_path)],
                input=snippet,
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def test_counts_connections_not_provider_entries(self) -> None:
        payload = [
            {"id": "a", "connections": [{}, {}, {}]},
            {"id": "b", "connections": [{}]},
        ]
        self.assertEqual(self._run_snippet(payload), "4")

    def test_counts_connections_in_the_wrapped_shape(self) -> None:
        payload = {"providers": [{"id": "a", "connections": [{}]}, {"id": "b"}]}
        self.assertEqual(self._run_snippet(payload), "1")


class TestRenderScriptBehaviour(unittest.TestCase):
    """Run a copy of the wrapper with a stubbed renderer.

    The wrapper is executed, not just read: the defects being guarded against live
    in how it parses what the renderer printed and in what it says when the
    renderer printed nothing.
    """

    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory(prefix="render-script-")
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.opt = self.root / "opt"
        self.opt.mkdir()
        self.config = self.home / ".config/opencode/opencode.json"

        source = (ADDON / "rootfs/usr/local/bin/render-opencode-config").read_text(encoding="utf-8")
        script = source.replace("/data/home", str(self.home)).replace(
            "/opt/opencode-mobile", str(self.opt)
        )
        # The renderer call is stubbed; the JSON parser inside the script still runs
        # for real (it is told apart by the `-c` flag below).
        self.python = self.root / "fake-renderer"
        script = script.replace(
            f"python3 {self.opt}/config_renderer.py",
            f"{self.python} {self.opt}/config_renderer.py",
        )
        self.script = self.root / "render-opencode-config"
        self.script.write_text(script, encoding="utf-8")

    def _stub_renderer(self, *, stdout: str, status: int) -> None:
        body = f"#!/bin/sh\nprintf '%s' {shlex.quote(stdout)}\nexit {status}\n"
        self.python.write_text(body, encoding="utf-8")
        self.python.chmod(0o755)

    def _run(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.script)],
            capture_output=True,
            text=True,
            env=dict(os.environ),
        )

    def test_awkward_backup_paths_reach_the_warning_verbatim(self) -> None:
        # A path is data, not a token: none of these may be split, quoted away or
        # swallowed by an option parser.  Every one used to break a line- or
        # whitespace-based reader.
        shapes = {
            "space": str(self.root / "with space" / "opencode.json.bak"),
            "newline": str(self.root / "with\nnewline" / "opencode.json.bak"),
            "single quote": str(self.root / "with'quote" / "opencode.json.bak"),
            "leading dash": f"-{self.root}/with-dash/opencode.json.bak",
        }
        for label, backup in shapes.items():
            with self.subTest(shape=label):
                payload = json.dumps(
                    {"disposition": "failed-after-quarantine", "backup": backup}
                )
                self._stub_renderer(stdout=payload, status=1)

                result = self._run()

                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    f"the previous file was moved to {backup} and no new configuration",
                    result.stderr,
                )

    def test_a_null_backup_is_reported_as_untouched(self) -> None:
        self._stub_renderer(
            stdout=json.dumps({"disposition": "failed-untouched", "backup": None}), status=3
        )

        result = self._run()

        self.assertEqual(result.returncode, 3)
        self.assertIn("the existing file was not modified", result.stderr)
        self.assertNotIn("moved to", result.stderr)

    def test_a_missing_backup_with_a_quarantine_failure_is_unknown(self) -> None:
        # `failed-after-quarantine` without a path cannot tell the user which file
        # to inspect, so it is not a usable result.
        self._stub_renderer(
            stdout=json.dumps({"disposition": "failed-after-quarantine"}), status=1
        )

        result = self._run()

        self.assertEqual(result.returncode, 1)
        self.assertIn("may or may not have been rendered", result.stderr)

    def test_an_aborted_renderer_reports_an_unknown_state(self) -> None:
        # Killed after the atomic replace but before printing: the new file may
        # already be in place, so "nothing was written" would be a lie.
        self._stub_renderer(stdout="", status=3)

        result = self._run()

        self.assertEqual(result.returncode, 3)
        self.assertIn("may or may not have been rendered", result.stderr)
        self.assertIn(str(self.config), result.stderr)
        self.assertIn(".bak*", result.stderr)
        self.assertNotIn("was not modified", result.stderr)
        self.assertNotIn("no new configuration was written", result.stderr)

    def test_a_renderer_that_exits_zero_without_a_disposition_is_not_trusted(self) -> None:
        self._stub_renderer(stdout="", status=0)

        result = self._run()

        # Exit 0 without a result is still "unknown", and must not be reported as
        # success to cont-init either.
        self.assertEqual(result.returncode, 1)
        self.assertIn("may or may not have been rendered", result.stderr)
        self.assertNotIn("INFO: Rendered", result.stderr)

    def test_a_rendered_disposition_is_reported_as_success(self) -> None:
        self._stub_renderer(stdout=json.dumps({"disposition": "rendered", "backup": None}), status=0)

        result = self._run()

        self.assertEqual(result.returncode, 0)
        # Logs are on stderr even without bashio: stdout stays clean by design,
        # not because of the order the calls happen to run in.
        self.assertEqual(result.stdout, "")
        self.assertIn("INFO: Rendered", result.stderr)
        self.assertNotIn("may or may not", result.stderr)

    def test_a_status_that_contradicts_the_disposition_is_unknown(self) -> None:
        self._stub_renderer(
            stdout=json.dumps({"disposition": "rendered", "backup": None}), status=1
        )

        result = self._run()

        self.assertEqual(result.returncode, 1)
        self.assertIn("may or may not have been rendered", result.stderr)


if __name__ == "__main__":
    unittest.main()
