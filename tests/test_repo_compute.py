"""Out-of-context compute and image peek."""

import base64
import os
import tempfile
import unittest
from unittest import mock

from tokensafe import repo_compute
from tokensafe.mcp_server import _redact_result_secrets, handle_tool_call


class TestRepoCompute(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        with open(os.path.join(self.root, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"x{i} = {i}" for i in range(10)) + "\n")
        with open(os.path.join(self.root, "b.py"), "w", encoding="utf-8") as fh:
            fh.write("def run():\n    return 1\n")
        with open(os.path.join(self.root, "blob.bin"), "wb") as fh:
            fh.write(b"\x00\x01\x02binary")

    def test_counts_files_and_lines(self):
        program = (
            "RESULT = {'files': len(INPUT['files']), "
            "'lines': sum(len(f['text'].splitlines()) for f in INPUT['files'])}"
        )
        result = repo_compute.run(program, ["**/*.py"], root=self.root)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["result"]["files"], 2)
        self.assertEqual(result["result"]["lines"], 12)
        self.assertEqual(result["files_read"], 2)

    def test_import_allowlist_rejects_os(self):
        result = repo_compute.run("import os\nRESULT = os.getcwd()", ["**/*.py"], root=self.root)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "import_not_allowed")

    def test_open_is_rejected(self):
        result = repo_compute.run("RESULT = open('x').read()", ["**/*.py"], root=self.root)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "name_not_allowed")

    def test_dunder_attribute_is_rejected(self):
        result = repo_compute.run("RESULT = ().__class__.__name__", ["**/*.py"], root=self.root)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "dunder_attribute")

    def test_timeout_kills_the_child(self):
        result = repo_compute.run("while True:\n    pass", ["**/*.py"], root=self.root, timeout_ms=1000)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "timeout")

    def test_path_outside_root_is_rejected(self):
        outside = os.path.join(os.path.dirname(self.root), "outside.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("nope")
        self.addCleanup(lambda: os.path.exists(outside) and os.unlink(outside))
        result = repo_compute.run("RESULT = 1", ["../outside.txt"], root=self.root)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "path_outside_root")

    def test_oversized_result_is_rejected(self):
        result = repo_compute.run("RESULT = 'x' * 100000", ["**/*.py"], root=self.root, max_result_bytes=2048)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "result_too_large")

    def test_missing_result_is_reported(self):
        result = repo_compute.run("x = 1", ["**/*.py"], root=self.root)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "no_result")

    def test_run_helper_compute_action(self):
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.root, "data")
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.root, "data", "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        result = handle_tool_call("run_helper", {
            "action": "compute",
            "program": "RESULT = {'files': len(INPUT['files'])}",
            "paths": ["**/*.py"],
            "root": self.root,
        })
        self.assertNotIn("isError", result)
        self.assertIn('"files": 2', result["content"][0]["text"])


    def test_program_error_hint_names_input_files(self):
        result = repo_compute.run("RESULT = FILES", ["**/*.py"], root=self.root)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "program_error")
        self.assertIn("INPUT['files']", result.get("hint") or "")

    def test_import_error_hint_points_at_paths(self):
        result = repo_compute.run("import glob\nRESULT = 1", ["**/*.py"], root=self.root)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "import_not_allowed")
        self.assertIn("paths", result.get("hint") or "")

    def test_failed_compute_records_no_savings(self):
        data = os.path.join(self.root, "compute_data")
        os.environ["TOKENSAFE_DATA_DIR"] = data
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        handle_tool_call("run_helper", {
            "action": "compute",
            "program": "RESULT = FILES",
            "paths": ["**/*.py"],
            "root": self.root,
        })
        from tokensafe.metrics import MetricsTracker
        events = MetricsTracker().get_recent_events(limit=20)
        compute = [e for e in events if e["event_type"] == "REPO_COMPUTE"]
        self.assertTrue(compute)
        self.assertEqual(compute[-1]["saved_tokens"], 0)
        self.assertFalse(compute[-1]["details"].get("ok"))
        self.assertIn("INPUT['files']", compute[-1]["details"].get("hint") or "")


class TestImagePeek(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.data_dir, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        self.image = os.path.join(self.tmp.name, "shot.png")
        with open(self.image, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"0" * 100)

    def _optimize(self, path, max_edge=1024, cache_dir=None):
        return {
            "success": True,
            "was_downscaled": False,
            "optimized_path": path,
            "dimensions": (800, 600),
            "bytes": 108,
            "estimated_tokens": 300,
            "saved_tokens": 0,
        }

    def test_image_block_is_returned_with_metadata(self):
        with mock.patch("tokensafe.image_downscale.ImageDownscaler.optimize", side_effect=self._optimize):
            result = handle_tool_call("smart_read_file", {"path": self.image, "include_image": True})
        self.assertNotIn("isError", result)
        types = [block.get("type") for block in result["content"]]
        self.assertEqual(types, ["text", "image"])
        self.assertIn("image/png", result["content"][0]["text"])
        self.assertEqual(result["content"][1]["mimeType"], "image/png")
        self.assertTrue(base64.b64decode(result["content"][1]["data"]))

    def test_image_without_flag_is_an_actionable_error(self):
        result = handle_tool_call("smart_read_file", {"path": self.image})
        self.assertTrue(result.get("isError"))
        self.assertIn("include_image=true", result["content"][0]["text"])

    def test_non_image_with_flag_reads_text(self):
        path = os.path.join(self.tmp.name, "app.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("def hello():\n    return 1\n")
        result = handle_tool_call("smart_read_file", {"path": path, "include_image": True})
        self.assertNotIn("isError", result)
        self.assertIn("def hello", result["content"][0]["text"])

    def test_oversized_preview_falls_back_to_metadata(self):
        big = os.path.join(self.tmp.name, "big.png")
        with open(big, "wb") as fh:
            fh.write(b"\x89PNG" + b"0" * (400 * 1024))
        with mock.patch(
            "tokensafe.image_downscale.ImageDownscaler.optimize",
            return_value={
                "success": True,
                "optimized_path": big,
                "dimensions": (4000, 3000),
                "estimated_tokens": 5000,
            },
        ):
            result = handle_tool_call("smart_read_file", {"path": big, "include_image": True})
        self.assertNotIn("isError", result)
        self.assertEqual(len(result["content"]), 1)
        self.assertIn("Preview omitted", result["content"][0]["text"])

    def test_redaction_skips_image_payloads(self):
        secretish = "sk-" + "a" * 40
        result = {"content": [{"type": "image", "data": secretish, "mimeType": "image/png"}]}
        redacted = _redact_result_secrets(result)
        self.assertEqual(redacted["content"][0]["data"], secretish)


if __name__ == "__main__":
    unittest.main()
