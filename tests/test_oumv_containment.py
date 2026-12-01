"""OUMV write containment: real-path jail, not a string prefix.

The offline fallback used ``abs_path.startswith(abspath(ws))``: a workspace
``.../app`` accepted ``../application/x`` because ``C:\\work\\application``
starts with ``C:\\work\\app``. The same bug was reachable on POSIX with a
sibling named ``app-sibling``.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.oumv_gateway import OUMVGateway


class ContainmentTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="tokensafe_jail_")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.ws = os.path.join(self.base, "app")
        self.sibling = os.path.join(self.base, "application")
        os.makedirs(self.ws)
        os.makedirs(self.sibling)
        with open(os.path.join(self.sibling, "secret.txt"), "w", encoding="utf-8") as handle:
            handle.write("SECRET\n")
        with open(os.path.join(self.base, "outside.txt"), "w", encoding="utf-8") as handle:
            handle.write("OUTSIDE\n")
        self.patches = [
            patch.object(OUMVGateway, "get_endpoints", return_value=(None, None)),
            patch.object(OUMVGateway, "mark_oumv_used", lambda *a, **k: None),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def _preview(self, rel_path):
        return OUMVGateway.preview(
            path=rel_path,
            replacement="pwned\n",
            workspace_dir=self.ws,
        )

    def test_a_sibling_with_a_shared_prefix_is_rejected(self):
        result = self._preview("../application/secret.txt")
        self.assertEqual(result.get("error"), "SECURITY_VIOLATION")

    def test_a_plain_parent_escape_is_rejected(self):
        result = self._preview("../outside.txt")
        self.assertEqual(result.get("error"), "SECURITY_VIOLATION")

    def test_an_inside_file_is_previewed(self):
        target = os.path.join(self.ws, "inside.txt")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("old\n")
        result = self._preview("inside.txt")
        self.assertNotEqual(result.get("error"), "SECURITY_VIOLATION")

    def test_a_dotdot_that_stays_inside_is_allowed(self):
        os.makedirs(os.path.join(self.ws, "pkg"))
        target = os.path.join(self.ws, "inside.txt")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("old\n")
        result = self._preview("pkg/../inside.txt")
        self.assertNotEqual(result.get("error"), "SECURITY_VIOLATION")


if __name__ == "__main__":
    unittest.main()
