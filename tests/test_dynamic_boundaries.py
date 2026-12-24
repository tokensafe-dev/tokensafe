import unittest

from tokensafe.graph.dynamic_boundaries import blank_comments_and_strings, scan_dynamic_dispatch


class TestDynamicBoundaries(unittest.TestCase):
    def test_blank_preserves_length_and_newlines(self):
        src = "const a = 'handlers[k]()'; // emit('x')\nreal[k](arg);\n"
        out = blank_comments_and_strings(src, "typescript")
        self.assertEqual(len(out), len(src))
        self.assertEqual(out.count("\n"), src.count("\n"))

    def test_ignores_comments_and_strings_detects_real_sites(self):
        ts_src = (
            "// handlers['fake']()\n"
            "const msg = \"bus.emit('fake')\";\n"
            "handlers['save'](payload);\n"
            "const mod = await import(modName);\n"
        )
        hits = scan_dynamic_dispatch(ts_src, file_path="src/dispatch.ts", start_line=10)
        forms = {h.form for h in hits}
        self.assertIn("computed-call", forms)
        self.assertIn("dynamic-import", forms)
        comp = next(h for h in hits if h.form == "computed-call")
        self.assertEqual(comp.line, 12)
        self.assertEqual(comp.key, "save")

    def test_python_getattr_and_go_reflection(self):
        py_src = "fn = getattr(self, name)\n# getattr(x, 'ignored')\n"
        py_hits = scan_dynamic_dispatch(py_src, file_path="app.py", start_line=1)
        self.assertEqual(len(py_hits), 1)
        self.assertEqual(py_hits[0].form, "python-getattr")

        go_src = 'm := reflect.ValueOf(svc).MethodByName("Handle")\n'
        go_hits = scan_dynamic_dispatch(go_src, file_path="main.go", start_line=20)
        self.assertEqual(len(go_hits), 1)
        self.assertEqual(go_hits[0].form, "reflection-invoke")
        self.assertEqual(go_hits[0].key, "Handle")
        self.assertEqual(go_hits[0].line, 20)


if __name__ == "__main__":
    unittest.main()
