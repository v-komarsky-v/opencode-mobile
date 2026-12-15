"""Rendering of the global OpenCode config (`/data/home/.config/opencode/opencode.json`).

The renderer is what turns the add-on options into the file OpenCode reads on
start: the default model, the tool-permission policy, and the Home Assistant MCP
server.  These tests pin the three things that decide whether the result is safe
and idempotent:

* the *shape* OpenCode expects (``mcp.servers.<name>``, a ``remote`` server with
  ``oauth: false``), because a wrong key is silently ignored by the CLI;
* the things a re-render must not do — mutate the caller's mapping, drop keys a
  user added by hand, or leave a half-written file behind;
* the one string that must never be expanded: the Supervisor token stays the
  literal ``{env:SUPERVISOR_TOKEN}`` placeholder even when the environment holds
  a real value.

R7: ``opencode-mobile/app`` for the module under test, ``tests`` for a future
shared helper, under both the dotted and the discovered invocation.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "opencode-mobile" / "app"))
sys.path.insert(0, str(ROOT / "tests"))

# The module as well as its names: a test that pokes a private helper (the backup
# reservation) fails on its own when that helper is missing instead of turning the
# whole file into an ImportError.
import config_renderer  # noqa: E402
from config_renderer import (  # noqa: E402
    DEFAULT_MODEL,
    EXIT_UNUSABLE_CONFIG,
    EXIT_WRITE_FAILED,
    MCP_URL,
    ConfigError,
    load_json,
    main,
    render_config,
    write_json_atomic,
)

SCHEMA_URL = "https://opencode.ai/config.json"


def _parse_disposition(output: str) -> dict[str, Any]:
    """Parse the renderer's stdout: one JSON object ``{disposition, backup}``.

    The wrapper parses the same line, so the tests read it the same way.  Anything
    that is not a JSON object (empty output from a crashed renderer, argparse help
    text, a torn line) yields ``{}`` — the "unknown" case the tests assert on.
    """
    line = output.strip()
    if not line:
        return {}
    try:
        document = json.loads(line)
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


class TestRenderConfig(unittest.TestCase):
    def setUp(self) -> None:
        # The brief's tests use ``self.tmp``; make it a real directory that is
        # removed even when a test fails half-way through.
        tmpdir = tempfile.TemporaryDirectory(prefix="config-renderer-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = tmpdir.name

    def test_ask_permissions_and_defaults(self) -> None:
        cfg = render_config(None)
        self.assertEqual(cfg["model"], "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(cfg["permission"], {"edit": "ask", "bash": "ask", "webfetch": "allow"})
        self.assertEqual(cfg["mcp"]["servers"]["homeassistant"]["url"], "http://supervisor/core/api/mcp")
        self.assertFalse(cfg["mcp"]["servers"]["homeassistant"]["oauth"])
        self.assertEqual(
            cfg["mcp"]["servers"]["homeassistant"]["headers"]["Authorization"],
            "Bearer {env:SUPERVISOR_TOKEN}",
        )
        self.assertEqual(cfg["$schema"], "https://opencode.ai/config.json")

    def test_allow_permissions(self) -> None:
        self.assertEqual(
            render_config({"model": "x"}, permission_mode="allow")["permission"],
            {"edit": "allow", "bash": "allow"},
        )

    def test_user_keys_survive_merge(self) -> None:
        cfg = render_config({"theme": "dark", "mcp": {"servers": {"other": {"type": "local", "command": ["x"]}}}})
        self.assertEqual(cfg["theme"], "dark")
        self.assertIn("other", cfg["mcp"]["servers"])
        self.assertIn("homeassistant", cfg["mcp"]["servers"])

    def test_ha_mcp_disabled_keeps_custom_servers(self) -> None:
        cfg = render_config({"mcp": {"servers": {"other": {"type": "local", "command": ["x"]}}}}, enable_ha_mcp=False)
        self.assertNotIn("homeassistant", cfg["mcp"]["servers"])
        self.assertIn("other", cfg["mcp"]["servers"])

    def test_broken_json_is_backed_up(self) -> None:
        path = Path(self.tmp) / "opencode.json"
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(load_json(path), {})
        self.assertTrue(Path(str(path) + ".bak").exists())

    def test_write_is_atomic_and_private(self) -> None:
        path = Path(self.tmp) / "sub" / "opencode.json"
        write_json_atomic(path, {"a": 1})
        self.assertEqual(json.loads(path.read_text()), {"a": 1})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    # ------------------------------------------------------- invariants

    def test_constants_are_the_mandated_ones(self) -> None:
        self.assertEqual(DEFAULT_MODEL, "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(MCP_URL, "http://supervisor/core/api/mcp")

    def test_input_mapping_is_never_mutated(self) -> None:
        existing = {
            "mcp": {"servers": {"other": {"type": "local", "command": ["x"]}}},
            "permission": {"edit": "ask"},
        }
        snapshot = json.dumps(existing, sort_keys=True)

        cfg = render_config(existing, permission_mode="allow")
        self.assertIsNot(cfg, existing)
        self.assertEqual(json.dumps(existing, sort_keys=True), snapshot)
        self.assertIsNot(cfg["mcp"], existing["mcp"])
        self.assertIsNot(cfg["mcp"]["servers"], existing["mcp"]["servers"])

        render_config(existing, enable_ha_mcp=False)
        self.assertEqual(json.dumps(existing, sort_keys=True), snapshot)
        self.assertNotIn("homeassistant", existing["mcp"]["servers"])

    def test_user_model_survives_and_schema_is_always_the_mandated_one(self) -> None:
        cfg = render_config({"model": "anthropic/claude-sonnet-4", "$schema": "https://example.com/x"})
        self.assertEqual(cfg["model"], "anthropic/claude-sonnet-4")
        self.assertEqual(cfg["$schema"], SCHEMA_URL)

    def test_unusable_model_falls_back_to_the_default(self) -> None:
        for value in (None, "", "   ", 42, ["x"]):
            with self.subTest(model=value):
                self.assertEqual(render_config({"model": value})["model"], DEFAULT_MODEL)

    def test_disabling_the_ha_mcp_leaves_an_empty_servers_mapping(self) -> None:
        cfg = render_config(None, enable_ha_mcp=False)
        # The `mcp` object is kept: OpenCode reads it, and deleting it would also
        # drop a user's own keys on the next merge.
        self.assertEqual(cfg["mcp"], {"servers": {}})

    def test_a_non_mapping_mcp_section_is_replaced(self) -> None:
        for value in ("nope", [], 7, None):
            with self.subTest(mcp=value):
                cfg = render_config({"mcp": value})
                self.assertEqual(cfg["mcp"]["servers"]["homeassistant"]["url"], MCP_URL)

    def test_unknown_permission_mode_is_rejected(self) -> None:
        # A typo must not silently become "allow": that would grant edit/bash
        # without the prompt the user configured.
        for mode in ("", "allowed", "ASK ", None, "deny"):
            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    render_config(None, permission_mode=mode)


class TestLoadJson(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory(prefix="config-loader-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = tmpdir.name
        self.path = Path(self.tmp) / "opencode.json"

    def test_missing_file_returns_empty_and_creates_nothing(self) -> None:
        self.assertEqual(load_json(self.path), {})
        self.assertEqual(list(Path(self.tmp).iterdir()), [])

    def test_valid_mapping_is_returned_verbatim(self) -> None:
        self.path.write_text('{"theme": "dark"}', encoding="utf-8")
        self.assertEqual(load_json(self.path), {"theme": "dark"})
        self.assertEqual([p.name for p in Path(self.tmp).iterdir()], ["opencode.json"])

    def test_broken_json_is_renamed_not_deleted(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(load_json(self.path), {})
        backup = Path(str(self.path) + ".bak")
        self.assertEqual(backup.read_text(encoding="utf-8"), "{broken")
        # Renamed, not copied: the renderer is free to write a fresh file.
        self.assertFalse(self.path.exists())

    def test_non_mapping_document_is_quarantined(self) -> None:
        # A separate file per case: quarantine names are unique now, so reusing
        # one path would leave the earlier backup in place of the current one.
        for index, document in enumerate(("[1, 2]", '"text"', "42", "null")):
            with self.subTest(document=document):
                path = Path(self.tmp) / f"opencode-{index}.json"
                path.write_text(document, encoding="utf-8")
                self.assertEqual(load_json(path), {})
                backup = Path(str(path) + ".bak")
                self.assertTrue(backup.exists())
                self.assertEqual(backup.read_text(encoding="utf-8"), document)

    def test_non_utf8_file_is_quarantined(self) -> None:
        self.path.write_bytes(b"\xff\xfe{}")
        self.assertEqual(load_json(self.path), {})
        self.assertTrue(Path(str(self.path) + ".bak").exists())

    def test_an_existing_backup_is_never_overwritten(self) -> None:
        # A corrupt file must not destroy the only copy of the one it replaced:
        # the second quarantine takes the next free name.
        self.path.write_text("{first", encoding="utf-8")
        self.assertEqual(load_json(self.path), {})
        self.path.write_text("{second", encoding="utf-8")
        self.assertEqual(load_json(self.path), {})

        self.assertEqual(Path(str(self.path) + ".bak").read_text(encoding="utf-8"), "{first")
        self.assertEqual(Path(str(self.path) + ".bak.1").read_text(encoding="utf-8"), "{second")
        self.assertEqual(len(list(Path(self.tmp).iterdir())), 2)

    def test_an_unmovable_broken_file_aborts_instead_of_being_replaced(self) -> None:
        # If the unusable file cannot be moved aside there is no copy of it, so
        # rendering must stop rather than let the atomic replace destroy it.
        self.path.write_text("{broken", encoding="utf-8")
        with mock.patch("os.replace", side_effect=OSError("read-only file system")):
            with self.assertRaises(ConfigError) as ctx:
                load_json(self.path)
        self.assertIn(str(self.path), str(ctx.exception))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{broken")
        # The failed move must not leave its empty reservation behind, or a crash
        # would litter zero-byte `.bak` files that look like backups of nothing.
        self.assertEqual([p.name for p in Path(self.tmp).iterdir()], ["opencode.json"])

    @unittest.skipIf(
        os.geteuid() == 0,
        "root bypasses file permissions, so a 0o000 file stays readable and the abort path cannot trigger",
    )
    def test_an_unreadable_file_aborts_without_returning_empty(self) -> None:
        self.path.write_text('{"theme": "dark"}', encoding="utf-8")
        self.path.chmod(0o000)
        self.addCleanup(self.path.chmod, 0o600)

        with self.assertRaises(ConfigError) as ctx:
            load_json(self.path)
        message = str(ctx.exception)
        # The message names the path and the reason; no traceback is involved.
        self.assertIn(str(self.path), message)
        self.assertIn("cannot be read", message)
        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o000)

    def test_a_directory_in_place_of_the_file_aborts(self) -> None:
        # Same abort path as a permission error, but reproducible for any uid.
        self.path.mkdir()
        with self.assertRaises(ConfigError) as ctx:
            load_json(self.path)
        self.assertIn(str(self.path), str(ctx.exception))
        self.assertTrue(self.path.is_dir())

    def test_backup_names_keep_counting_up(self) -> None:
        for body in ("{a", "{b", "{c"):
            self.path.write_text(body, encoding="utf-8")
            load_json(self.path)
        self.assertEqual(
            sorted(p.name for p in Path(self.tmp).iterdir()),
            ["opencode.json.bak", "opencode.json.bak.1", "opencode.json.bak.2"],
        )
        self.assertEqual(Path(str(self.path) + ".bak.2").read_text(encoding="utf-8"), "{c")

    def test_exhausted_backup_names_fall_back_to_a_timestamp(self) -> None:
        # The sequence is bounded at ten names: `.bak`, `.bak.1` … `.bak.9`.
        attempts = 10
        self.path.write_text("{broken", encoding="utf-8")
        for index in range(attempts):
            name = self.path.name + ".bak" if index == 0 else f"{self.path.name}.bak.{index}"
            (Path(self.tmp) / name).write_text("occupied", encoding="utf-8")

        self.assertEqual(load_json(self.path), {})

        stamp = re.compile(
            r"^opencode\.json\.bak\.\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\.\d{6}(\.\d+)?$"
        )
        fallbacks = [p for p in Path(self.tmp).iterdir() if stamp.match(p.name)]
        self.assertEqual(len(fallbacks), 1, sorted(p.name for p in Path(self.tmp).iterdir()))
        self.assertEqual(fallbacks[0].read_text(encoding="utf-8"), "{broken")
        # None of the occupied names was touched, including the last one.
        for index in range(attempts):
            name = self.path.name + ".bak" if index == 0 else f"{self.path.name}.bak.{index}"
            self.assertEqual((Path(self.tmp) / name).read_text(encoding="utf-8"), "occupied")

    def test_exhausted_timestamp_collisions_fail_with_a_named_directory(self) -> None:
        # Ten sequential names and five variants of one timestamp are all taken:
        # the search must stop with an error naming the directory, not loop.
        self.path.write_text("{broken", encoding="utf-8")
        for index in range(10):
            name = self.path.name + ".bak" if index == 0 else f"{self.path.name}.bak.{index}"
            (Path(self.tmp) / name).write_text("occupied", encoding="utf-8")
        stamp = "2026-12-14T03-15-00.123456"
        base = f"{self.path.name}.bak.{stamp}"
        for index in range(5):
            name = base if index == 0 else f"{base}.{index}"
            (Path(self.tmp) / name).write_text("occupied", encoding="utf-8")

        fake_now = mock.Mock()
        fake_now.strftime.return_value = stamp
        with mock.patch.object(config_renderer, "datetime") as fake_datetime:
            fake_datetime.now.return_value = fake_now
            with self.assertRaises(ConfigError) as ctx:
                load_json(self.path)

        message = str(ctx.exception)
        self.assertIn(str(Path(self.tmp)), message, "the error must name the directory")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{broken")

    def test_backup_names_are_reserved_exclusively(self) -> None:
        reserve = getattr(config_renderer, "_reserve_backup", None)
        self.assertIsNotNone(
            reserve,
            "the backup name must be reserved atomically, not chosen with an existence check",
        )
        workers = 8
        barrier = threading.Barrier(workers)
        names: list[Path] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def reserve_one() -> None:
            try:
                barrier.wait(timeout=10)
                reserved = reserve(self.path)  # type: ignore[misc]
            except BaseException as exc:  # noqa: BLE001 - reported below
                with lock:
                    errors.append(exc)
                return
            with lock:
                names.append(reserved)

        threads = [threading.Thread(target=reserve_one) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(names), workers)
        self.assertEqual(len(set(names)), workers, "two renderers reserved the same backup name")
        for reserved in names:
            self.assertTrue(reserved.exists(), reserved)
            self.assertEqual(reserved.stat().st_size, 0)

    def test_concurrent_quarantines_keep_both_originals(self) -> None:
        """The destructive interleaving: a renderer that decided to quarantine while
        the file was still broken must not move the freshly rendered configuration
        over the backup the other renderer just made."""
        self.path.write_text("{broken", encoding="utf-8")
        blocked = threading.Event()
        release = threading.Event()
        real_replace = os.replace
        failures: list[BaseException] = []

        def slow_replace(src: object, dst: object) -> None:
            # Pause the stale renderer with its rename pending: that is the window
            # between choosing a name and moving onto it.
            if threading.current_thread().name == "stale-renderer" and not release.is_set():
                blocked.set()
                if not release.wait(timeout=10):
                    raise AssertionError("the stale renderer was never released")
            real_replace(src, dst)  # type: ignore[arg-type]

        def stale_renderer() -> None:
            try:
                with mock.patch("os.replace", side_effect=slow_replace):
                    load_json(self.path)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                failures.append(exc)

        thread = threading.Thread(target=stale_renderer, name="stale-renderer")
        thread.start()
        try:
            self.assertTrue(blocked.wait(timeout=10), "the stale renderer never reached its rename")
            # The other renderer quarantines what it finds and writes a new config,
            # using only the public entry points.
            write_json_atomic(self.path, render_config(load_json(self.path)))
        finally:
            release.set()
            thread.join(timeout=10)

        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])

        contents = {p.name: p.read_text(encoding="utf-8") for p in Path(self.tmp).iterdir()}
        backups = {name: text for name, text in contents.items() if ".bak" in name}
        self.assertEqual(len(backups), 2, sorted(contents))
        # Both versions survive, in distinct files: the broken original and the
        # configuration that was rendered after it.
        self.assertIn("{broken", backups.values(), f"a backup was destroyed: {sorted(contents)}")
        self.assertEqual(
            sum(1 for text in backups.values() if '"$schema"' in text),
            1,
            sorted(contents),
        )


class TestWriteJsonAtomic(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory(prefix="config-writer-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = tmpdir.name
        self.path = Path(self.tmp) / "nested" / "opencode.json"

    def test_creates_parent_directories_and_leaves_one_file(self) -> None:
        write_json_atomic(self.path, {"a": 1, "b": [2]})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"a": 1, "b": [2]})
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["opencode.json"])

    def test_mode_is_0600_from_creation_not_chmod_after_write(self) -> None:
        # With a permissive umask a plain open() would produce 0666; only a mode
        # passed to os.open (or a chmod) yields 0600.  The brief requires the
        # descriptor itself to be created private.
        previous = os.umask(0)
        try:
            write_json_atomic(self.path, {"a": 1})
        finally:
            os.umask(previous)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_replaces_an_existing_more_permissive_file(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"old": true}', encoding="utf-8")
        self.path.chmod(0o644)

        write_json_atomic(self.path, {"new": True})

        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"new": True})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_a_failed_replace_leaves_no_temporary_file(self) -> None:
        with mock.patch("os.replace", side_effect=OSError("no space left on device")):
            with self.assertRaises(OSError):
                write_json_atomic(self.path, {"a": 1})
        # Neither a half-written target nor a leftover `.opencode.json.*.tmp`.
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_a_failed_write_leaves_no_temporary_file(self) -> None:
        with mock.patch("os.fdopen", side_effect=OSError("bad descriptor")):
            with self.assertRaises(OSError):
                write_json_atomic(self.path, {"a": 1})
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_the_temporary_file_lives_next_to_the_target(self) -> None:
        seen: list[Path] = []
        real_replace = os.replace

        def spy(src: object, dst: object) -> None:
            seen.append(Path(src))  # type: ignore[arg-type]
            real_replace(src, dst)  # type: ignore[arg-type]

        with mock.patch("os.replace", side_effect=spy):
            write_json_atomic(self.path, {"a": 1})

        self.assertEqual(len(seen), 1)
        # Same directory: a rename across filesystems is not atomic and would
        # raise EXDEV inside the container.
        self.assertEqual(seen[0].parent, self.path.parent)
        self.assertNotEqual(seen[0], self.path)


class TestMain(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory(prefix="config-main-")
        self.addCleanup(tmpdir.cleanup)
        self.tmp = tmpdir.name
        self.path = Path(self.tmp) / "opencode.json"

    def _run(self, argv: list[str]) -> tuple[int, dict[str, str]]:
        """Run `main`, returning ``(exit_code, parsed_disposition)``.

        stdout is where the disposition line lives; stderr carries argparse usage
        text and log lines, which would only make the test output noisy.
        """
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, _parse_disposition(out.getvalue())

    def test_renders_a_file_and_returns_zero(self) -> None:
        code = main(["--path", str(self.path), "--permission-mode", "allow", "--ha-mcp", "false"])
        self.assertEqual(code, 0)
        cfg = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["permission"], {"edit": "allow", "bash": "allow"})
        self.assertNotIn("homeassistant", cfg["mcp"]["servers"])
        self.assertEqual(cfg["model"], DEFAULT_MODEL)

    def test_a_second_run_keeps_the_first_run_idempotent(self) -> None:
        self.assertEqual(main(["--path", str(self.path)]), 0)
        first = self.path.read_text(encoding="utf-8")
        self.assertEqual(main(["--path", str(self.path)]), 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), first)

    def test_a_broken_existing_file_is_backed_up_before_the_new_one(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(main(["--path", str(self.path)]), 0)
        self.assertTrue(Path(str(self.path) + ".bak").exists())
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["$schema"], SCHEMA_URL)

    def test_supervisor_token_is_never_expanded(self) -> None:
        with mock.patch.dict(os.environ, {"SUPERVISOR_TOKEN": "sk-live-supervisor-secret"}):
            self.assertEqual(main(["--path", str(self.path), "--ha-mcp", "true"]), 0)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("Bearer {env:SUPERVISOR_TOKEN}", text)
        # The add-on runs with the real token in its environment; it must not be
        # baked into a file that outlives the boot.
        self.assertNotIn("sk-live-supervisor-secret", text)

    @unittest.skipIf(
        os.geteuid() == 0,
        "root bypasses file permissions, so a 0o000 file stays readable and the abort path cannot trigger",
    )
    def test_an_unreadable_config_aborts_and_is_left_untouched(self) -> None:
        original = '{"theme": "dark", "model": "anthropic/claude"}'
        self.path.write_text(original, encoding="utf-8")
        self.path.chmod(0o000)
        try:
            self.assertEqual(main(["--path", str(self.path)]), EXIT_UNUSABLE_CONFIG)
            # Nothing was written and nothing was renamed.
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o000)
            self.assertEqual(sorted(p.name for p in Path(self.tmp).iterdir()), ["opencode.json"])
        finally:
            self.path.chmod(0o600)
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

    def test_a_directory_in_place_of_the_config_aborts_with_the_unusable_code(self) -> None:
        self.path.mkdir()
        self.assertEqual(main(["--path", str(self.path)]), EXIT_UNUSABLE_CONFIG)
        self.assertTrue(self.path.is_dir())
        self.assertEqual(list(self.path.iterdir()), [])

    def test_a_quarantine_that_fails_aborts_with_the_unusable_code(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        with mock.patch("os.replace", side_effect=OSError("read-only file system")):
            self.assertEqual(main(["--path", str(self.path)]), EXIT_UNUSABLE_CONFIG)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{broken")

    # ------------------------------------------------------- dispositions

    def test_success_reports_the_rendered_disposition(self) -> None:
        code, what = self._run(["--path", str(self.path)])
        self.assertEqual(code, 0)
        self.assertEqual(what, {"disposition": "rendered", "backup": None})

    def test_success_after_quarantine_names_the_backup(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        code, what = self._run(["--path", str(self.path)])
        self.assertEqual(code, 0)
        self.assertEqual(
            what, {"disposition": "rendered-after-quarantine", "backup": str(self.path) + ".bak"}
        )
        self.assertEqual(Path(what["backup"]).read_text(encoding="utf-8"), "{broken")

    def test_a_write_failure_after_quarantine_reports_the_backup(self) -> None:
        # Quarantine succeeded, so the old file is no longer at the target: saying
        # it was "left unchanged" would be wrong, and the operator needs its path.
        self.path.write_text("{broken", encoding="utf-8")
        real_replace = os.replace

        def flaky(src: object, dst: object) -> None:
            if Path(dst) == self.path:
                raise OSError("no space left on device")
            real_replace(src, dst)  # type: ignore[arg-type]

        with mock.patch("os.replace", side_effect=flaky):
            code, what = self._run(["--path", str(self.path)])

        self.assertEqual(code, EXIT_WRITE_FAILED)
        self.assertEqual(
            what, {"disposition": "failed-after-quarantine", "backup": str(self.path) + ".bak"}
        )
        self.assertEqual(Path(what["backup"]).read_text(encoding="utf-8"), "{broken")
        # The reservation became the backup: no empty `.bak` left over, no
        # half-written target, no `.tmp`.
        self.assertFalse(self.path.exists())
        self.assertEqual(sorted(p.name for p in Path(self.tmp).iterdir()), ["opencode.json.bak"])

    def test_an_unusable_config_reports_failed_untouched(self) -> None:
        self.path.mkdir()
        code, what = self._run(["--path", str(self.path)])
        self.assertEqual(code, EXIT_UNUSABLE_CONFIG)
        self.assertEqual(what, {"disposition": "failed-untouched", "backup": None})
        self.assertTrue(self.path.is_dir())

    def test_bad_input_reports_failed_untouched(self) -> None:
        code, what = self._run(["--path", str(self.path), "--ha-mcp", "maybe"])
        self.assertEqual(code, 2)
        self.assertEqual(what, {"disposition": "failed-untouched", "backup": None})
        self.assertFalse(self.path.exists())

    def test_help_prints_no_disposition(self) -> None:
        code, what = self._run(["--help"])
        self.assertEqual(code, 0)
        self.assertEqual(what, {})

    def test_the_disposition_is_one_json_object_on_stdout(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main(["--path", str(self.path)]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, out.getvalue())
        self.assertEqual(json.loads(lines[0]), {"disposition": "rendered", "backup": None})
        # Nothing else on stdout: a log line there would corrupt the contract.
        self.assertNotIn("rendered", lines[0].replace('"rendered"', ""))

    def test_awkward_backup_paths_survive_the_json_line(self) -> None:
        # The path is data: a space, a quote or a leading dash must come back out
        # of the JSON exactly as it went in.
        for label, name in (
            ("space", "with space"),
            ("single quote", "with'quote"),
            ("leading dash", "-with-dash"),
        ):
            with self.subTest(shape=label):
                odd = Path(self.tmp) / name
                odd.mkdir()
                path = odd / "opencode.json"
                path.write_text("{broken", encoding="utf-8")
                self.addCleanup(path.unlink, missing_ok=True)

                code, what = self._run(["--path", str(path)])

                self.assertEqual(code, 0)
                self.assertEqual(
                    what,
                    {"disposition": "rendered-after-quarantine", "backup": str(path) + ".bak"},
                )
                self.assertTrue(Path(what["backup"]).exists())

    def test_a_backup_path_with_a_newline_survives_the_json_line(self) -> None:
        odd = Path(self.tmp) / "with\nnewline"
        try:
            odd.mkdir()
        except (OSError, ValueError):
            self.skipTest("this filesystem rejects a newline in a directory name")
        path = odd / "opencode.json"
        path.write_text("{broken", encoding="utf-8")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main(["--path", str(path)]), 0)

        # A newline in the path must not turn the one-line contract into two: the
        # JSON encoder escapes it.
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, out.getvalue())
        what = json.loads(lines[0])
        self.assertEqual(
            what,
            {"disposition": "rendered-after-quarantine", "backup": str(path) + ".bak"},
        )
        self.assertIn("\n", what["backup"])
        self.assertTrue(Path(what["backup"]).exists())

    def test_bad_input_returns_non_zero_and_writes_nothing(self) -> None:
        for argv in (
            ["--path", str(self.path), "--ha-mcp", "maybe"],
            ["--path", str(self.path), "--ha-mcp", ""],
            ["--path", str(self.path), "--permission-mode", "sometimes"],
            ["--permission-mode", "ask"],
            ["--path", str(self.path), "--unknown-flag"],
        ):
            with self.subTest(argv=argv):
                self.assertNotEqual(main(argv), 0)
                self.assertFalse(self.path.exists())

    def test_ha_mcp_flag_parsing(self) -> None:
        accepted = {
            "true": True,
            "TRUE": True,
            "True": True,
            "1": True,
            "yes": True,
            "YES": True,
            "false": False,
            "FALSE": False,
            "False": False,
            "0": False,
            "no": False,
            "NO": False,
        }
        for value, enabled in accepted.items():
            with self.subTest(value=value):
                self.path.unlink(missing_ok=True)
                self.assertEqual(main(["--path", str(self.path), "--ha-mcp", value]), 0)
                cfg = json.loads(self.path.read_text(encoding="utf-8"))
                self.assertEqual("homeassistant" in cfg["mcp"]["servers"], enabled)

        # A typo is a user asking for something; guessing it would either wire an
        # MCP the user disabled or silently drop the one they enabled.
        for value in ("maybe", "on", "off", "2", "truee", "-1"):
            with self.subTest(rejected=value):
                self.path.unlink(missing_ok=True)
                self.assertNotEqual(main(["--path", str(self.path), "--ha-mcp", value]), 0)
                self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
