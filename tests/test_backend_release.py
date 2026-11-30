"""The backend release tag is one string, not three.

Before 4.11.0 the engine pinned `v0.13.0` for `go get`, `v0.19.0` for the
sidecars and a literal `v0.19.0` in the activation brief — `tokensafe inject`
installed an adapter three minor lines behind the certified one and every test
stayed green. These tests fail the build if a literal comes back.
"""

import json
import os
import re
import unittest
import unittest.mock

from src import auto_inject
from src import session_brief
from src.backend_release import BACKEND_NPM_VERSION, BACKEND_RELEASE_TAG, BACKEND_WIRE_VERSION

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


class BackendReleasePinTest(unittest.TestCase):
    def test_tag_looks_like_a_release_tag(self):
        self.assertRegex(BACKEND_RELEASE_TAG, r"^v\d+\.\d+\.\d+$")
        self.assertRegex(BACKEND_WIRE_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertRegex(BACKEND_NPM_VERSION, r"^\d+\.\d+\.\d+$")

    def test_npm_pin_matches_the_shipped_package(self):
        package = os.path.abspath(
            os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "..",
                "tokensafe-backend",
                "node",
                "package.json",
            )
        )
        if not os.path.isfile(package):
            self.skipTest("tokensafe-backend checkout not available")
        with open(package, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["version"], BACKEND_NPM_VERSION)

    def test_every_pin_reads_the_shared_constant(self):
        self.assertEqual(auto_inject._GO_MODULE_VERSION, BACKEND_RELEASE_TAG)
        self.assertEqual(auto_inject._SIDECAR_RELEASE_TAG, BACKEND_RELEASE_TAG)

    def test_no_module_hardcodes_a_backend_tag(self):
        offenders = []
        for name in sorted(os.listdir(SRC)):
            if not name.endswith(".py") or name == "backend_release.py":
                continue
            with open(os.path.join(SRC, name), encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            if re.search(r"tokensafe-backend/go@v\d", text):
                offenders.append(f"{name}: go@v<literal>")
            if re.search(r'_SIDECAR_RELEASE_TAG\s*=\s*"v\d', text):
                offenders.append(f"{name}: _SIDECAR_RELEASE_TAG literal")
            if re.search(r'_GO_MODULE_VERSION\s*=\s*"v\d', text):
                offenders.append(f"{name}: _GO_MODULE_VERSION literal")
            if re.search(r"tokensafe-backend-node@\d", text):
                offenders.append(f"{name}: npm version literal")
        self.assertEqual(offenders, [], "backend tag hardcoded instead of BACKEND_RELEASE_TAG")

    def test_the_brief_names_the_pin(self):
        readiness = {"backend": {"provider": "go", "framework": "gin", "ready": False}}
        with unittest.mock.patch("src.retrofit.run_doctor", return_value={"adapter_readiness": readiness}):
            hints = session_brief._activation("/tmp", {"kind": "backend"})
        self.assertTrue(any(BACKEND_RELEASE_TAG in hint for hint in hints), hints)


if __name__ == "__main__":
    unittest.main()
