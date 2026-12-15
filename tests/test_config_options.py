"""Session metadata tests: models, modes and effort come from ``configOptions``.

OpenCode reports the session's selectors as a ``configOptions`` array
(``model``, ``effort``, ``mode``) rather than the donor's ``modes`` /
``thought_level`` / turbo fiction.  These tests drive the real stdio fake agent
and assert both what the client keeps in its snapshot and what it puts on the
wire when the UI changes a selector.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# ``opencode-mobile/app`` for the module under test, ``tests`` so that
# ``from fake_acp import ...`` works both under
# ``python -m unittest discover -s tests`` and ``python -m unittest
# tests.test_config_options`` (the dotted form does not put ``tests/`` on
# sys.path).
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

from acp_client import ACPClient  # noqa: E402
from fake_acp import make_fake_acp  # noqa: E402

APP_JS = ROOT / "opencode-mobile" / "app" / "static" / "app.js"

# Runs the shipped selector helpers in Node with a tiny fake DOM: no browser,
# no duplicated logic, and the source under test is the real `app.js`.
_SELECT_HARNESS = r"""
const vm = require("vm");
const fnSrc = __FN__;
const ctx = { document: { createElement: () => ({}) } };
vm.createContext(ctx);
const api = vm.runInContext(
  fnSrc + "\n;({ selectedOption: typeof selectedOption === 'undefined' ? null : selectedOption, modeSelector: typeof modeSelector === 'undefined' ? null : modeSelector, populateSelect });",
  ctx
);
const cases = __CASES__;
function makeSelect() {
  return {
    innerHTML: "stale",
    disabled: false,
    children: [],
    appendChild(el) { this.children.push(el); },
  };
}
function snap(select) {
  return {
    disabled: select.disabled,
    cleared: select.innerHTML === "",
    options: select.children.map((option) => ({
      hasValue: Object.prototype.hasOwnProperty.call(option, "value"),
      value: Object.prototype.hasOwnProperty.call(option, "value") ? option.value : null,
      text: option.textContent,
      selected: Boolean(option.selected),
      disabled: Boolean(option.disabled),
    })),
  };
}
const out = cases.map((c) => {
  // A case either drives the select directly, or resolves the mode selector
  // from `configOptions` + the legacy `state.modes` snapshot first.
  let options = c.options;
  let current = c.missing ? undefined : c.currentValue;
  if (c.configOptions) {
    const resolved = api.modeSelector(c.configOptions, c.legacyModes || {});
    options = resolved.options;
    current = resolved.value;
  }
  const select = makeSelect();
  api.populateSelect(select, options, current);
  const match = api.selectedOption ? api.selectedOption(options, current) : "no-helper";
  return {
    name: c.name,
    select: snap(select),
    match: match && match.value !== undefined ? match.value : null,
    pill: match && typeof match === "object" ? match.name : "default",
  };
});
console.log(JSON.stringify(out));
"""


def _extract_js_function(source: str, name: str) -> str | None:
    """Return ``function name(...) { ... }`` from ``source``, or None if absent."""
    start = source.find(f"function {name}(")
    if start < 0:
        return None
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


class TestDeriveMetadata(unittest.IsolatedAsyncioTestCase):
    async def test_modes_and_models_from_config_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env = make_fake_acp(Path(tmp))
            client = ACPClient(cwd=tmp, command=cmd, env=env)
            await client.start()
            await client.new_session()
            snap = client.snapshot()
            self.assertEqual(snap["modes"]["currentModeId"], "build")
            self.assertEqual(
                [m["id"] for m in snap["modes"]["availableModes"]], ["build", "plan"]
            )
            self.assertEqual(snap["models"]["currentModelId"], "opencode/deepseek-v4.1-flash-free")
            self.assertEqual(snap["models"]["availableModels"][0]["id"], "opencode/deepseek-v4.1-flash-free")
            await client.stop()

    async def test_model_without_effort_has_no_effort_option(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env = make_fake_acp(Path(tmp), mode="no_effort")
            client = ACPClient(cwd=tmp, command=cmd, env=env)
            await client.start()
            await client.new_session()
            snap = client.snapshot()
            ids = [o["id"] for o in snap["configOptions"]]
            self.assertNotIn("effort", ids)
            # A missing effort selector must not take the other selectors down.
            self.assertEqual(snap["modes"]["currentModeId"], "build")
            self.assertEqual(snap["models"]["currentModelId"], "opencode/deepseek-v4.1-flash-free")
            await client.stop()

    async def test_set_config_updates_options_and_broadcasts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env = make_fake_acp(Path(tmp))
            client = ACPClient(cwd=tmp, command=cmd, env=env)
            events: list[dict] = []

            async def collect(event: dict) -> None:
                events.append(event)

            client.subscribe(collect)
            await client.start()
            await client.new_session()
            await client.set_config_option("model", "opencode/other-free")
            self.assertTrue(any(e["type"] == "config_update" for e in events))
            self.assertEqual(client.snapshot()["models"]["currentModelId"], "opencode/other-free")
            await client.stop()

    async def test_set_mode_uses_config_option(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env = make_fake_acp(Path(tmp))
            client = ACPClient(cwd=tmp, command=cmd, env=env)
            await client.start()
            await client.new_session()
            await client.set_mode("plan")
            record = json.loads((Path(tmp) / "session_set_config_option.json").read_text())
            self.assertEqual(record["configId"], "mode")
            self.assertEqual(record["value"], "plan")
            self.assertEqual(client.snapshot()["modes"]["currentModeId"], "plan")
            await client.stop()

    async def test_usage_update_reaches_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env = make_fake_acp(Path(tmp))
            client = ACPClient(cwd=tmp, command=cmd, env=env)
            usage_seen = asyncio.Event()

            async def collect(event: dict) -> None:
                if event.get("type") == "usage_update":
                    usage_seen.set()

            client.subscribe(collect)
            await client.start()
            await client.new_session()
            await client.send_prompt("hi")
            # `send_prompt` starts the turn in the background, so wait for the
            # agent's `usage_update` rather than racing it.
            await asyncio.wait_for(usage_seen.wait(), timeout=5)
            self.assertEqual(client.snapshot()["usage"]["used"], 1200)
            self.assertEqual(client.snapshot()["usage"]["size"], 200000)
            self.assertEqual(client.snapshot()["usage"]["cost"], 0.0012)
            await client.stop()


class TestDeriveHelpers(unittest.TestCase):
    """The derivation helpers must be total: the client calls them on every reply."""

    def test_empty_option_list_yields_empty_shapes(self) -> None:
        self.assertEqual(
            ACPClient._derive_modes([]),
            {"currentModeId": "", "availableModes": []},
        )
        self.assertEqual(
            ACPClient._derive_models([]),
            {"currentModelId": "", "availableModels": []},
        )

    def test_option_without_options_key_keeps_current_value(self) -> None:
        self.assertEqual(
            ACPClient._derive_modes([{"id": "mode", "currentValue": "build"}]),
            {"currentModeId": "build", "availableModes": []},
        )

    def test_malformed_entries_are_skipped(self) -> None:
        self.assertEqual(
            ACPClient._derive_models(
                [None, "model", {"id": "model", "options": [None, {"name": "No value"}]}]
            ),
            {"currentModelId": "", "availableModels": []},
        )

    def test_missing_current_value_yields_empty_selector(self) -> None:
        """A selector with no current value must not offer its choices.

        Rendering the first choice as selected would be a lie: the UI would then
        write a value the user never picked back to the agent.
        """
        for current in ({}, {"currentValue": None}, {"currentValue": ""}):
            mode_opt = {
                "id": "mode",
                "options": [{"value": "build", "name": "Build"}],
                **current,
            }
            model_opt = {
                "id": "model",
                "options": [{"value": "opencode/grok-code", "name": "Grok Code"}],
                **current,
            }
            self.assertEqual(
                ACPClient._derive_modes([mode_opt]),
                {"currentModeId": "", "availableModes": []},
                current,
            )
            self.assertEqual(
                ACPClient._derive_models([model_opt]),
                {"currentModelId": "", "availableModels": []},
                current,
            )


class TestFrontendHasNoTurboState(unittest.TestCase):
    """Global constraint: turbo is gone from the UI, not just from the snapshot.

    The turbo state only ever lived in the frontend, so the requirement is a
    source-level one: no token, no dead style rule.
    """

    def test_frontend_sources_mention_no_turbo(self) -> None:
        for rel in (
            "opencode-mobile/app/static/app.js",
            "opencode-mobile/app/static/style.css",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?i)turbo", f"{rel} still mentions turbo")


class TestSelectPlaceholder(unittest.TestCase):
    """A select must never imply a choice the agent did not report.

    `configOptions` can carry an `options` list without a usable
    `currentValue`; the browser would then render the first entry as selected
    while the matching pill stayed neutral.  These tests run the shipped
    `selectedOption` / `populateSelect` functions in Node with a fake DOM.
    """

    MODE_OPTIONS = [
        {"value": "build", "name": "Build"},
        {"value": "plan", "name": "Plan"},
    ]

    def _cases(self) -> list[dict]:
        return [
            {"name": "matching", "options": self.MODE_OPTIONS, "currentValue": "build"},
            {"name": "missing", "options": self.MODE_OPTIONS, "missing": True},
            {"name": "null", "options": self.MODE_OPTIONS, "currentValue": None},
            {"name": "empty", "options": self.MODE_OPTIONS, "currentValue": ""},
            {"name": "unknown", "options": self.MODE_OPTIONS, "currentValue": "retired"},
            {"name": "no-options", "options": [], "currentValue": "build"},
        ]

    def _run(self, cases: list[dict]) -> dict[str, dict]:
        source = APP_JS.read_text(encoding="utf-8")
        functions = [
            fn
            for fn in (
                _extract_js_function(source, "selectedOption"),
                _extract_js_function(source, "modeSelector"),
                _extract_js_function(source, "populateSelect"),
            )
            if fn
        ]
        self.assertTrue(functions, "populateSelect not found in app.js")
        script = _SELECT_HARNESS.replace("__FN__", json.dumps("\n".join(functions))).replace(
            "__CASES__", json.dumps(cases)
        )
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return {item["name"]: item for item in json.loads(proc.stdout)}

    def test_unset_or_unknown_current_value_shows_disabled_placeholder(self) -> None:
        results = self._run(self._cases())

        matching = results["matching"]["select"]
        self.assertFalse(matching["disabled"])
        self.assertEqual([o["value"] for o in matching["options"]], ["build", "plan"])
        self.assertEqual([o["value"] for o in matching["options"] if o["selected"]], ["build"])

        for name in ("missing", "null", "empty", "unknown"):
            select = results[name]["select"]
            self.assertFalse(select["disabled"], name)
            self.assertEqual(
                select["options"][0],
                {"hasValue": True, "value": "", "text": "—", "selected": True, "disabled": True},
                name,
            )
            real = select["options"][1:]
            self.assertEqual([o["value"] for o in real], ["build", "plan"], name)
            self.assertFalse(any(o["selected"] for o in real), name)

        empty = results["no-options"]["select"]
        self.assertTrue(empty["disabled"], "models without effort must keep the select disabled")
        self.assertEqual(len(empty["options"]), 1)
        self.assertEqual(empty["options"][0]["text"], "—")
        self.assertFalse(empty["options"][0]["hasValue"])

    def test_pill_resolution_returns_nothing_for_an_unset_value(self) -> None:
        source = APP_JS.read_text(encoding="utf-8")
        self.assertIsNotNone(
            _extract_js_function(source, "selectedOption"),
            "renderControls must resolve the pill through selectedOption",
        )
        results = self._run(self._cases())
        self.assertEqual(results["matching"]["match"], "build")
        for name in ("missing", "null", "empty", "unknown", "no-options"):
            self.assertIsNone(results[name]["match"], name)

    def test_render_controls_keeps_pill_neutral_and_legacy_mode_path(self) -> None:
        source = APP_JS.read_text(encoding="utf-8")
        # Both inputs must reach the resolver: config options (authoritative when
        # present) and the legacy `state.modes` snapshot (only used without one).
        self.assertIn(
            "modeSelector(state.configOptions, state.modes)",
            source,
            "renderControls must resolve the mode through modeSelector",
        )
        # With no match the pill stays neutral instead of naming an unpicked mode.
        self.assertIn(
            'els.pillMode.textContent = activeModeObj ? activeModeObj.name : "default";',
            source,
            "mode pill lost its neutral fallback",
        )

    def test_mode_option_is_the_only_source_of_truth(self) -> None:
        results = self._run(
            [
                {
                    "name": "mode-option-without-current",
                    "configOptions": [
                        {
                            "id": "mode",
                            "name": "Mode",
                            "options": [
                                {"value": "build", "name": "Build"},
                                {"value": "plan", "name": "Plan"},
                            ],
                        }
                    ],
                    # Stale snapshot: `config_update` does not refresh state.modes.
                    "legacyModes": {
                        "currentModeId": "plan",
                        "availableModes": [{"id": "plan", "name": "Plan"}],
                    },
                },
                {
                    "name": "legacy-agent",
                    "configOptions": [],
                    "legacyModes": {
                        "currentModeId": "plan",
                        "availableModes": [
                            {"id": "build", "name": "Build"},
                            {"id": "plan", "name": "Plan"},
                        ],
                    },
                },
            ]
        )

        # A `mode` option exists, so its missing currentValue must win over the
        # stale legacy snapshot: placeholder, enabled select, neutral pill.
        stale = results["mode-option-without-current"]
        self.assertFalse(stale["select"]["disabled"])
        self.assertEqual(
            stale["select"]["options"][0],
            {"hasValue": True, "value": "", "text": "—", "selected": True, "disabled": True},
        )
        self.assertEqual(
            [o["value"] for o in stale["select"]["options"][1:]], ["build", "plan"]
        )
        self.assertFalse(any(o["selected"] for o in stale["select"]["options"][1:]))
        self.assertIsNone(stale["match"])
        self.assertEqual(stale["pill"], "default")

        # No `mode` option: the legacy agent still supplies list and current value.
        legacy = results["legacy-agent"]
        self.assertFalse(legacy["select"]["disabled"])
        self.assertEqual(
            [o["value"] for o in legacy["select"]["options"]], ["build", "plan"]
        )
        self.assertEqual(
            [o["value"] for o in legacy["select"]["options"] if o["selected"]], ["plan"]
        )
        self.assertEqual(legacy["match"], "plan")
        self.assertEqual(legacy["pill"], "Plan")
