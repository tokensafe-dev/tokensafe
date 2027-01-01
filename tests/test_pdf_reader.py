"""PDF reading in smart_read_file (stage 2.1).

A generated minimal PDF (Helvetica, no dependencies) stands in for a real
document: the text cascade pymupdf -> pypdf -> pdftotext must return the text
layer, a blank page must be reported as "no text layer" with a render hint, and
`include_image=true` must return a PNG image block instead of a binary error.
Backend-specific tests skip when this machine has no such backend.
"""

import base64
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from tokensafe import pdf_reader
from tokensafe.mcp_server import handle_tool_call


def _build_pdf(page_texts):
    """A valid PDF with one Helvetica line per page (None -> blank page)."""
    count = len(page_texts)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(count))
    objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode(),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    for i, text in enumerate(page_texts):
        page_id, content_id = 4 + 2 * i, 5 + 2 * i
        objs[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
        ).encode()
        stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode() if text else b""
        objs[content_id] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for oid in sorted(objs):
        offsets[oid] = len(out)
        out += b"%d 0 obj\n" % oid + objs[oid] + b"\nendobj\n"
    xref_pos = len(out)
    max_id = max(objs) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % max_id
    for oid in range(1, max_id):
        out += b"%010d 00000 n \n" % offsets.get(oid, 0)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (max_id, xref_pos)
    return bytes(out)


class TestParsePages(unittest.TestCase):
    def test_single_range_list_and_all(self):
        self.assertEqual(pdf_reader.parse_pages(1), [1])
        self.assertEqual(pdf_reader.parse_pages("2"), [2])
        self.assertEqual(pdf_reader.parse_pages("1-3"), [1, 2, 3])
        self.assertEqual(pdf_reader.parse_pages("1,3-5"), [1, 3, 4, 5])
        self.assertEqual(pdf_reader.parse_pages("all", page_count=3), [1, 2, 3])
        self.assertEqual(pdf_reader.parse_pages(None, page_count=3), [1, 2, 3])

    def test_ranges_are_clamped_and_capped(self):
        self.assertEqual(pdf_reader.parse_pages("1-99", page_count=3), [1, 2, 3])
        self.assertEqual(
            len(pdf_reader.parse_pages("all", page_count=500)),
            pdf_reader.MAX_PAGES_PER_CALL,
        )

    def test_invalid_and_out_of_range_specs_raise_with_a_hint(self):
        with self.assertRaises(ValueError) as ctx:
            pdf_reader.parse_pages("1-3-5")
        self.assertIn("pages", str(ctx.exception))
        with self.assertRaises(ValueError):
            pdf_reader.parse_pages("0")
        with self.assertRaises(ValueError):
            pdf_reader.parse_pages("4", page_count=3)


class TestPdfReaderUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.pdf = os.path.join(self.tmp.name, "doc.pdf")
        with open(self.pdf, "wb") as handle:
            handle.write(_build_pdf(["Hello TokenSafe PDF", "Second page body"]))

    def test_is_pdf_accepts_extension_and_magic_header(self):
        self.assertTrue(pdf_reader.is_pdf(self.pdf))
        renamed = os.path.join(self.tmp.name, "doc.bin")
        os.replace(self.pdf, renamed)
        with open(self.pdf, "wb") as handle:
            handle.write(_build_pdf(["Hello TokenSafe PDF", "Second page body"]))
        self.assertTrue(pdf_reader.is_pdf(renamed))

    def test_page_count_reports_two_pages(self):
        self.assertEqual(pdf_reader.page_count(self.pdf), 2)

    def test_extract_text_returns_the_text_layer(self):
        if not pdf_reader.backends_available()["text"]:
            self.skipTest("no PDF text backend installed")
        result = pdf_reader.extract_text(self.pdf)
        self.assertTrue(result["success"], result)
        self.assertIn("Hello TokenSafe PDF", result["text"])
        self.assertIn("Second page body", result["text"])
        self.assertEqual(result["pages"], [1, 2])
        self.assertFalse(result["no_text_layer"])

    def test_extract_text_honours_the_pages_selection(self):
        if not pdf_reader.backends_available()["text"]:
            self.skipTest("no PDF text backend installed")
        result = pdf_reader.extract_text(self.pdf, pages="2")
        self.assertTrue(result["success"], result)
        self.assertIn("Second page body", result["text"])
        self.assertNotIn("Hello TokenSafe PDF", result["text"])

    def test_blank_page_is_reported_as_no_text_layer(self):
        blank = os.path.join(self.tmp.name, "scan.pdf")
        with open(blank, "wb") as handle:
            handle.write(_build_pdf([None]))
        if not pdf_reader.backends_available()["text"]:
            self.skipTest("no PDF text backend installed")
        result = pdf_reader.extract_text(blank)
        self.assertTrue(result["success"], result)
        self.assertTrue(result["no_text_layer"])

    def test_pdftoppm_returns_the_image_and_leaves_no_file(self):
        if not pdf_reader._pdftoppm_bin():
            self.skipTest("pdftoppm not installed")
        before = set(os.listdir("."))
        result = pdf_reader._render_pdftoppm(self.pdf, 2, 256)
        self.assertTrue(result and result["data"].startswith(b"\x89PNG"))
        self.assertEqual(set(os.listdir(".")) - before, set())

    def test_render_page_returns_a_png(self):
        if not pdf_reader.backends_available()["render"]:
            self.skipTest("no PDF render backend installed")
        result = pdf_reader.render_page(self.pdf, page=1, max_edge=512)
        self.assertTrue(result["success"], result)
        self.assertTrue(result["data"].startswith(b"\x89PNG"))
        self.assertLessEqual(max(result["width"], result["height"]), 512)

    def test_render_page_out_of_range(self):
        result = pdf_reader.render_page(self.pdf, page=9)
        self.assertFalse(result["success"])
        self.assertIn("out of range", result["error"])

    def test_missing_backends_give_a_pymupdf_hint_not_a_traceback(self):
        with mock.patch.object(pdf_reader, "_import_pymupdf", return_value=None), \
             mock.patch.object(pdf_reader, "_import_pypdf", return_value=None), \
             mock.patch.object(pdf_reader, "_pdftotext_bin", return_value=""), \
             mock.patch.object(pdf_reader, "_pdftoppm_bin", return_value=""), \
             mock.patch("tokensafe.pdf_reader.shutil.which", return_value=""):
            text = pdf_reader.extract_text(self.pdf, pages="1")
            rendered = pdf_reader.render_page(self.pdf, page=1)
        self.assertFalse(text["success"])
        self.assertTrue(text["no_backend"])
        self.assertIn("pymupdf", text["error"])
        self.assertFalse(rendered["success"])
        self.assertIn("pymupdf", rendered["error"])


class TestPdfSmartReadFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(self.data_dir, "metrics.db")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        self.addCleanup(os.environ.pop, "TOKENSAFE_DB_PATH", None)
        from tokensafe import mcp_server
        self.mcp_server = mcp_server
        mcp_server._IMAGE_DELIVERED.clear()
        self.addCleanup(mcp_server._IMAGE_DELIVERED.clear)
        self.pdf = os.path.join(self.tmp.name, "report.pdf")
        with open(self.pdf, "wb") as handle:
            handle.write(_build_pdf(["Hello TokenSafe PDF", "Second page body"]))

    def _events(self, event_type):
        con = sqlite3.connect(os.environ["TOKENSAFE_DB_PATH"])
        con.row_factory = sqlite3.Row
        try:
            return con.execute(
                "SELECT measurement, original_tokens, optimized_tokens FROM events WHERE event_type = ?",
                (event_type,),
            ).fetchall()
        finally:
            con.close()

    def test_pdf_reads_the_text_layer_instead_of_a_binary_error(self):
        if not pdf_reader.backends_available()["text"]:
            self.skipTest("no PDF text backend installed")
        result = handle_tool_call("smart_read_file", {"path": self.pdf})
        self.assertNotIn("isError", result)
        text = result["content"][0]["text"]
        self.assertIn("[TS pdf]", text)
        self.assertIn("Hello TokenSafe PDF", text)
        self.assertIn("Second page body", text)
        rows = self._events("PDF_TEXT")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["measurement"], "measured")

    def test_pages_argument_limits_the_text(self):
        if not pdf_reader.backends_available()["text"]:
            self.skipTest("no PDF text backend installed")
        result = handle_tool_call("smart_read_file", {"path": self.pdf, "pages": "2"})
        self.assertNotIn("isError", result)
        text = result["content"][0]["text"]
        self.assertIn("Second page body", text)
        self.assertNotIn("Hello TokenSafe PDF", text)

    def test_invalid_pages_is_an_actionable_input_error(self):
        result = handle_tool_call("smart_read_file", {"path": self.pdf, "pages": "abc"})
        self.assertTrue(result.get("isError"))
        self.assertIn("pages", result["content"][0]["text"])

    def test_include_image_renders_the_page_as_an_image_block(self):
        if not pdf_reader.backends_available()["render"]:
            self.skipTest("no PDF render backend installed")
        result = handle_tool_call(
            "smart_read_file", {"path": self.pdf, "include_image": True, "page": 1}
        )
        self.assertNotIn("isError", result)
        types = [block.get("type") for block in result["content"]]
        self.assertEqual(types, ["text", "image"])
        self.assertIn("[TS pdf page]", result["content"][0]["text"])
        self.assertEqual(result["content"][1]["mimeType"], "image/png")
        self.assertTrue(base64.b64decode(result["content"][1]["data"]).startswith(b"\x89PNG"))
        rows = self._events("IMAGE_PDF_PAGE")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["measurement"], "estimated")

    def test_same_page_is_delivered_once_per_session(self):
        if not pdf_reader.backends_available()["render"]:
            self.skipTest("no PDF render backend installed")
        first = handle_tool_call(
            "smart_read_file", {"path": self.pdf, "include_image": True, "page": 1}
        )
        self.assertEqual(len(first["content"]), 2)
        second = handle_tool_call(
            "smart_read_file", {"path": self.pdf, "include_image": True, "page": 1}
        )
        self.assertEqual(len(second["content"]), 1)
        self.assertIn("already delivered", second["content"][0]["text"])
        forced = handle_tool_call(
            "smart_read_file",
            {"path": self.pdf, "include_image": True, "page": 1, "force_full": True},
        )
        self.assertEqual(len(forced["content"]), 2)

    def test_scanned_pdf_points_at_the_render_path(self):
        blank = os.path.join(self.tmp.name, "scan.pdf")
        with open(blank, "wb") as handle:
            handle.write(_build_pdf([None]))
        if not pdf_reader.backends_available()["text"]:
            self.skipTest("no PDF text backend installed")
        result = handle_tool_call("smart_read_file", {"path": blank})
        self.assertNotIn("isError", result)
        self.assertIn("include_image=true", result["content"][0]["text"])

    def test_no_backend_error_names_pymupdf(self):
        with mock.patch.object(pdf_reader, "_import_pymupdf", return_value=None), \
             mock.patch.object(pdf_reader, "_import_pypdf", return_value=None), \
             mock.patch.object(pdf_reader, "_pdftotext_bin", return_value=""), \
             mock.patch.object(pdf_reader, "_pdftoppm_bin", return_value=""), \
             mock.patch("tokensafe.pdf_reader.shutil.which", return_value=""):
            result = handle_tool_call("smart_read_file", {"path": self.pdf})
        self.assertTrue(result.get("isError"))
        self.assertIn("pymupdf", result["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
