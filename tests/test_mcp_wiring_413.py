"""End-to-end wiring tests for the consolidated MCP tools added in 4.13.0."""
import http.server
import json
import os
import shutil
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

from tokensafe.web_reader import WebReader

ENTRY = '<html><body><script type="module" src="/assets/index-def67890.js"></script></body></html>'
CHUNK = "export const VipPresaleSheet=()=>{/* shipped */};\n"


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        routes = {
            "/": (200, "text/html", ENTRY),
            "/assets/index-def67890.js": (200, "application/javascript", CHUNK),
        }
        status, ctype, body = routes.get(self.path, (404, "text/plain", "nope"))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *args):
        pass


class TestMcpWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        socketserver.TCPServer.allow_reuse_address = True
        cls.server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_wiring_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        os.makedirs(os.path.join(self.root, "src", "components"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "src", "tabs"), exist_ok=True)
        with open(os.path.join(self.root, "src", "components", "Sheet.tsx"), "w", encoding="utf-8") as f:
            f.write("export interface SheetProps {\n  open: boolean;\n}\n"
                    "export function Sheet({ open }: SheetProps) { return <div>{open}</div>; }\n")
        with open(os.path.join(self.root, "src", "tabs", "AdsTab.tsx"), "w", encoding="utf-8") as f:
            f.write("export const AdsTab = 1;\n")
        with open(os.path.join(self.root, "src", "tabs", "OtherTab.tsx"), "w", encoding="utf-8") as f:
            f.write("export const OtherTab = 1;\n")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.root, ".tsdata")
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.root, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)

    def test_oumv_brief_through_the_consolidated_tool(self):
        from tokensafe import mcp_server
        # brief answers {status: warming} on a cold graph (c4feccc).
        from tokensafe.graph_engine import GraphEngine
        GraphEngine.get_instance(self.root)
        res = mcp_server.handle_tool_call("oumv", {
            "action": "brief",
            "target": "src/components/Sheet.tsx",
            "workspace_dir": self.root,
        })
        self.assertFalse(res.get("isError"))
        payload = json.loads(res["content"][0]["text"])
        self.assertTrue(payload["targetResolved"])
        self.assertEqual(payload["publicProps"]["name"], "SheetProps")
        self.assertIn("Sheet", payload["skeleton"])

    def test_scoped_search_path_to_file_through_the_tool(self):
        from tokensafe import mcp_server
        target = os.path.join(self.root, "src", "tabs", "AdsTab.tsx")
        res = mcp_server.handle_tool_call(
            "scoped_search", {"query": "AdsTab", "path": target, "cwd": self.root}
        )
        text = res["content"][0]["text"]
        self.assertIn("file: `src/tabs/AdsTab.tsx`", text)
        self.assertNotIn("OtherTab.tsx", text)

    def test_bundle_probe_through_run_helper(self):
        from tokensafe import mcp_server
        with patch.object(WebReader, "is_safe_url", classmethod(lambda cls, url: True)):
            res = mcp_server.handle_tool_call("run_helper", {
                "action": "bundle-probe",
                "url": f"http://127.0.0.1:{self.port}/",
                "expect": ["VipPresaleSheet"],
                "reject": ["__STALE__"],
            })
        self.assertFalse(res.get("isError"))
        text = res["content"][0]["text"]
        self.assertIn("Bundle probe:", text)
        self.assertIn("| check | kind | found | location |", text)
        self.assertNotIn("Fatal", text)


if __name__ == "__main__":
    unittest.main()
