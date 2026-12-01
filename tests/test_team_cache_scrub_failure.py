"""A team-cache entry the scrubber could not inspect must not be uploaded.

The old path kept the raw value when `SecretRedactor.redact_text` raised and
published it anyway. That turned any redactor bug into a secret leak to the
cloud; the upload now aborts instead.
"""

import os
import unittest
from unittest import mock

from tokensafe.team_cache import TeamCache


class ScrubFailureTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(
            os.environ, {"TOKENSAFE_CLOUD_URL": "https://cloud.invalid"}, clear=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        with TeamCache._cooldown_lock:
            TeamCache._cooldown_until = 0.0
            TeamCache._cooldowns.clear()

    def test_a_scrub_failure_never_starts_an_upload(self):
        with mock.patch(
            "tokensafe.secret_redactor.SecretRedactor.redact_text",
            side_effect=RuntimeError("redactor bug"),
        ), mock.patch("tokensafe.team_cache.threading.Thread") as thread:
            TeamCache.put("PROMPT", "cache-key", "password=hunter2", lic_key="TS1.test")
        thread.assert_not_called()

    def test_a_successful_scrub_starts_the_upload(self):
        with mock.patch(
            "tokensafe.secret_redactor.SecretRedactor.redact_text",
            return_value=("[REDACTED]", 1, []),
        ), mock.patch("tokensafe.team_cache.threading.Thread") as thread:
            TeamCache.put("PROMPT", "cache-key", "password=hunter2", lic_key="TS1.test")
        thread.assert_called_once()


if __name__ == "__main__":
    unittest.main()
