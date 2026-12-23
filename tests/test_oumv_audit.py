import os
import shutil
import tempfile
import unittest

from tokensafe.oumv_audit import format_oumv_audit, run_oumv_audit, run_pii_redaction_check, scan_sandbox_risks


class TestOumvAudit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_audit_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, rel, content):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_detects_escape_hatches_and_outbound_risks(self):
        self._write("src/OrderService.java", """
@RestController
public class OrderService {
    @PostMapping("/orders")
    @Transactional(propagation = Propagation.REQUIRES_NEW)
    public void create() { new RestTemplate().postForObject("http://pay", null, String.class); }
    @Async public void notifyUser() {}
}
""")
        self._write("api/app.py", """
from fastapi import BackgroundTasks
import httpx
@app.post("/items")
def add_item(bg: BackgroundTasks):
    httpx.post("https://example.com")
""")
        self._write("svc/handler.go", """
package svc
func Handle() {
    go func() {}()
    _, _ = http.DefaultClient.Get("https://example.com")
}
""")
        risks = scan_sandbox_risks(self.tmp)
        cats = {f["category"] for f in risks["findings"]}
        self.assertIn("nested_transaction", cats)
        self.assertIn("async_escape", cats)
        self.assertIn("outbound_http", cats)
        self.assertGreaterEqual(risks["route_classification"]["ephemeral_recommended"], 1)

    def test_clean_guarded_repo_scores_high(self):
        self._write("api/clean.py", """
from tokensafe_python.core.side_effects import intercept_outbound_side_effects
@app.get("/health")
def health():
    return {"ok": True}
""")
        report = run_oumv_audit(self.tmp, live_probe=False, pii_check=True)
        self.assertEqual(report["grade"], "A")
        self.assertTrue(report["pii_redaction"]["passed"])
        self.assertIn("intercept_outbound_side_effects", report["guards_detected"])
        text = format_oumv_audit(report)
        self.assertIn("Safety Grade:    A", text)

    def test_pii_redaction_self_test(self):
        pii = run_pii_redaction_check()
        self.assertTrue(pii["passed"], pii)
        self.assertEqual(pii["leaks"], [])
        self.assertGreaterEqual(pii["canaries_tested"], 4)


if __name__ == "__main__":
    unittest.main()
