import base64
import contextlib
import io
import os
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.binary_files import is_binary_file, is_image_file
from tokensafe.format_parsers.blender import BlenderLogReducer
from tokensafe.metrics import MetricsTracker
from tokensafe.output_fold import fold_lines
from tokensafe.secret_redactor import SecretRedactor


class TestBinaryGuard(unittest.TestCase):
    def test_extensions_and_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = os.path.join(tmp, "shot.png")
            blend = os.path.join(tmp, "scene.blend")
            code = os.path.join(tmp, "app.py")
            gltf = os.path.join(tmp, "scene.gltf")
            for path, data in (
                (png, b"\x89PNG\r\n\x1a\n" + b"0" * 64),
                (blend, b"BLENDER" + b"\x00" * 64),
                (code, b"print('hi')\n"),
                (gltf, b'{"asset":{"version":"2.0"}}'),
            ):
                with open(path, "wb") as handle:
                    handle.write(data)
            self.assertTrue(is_image_file(png))
            self.assertTrue(is_binary_file(png))
            self.assertTrue(is_binary_file(blend))
            self.assertFalse(is_binary_file(code))
            self.assertFalse(is_binary_file(gltf))

    def test_extensionless_nul_is_binary(self):
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(b"abc\x00def")
            path = handle.name
        try:
            self.assertTrue(is_binary_file(path))
        finally:
            os.remove(path)


class TestBlenderLogReducer(unittest.TestCase):
    def test_folds_progress_and_surfaces_traceback(self):
        raw = "\n".join(
            [f"Fra:{i} Mem:1.0M | Time:00:00.10 | Remaining:00:01.00" for i in range(100)]
            + [
                "Saved: '/tmp/frame_1.png'",
                "Saved: '/tmp/frame_2.png'",
                "Traceback (most recent call last):",
                '  File "script.py", line 12, in <module>',
                "TypeError: enum \"FOG_GLOW\" not found",
                "Blender quit",
            ]
        )
        compacted, was_reduced = BlenderLogReducer.reduce(raw, 0)
        self.assertTrue(was_reduced)
        self.assertIn("blender: FAILED", compacted)
        self.assertIn("TypeError", compacted)
        self.assertIn("Traceback", compacted)
        self.assertNotIn("Fra:99", compacted)
        self.assertLess(len(compacted), len(raw))

    def test_success_verdict(self):
        raw = "Fra:1 Mem:1.0M | Time:00:00.10\nSaved: '/tmp/a.png'\nBlender quit"
        compacted, was_reduced = BlenderLogReducer.reduce(raw, 0)
        self.assertTrue(was_reduced)
        self.assertIn("OK", compacted)
        self.assertIn("1 frames", compacted)


class TestOutputFold(unittest.TestCase):
    def test_keeps_middle_error(self):
        lines = [f"line {i}" for i in range(100)]
        lines[50] = "ERROR: the thing broke"
        folded = fold_lines(lines)
        self.assertIn("ERROR: the thing broke", folded)
        self.assertLessEqual(len(folded), 40)
        self.assertTrue(any("omitted" in line for line in folded))

    def test_short_output_unchanged(self):
        lines = ["a", "b", "c"]
        self.assertEqual(fold_lines(lines), lines)


class TestMetricsInvalidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.tracker = MetricsTracker(db_path=self.tmp.name)

    def tearDown(self):
        self.tracker.close()
        for suffix in ("",):
            path = self.tmp.name + suffix
            if os.path.exists(path):
                os.remove(path)
        for name in os.listdir(os.path.dirname(self.tmp.name) or "."):
            if name.startswith(os.path.basename(self.tmp.name) + ".bak-"):
                try:
                    os.remove(os.path.join(os.path.dirname(self.tmp.name) or ".", name))
                except OSError:
                    pass

    def test_invalidates_only_matching_extension(self):
        self.tracker.record_event("s", "TOOL_READ", 100, 0, details={"target_file": "shot.png"})
        self.tracker.record_event("s", "TOOL_READ", 50, 0, details={"target_file": "app.py"})
        before = self.tracker.get_summary()["total_saved_tokens_measured"]
        result = self.tracker.invalidate_events(extensions=[".png"], dry_run=False)
        self.assertEqual(result["matched_events"], 1)
        after = self.tracker.get_summary()
        self.assertEqual(after["total_saved_tokens_measured"], before - 100)
        self.assertEqual(after["invalid_events"], 1)
        self.assertEqual(self.tracker.get_summary()["total_saved_tokens_measured"], 50)

    def test_turn_footer_excludes_invalid(self):
        self.tracker.record_event("convA", "TURN_START", 0, 0, {"root": os.getcwd()})
        self.tracker.record_event("convA", "TOOL_READ", 100, 0, details={"target_file": "shot.png"})
        self.tracker.record_event("mcp:x", "TOOL_CALL", 0, 0, {"tool": "apply_edits"})
        self.tracker.invalidate_events(extensions=[".png"], dry_run=False)
        turn = self.tracker.get_turn_summary(root=os.getcwd(), session_id="mcp:x")
        self.assertEqual(turn["saved_tokens"], 0)
        self.assertNotIn("+100", turn["footer"])


