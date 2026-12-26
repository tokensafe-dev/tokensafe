"""Tests for 14-language PromptCompactor, universal negated_destructive, and proxy prompt replay."""

import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tokensafe.compactor import PromptCompactor
from tokensafe.proxy_pkg import prompt_replay, server as proxy_server


class CompactorMultilingualTest(unittest.TestCase):
    def test_detect_language_14_languages(self):
        cases = [
            ("en", "why will the worker die if it was started twice"),
            ("es", "por favor arregla el archivo de la app"),
            ("de", "Die Funktion ist kaputt, bitte repariere den Fehler"),
            ("fr", "peux-tu réparer le fichier dans le projet"),
            ("pt", "você pode verificar o arquivo para mim"),
            ("it", "puoi verificare il codice della app"),
            ("ru", "почини сборку в проекте"),
            ("uk", "будь ласка, виправ помилку у файлі auth.py"),
            ("zh", "请帮我修复 auth.py 文件中的错误"),
            ("ja", "auth.py のエラーを修正してください"),
            ("ko", "auth.py 파일의 오류를 수정해 주세요"),
            ("ar", "من فضلك أصلح الخطأ في ملف auth.py"),
            ("tr", "lütfen auth.py dosyasında hatayı düzelt"),
            ("pl", "proszę napraw błąd w pliku auth.py"),
        ]
        for expected, text in cases:
            with self.subTest(expected=expected):
                self.assertEqual(PromptCompactor.detect_language(text), expected, text)

    def test_new_languages_compact_and_extract_intent(self):
        cases = [
            ("uk", "Будь ласка, перевір помилку у файлі auth.py для функції validate_token"),
            ("ar", "من فضلك أصلح الخطأ في ملف auth.py للدالة validate_token"),
            ("ko", "부탁합니다 auth.py 파일의 함수 validate_token 오류를 수정해 주세요"),
            ("tr", "Lütfen auth.py dosyasında fonksiyon validate_token hatasını düzelt"),
            ("pl", "Proszę napraw błąd w pliku auth.py dla funkcji validate_token"),
        ]
        for lang, text in cases:
            with self.subTest(lang=lang):
                res = PromptCompactor.compact(text, enable_distill=False)
                self.assertEqual(PromptCompactor.detect_language(text), lang)
                self.assertEqual(res["target_file"], "auth.py")
                self.assertEqual(res["symbol"], "validate_token")
                self.assertIn(res["action"], ("DEBUG", "AUDIT"), res)

    def test_negated_destructive_all_14_languages_never_clean(self):
        samples = [
            ("en", "Do NOT delete auth.py yet, explain what it does"),
            ("ru", "Пожалуйста, не удаляй auth.py, объясни как он работает"),
            ("uk", "Будь ласка, не видаляй auth.py, поясни як він працює"),
            ("es", "Por favor no borres auth.py, explica cómo funciona"),
            ("de", "Bitte lösche auth.py nicht, erkläre was es macht"),
            ("fr", "Ne supprime pas auth.py s'il te plaît, explique comment il marche"),
            ("pt", "Por favor não apague auth.py, explique como funciona"),
            ("it", "Per favore non cancellare auth.py, spiega come funziona"),
            ("pl", "Proszę nie usuwaj auth.py, wyjaśnij jak działa"),
            ("tr", "Lütfen auth.py dosyasını silme, nasıl çalıştığını açıkla"),
            ("zh", "请不要删除 auth.py，解释它的作用"),
            ("ja", "auth.py を削除しないでください。何をしているか説明して"),
            ("ko", "auth.py 파일을 삭제하지 마세요. 어떻게 동작하는지 설명해 주세요"),
            ("ar", "من فضلك لا تحذف auth.py واشرح كيف يعمل"),
        ]
        for lang, prompt in samples:
            with self.subTest(lang=lang):
                res = PromptCompactor.compact(prompt, enable_distill=False)
                self.assertNotEqual(res["action"], "CLEAN", f"{lang}: {res}")


class PromptReplayProxyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_preplay_")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp,
                "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
                "TOKENSAFE_TELEMETRY_DISABLED": "1",
                "TOKENSAFE_TESTS": "1",
            },
        )
        self._env.start()
        prompt_replay.reset_prompt_replay_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(prompt_replay.reset_prompt_replay_cache)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _send(self, messages):
        captured = []

        class _FakeResp:
            status = 200

            def read(self):
                return json.dumps({"id": "r1", "usage": {"input_tokens": 100, "cache_read_input_tokens": 0}}).encode("utf-8")

            def getheaders(self):
                return [("Content-Type", "application/json")]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        body = json.dumps({"model": "claude-sonnet-4-5", "messages": messages}).encode("utf-8")
        handler = proxy_server.TokenSafeProxyHandler.__new__(proxy_server.TokenSafeProxyHandler)
        handler.headers = {"Content-Length": str(len(body)), "Authorization": "Bearer test-key"}
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        def _fake_open(req, timeout=30.0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        with patch.dict(os.environ, {"TOKENSAFE_UPSTREAM_URL": "https://api.anthropic.com/v1/messages"}), \
             patch("urllib.request.urlopen", side_effect=_fake_open):
            handler.handle_chat_completions()
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_proxy_replace_replays_byte_identical_history_on_next_turn(self):
        long_prompt = (
            "Hello there, could you please kindly help me refactor the function calculate_billing_total "
            "in src/billing.py? Basically I would like you to make sure to add redis caching and make it "
            "async so that it is much faster across the project, and please make sure to check error "
            "handling and logging and database connection pooling and timeout retries. "
            "Please kindly verify everything carefully when you are done. Thank you in advance!"
        )
        uncached_old = "Earlier turn that was never rewritten."
        turn1 = self._send([
            {"role": "system", "content": "Static system."},
            {"role": "user", "content": uncached_old},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": long_prompt},
        ])
        self.assertEqual(turn1["messages"][0]["content"], uncached_old)
        rewritten_turn1 = turn1["messages"][2]["content"]
        self.assertNotEqual(rewritten_turn1, long_prompt)
        self.assertTrue(rewritten_turn1.startswith("(REFACTOR "), rewritten_turn1)

        # Turn 2: client resends raw long_prompt in history -> MUST replay byte-identical rewrite.
        turn2 = self._send([
            {"role": "system", "content": "Static system."},
            {"role": "user", "content": uncached_old},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": long_prompt},
            {"role": "assistant", "content": "Done."},
            {"role": "user", "content": "Thanks, now summarize."},
        ])
        self.assertEqual(turn2["messages"][0]["content"], uncached_old)
        self.assertEqual(turn2["messages"][2]["content"], rewritten_turn1)

    def test_anthropic_multiblock_replay_preserves_synthetic_frames(self):
        prompt_replay.put_cached_prompt_replacement("raw verbose prompt", "(DEBUG app.py \"fix\")")
        msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "<system-reminder>keep me</system-reminder>\nraw verbose prompt"},
                    {"type": "tool_result", "tool_use_id": "tu1", "content": "tool out"},
                ],
            },
            {"role": "assistant", "content": "ok"},
        ]

        def _unwrap(m):
            blk = m["content"][0]
            return blk["text"], lambda v: blk.__setitem__("text", v)

        count = prompt_replay.replay_historical_user_prompts(msgs, _unwrap)
        self.assertEqual(count, 1)
        self.assertIn("<system-reminder>keep me</system-reminder>", msgs[0]["content"][0]["text"])
        self.assertIn('(DEBUG app.py "fix")', msgs[0]["content"][0]["text"])
        self.assertEqual(msgs[0]["content"][1]["content"], "tool out")

    def test_prompt_replay_disk_persistence_ttl_and_lru_eviction(self):
        prompt_replay.put_cached_prompt_replacement("raw_p", "compacted_p")
        # Reset in-memory cache and confirm reload from prompt_replay_cache.json
        with prompt_replay._LOCK:
            prompt_replay._CACHE.clear()
            prompt_replay._LOADED_DIR = None
        self.assertEqual(prompt_replay.get_cached_prompt_replacement("raw_p"), "compacted_p")

        # Expired entry returns None and is dropped
        with prompt_replay._LOCK:
            k = prompt_replay._cache_key("raw_p")
            prompt_replay._CACHE[k] = (0.0, "compacted_p")
        self.assertIsNone(prompt_replay.get_cached_prompt_replacement("raw_p"))

        # LRU bound enforced
        with patch.object(prompt_replay, "CACHE_MAX_ENTRIES", 3):
            for i in range(5):
                prompt_replay.put_cached_prompt_replacement(f"p_{i}", f"c_{i}")
            self.assertIsNone(prompt_replay.get_cached_prompt_replacement("p_0"))
            self.assertEqual(prompt_replay.get_cached_prompt_replacement("p_4"), "c_4")
        self.assertIsNone(prompt_replay.get_cached_prompt_replacement("   "))
        self.assertEqual(prompt_replay.replay_historical_user_prompts([], lambda m: ("", None)), 0)


if __name__ == "__main__":
    unittest.main()
