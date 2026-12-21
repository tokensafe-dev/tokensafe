"""String-catalog parser, lint heuristics, byte-preserving apply, and surfaces."""

import io
import contextlib
import json
import os
import shutil
import tempfile
import unittest

from tokensafe.format_parsers.i18n_strings import (
    StringCatalogReducer,
    parse,
    placeholders,
    sniff,
    try_parse,
)
from tokensafe import i18n_catalog as catalog_mod
from tokensafe.stash import retrieve_block


# 40+ lines and 15+ leaves, so the reducer's size floor is satisfied.
BASE_TS = """export const landing = {
  hero: {
    title1: 'You pay for lines nobody reads.',
    title2: "It's done before it works.",
    // translators: keep the arrow glyph
    deck:
      'A sentence about reading less, checking more and never guessing.',
  },
  rows: [
    { kicker: 'Too much code', title: 'It reads the whole file' },
    { kicker: 'Leaked keys', title: 'It drags secrets into the log' },
  ],
  chips: ['Read less', 'Repeat less', 'Expose less'],
  legal: {
    scopeBefore: 'your access to ',
    scopeAfter: ', the TokenSafe terms.',
  },
  pricing: {
    title: 'Team plan',
    price: '${amount} per seat',
    cta: 'Start a trial with {count} seats',
  },
  footer: {
    note: 'Local first.',
    brand: 'TokenSafe Community Edition',
    docs: 'Read the docs',
  },
  nav: {
    home: 'Home',
    pricing: 'Pricing',
    docs: 'Docs',
    about: 'About',
    blog: 'Blog',
    admin: 'Admin',
    terms: 'Terms',
    privacy: 'Privacy',
    contact: 'Contact',
    status: 'Status',
    login: 'Log in',
    signup: 'Sign up',
    faq: 'FAQ',
    bench: 'Benchmarks',
    oumv: 'Sextant',
    dashboard: 'Dashboard',
    account: 'Account',
    billing: 'Billing',
  },
}
"""


def _pseudo_translate(text):
    """Rewrites every prose value into filler words, keeping terms and placeholders."""
    replacements = []
    for entry in parse(text):
        parts = entry.value.split()
        if len(parts) < 3:
            continue
        if any(term in entry.value for term in ("TokenSafe", "OUMV", "Sextant", "MCP", "OCC")):
            continue
        # Placeholders must survive the pseudo-translation, so keep them in place.
        new_parts = [
            part if ("{" in part and "}" in part) else "слово"
            for part in parts
        ]
        literal = "'" + " ".join(new_parts) + "'"
        replacements.append((entry.value_start, entry.value_end, literal))
    for start, end, literal in sorted(replacements, reverse=True):
        text = text[:start] + literal + text[end:]
    return text