class TestSecretRedaction(unittest.TestCase):
    def test_context7_and_github(self):
        text = '{"CONTEXT7_API_KEY": "ctx7sk-abcdefghijklmnop123456", "GH": "ghp_' + "a" * 36 + '"}'
        out = SecretRedactor.redact_text(text)
        out = out[0] if isinstance(out, tuple) else out
        self.assertNotIn("ctx7sk-abcdefghijklmnop123456", out)
        self.assertNotIn("ghp_" + "a" * 36, out)
        self.assertIn("CONTEXT7_API_KEY", out)


class TestBlenderWrapProfile(unittest.TestCase):
    def test_traceback_flips_exit_code(self):
        from tokensafe.cli import _run_wrapped_command

        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as handle:
            handle.write(
                "print('Fra:1 Mem:1.0M | Time:00:00.10')\n"
                "print(\"Saved: '/tmp/a.png'\")\n"
                "print('Traceback (most recent call last):')\n"
                "print('  File \"x.py\", line 1, in <module>')\n"
                "print('TypeError: boom')\n"
            )
            script = handle.name
        try:
            cmd = f"{shlex.quote(sys.executable)} {shlex.quote(script)}"
            buf = io.StringIO()
            with patch.dict(os.environ, {"TOKENSAFE_BLENDER_STRICT_RC": "1"}):
                with contextlib.redirect_stdout(buf):
                    rc = _run_wrapped_command(cmd, profile="blender")
            out = buf.getvalue()
            self.assertEqual(rc, 1)
            self.assertIn("blender: FAILED", out)
            self.assertIn("TypeError", out)
        finally:
            os.remove(script)


class TestReadDedupeAfterEdit(unittest.TestCase):
    def setUp(self):
        from tokensafe import mcp_server
        self.mcp = mcp_server
        mcp_server._LAST_READ_WINDOWS.clear()
        mcp_server._READ_SNAPSHOTS.clear()

    def tearDown(self):
        self.mcp._LAST_READ_WINDOWS.clear()
        self.mcp._READ_SNAPSHOTS.clear()

    def test_changed_file_is_not_already_delivered(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.py")
            lines = [f"line {i}" for i in range(1, 201)]
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            self.mcp._remember_read_window(path, 10, 50)
            covered, _ = self.mcp._slice_coverage(path, 10, 50)
            self.assertEqual(covered, [(10, 50)])
            lines[19] = "line 20 changed"
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            covered, _ = self.mcp._slice_coverage(path, 10, 50)
            self.assertEqual(covered, [])


class TestImagePolicy(unittest.TestCase):
    def test_first_read_original_then_512(self):
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "pre_tool_use_test", os.path.join(root, "hooks", "pre_tool_use.py")
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "shot.png")
            with open(path, "wb") as handle:
                handle.write(base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                ))
            self.assertEqual(module._image_read_edge(path, "conv-test"), 1024)
            self.assertEqual(module._image_read_edge(path, "conv-test"), 512)


class TestMCPProxyBlender(unittest.TestCase):
    def test_fold_tool_text_uses_blender_reducer(self):
        from tokensafe.mcp_proxy import fold_tool_text
        raw = "\n".join(
            [f"Fra:{i} Mem:1.0M | Time:00:00.10" for i in range(80)]
            + ["Saved: '/tmp/a.png'", "Blender quit"]
        )
        folded, was_folded = fold_tool_text(raw, "look")
        self.assertTrue(was_folded)
        self.assertIn("blender:", folded)
        self.assertNotIn("Fra:79", folded)


class TestMCPImageDedupe(unittest.TestCase):
    def test_repeated_image_returns_pointer(self):
        from tokensafe import mcp_server
        mcp_server._IMAGE_DELIVERED.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "shot.png")
            with open(path, "wb") as handle:
                handle.write(base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                ))
            first = mcp_server._render_image_peek(path, {"include_image": True}, None)
            self.assertTrue(any(p.get("type") == "image" for p in first["content"]))
            second = mcp_server._render_image_peek(path, {"include_image": True}, None)
            self.assertIn("already delivered", second["content"][0]["text"])
            third = mcp_server._render_image_peek(
                path, {"include_image": True, "force_full": True}, None
            )
            self.assertTrue(any(p.get("type") == "image" for p in third["content"]))
        mcp_server._IMAGE_DELIVERED.clear()


if __name__ == "__main__":
    unittest.main()
