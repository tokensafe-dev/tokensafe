import base64
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.cloud_url import cloud_base_url
from tokensafe.license_manager import LicenseManager
from tokensafe.revocation_feed import (
    RevocationFeed,
    canonical_message,
    feed_path,
    is_revoked,
    load_cache,
    refresh,
    verify_feed,
)


def _keypair():
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives.serialization import (
        Encoding, NoEncryption, PrivateFormat, PublicFormat,
    )
    priv = ed25519.Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    priv_raw = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    return priv_raw.hex(), pub_raw.hex(), priv


def _signed_feed(priv, revoked, generated_at=1700000000, version=1):
    msg = canonical_message(version, generated_at, revoked)
    sig = priv.sign(msg)
    return {
        "version": version,
        "generated_at": generated_at,
        "algorithm": "ed25519",
        "revoked": revoked,
        "count": len(revoked),
        "signature": base64.b64encode(sig).decode("ascii"),
    }


def _hash16(license_key: str) -> str:
    return hashlib.sha256(license_key.encode("utf-8")).hexdigest()[:16]


class RevocationFeedTest(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="ts_revoke_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.priv_hex, self.pub_hex, self.priv = _keypair()
        patcher = mock.patch("tokensafe.license_manager.DEFAULT_ED25519_PUBLIC_KEY", self.pub_hex)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_cache(self, feed):
        with open(feed_path(), "w", encoding="utf-8") as handle:
            json.dump(feed, handle)

    def test_canonical_message_matches_the_server(self):
        self.assertEqual(
            canonical_message(1, 100, ["bb", "aa"]),
            b"tsrevoke1\n1\n100\naa\nbb",
        )

    def test_signature_verification_accepts_and_rejects(self):
        revoked_key = "TS2.revoked.example"
        feed = _signed_feed(self.priv, [_hash16(revoked_key)])
        self.assertTrue(verify_feed(feed))
        tampered = dict(feed, revoked=[_hash16("TS2.other")])
        self.assertFalse(verify_feed(tampered), "changing the list must break the signature")

    def test_is_revoked_reads_the_verified_cache_only(self):
        revoked_key = "TS2.revoked.example"
        self._write_cache(_signed_feed(self.priv, [_hash16(revoked_key)]))
        self.assertTrue(is_revoked(revoked_key))
        self.assertFalse(is_revoked("TS2.active.example"))

    def test_an_unsigned_cache_file_is_ignored(self):
        self._write_cache({
            "version": 1,
            "generated_at": 1,
            "revoked": [_hash16("TS2.revoked.example")],
            "signature": base64.b64encode(b"\x00" * 64).decode("ascii"),
        })
        self.assertIsNone(load_cache())
        self.assertFalse(is_revoked("TS2.revoked.example"))

    def test_refresh_stores_a_verified_feed(self):
        revoked_key = "TS2.revoked.example"
        feed = _signed_feed(self.priv, [_hash16(revoked_key)], generated_at=int(__import__("time").time()))

        class FakeResponse:
            status = 200

            def read(self, _limit=-1):
                return json.dumps(feed).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch("urllib.request.urlopen", new=lambda *a, **k: FakeResponse()):
            self.assertTrue(refresh(force=True))
        self.assertTrue(is_revoked(revoked_key))

    def test_refresh_discards_a_forged_feed(self):
        feed = _signed_feed(self.priv, [_hash16("TS2.revoked.example")])
        feed["revoked"] = [_hash16("TS2.someoneelse")]

        class FakeResponse:
            status = 200

            def read(self, _limit=-1):
                return json.dumps(feed).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch("urllib.request.urlopen", new=lambda *a, **k: FakeResponse()):
            self.assertFalse(refresh(force=True))
        self.assertIsNone(load_cache())

    def test_license_validation_rejects_a_revoked_key(self):
        license_key = LicenseManager.generate_license(
            "solo", "revoked@example.com", 30, signing_key=self.priv_hex)
        if not license_key:
            self.skipTest("generate_license unavailable")
        valid, _, _ = LicenseManager.validate_license(license_key, public_key=self.pub_hex)
        self.assertTrue(valid)
        self._write_cache(_signed_feed(self.priv, [_hash16(license_key)]))
        LicenseManager._VALIDATION_CACHE.clear()
        valid, _, reason = LicenseManager.validate_license(license_key, public_key=self.pub_hex)
        self.assertFalse(valid)
        self.assertIn("revoked", reason.lower())


if __name__ == "__main__":
    unittest.main()