class CatalogRepoMixin:
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="tokensafe-i18n-")
        self._old_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self._tmp, "data")
        os.makedirs(os.environ["TOKENSAFE_DATA_DIR"], exist_ok=True)
        self.messages = os.path.join(self._tmp, "proj", "src", "i18n", "messages")
        os.makedirs(os.path.join(self.messages, "en"))
        catalog_mod.clear_cache()

    def tearDown(self):
        catalog_mod.clear_cache()
        if self._old_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._old_data_dir
        shutil.rmtree(self._tmp, ignore_errors=True)

    def write(self, locale, name, text):
        locale_dir = os.path.join(self.messages, locale)
        os.makedirs(locale_dir, exist_ok=True)
        path = os.path.join(locale_dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        catalog_mod.clear_cache()
        return path


class TestParser(CatalogRepoMixin, unittest.TestCase):
    def test_parses_wrapped_values_comments_and_arrays(self):
        entries, error = try_parse(BASE_TS)
        self.assertIsNone(error)
        values = {e.path: e.value for e in entries}
        self.assertEqual(values["landing.hero.title1"], "You pay for lines nobody reads.")
        # Value wrapped onto the next line by Prettier.
        self.assertTrue(values["landing.hero.deck"].startswith("A sentence about reading"))
        # Double quotes because the value holds an apostrophe.
        self.assertEqual(values["landing.hero.title2"], "It's done before it works.")
        # Arrays of flat objects and of bare strings.
        self.assertEqual(values["landing.rows[1].kicker"], "Leaked keys")
        self.assertEqual(values["landing.chips[2]"], "Expose less")

    def test_trailing_space_is_data(self):
        entries, _ = try_parse(BASE_TS)
        values = {e.path: e.value for e in entries}
        self.assertEqual(values["landing.legal.scopeBefore"], "your access to ")
        self.assertEqual(values["landing.legal.scopeAfter"], ", the TokenSafe terms.")

    def test_spans_point_at_the_literal(self):
        entries = parse(BASE_TS)
        entry = next(e for e in entries if e.path == "landing.pricing.price")
        self.assertEqual(BASE_TS[entry.value_start:entry.value_end], "'${amount} per seat'")

    def test_shorthand_index_aggregator_parses_empty(self):
        entries, error = try_parse("export const en = { common, nav, landing }\n")
        self.assertIsNone(error)
        self.assertEqual(entries, [])

    def test_placeholders_strip_rich_markup(self):
        self.assertEqual(placeholders("Hi {name}, {em}there{/em} — {count}"), ["count", "name"])

    def test_sniff_detects_catalog_and_rejects_code(self):
        self.assertTrue(sniff(BASE_TS))
        self.assertFalse(sniff("import os\n\n\ndef main():\n    return os.getcwd()\n"))

    def test_path_gate(self):
        self.assertTrue(StringCatalogReducer.is_string_catalog("/p/messages/ru/landing.ts"))
        self.assertTrue(StringCatalogReducer.is_string_catalog("/p/locales/fr.json"))
        self.assertFalse(StringCatalogReducer.is_string_catalog("/p/src/landing.ts"))
        self.assertFalse(StringCatalogReducer.is_string_catalog("/p/messages/ru/notes.md"))


class TestReducer(CatalogRepoMixin, unittest.TestCase):
    def test_digest_is_reversible_and_smaller(self):
        reduced, was_reduced = StringCatalogReducer.reduce(BASE_TS, "landing.ts")
        self.assertTrue(was_reduced)
        self.assertIn("[TokenSafe Catalog Digest:", reduced)
        self.assertIn("landing.hero", reduced)
        self.assertNotIn("You pay for lines nobody reads.", reduced)
        self.assertEqual(retrieve_block(reduced), BASE_TS)
        self.assertLess(len(reduced), len(BASE_TS))

    def test_small_catalog_passes_through(self):
        small = "export const x = {\n  a: 'one',\n  b: 'two',\n}\n"
        reduced, was_reduced = StringCatalogReducer.reduce(small, "x.ts")
        self.assertFalse(was_reduced)
        self.assertEqual(reduced, small)


class TestLint(CatalogRepoMixin, unittest.TestCase):
    def _lint_with_target(self, target_text):
        self.write("en", "landing.ts", BASE_TS)
        self.write("ru", "landing.ts", target_text)
        return catalog_mod.lint(self.messages, "ru", "en")

    def test_reports_missing_orphan_and_placeholder_drift(self):
        target = (
            BASE_TS
            .replace("You pay for lines nobody reads.", "Вы платите за строки, которые никто не читает.")
            .replace("Start a trial with {count} seats", "Начать триал")
            .replace("    docs: 'Read the docs',\n", "    docs: 'Read the docs',\n    extra: 'Лишний ключ',\n")
            .replace("    home: 'Home',\n", "")
        )
        result = self._lint_with_target(target)
        reasons = {item["path"]: item["reasons"] for item in result["suspects"]}
        self.assertIn("placeholder_mismatch", reasons["landing.pricing.cta"])
        self.assertIn("missing", reasons["landing.nav.home"])
        self.assertIn("orphan", reasons["landing.footer.extra"])
        self.assertEqual(result["stats"]["missing"], 1)
        self.assertEqual(result["stats"]["orphan"], 1)

    def test_identical_prose_is_high_brand_is_low(self):
        target = (
            BASE_TS
            .replace("You pay for lines nobody reads.", "You pay for lines nobody reads.")
            .replace("Team plan", "Team plan")
            .replace("TokenSafe Community Edition", "TokenSafe Community Edition")
        )
        result = self._lint_with_target(target)
        by_path = {item["path"]: item for item in result["suspects"]}
        self.assertEqual(by_path["landing.hero.title1"]["severity"], "high")
        # Brand-only strings stay identical on purpose: reported, not escalated.
        self.assertEqual(by_path["landing.footer.brand"]["severity"], "low")
        self.assertIn("identical", by_path["landing.footer.brand"]["reasons"])

    def test_brand_dropped_is_high(self):
        target = BASE_TS.replace("'TokenSafe Community Edition'", "'Сообщество'")
        result = self._lint_with_target(target)
        by_path = {item["path"]: item for item in result["suspects"]}
        self.assertIn("glossary:TokenSafe", by_path["landing.footer.brand"]["reasons"])
        self.assertEqual(by_path["landing.footer.brand"]["severity"], "high")

    def test_severity_filter_reports_both_counts(self):
        target = BASE_TS.replace("Team plan", "Team plan")
        result = self._lint_with_target(target)
        high_only = catalog_mod.lint(self.messages, "ru", "en", severity="high")
        self.assertEqual(high_only["stats"]["total_suspects"], result["stats"]["total_suspects"])
        self.assertLessEqual(high_only["stats"]["suspects"], result["stats"]["total_suspects"])
        self.assertTrue(all(s["severity"] == "high" for s in high_only["suspects"]))

    def test_clean_locale_has_no_high_suspects(self):
        target = _pseudo_translate(BASE_TS)
        result = self._lint_with_target(target)
        high = [s for s in result["suspects"] if s["severity"] == "high"]
        self.assertEqual(high, [])


class TestApply(CatalogRepoMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.write("en", "landing.ts", BASE_TS)
        self.path = self.write("ru", "landing.ts", BASE_TS)

    def _read(self):
        with open(self.path, "r", encoding="utf-8") as handle:
            return handle.read()

    def test_dry_run_does_not_write(self):
        before = self._read()
        result = catalog_mod.apply(
            self.messages, "ru", {"landing.hero.title1": "Новая строка"}, dry_run=True,
        )
        self.assertEqual([c["path"] for c in result["changed"]], ["landing.hero.title1"])
        self.assertEqual(result["written_files"], [])
        self.assertEqual(self._read(), before)
        self.assertIn("-    title1: 'You pay for lines nobody reads.'", result["diff"])

    def test_writes_only_the_patched_line(self):
        expected = self._read().replace(
            "title1: 'You pay for lines nobody reads.'",
            "title1: 'Новая строка'",
        )
        result = catalog_mod.apply(self.messages, "ru", {"landing.hero.title1": "Новая строка"})
        self.assertEqual(result["refused"], {})
        self.assertEqual(self._read(), expected)
        catalog_mod.clear_cache()
        parsed = catalog_mod.load_locale(self.messages, "ru")
        self.assertEqual(parsed.entries["landing.hero.title1"].value, "Новая строка")

    def test_add_inserts_a_new_key_after_the_anchor_line(self):
        result = catalog_mod.apply(
            self.messages, "ru", {"landing.hero.eyebrow": "Новый бейдж"},
            add=True, after="landing.hero.title1",
        )
        self.assertEqual(result["refused"], {})
        catalog_mod.clear_cache()
        parsed = catalog_mod.load_locale(self.messages, "ru")
        self.assertEqual(parsed.entries["landing.hero.eyebrow"].value, "Новый бейдж")
        self.assertEqual(parsed.entries["landing.hero.title1"].value,
                         "You pay for lines nobody reads.")
        body = self._read()
        self.assertIn("title1: 'You pay for lines nobody reads.',", body)
        self.assertIn("eyebrow: 'Новый бейдж'", body)

    def test_add_prefers_the_last_leaf_under_a_prefix_anchor(self):
        result = catalog_mod.apply(
            self.messages, "ru", {"landing.hero.eyebrow": "Бейдж"},
            add=True, after="landing.hero",
        )
        self.assertEqual(result["refused"], {})
        self.assertEqual(result["changed"][0]["anchor"], "landing.hero.deck")

    def test_add_without_an_anchor_names_the_flag(self):
        result = catalog_mod.apply(
            self.messages, "ru", {"landing.hero.eyebrow": "x"}, add=True,
        )
        self.assertIn("--add --after", result["refused"]["landing.hero.eyebrow"])

    def test_add_refuses_a_nested_path(self):
        result = catalog_mod.apply(
            self.messages, "ru", {"landing.hero.deep.key": "x"},
            add=True, after="landing.hero.title1",
        )
        self.assertIn("flat key", result["refused"]["landing.hero.deep.key"])

    def test_refuses_a_locale_that_escapes_the_messages_dir(self):
        for locale in ("../outside", "..", "ru/../../x", ".hidden"):
            with self.assertRaises(ValueError):
                catalog_mod.load_locale(self.messages, locale)

    def test_skips_a_catalog_symlinked_outside_the_locale_dir(self):
        import tempfile
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(outside, ignore_errors=True))
        with open(os.path.join(outside, 'evil.ts'), 'w', encoding='utf-8') as handle:
            handle.write("export default { evil: 'from outside' }\n")
        link = os.path.join(self.messages, 'ru', 'zz-evil.ts')
        os.symlink(os.path.join(outside, 'evil.ts'), link)
        self.addCleanup(lambda: os.path.exists(link) and os.unlink(link))
        catalog_mod.clear_cache()
        parsed = catalog_mod.load_locale(self.messages, 'ru')
        self.assertNotIn('evil', parsed.entries)

    def test_switches_quote_when_value_holds_an_apostrophe(self):
        result = catalog_mod.apply(self.messages, "ru", {"landing.hero.title2": "C'est fait."})
        self.assertEqual(result["refused"], {})
        self.assertIn('title2: "C\'est fait."', self._read())

    def test_refuses_placeholder_drift_and_unknown_paths(self):
        result = catalog_mod.apply(self.messages, "ru", {
            "landing.pricing.cta": "Начать триал",
            "landing.nope.missing": "x",
        })
        self.assertEqual(result["changed"], [])
        self.assertIn("placeholder mismatch", result["refused"]["landing.pricing.cta"])
        self.assertIn("not found", result["refused"]["landing.nope.missing"])
        self.assertIn("{count} seats", self._read())

    def test_preserves_trailing_space_value(self):
        result = catalog_mod.apply(self.messages, "ru", {"landing.legal.scopeBefore": "ваш доступ к "})
        self.assertEqual(result["refused"], {})
        self.assertIn("scopeBefore: 'ваш доступ к '", self._read())


class TestCoverageAndSurfaces(CatalogRepoMixin, unittest.TestCase):
    def test_coverage_flags_untranslated_and_missing(self):
        self.write("en", "landing.ts", BASE_TS)
        self.write("ru", "landing.ts", BASE_TS.replace("    home: 'Home',\n", ""))
        result = catalog_mod.coverage(self.messages, "en")
        ru = next(row for row in result["locales"] if row["locale"] == "ru")
        self.assertEqual(ru["missing"], 1)
        self.assertEqual(ru["orphan"], 0)
        self.assertGreater(ru["identical_to_base"], 0)
        en = next(row for row in result["locales"] if row["locale"] == "en")
        self.assertEqual(en["identical_to_base"], 0)

    def test_show_supports_prefix_expansion(self):
        self.write("en", "landing.ts", BASE_TS)
        self.write("ru", "landing.ts", BASE_TS)
        payload = catalog_mod.show(self.messages, "ru", ["landing.hero", "landing.hero.title1"])
        values = payload["values"]
        self.assertEqual(values["landing.hero.title1"], "You pay for lines nobody reads.")
        self.assertIn("landing.hero.deck", values["landing.hero"])

    def test_resolve_messages_dir_prefers_src_i18n(self):
        self.write("en", "landing.ts", BASE_TS)
        project_root = os.path.join(self._tmp, "proj")
        self.assertEqual(
            catalog_mod.resolve_messages_dir(project_root),
            os.path.abspath(self.messages),
        )

    def test_cli_help_returns_zero(self):
        from tokensafe.cli import main
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            main(["dict", "--help"])
        out = buffer.getvalue()
        self.assertIn("tokensafe dict lint", out)
        self.assertIn("--dry-run", out)

    def test_mcp_dict_action_lints(self):
        from tokensafe.mcp_server import handle_tool_call
        self.write("en", "landing.ts", BASE_TS)
        # Identical prose (>=12 chars) must surface as a suspect.
        self.write("ru", "landing.ts", BASE_TS.replace("It reads the whole file", "It reads the whole file"))
        result = handle_tool_call(
            "run_helper",
            {"action": "dict", "command": "lint --locale ru --json", "cwd": os.path.join(self._tmp, "proj")},
        )
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["locale"], "ru")
        self.assertIn("landing.rows[0].title", {s["path"] for s in payload["suspects"]})

    def test_mcp_dict_action_errors_without_catalog(self):
        from tokensafe.mcp_server import handle_tool_call
        result = handle_tool_call(
            "run_helper",
            {"action": "dict", "command": "coverage", "cwd": os.path.join(self._tmp, "empty")},
        )
        self.assertTrue(result.get("isError"))
        self.assertIn("no message catalog", result["content"][0]["text"])

    def test_mcp_read_returns_digest_and_restores(self):
        from tokensafe.mcp_server import handle_tool_call
        self.write("en", "landing.ts", BASE_TS)
        path = self.write("ru", "landing.ts", BASE_TS)
        result = handle_tool_call("smart_read_file", {"path": path})
        text = result["content"][0]["text"]
        self.assertIn("[TokenSafe Catalog Digest:", text)
        import re
        match = re.search(r"#([0-9a-f]{8})", text)
        self.assertIsNotNone(match)
        restored = handle_tool_call("run_helper", {"action": "expand", "hash": match.group(1)})
        self.assertEqual(restored["content"][0]["text"], BASE_TS)


    def test_ranged_read_of_a_catalog_returns_raw_lines_not_the_digest(self):
        from tokensafe.mcp_server import handle_tool_call
        path = self.write("ru", "landing.ts", BASE_TS)
        result = handle_tool_call("smart_read_file", {"path": path, "start_line": 1, "end_line": 5})
        text = result["content"][0]["text"]
        self.assertIn("TOCP Raw Slice: lines 1-", text)
        self.assertNotIn("Catalog Digest", text)

    def test_force_full_returns_the_raw_catalog_not_the_digest(self):
        from tokensafe.mcp_server import handle_tool_call
        path = self.write("ru", "landing.ts", BASE_TS)
        result = handle_tool_call("smart_read_file", {"path": path, "force_full": True})
        text = result["content"][0]["text"]
        self.assertNotIn("Catalog Digest", text)
        self.assertIn(BASE_TS.splitlines()[0], text)

    def test_keys_filter_returns_exact_values_instead_of_the_digest(self):
        from tokensafe.mcp_server import handle_tool_call
        path = self.write("ru", "landing.ts", BASE_TS)
        result = handle_tool_call("smart_read_file", {"path": path, "keys": ["landing.hero.title1"]})
        text = result["content"][0]["text"]
        self.assertNotIn("Catalog Digest", text)
        self.assertIn("landing.hero.title1", text)
        self.assertIn("You pay for lines nobody reads.", text)
        self.assertIn("1 of", text)
        self.assertNotIn("landing.footer", text)

    def test_keys_filter_accepts_a_prefix_and_comma_string(self):
        from tokensafe.mcp_server import handle_tool_call
        path = self.write("ru", "landing.ts", BASE_TS)
        result = handle_tool_call("smart_read_file", {"path": path, "key": "landing.hero,landing.nope"})
        text = result["content"][0]["text"]
        self.assertIn("landing.hero.deck", text)
        self.assertIn("landing.hero.title1", text)
        self.assertNotIn("landing.footer.note", text)
        self.assertIn("# not found: landing.nope", text)

    def test_digest_advises_the_real_show_syntax(self):
        from tokensafe.mcp_server import handle_tool_call
        path = self.write("ru", "landing.ts", BASE_TS)
        text = handle_tool_call("smart_read_file", {"path": path})["content"][0]["text"]
        self.assertIn("show --locale <locale> --keys", text)
        self.assertNotIn("show <locale> <path>", text)

    def test_mcp_dict_action_advertises_root_in_its_schema(self):
        from tokensafe.mcp_server import FULL_TOOLS, TOOLS
        tool = next(t for t in TOOLS if t["name"] == "run_helper")
        self.assertIn("root", tool["inputSchema"]["properties"])
        # Alias `cwd` stays advertised in FULL_TOOLS and accepted by the handler.
        full_tool = next(t for t in FULL_TOOLS if t["name"] == "run_helper")
        self.assertIn("cwd", full_tool["inputSchema"]["properties"])

    def test_mcp_dict_action_accepts_root(self):
        from tokensafe.mcp_server import handle_tool_call
        self.write("en", "landing.ts", BASE_TS)
        self.write("ru", "landing.ts", BASE_TS)
        result = handle_tool_call(
            "run_helper",
            {"action": "dict", "command": "lint --locale ru --json", "root": os.path.join(self._tmp, "proj")},
        )
        self.assertNotIn("isError", result, result)

    def test_mcp_dict_without_a_named_root_retries_the_live_turn_repo(self):
        from unittest.mock import patch
        from tokensafe import mcp_server
        from tokensafe.mcp_server import handle_tool_call
        self.write("en", "landing.ts", BASE_TS)
        self.write("ru", "landing.ts", BASE_TS)
        live = os.path.join(self._tmp, "proj")
        with patch.object(mcp_server, "_recent_hook_workspace", return_value=live):
            result = handle_tool_call("run_helper", {"action": "dict", "command": "coverage"})
        self.assertNotIn("isError", result, result)

    def test_mcp_dict_error_does_not_point_at_a_raw_read(self):
        from tokensafe.mcp_server import handle_tool_call
        result = handle_tool_call(
            "run_helper", {"action": "dict", "command": "coverage", "cwd": os.path.join(self._tmp, "empty")}
        )
        text = result["content"][0]["text"]
        self.assertIn("no message catalog", text)
        self.assertIn("root='<project>'", text)
        self.assertNotIn("read_file", text)


