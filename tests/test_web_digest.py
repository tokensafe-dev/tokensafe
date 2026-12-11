"""Web digest: structural map plus section/lines/query retrieval.

The point of the feature is that a large page never arrives as a blind head+tail
cut: the caller gets a heading map with line ranges and pays for one section.
Every test here is offline — ``fetch_url`` is stubbed.
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.web_reader import WebReader, _parse_line_span


def _page(sections=40, filler=8):
    lines = [
        "# [TokenSafe Web Extract: https://example.com/doc]",
        "",
        "Intro paragraph.",
        "",
    ]
    for index in range(1, sections + 1):
        lines.append(f"## Section {index} Heading")
        lines.append("")
        lines.append((f"Body of section {index}. " * filler).strip())
        lines.append("")
    lines.append("## Methods")
    lines.append("")
    lines.append("`capacity` returns the allocated capacity of the string buffer.")
    lines.append("")
    lines.append(
        '[TokenSafe folded: #abc12345 (900 lines / 40000 chars omitted) — call '
        'run_helper(action="expand", hash="abc12345") to restore raw content]'
    )
    return "\n".join(lines)


class TestLineSpan(unittest.TestCase):
    def test_accepts_dash_colon_and_single_line(self):
        self.assertEqual(_parse_line_span("10-40"), (10, 40))
        self.assertEqual(_parse_line_span("10:40"), (10, 40))
        self.assertEqual(_parse_line_span("12"), (12, 132))
        self.assertIsNone(_parse_line_span(""))
        self.assertIsNone(_parse_line_span("nonsense"))


class TestWebDigest(unittest.TestCase):
    def setUp(self):
        self.page = _page()
        self._real_fetch = WebReader.fetch_url

    def tearDown(self):
        WebReader.fetch_url = self._real_fetch

    def _stub(self, body):
        WebReader.fetch_url = classmethod(
            lambda cls, url, timeout=8.0, force_refresh=False, custom_headers=None: (
                body,
                True,
                None,
            )
        )

    def test_map_lists_headings_with_line_ranges_and_skips_boilerplate(self):
        view = WebReader.render_map(self.page, "https://example.com/doc")
        self.assertIn("Section 1 Heading", view)
        self.assertIn("Methods", view)
        self.assertNotIn("[TokenSafe Web Extract", view)
        self.assertNotIn("[TokenSafe folded:", view)
        self.assertIn("[jump:", view)
        self.assertRegex(view, r"L\d+-\d+ Section 1 Heading")

    def test_map_stays_inside_the_budget(self):
        view = WebReader.render_map(self.page, "https://example.com/doc", budget_bytes=900)
        self.assertLessEqual(len(view.encode("utf-8")), 900)
        self.assertIn("more sections", view)

    def test_map_survives_a_page_with_no_headings(self):
        view = WebReader.render_map("plain text\n" * 5_000, "https://example.com/flat")
        self.assertIn("no headings", view)
        self.assertIn("[jump:", view)
        self.assertIn("more lines", view)
        self.assertLessEqual(len(view.encode("utf-8")), 8_800)

    def test_find_section_by_title_index_substring_and_miss(self):
        self.assertEqual(WebReader.find_section(self.page, "Methods").title, "Methods")
        self.assertEqual(WebReader.find_section(self.page, "3").title, "Section 3 Heading")
        self.assertEqual(
            WebReader.find_section(self.page, "section 7 heading").title, "Section 7 Heading"
        )
        self.assertIsNone(WebReader.find_section(self.page, "not-there-at-all"))

    def test_rank_sections_finds_the_buried_fact(self):
        ranked = WebReader.rank_sections(self.page, "allocated capacity buffer")
        self.assertTrue(ranked)
        self.assertEqual(ranked[0].title, "Methods")

    def test_read_view_returns_body_when_it_fits(self):
        self._stub("## Tiny\n\nshort body\n")
        text, ok, err = WebReader.read_view("https://example.com/small")
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(WebReader.last_view, "body")
        self.assertEqual(text, "## Tiny\n\nshort body\n")

    def test_read_view_returns_map_when_over_budget(self):
        self._stub(self.page)
        text, ok, _ = WebReader.read_view("https://example.com/doc", budget_bytes=1_200)
        self.assertTrue(ok)
        self.assertEqual(WebReader.last_view, "map")
        self.assertLessEqual(len(text.encode("utf-8")), 1_200)

    def test_read_view_section_matches_cached_lines(self):
        self._stub(self.page)
        text, ok, _ = WebReader.read_view("https://example.com/doc", section="Methods")
        self.assertTrue(ok)
        self.assertEqual(WebReader.last_view, "section")
        self.assertIn("L", text.splitlines()[0])
        self.assertIn("allocated capacity", text)

    def test_read_view_lines_are_1_based_and_bounded(self):
        self._stub(self.page)
        rows = self.page.splitlines()
        text, ok, _ = WebReader.read_view("https://example.com/doc", lines="5-9")
        self.assertTrue(ok)
        self.assertEqual(WebReader.last_view, "lines")
        body = text.split("\n\n", 1)[1]
        self.assertEqual(body.splitlines(), rows[4:9])

    def test_read_view_lines_past_the_end_is_explained(self):
        self._stub(self.page)
        text, ok, _ = WebReader.read_view("https://example.com/doc", lines="99999-100050")
        self.assertTrue(ok)
        self.assertIn("past the end", text)

    def test_read_view_query_returns_the_best_sections(self):
        self._stub(self.page)
        text, ok, _ = WebReader.read_view("https://example.com/doc", query="allocated capacity")
        self.assertTrue(ok)
        self.assertEqual(WebReader.last_view, "query")
        self.assertIn("Methods", text)
        self.assertLessEqual(len(text.encode("utf-8")), 8_800)

    def test_read_view_unknown_section_falls_back_to_the_map(self):
        self._stub(self.page)
        text, ok, _ = WebReader.read_view("https://example.com/doc", section="nope")
        self.assertTrue(ok)
        self.assertIn("no section matching", text)
        self.assertIn("[jump:", text)


class TestWebToolSurface(unittest.TestCase):
    def test_full_tools_schema_exposes_the_digest_parameters(self):
        from tokensafe import mcp_server

        tool = next(item for item in mcp_server.FULL_TOOLS if item["name"] == "read_web_page")
        properties = tool["inputSchema"]["properties"]
        for name in ("section", "lines", "query", "urls"):
            # urls lives on the run_helper surface; section/lines/query on both.
            if name == "urls":
                continue
            self.assertIn(name, properties)

    def test_handler_forwards_digest_parameters_and_views(self):
        from unittest.mock import patch

        from tokensafe.mcp_server import handle_tool_call

        seen = {}

        def fake_read_view(cls, url, **kwargs):
            seen.update(kwargs)
            seen["url"] = url
            return "[TokenSafe web map: stub]", True, None

        with patch.object(WebReader, "read_view", classmethod(fake_read_view)):
            res = handle_tool_call(
                "read_web_page",
                {
                    "url": "https://example.com/doc",
                    "section": "Methods",
                    "lines": "10-20",
                    "query": "capacity",
                },
            )

        text = res["content"][0]["text"]
        self.assertIn("web map", text)
        self.assertEqual(seen["url"], "https://example.com/doc")
        self.assertEqual(seen["section"], "Methods")
        self.assertEqual(seen["lines"], "10-20")
        self.assertEqual(seen["query"], "capacity")
        self.assertGreater(seen["budget_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
