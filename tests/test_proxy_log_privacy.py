"""Regression: proxy.log must not receive request content by default.

An upstream 400 used to write `body[:1200]={...}` (user prompts, tool inputs)
to stderr, which launchd appends to ~/.tokensafe/data/proxy.log.
"""

import os
import unittest
from unittest.mock import patch

from tokensafe import proxy

SECRET_TEXT = "please run rm -rf /srv/private-project and read notes.txt"
FAKE_KEY = "sk-ant-api03-" + "A" * 90


def _payload():
    return {
        "model": "claude-opus",
        "max_tokens": 4096,
        "system": "system prompt text",
        "messages": [
            {"role": "user", "content": SECRET_TEXT},
            {"role": "assistant", "content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": f"curl -H 'x-api-key: {FAKE_KEY}' https://x"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "secret output"},
            ]},
        ],
    }


class ProxyLogPrivacyTests(unittest.TestCase):
    def test_default_line_has_metadata_only(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENSAFE_PROXY_DEBUG_BODY", None)
            line = proxy._debug_payload_line("upstream-400", _payload())
        self.assertIn("model='claude-opus'", line)
        self.assertIn("msgs=3", line)
        self.assertIn("user[text]", line)
        self.assertIn("assistant[text,tool_use]", line)
        self.assertIn("user[tool_result]", line)
        self.assertIn("max_tokens=4096", line)
        self.assertIn("bytes=", line)
        self.assertIn("keys=max_tokens,messages,model,system", line)
        for leaked in (SECRET_TEXT, "rm -rf", "secret output", "system prompt text", FAKE_KEY, "body["):
            self.assertNotIn(leaked, line)

    def test_opt_in_body_preview_is_redacted(self):
        with patch.dict(os.environ, {"TOKENSAFE_PROXY_DEBUG_BODY": "1"}):
            line = proxy._debug_payload_line("upstream-400", _payload(), preview_chars=5000)
        self.assertIn("body[:5000]=", line)
        self.assertIn("rm -rf", line)  # explicit opt-in shows content
        self.assertNotIn(FAKE_KEY, line)  # ...but secrets stay redacted

    def test_non_dict_payload_is_safe(self):
        line = proxy._debug_payload_line("translate fail", ["x"])
        self.assertIn("type=list", line)
        self.assertTrue(line.endswith("\n"))

    def test_proxy_source_has_no_raw_body_dumps(self):
        src_path = proxy.__file__
        with open(src_path, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("json.dumps(payload)[:", src)
        self.assertNotIn("json.dumps(payload, ensure_ascii=False)[:1200]", src)


if __name__ == "__main__":
    unittest.main()
