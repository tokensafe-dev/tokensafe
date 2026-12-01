"""Regression tests for run_helper(action='bundle-probe')."""
import http.server
import socketserver
import threading
import unittest
from unittest.mock import patch

from tokensafe.bundle_probe import probe_bundle
from tokensafe.web_reader import WebReader

ENTRY = (
    '<html><head><link rel="stylesheet" href="/assets/index-abc12345.css"></head>'
    '<body><script type="module" src="/assets/index-def67890.js"></script></body></html>'
)
CHUNK = "export const VipPresaleSheet=()=>{/* shipped */};\n"


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        routes = {
            "/": (200, "text/html", ENTRY),
            "/assets/index-def67890.js": (200, "application/javascript", CHUNK),
            "/assets/index-abc12345.css": (200, "text/css", ".sheet{color:red}"),
        }
        status, ctype, body = routes.get(self.path, (404, "text/plain", "nope"))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *args):
        pass


class TestBundleProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        socketserver.TCPServer.allow_reuse_address = True
        cls.server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.url = f"http://127.0.0.1:{self.port}/"

    def _safe_get(self):
        # The probe targets this test's own loopback server: lift both the URL
        # check and the connect-time address guard that would refuse 127.0.0.1.
        import contextlib
        import socket
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(WebReader, "is_safe_url", classmethod(lambda cls, url: True)))
        stack.enter_context(patch("tokensafe.web_reader._guarded_create_connection", socket.create_connection))
        return stack

    def test_probe_discovers_hashed_chunks_and_checks_strings(self):
        with self._safe_get():
            res = probe_bundle(self.url, expect=["VipPresaleSheet"], reject=["__STALE__"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["missing"], [])
        self.assertEqual(len(res["chunks"]), 2)
        expect = [c for c in res["checks"] if c["kind"] == "expect"][0]
        self.assertTrue(expect["found"])
        self.assertTrue(expect["locations"])
        self.assertIn("| check | kind | found | location |", res["markdown"])

    def test_missing_expect_and_present_reject_fail_the_probe(self):
        with self._safe_get():
            res = probe_bundle(self.url, expect=["NotThere"], reject=["color:red"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["missing"], ["NotThere"])
        self.assertEqual(res["unexpected"], ["color:red"])

    def test_explicit_chunk_list_skips_auto_discovery(self):
        with self._safe_get():
            res = probe_bundle(
                self.url, expect=["VipPresaleSheet"], chunks=["/assets/index-def67890.js"]
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["chunks"]), 1)

    def test_unsafe_url_is_refused(self):
        res = probe_bundle(self.url, expect=["anything"])
        self.assertFalse(res["ok"])
        self.assertIn("unsafe", (res["entry"] or {}).get("error", ""))


if __name__ == "__main__":
    unittest.main()
