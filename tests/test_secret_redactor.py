import unittest
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.compactor import PromptCompactor

class TestSecretRedactor(unittest.TestCase):

    def test_stripe_keys(self):
        fake_stripe_live = "sk_live_" + "0" * 28
        fake_webhook = "whsec_" + "a" * 36
        text = f"Connect with key {fake_stripe_live} and webhook {fake_webhook}"
        redacted, count, types = SecretRedactor.redact_text(text)
        self.assertEqual(count, 2)
        self.assertIn("stripe_secret", types)
        self.assertIn("stripe_webhook", types)
        self.assertNotIn(fake_stripe_live, redacted)
        self.assertNotIn(fake_webhook, redacted)
        self.assertIn("sk_live_mock_tokensafe_anchor", redacted)
        self.assertIn("whsec_mock_tokensafe_anchor", redacted)

    def test_aws_credentials(self):
        fake_aws_key = "AKIA" + "0" * 16
        fake_aws_secret = "wJalrXUtn" + "0" * 31
        text = f'AWS credentials: {fake_aws_key} and aws_secret_access_key="{fake_aws_secret}"'
        redacted, count, types = SecretRedactor.redact_text(text)
        self.assertEqual(count, 2)
        self.assertIn("aws_access_key", types)
        self.assertIn("aws_secret_key", types)
        self.assertNotIn(fake_aws_key, redacted)
        self.assertNotIn(fake_aws_secret, redacted)
        self.assertIn("AKIA_MOCK_AWS_KEY_ID", redacted)
        self.assertIn("[REDACTED_AWS_SECRET_KEY]", redacted)

    def test_jwt_token(self):
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        text = f"Bearer {jwt}"
        redacted, count, types = SecretRedactor.redact_text(text)
        self.assertEqual(count, 1)
        self.assertIn("jwt_token", types)
        self.assertNotIn(jwt, redacted)
        self.assertIn("eyJ_MOCK_JWT_PAYLOAD_ANCHOR", redacted)

    def test_database_connection_urls(self):
        pg_url = "postgres://" + "postgres:test_pass@internal-db:5432/main_db"
        mongo_url = "mongodb" + "+srv://test_user:test_secret@cluster0.test.net/app"
        text = f"Connect to {pg_url} or {mongo_url}"
        redacted, count, types = SecretRedactor.redact_text(text)
        self.assertEqual(count, 2)
        self.assertIn("db_connection_url", types)
        self.assertNotIn("test_pass", redacted)
        self.assertNotIn("test_secret", redacted)
        self.assertIn("postgres://postgres:[REDACTED_DB_PWD]@internal-db:5432/main_db", redacted)
        self.assertIn("mongodb+srv://test_user:[REDACTED_DB_PWD]@cluster0.test.net/app", redacted)

    def test_ai_provider_keys(self):
        openai_key = "sk-proj-abc123def456ghi789jkl012mno345pqr678stu901vwx234"
        anthropic_key = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789-_ABCDEFGHIJKLMNOP"
        text = f"Keys: {openai_key} and {anthropic_key}"
        redacted, count, types = SecretRedactor.redact_text(text)
        self.assertEqual(count, 2)
        self.assertNotIn(openai_key, redacted)
        self.assertNotIn(anthropic_key, redacted)
        self.assertIn("sk-proj-MOCK_OPENAI_KEY_ANCHOR", redacted)
        self.assertIn("sk-ant-MOCK_ANTHROPIC_KEY_ANCHOR", redacted)

    def test_private_key(self):
        rsa_key = """-----BEGIN RSA PRIVATE KEY-----
MIIEowIBAAKCAQEA0Y2X9w8s7d6f5g4h3j2k1l0m9n8b7v6c5x4z3a2s1d0f
-----END RSA PRIVATE KEY-----"""
        text = f"Private key config:\n{rsa_key}"
        redacted, count, types = SecretRedactor.redact_text(text)
        self.assertEqual(count, 1)
        self.assertIn("private_key", types)
        self.assertNotIn("MIIEowIBAAKCAQEA0Y2X9w8s7d6f5g4h3j2k1l0m9n8b7v6c5x4z3a2s1d0f", redacted)
        self.assertIn("[REDACTED_PRIVATE_KEY_MOCK_ANCHOR]", redacted)

    def test_redact_messages(self):
        fake_key = "sk_live_" + "9" * 28
        messages = [
            {"role": "system", "content": "You are a backend assistant with db: postgres://u:pwd123@localhost:5432/db"},
            {"role": "user", "content": f"Debug this Stripe key: {fake_key}"}
        ]
        redacted_msgs, total = SecretRedactor.redact_messages(messages)
        self.assertEqual(total, 2)
        self.assertNotIn("pwd123", redacted_msgs[0]["content"])
        self.assertNotIn(fake_key, redacted_msgs[1]["content"])
        self.assertIn("[REDACTED_DB_PWD]", redacted_msgs[0]["content"])
        self.assertIn("sk_live_mock_tokensafe_anchor", redacted_msgs[1]["content"])

    def test_compactor_secret_scrubbing(self):
        raw_prompt = "Пожалуйста, проверь подключение к базе данных postgres://admin:VerySecretPass99@db:5432/prod в файле server.ts и почини ошибку"
        res = PromptCompactor.compact(raw_prompt, enable_distill=False)
        self.assertNotIn("VerySecretPass99", res["compact_text"])
        self.assertIn("REDACTED_DB_PWD", res["compact_text"])

    def test_check_secret_fallback_python(self):
        # Dangerous fallback with Ed25519 hex private key
        code_bad = 'DEFAULT_ED25519_PRIVATE_KEY = os.environ.get("TOKENSAFE_PRIVATE_KEY", "65b68297d7a3901d8a4b3287b7757f11e7cfc34377a21b039d0f750d643ad9d5")'
        is_bad, reason = SecretRedactor.check_secret_fallback(code_bad, file_path="src/license_manager.py")
        self.assertTrue(is_bad)
        self.assertIn("TOKENSAFE_PRIVATE_KEY", reason)

        # Safe empty fallback
        code_good = 'DEFAULT_ED25519_PRIVATE_KEY = os.environ.get("TOKENSAFE_PRIVATE_KEY", "")'
        is_bad, _ = SecretRedactor.check_secret_fallback(code_good, file_path="src/license_manager.py")
        self.assertFalse(is_bad)

        # Safe placeholder fallback
        code_mock = 'API_SECRET = os.environ.get("API_SECRET", "mock_secret_key")'
        is_bad, _ = SecretRedactor.check_secret_fallback(code_mock, file_path="src/config.py")
        self.assertFalse(is_bad)

    def test_check_secret_fallback_javascript(self):
        # Dangerous fallback in TypeScript/JS
        _prefix = "sk" + "_live" + "_"
        code_bad = 'const key = process.env.STRIPE_SECRET_KEY || "' + _prefix + ('8' * 28) + '"'
        is_bad, reason = SecretRedactor.check_secret_fallback(code_bad, file_path="server/billing.ts")
        self.assertTrue(is_bad)

        # Safe placeholder
        code_good = 'const key = process.env.STRIPE_SECRET_KEY || "mock_key"'
        is_bad, _ = SecretRedactor.check_secret_fallback(code_good, file_path="server/billing.ts")
        self.assertFalse(is_bad)

    def test_check_secret_fallback_public_key_allowed(self):
        # Public key must NOT be blocked (designed to be in client code)
        code_pub = 'DEFAULT_ED25519_PUBLIC_KEY = os.environ.get("TOKENSAFE_PUBLIC_KEY", "3911e2ffe5ad07ee23be392b88f238af302f9d3a0bf51881de8b5e0e6af71430")'
        is_bad, _ = SecretRedactor.check_secret_fallback(code_pub, file_path="src/license_manager.py")
        self.assertFalse(is_bad)

    def test_check_secret_fallback_in_test_files_allowed(self):
        # Test fixture assignment in test files is permitted
        code_test = 'TEST_PRIV_HEX = "db13e3dd82937482937482937482937482937482937482937482937482937482"'
        is_bad, _ = SecretRedactor.check_secret_fallback(code_test, file_path="tests/test_crypto.py")
        self.assertFalse(is_bad)

        # But live provider keys are blocked even in tests!
        _prefix = "sk" + "_live" + "_"
        code_live_stripe = 'STRIPE_KEY = "' + _prefix + ('7' * 28) + '"'
        is_bad, _ = SecretRedactor.check_secret_fallback(code_live_stripe, file_path="tests/test_crypto.py")
        self.assertTrue(is_bad)

    def test_check_secret_fallback_public_env_prefix(self):
        blocked = [
            "NEXT_PUBLIC_STRIPE_SECRET_KEY",
            "VITE_SUPABASE_SERVICE_ROLE_KEY",
            "REACT_APP_AUTH_TOKEN",
            "PUBLIC_DB_PASSWORD",
            "NUXT_PUBLIC_SIGNING_KEY",
            "EXPO_PUBLIC_API_KEY",
            "NEXT_PUBLIC_ANON_SECRET_KEY",
        ]
        for name in blocked:
            is_bad, reason = SecretRedactor.check_secret_fallback(
                f"{name} = 'placeholder'", file_path="src/config.ts"
            )
            self.assertTrue(is_bad, name)
            self.assertIn(name, reason)

        allowed = [
            "VITE_API_URL",
            "VITE_FIREBASE_API_KEY",
            "VITE_CLERK_PUBLISHABLE_KEY",
            "NEXT_PUBLIC_SENTRY_DSN",
            "PUBLIC_ANON_KEY",
            "NEXT_PUBLIC_APP_ID",
        ]
        for name in allowed:
            is_bad, _ = SecretRedactor.check_secret_fallback(
                f"{name} = 'https://example.com'", file_path="src/config.ts"
            )
            self.assertFalse(is_bad, name)

    def test_registry_hub_and_webhook_credentials_are_redacted(self):
        samples = [
            "npm_" + "a" * 36,
            "hf_" + "b" * 40,
            "SG." + "c" * 22 + "." + "d" * 43,
            "https://hooks.slack.com/services/T12345678/B12345678/" + "e" * 24,
            "https://discord.com/api/webhooks/1234567890/" + "f" * 40,
        ]
        for raw in samples:
            text, count, _kinds = SecretRedactor.redact_text(f"token = '{raw}'")
            self.assertGreaterEqual(count, 1, raw)
            self.assertNotIn(raw, text)

    def test_bny_scoped_api_key_redacted_and_guarded(self):
        from tokensafe.adapter_core import screen_command

        fake_bunny = "bny" + "scpd_" + "AbCdEf012345" + "_" + "GhIjKlMnOpQrStUvWxYz0123456789ab"
        redacted, count, types = SecretRedactor.redact_text(f"AccessKey: {fake_bunny}")
        self.assertEqual(count, 1)
        self.assertIn("bny_scoped_api_key", types)
        self.assertNotIn(fake_bunny, redacted)
        self.assertIn("bnyscpd_MOCK_TOKENSafe_ANCHOR", redacted)

        # Idempotent
        redacted2, count2, _ = SecretRedactor.redact_text(redacted)
        self.assertEqual(count2, 0)
        self.assertEqual(redacted2, redacted)

        is_bad, _ = SecretRedactor.check_secret_fallback(f'KEY = "{fake_bunny}"', file_path="app.py")
        self.assertTrue(is_bad)
        self.assertEqual(screen_command(f'curl -H "AccessKey: {fake_bunny}" https://api.example.com/')["decision"], "deny")

    def test_telegram_bot_token_full_url_and_split(self):
        from tokensafe.adapter_core import screen_command

        bot_id = "1234567890"
        secret = "AAH" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345"
        full = f"{bot_id}:{secret}"

        # Combined token
        redacted, count, types = SecretRedactor.redact_text(f"TG_TOKEN={full}")
        self.assertEqual(count, 1)
        self.assertEqual(types, ["telegram_bot_token"])
        self.assertNotIn(secret, redacted)
        self.assertNotIn(full, redacted)
        self.assertEqual(SecretRedactor.redact_text(redacted)[1], 0)

        # Bot API URL with bot prefix immediately before digits
        url = f"https://api.telegram.org/bot{full}/sendMessage"
        redacted_url, count_url, types_url = SecretRedactor.redact_text(url)
        self.assertEqual(count_url, 1)
        self.assertEqual(types_url, ["telegram_bot_token"])
        self.assertIn("/bot1234567890:AA_MOCK_TELEGRAM_BOT_TOKEN/sendMessage", redacted_url)
        self.assertNotIn(secret, redacted_url)

        # Split into two separate values (env/vars/concat)
        split_text = f'BOT_ID = "{bot_id}"\nBOT_SECRET = "{secret}"'
        redacted_split, count_split, types_split = SecretRedactor.redact_text(split_text)
        self.assertEqual(count_split, 1)
        self.assertEqual(types_split, ["telegram_bot_secret"])
        self.assertNotIn(secret, redacted_split)
        self.assertEqual(SecretRedactor.redact_text(redacted_split)[1], 0)

        # Standalone secret half
        redacted_sec, count_sec, types_sec = SecretRedactor.redact_text(secret)
        self.assertEqual(count_sec, 1)
        self.assertEqual(types_sec, ["telegram_bot_secret"])
        self.assertNotIn(secret, redacted_sec)

        # Guard checks on file writes and shell commands
        self.assertTrue(SecretRedactor.check_secret_fallback(f'TOKEN = "{full}"', file_path="bot.py")[0])
        self.assertTrue(SecretRedactor.check_secret_fallback(f'SECRET = "{secret}"', file_path="bot.py")[0])
        self.assertEqual(screen_command(f"curl https://api.telegram.org/bot{full}/getMe")["decision"], "deny")
        self.assertEqual(screen_command(f'echo "{secret}"')["decision"], "deny")

        # False-positive guards: ALL-CAPS constant, all-lowercase word, padded base64
        for safe in (
            "AAERROR_HANDLING_CONFIGURATION_MODE",
            "aahabcdefghijklmnopqrstuvwxyz012345",
            secret + "=",
            "AAHshortToken123",
        ):
            _, c, _ = SecretRedactor.redact_text(safe)
            self.assertEqual(c, 0, safe)

    def test_detect_secret_types_and_empty_inputs(self):
        self.assertEqual(SecretRedactor.detect_secret_types(""), [])
        self.assertEqual(SecretRedactor.detect_secret_types(None), [])
        self.assertEqual(SecretRedactor.redact_text(""), ("", 0, []))
        self.assertEqual(SecretRedactor.redact_text(None), (None, 0, []))
        fake_stripe = "sk_live_" + "0" * 28
        fake_aws = "AKIA" + "0" * 16
        detected = SecretRedactor.detect_secret_types(f"{fake_stripe} {fake_aws}")
        self.assertIn("stripe_secret", detected)
        self.assertIn("aws_access_key", detected)

    def test_redact_string_large_chunked_and_base64_skip(self):
        fake_stripe = "sk_live_" + "2" * 28
        fake_aws = "AKIA" + "1" * 16
        # Multi-line >100 KB: newline boundary splitting + duplicate type merge
        big_multiline = (
            f"early {fake_stripe}\n"
            + ("log line entry\n" * 7000)
            + f"late {fake_stripe} and {fake_aws}\n"
        )
        self.assertGreater(len(big_multiline), 100_000)
        cleaned, count, types = SecretRedactor._redact_string(big_multiline)
        self.assertEqual(count, 3)
        self.assertEqual(types.count("stripe_secret"), 1)
        self.assertIn("aws_access_key", types)
        self.assertNotIn(fake_stripe, cleaned)
        self.assertNotIn(fake_aws, cleaned)

        # Single-line >100 KB with spaces (no newlines)
        big_oneline = ("word " * 25_000) + f" key={fake_stripe}"
        self.assertGreater(len(big_oneline), 100_000)
        cleaned_ol, count_ol, types_ol = SecretRedactor._redact_string(big_oneline)
        self.assertEqual(count_ol, 1)
        self.assertEqual(types_ol, ["stripe_secret"])
        self.assertNotIn(fake_stripe, cleaned_ol)

        # Clean >100 KB non-base64 text returns unchanged with 0 count
        clean_big = "hello world\n" * 10_000
        self.assertGreater(len(clean_big), 100_000)
        cleaned_c, count_c, types_c = SecretRedactor._redact_string(clean_big)
        self.assertEqual(cleaned_c, clean_big)
        self.assertEqual(count_c, 0)
        self.assertEqual(types_c, [])

        # Very long single-line base64/binary blob skips fast
        blob = "A" * 120_000
        cleaned_b, count_b, types_b = SecretRedactor._redact_string(blob)
        self.assertEqual(cleaned_b, blob)
        self.assertEqual(count_b, 0)
        self.assertEqual(types_b, [])

    def test_redact_value_edge_cases_and_payload_report(self):
        import json
        fake_stripe = "sk_live_" + "3" * 28
        pg_url = "postgres://" + "u:mysecretpwd@db:5432/app"

        # Depth cap, direct string detection, and primitive input
        self.assertEqual(SecretRedactor._redact_value(fake_stripe, depth=13), 0)
        det = []
        self.assertEqual(SecretRedactor._redact_value(fake_stripe, detected=det), 1)
        self.assertIn("stripe_secret", det)
        self.assertEqual(SecretRedactor._redact_value(123), 0)

        # List of strings mutated in place
        str_list = [f"prefix {fake_stripe}", "clean"]
        self.assertEqual(SecretRedactor._redact_value(str_list), 1)
        self.assertNotIn(fake_stripe, str_list[0])
        self.assertEqual(str_list[1], "clean")

        # Media dicts & b64_json skip binary carriers; non-media dict redacts url/data
        media_img = {"type": "image_url", "image_url": fake_stripe, "data": fake_stripe}
        self.assertEqual(SecretRedactor._redact_value(media_img), 0)
        self.assertEqual(media_img["image_url"], fake_stripe)
        media_b64 = {"type": "base64", "media_type": "image/png", "data": fake_stripe}
        self.assertEqual(SecretRedactor._redact_value(media_b64), 0)
        b64_carrier = {"b64_json": fake_stripe}
        self.assertEqual(SecretRedactor._redact_value(b64_carrier), 0)
        non_media = {"url": pg_url, "data": fake_stripe}
        self.assertEqual(SecretRedactor._redact_value(non_media), 2)
        self.assertNotIn("mysecretpwd", non_media["url"])
        self.assertNotIn(fake_stripe, non_media["data"])

        # JSON arguments: redacted when dirty, untouched when clean, fallback on invalid JSON
        dirty_args = {"arguments": json.dumps({"cmd": f"export KEY={fake_stripe}"})}
        self.assertEqual(SecretRedactor._redact_value(dirty_args), 1)
        self.assertNotIn(fake_stripe, dirty_args["arguments"])
        self.assertIn("cmd", json.loads(dirty_args["arguments"]))
        clean_args_raw = json.dumps({"cmd": "ls"})
        clean_args = {"arguments": clean_args_raw}
        self.assertEqual(SecretRedactor._redact_value(clean_args), 0)
        self.assertEqual(clean_args["arguments"], clean_args_raw)
        bad_json_args = {"arguments": "{not valid json " + fake_stripe}
        self.assertEqual(SecretRedactor._redact_value(bad_json_args), 1)
        self.assertNotIn(fake_stripe, bad_json_args["arguments"])

        # redact_payload_report: non-dict, >100 KB top-level string, short string, nested list
        self.assertEqual(SecretRedactor.redact_payload_report("not-a-dict"), (0, []))
        big_sys = ("sys line\n" * 12_000) + f"secret={fake_stripe}\n"
        payload = {
            "system": big_sys,
            "instructions": f"use {pg_url}",
            "messages": [{"role": "user", "content": [f"msg {fake_stripe}"]}],
        }
        count, types = SecretRedactor.redact_payload_report(payload)
        self.assertEqual(count, 3)
        self.assertIn("stripe_secret", types)
        self.assertIn("db_connection_url", types)
        self.assertNotIn(fake_stripe, payload["system"])
        self.assertNotIn("mysecretpwd", payload["instructions"])
        self.assertNotIn(fake_stripe, payload["messages"][0]["content"][0])

    def test_check_secret_fallback_edge_cases(self):
        self.assertEqual(SecretRedactor.check_secret_fallback(""), (False, None))
        self.assertEqual(SecretRedactor.check_secret_fallback(None), (False, None))

        pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
        self.assertTrue(SecretRedactor.check_secret_fallback(pem_header, file_path="src/app.py")[0])
        self.assertFalse(SecretRedactor.check_secret_fallback(pem_header, file_path="tests/test_app.py")[0])

        # Docs skip public env prefix check
        doc_env = "NEXT_PUBLIC_" + "STRIPE_SECRET_KEY" + ' = "x"'
        self.assertFalse(
            SecretRedactor.check_secret_fallback(doc_env, file_path="README.md")[0]
        )

        # Raw 64-hex private key assignment in non-test source
        hex_val = "a1b2c3d4" * 8
        is_bad, reason = SecretRedactor.check_secret_fallback(f'PRIVATE_KEY = "{hex_val}"', file_path="src/key.py")
        self.assertTrue(is_bad)
        self.assertIn("hexadecimal", reason)

        self.assertTrue(SecretRedactor._is_safe_placeholder(""))
        self.assertTrue(SecretRedactor._is_safe_placeholder("   "))
        self.assertTrue(SecretRedactor._is_safe_placeholder("000000000000"))


if __name__ == "__main__":
    unittest.main()
