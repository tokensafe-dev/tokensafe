"""The managed cloud distiller is retired: prompts stay local.

Only a self-hosted deployment (TOKENSAFE_SELF_HOSTED=1) with its own BYOK keys
may call a remote provider; every other install compiles prompts with the local
regex compactor, and the old cloud opt-ins no longer do anything.
"""

import os
import tempfile
import unittest
from unittest import mock

from tokensafe.distiller import UniversalDistiller


class LocalOnlyDistillerTest(unittest.TestCase):
    def test_cloud_transport_is_gone(self):
        self.assertFalse(hasattr(UniversalDistiller, "_call_cloud_distill"))
        self.assertFalse(hasattr(UniversalDistiller, "cloud_booster_enabled"))
        self.assertFalse(hasattr(UniversalDistiller, "distill_history"))

    def test_paid_tier_has_no_remote_provider_even_with_the_old_env(self):
        with mock.patch.object(UniversalDistiller, "is_self_hosted", return_value=False), \
             mock.patch("tokensafe.license_manager.LicenseManager.get_active_license",
                        return_value=("team", {"tier": "team"})), \
             mock.patch("tokensafe.license_manager.LicenseManager.get_active_license_key",
                        return_value="TS2.test.team"), \
             mock.patch.dict(os.environ, {"TOKENSAFE_CLOUD_DISTILL": "1"}):
            self.assertEqual(UniversalDistiller.get_configured_providers(), {})
            self.assertIsNone(UniversalDistiller.distill(
                "please refactor the get_balance function in wallet.ts and add redis caching"))

    def test_self_hosted_byok_still_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as handle:
                handle.write('{"openai_api_key": "sk-test"}')
            with mock.patch.object(UniversalDistiller, "is_self_hosted", return_value=True), \
                 mock.patch("tokensafe.license_manager.LicenseManager.get_active_license",
                            return_value=("solo", {"tier": "solo"})), \
                 mock.patch("tokensafe.distiller.resolve_data_dir", return_value=tmp):
                providers = UniversalDistiller.get_configured_providers()
        self.assertIn("openai", providers)


if __name__ == "__main__":
    unittest.main()
