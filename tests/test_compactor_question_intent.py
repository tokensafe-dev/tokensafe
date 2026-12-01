"""TOCP intent regressions: questions / check / assess prompts must not compile
to a mutating action, and a file merely mentioned in a question is no target."""
import unittest

from tokensafe.compactor import PromptCompactor

AUDIT_QUESTION_RU = (
    "1. Проверь засикану ли у нас skill, agents.md, global rule, mcp и proxy "
    "2. Всё ли оптимизировано и правильно сделано в mcp? "
    "3. Как ты оцениваешь в целом полезность продукта (tokensafe + oumv)?"
)


def _compact(text):
    return PromptCompactor.compact(text, enable_distill=False)


class TestQuestionIntent(unittest.TestCase):
    def test_reported_russian_audit_question(self):
        res = _compact(AUDIT_QUESTION_RU)
        self.assertIn(res["action"], ("AUDIT", "EXPLAIN"))
        self.assertNotEqual(res["action"], "CREATE")
        self.assertEqual(res["target_file"], "")
        self.assertNotIn("(CREATE", res["compact_text"])
        # the mention survives intact in the payload (not mangled to 'agents md')
        self.assertIn("agents.md", res["compact_text"])

    def test_russian_participles_are_not_create(self):
        for text in (
            "Оцени, всё ли правильно сделано в compactor.py?",
            "Проверь, создано ли окружение и добавлен ли ключ в конфиг",
        ):
            with self.subTest(text=text):
                self.assertNotEqual(_compact(text)["action"], "CREATE")

    def test_assess_verbs_map_to_audit(self):
        self.assertEqual(_compact("Оцени качество кода в модуле поиска")["action"], "AUDIT")
        self.assertEqual(_compact("Please assess the quality of the search module")["action"], "AUDIT")

    def test_how_question_with_add_is_explain(self):
        res = _compact("How do I add a new route to server.py?")
        self.assertEqual(res["action"], "EXPLAIN")

    def test_unclassified_question_is_explain_and_list_mention_dropped(self):
        res = _compact("Is everything in auth.py and session.py correctly done?")
        self.assertEqual(res["action"], "EXPLAIN")
        self.assertEqual(res["target_file"], "")

    def test_explicit_create_verbs_still_create(self):
        for text, target in (
            ("Can you create a new file utils.py with a slugify helper?", "utils.py"),
            ("Добавь в agents.md раздел про прокси", "agents.md"),
            ("Напиши новый модуль parser.py для разбора логов", "parser.py"),
            ("Сделай новый endpoint в server.py для health check", "server.py"),
        ):
            with self.subTest(text=text):
                res = _compact(text)
                self.assertEqual(res["action"], "CREATE")
                self.assertEqual(res["target_file"], target)

    def test_imperative_after_question_keeps_mutation(self):
        res = _compact("Why is the cache cold? Add a warmup step to boot.py")
        self.assertEqual(res["action"], "CREATE")
        self.assertEqual(res["target_file"], "boot.py")

    def test_single_file_audit_keeps_target(self):
        res = _compact("Проверь agents.md на устаревшие правила")
        self.assertEqual(res["action"], "AUDIT")
        self.assertEqual(res["target_file"], "agents.md")


if __name__ == "__main__":
    unittest.main()
