"""Client Low items: history cache keys and SSO/login pages in web docs."""

import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.distiller import UniversalDistiller
from tokensafe.web_reader import WebReader


class HistoryCacheKeyTest(unittest.TestCase):
    def test_long_transcripts_sharing_a_prefix_do_not_collide(self):
        prefix = "x" * 4000
        a = prefix + " alpha result"
        b = prefix + " beta result"
        self.assertNotEqual(UniversalDistiller._history_cache_key(a), UniversalDistiller._history_cache_key(b))

    def test_key_is_stable_and_length_aware(self):
        text = "same transcript"
        self.assertEqual(UniversalDistiller._history_cache_key(text), UniversalDistiller._history_cache_key(text))
        self.assertNotEqual(UniversalDistiller._history_cache_key(text), UniversalDistiller._history_cache_key(text + "!"))
        self.assertRegex(UniversalDistiller._history_cache_key(text), r"^HIST:\d+:[0-9a-f]{64}$")


class _Response:
    def __init__(self, body: bytes, final_url: str, content_type: str = "text/plain"):
        self._body = body
        self._final_url = final_url
        self.status = 200
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        if n is None or n < 0:
            n = len(self._body)
        chunk, self._body = self._body[:n], self._body[n:]
        return chunk

    def geturl(self):
        return self._final_url


class _Opener:
    def __init__(self, response):
        self._response = response

    def open(self, req, timeout=None):
        return self._response


class WebDocsAuthWallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_web_")
        self._old_data = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = self.tmp
        WebReader._mem_cache.clear()
        # DNS in the test sandbox is not reliable; keep the SSRF decision local.
        self._safe_patch = patch.object(
            WebReader, "is_safe_url", side_effect=lambda u: "127.0.0.1" not in u
        )
        self._safe_patch.start()

    def tearDown(self):
        self._safe_patch.stop()
        if self._old_data is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._old_data
        WebReader._mem_cache.clear()

    def test_sso_login_page_is_refused_and_never_cached(self):
        login = b"<html><form><input type='password' name='pw'></form></html>"
        response = _Response(login, "https://id.example.com/sso/login", "text/html")
        with patch("tokensafe.web_reader._safe_opener", return_value=_Opener(response)), \
             patch.object(WebReader, "set_cached") as set_cached:
            content, ok, err = WebReader.fetch_url("https://docs.example.com/private")
        self.assertFalse(ok)
        self.assertIn("Authentication required", err or "")
        self.assertEqual(content, "")
        set_cached.assert_not_called()

    def test_redirected_document_is_cached_under_the_final_url(self):
        response = _Response(b"canonical docs", "https://docs.example.com/real")
        with patch("tokensafe.web_reader._safe_opener", return_value=_Opener(response)):
            content, ok, err = WebReader.fetch_url("https://docs.example.com/alias")
        self.assertTrue(ok, err)
        self.assertEqual(content, "canonical docs")
        cached, tier = WebReader.get_cached("https://docs.example.com/real")
        self.assertEqual(cached, "canonical docs")
        self.assertEqual(tier, "L1")

    def test_redirect_into_a_private_host_is_refused(self):
        response = _Response(b"internal", "http://127.0.0.1:8080/admin")
        with patch("tokensafe.web_reader._safe_opener", return_value=_Opener(response)):
            _content, ok, err = WebReader.fetch_url("https://docs.example.com/alias")
        self.assertFalse(ok)
        self.assertIn("Refused", err or "")


if __name__ == "__main__":
    unittest.main()