class TestProxyCatalogFold(CatalogRepoMixin, unittest.TestCase):
    """The proxy reaches native host reads, so the fold is age-blind."""

    def _catalog(self, n=60):
        lines = ["export const demo = {"]
        for i in range(n):
            lines.append(f"  key{i}: 'Sentence number {i} with enough words to matter.',")
        lines.append("}")
        return "\n".join(lines)

    def _messages(self, catalog_text):
        return [
            {"role": "user", "content": "review the translations"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"path": "src/i18n/messages/ru/demo.ts"})},
                }],
            },
            # Deliberately the LAST message: the generic ledger protects the
            # recent tail, and that protection is exactly what let the 28M run
            # keep 18 catalogs alive.
            {"role": "tool", "tool_call_id": "call_1", "content": catalog_text},
        ]

    def test_catalog_folded_even_in_recent_tail(self):
        from tokensafe.result_ledger import fold_catalog_results
        catalog_text = self._catalog()
        messages = self._messages(catalog_text)
        folded, stats = fold_catalog_results(messages, record_metrics=False)
        self.assertEqual(stats["folded"], 1)
        self.assertGreater(stats["saved_tokens"], 0)
        self.assertIn("[TokenSafe Catalog Digest:", folded[-1]["content"])
        self.assertEqual(retrieve_block(folded[-1]["content"]), catalog_text)

    def test_fold_is_idempotent(self):
        from tokensafe.result_ledger import fold_catalog_results
        messages = self._messages(self._catalog())
        once, _ = fold_catalog_results(messages, record_metrics=False)
        twice, stats = fold_catalog_results(once, record_metrics=False)
        self.assertEqual(stats["folded"], 0)
        self.assertEqual(twice[-1]["content"], once[-1]["content"])

    def test_non_catalog_tool_result_is_left_alone(self):
        from tokensafe.result_ledger import fold_catalog_results
        messages = self._messages("plain command output\n" * 200)
        out, stats = fold_catalog_results(messages, record_metrics=False)
        self.assertEqual(stats["folded"], 0)
        self.assertEqual(out[-1]["content"], messages[-1]["content"])

    def test_master_switch_disables_the_fold(self):
        from tokensafe.result_ledger import fold_catalog_results
        messages = self._messages(self._catalog())
        os.environ["TOKENSAFE_TOOL_LEDGER"] = "0"
        try:
            _out, stats = fold_catalog_results(messages, record_metrics=False)
        finally:
            os.environ.pop("TOKENSAFE_TOOL_LEDGER", None)
        self.assertEqual(stats["folded"], 0)


if __name__ == "__main__":
    unittest.main()
