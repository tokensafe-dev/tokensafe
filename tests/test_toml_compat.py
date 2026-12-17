"""The shared TOML reader: one path for 3.11+ (tomllib) and 3.10 (tomli)."""

import unittest
from unittest.mock import patch

from tokensafe import toml_compat


class TomlCompatTest(unittest.TestCase):
    def test_loads_parses_a_document(self):
        parsed = toml_compat.loads('model = "gpt-5"\n\n[model_providers.tokensafe]\nwire_api = "responses"\n')
        self.assertEqual(parsed["model"], "gpt-5")
        self.assertEqual(parsed["model_providers"]["tokensafe"]["wire_api"], "responses")

    def test_invalid_toml_raises_a_parse_error(self):
        with self.assertRaises(Exception) as ctx:
            toml_compat.loads('[model_providers.tokensafe]\n[model_providers.tokensafe]\n')
        self.assertNotIsInstance(ctx.exception, ImportError)

    def test_a_missing_parser_is_an_import_error(self):
        with patch.object(toml_compat, "_parser", None):
            self.assertFalse(toml_compat.available())
            with self.assertRaises(ImportError):
                toml_compat.loads("a = 1\n")


if __name__ == "__main__":
    unittest.main()
