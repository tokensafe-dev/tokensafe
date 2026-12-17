"""
Unit tests for the Community Edition license payload:
- generate_license(quota_monthly=...) signed payload embedding
- check_quota server-issued quota override
"""

import unittest
from unittest import mock

from tokensafe.license_manager import LicenseManager


class TestQuotaOverride(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        self._tmp = tempfile.mkdtemp(prefix="tokensafe_quota_ovr_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self._p_dir = mock.patch("tokensafe.license_manager.resolve_data_dir", return_value=self._tmp)
        self._p_dir.start()
        self.addCleanup(self._p_dir.stop)

    def test_server_quota_overrides_embedded_default(self):
        tracker = mock.Mock()
        tracker.get_monthly_saved_tokens.return_value = 150
        with mock.patch.object(
            LicenseManager,
            "get_active_license",
            return_value=("free", {"tier": "free", "max_tokens_monthly": 100}),
        ):
            res = LicenseManager.check_quota(tracker)
        self.assertEqual(res["monthly_limit"], 100)
        self.assertTrue(res["is_quota_exceeded"])

    def test_embedded_default_500k_when_payload_carries_no_server_quota(self):
        tracker = mock.Mock()
        tracker.get_monthly_saved_tokens.return_value = 499_999
        with mock.patch.object(
            LicenseManager,
            "get_active_license",
            return_value=("free", {"tier": "free"}),
        ):
            res = LicenseManager.check_quota(tracker)
        self.assertEqual(res["monthly_limit"], 500_000)
        self.assertFalse(res["is_quota_exceeded"])

    def test_paid_tier_stays_unlimited(self):
        tracker = mock.Mock()
        with mock.patch.object(LicenseManager, "get_active_license", return_value=("solo", {"tier": "solo"})):
            res = LicenseManager.check_quota(tracker)
        self.assertIsNone(res["monthly_limit"])
        self.assertFalse(res["is_quota_exceeded"])


class TestGenerateLicenseQuotaEmbedding(unittest.TestCase):
    def test_quota_monthly_embedded_in_signed_payload(self):
        priv_hex = "ab" * 32
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

            pub_hex = (
                Ed25519PrivateKey.from_private_bytes(bytes.fromhex(priv_hex))
                .public_key()
                .public_bytes(Encoding.Raw, PublicFormat.Raw)
                .hex()
            )
        except Exception:
            self.skipTest("cryptography backend unavailable")

        with mock.patch("tokensafe.license_manager.DEFAULT_ED25519_PUBLIC_KEY", pub_hex):
            key = LicenseManager.generate_license(
                tier="free",
                email="community@tokensafe.dev",
                duration_days=30,
                jti="testjti",
                quota_monthly=12345,
                signing_key=priv_hex,
            )
            ok, payload, msg = LicenseManager.validate_license(key)
        self.assertTrue(ok, msg)
        self.assertEqual(payload.get("tier"), "free")
        self.assertEqual(payload.get("max_tokens_monthly"), 12345)
        self.assertEqual(payload.get("jti"), "testjti")

    def test_quota_omitted_when_not_provided(self):
        priv_hex = "cd" * 32
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

            pub_hex = (
                Ed25519PrivateKey.from_private_bytes(bytes.fromhex(priv_hex))
                .public_key()
                .public_bytes(Encoding.Raw, PublicFormat.Raw)
                .hex()
            )
        except Exception:
            self.skipTest("cryptography backend unavailable")

        with mock.patch("tokensafe.license_manager.DEFAULT_ED25519_PUBLIC_KEY", pub_hex):
            key = LicenseManager.generate_license(
                tier="solo",
                email="dev@test.dev",
                duration_days=30,
                signing_key=priv_hex,
            )
            ok, payload, msg = LicenseManager.validate_license(key)
        self.assertTrue(ok, msg)
        self.assertNotIn("max_tokens_monthly", payload)


if __name__ == "__main__":
    unittest.main()
