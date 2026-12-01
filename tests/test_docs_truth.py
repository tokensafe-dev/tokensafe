"""Documentation claims must match the code that ships them.

The engine's docs and README are also the npm/MCP pages, so a stale version or
a mount recipe that the CLI no longer accepts is a defect, not prose. These
checks are deliberately narrow: they pin the claims that have drifted before.
"""

import inspect
import re
import unittest
from pathlib import Path

from tokensafe.backend_release import BACKEND_NPM_VERSION
from tokensafe.oumv_gateway import OUMVGateway
from tokensafe.retrofit import get_adapters_catalog

REPO = Path(__file__).resolve().parents[1]
README = (REPO / "README.md").read_text(encoding="utf-8")
DOC = (REPO / "docs" / "OUMV.md").read_text(encoding="utf-8")


class DocsTruthTest(unittest.TestCase):
    def test_prose_carries_no_wire_version_literal(self):
        # The wire version lives in tokensafe/backend_release.py. A literal in prose drifts
        # silently (README said 1.7.0 while the engine shipped 1.8.0).
        for name, text in (("README.md", README), ("docs/OUMV.md", DOC)):
            self.assertIsNone(re.search(r"wire 1\.\d", text), f"{name} names a stale wire version")

    def test_node_install_claims_carry_the_shipped_pin(self):
        self.assertIn(f"tokensafe-backend-node@{BACKEND_NPM_VERSION}", DOC)
        for entry in get_adapters_catalog():
            package = (entry.get("technology") or {}).get("package") or {}
            install = str(package.get("install") or "")
            if "tokensafe-backend-node" in install:
                self.assertIn(
                    f"@{BACKEND_NPM_VERSION}",
                    install,
                    f"{entry.get('id')} installs an unpinned backend node package",
                )

    def test_descriptor_docs_match_the_engine_path(self):
        self.assertIn("~/.tokensafe/runtimes/<hash>.json", DOC)
        source = inspect.getsource(OUMVGateway.global_runtime_file)
        self.assertIn("TOKENSAFE_HOME", source)
        self.assertIn("[:16]", source)


if __name__ == "__main__":
    unittest.main()
