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
import hashlib
import subprocess

from tokensafe import auto_inject
from tokensafe import session_brief
from tokensafe.backend_release import BACKEND_NPM_VERSION, BACKEND_RELEASE_TAG, BACKEND_WIRE_VERSION

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tokensafe")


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
        with unittest.mock.patch("tokensafe.retrofit.run_doctor", return_value={"adapter_readiness": readiness}):
            hints = session_brief._activation("/tmp", {"kind": "backend"})
        self.assertTrue(any(BACKEND_RELEASE_TAG in hint for hint in hints), hints)


class MiddlewarePinTest(unittest.TestCase):
    """`tokensafe inject` copies the sandbox middleware byte-for-byte.

    The pin is the whole point: a stale hash either refuses to inject or, worse,
    ships bytes the certificate never saw. The checkout check only runs where the
    backend repository is available and sits exactly on the release tag.
    """

    def test_every_pin_is_a_sha256(self):
        for group_name, mapping in (("sidecar", auto_inject._SIDECARS), ("middleware", auto_inject._MIDDLEWARE)):
            self.assertEqual(set(mapping), {"spring", "php"}, group_name)
            for kind, (rel_source, filename, expected) in mapping.items():
                self.assertEqual(os.path.basename(rel_source), filename, f"{group_name}/{kind}")
                self.assertRegex(expected, r"^[0-9a-f]{64}$", f"{group_name}/{kind}")

    def test_pins_match_the_checkout_at_the_release_tag(self):
        backend = os.path.abspath(
            os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "..",
                "tokensafe-backend",
            )
        )
        if not os.path.isdir(backend):
            self.skipTest("tokensafe-backend checkout not available")
        try:
            tags = subprocess.run(
                ["git", "-C", backend, "tag", "--points-at", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.splitlines()
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
            self.skipTest("backend checkout is not at a release tag")
        if BACKEND_RELEASE_TAG not in tags:
            label = ", ".join(sorted(tags)) or "no tag"
            self.skipTest(f"backend checkout is at {label}, not {BACKEND_RELEASE_TAG}")
        for group_name, mapping in (("sidecar", auto_inject._SIDECARS), ("middleware", auto_inject._MIDDLEWARE)):
            for kind, (rel_source, _, expected) in mapping.items():
                path = os.path.join(backend, rel_source)
                self.assertTrue(os.path.isfile(path), f"{group_name}/{kind}: {rel_source} is missing")
                with open(path, "rb") as handle:
                    actual = hashlib.sha256(handle.read()).hexdigest()
                self.assertEqual(actual, expected, f"{group_name}/{kind}: pin does not match {BACKEND_RELEASE_TAG}")


if __name__ == "__main__":
    unittest.main()
