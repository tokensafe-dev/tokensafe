import os
import tempfile
import unittest

from tokensafe.graph_engine import CodeGraph
from tokensafe.graph.scip_overlay import WireReader, apply_scip_overlay, decode_scip_index


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _field_varint(field_no: int, val: int) -> bytes:
    return _varint((field_no << 3) | 0) + _varint(val)


def _field_bytes(field_no: int, payload: bytes) -> bytes:
    return _varint((field_no << 3) | 2) + _varint(len(payload)) + payload


def _encode_occ(line_0based: int, symbol: str, roles: int = 0) -> bytes:
    rng = _varint(line_0based) + _varint(0) + _varint(10)
    data = _field_bytes(1, rng) + _field_bytes(2, symbol.encode("utf-8"))
    if roles:
        data += _field_varint(3, roles)
    return data


def _encode_doc(rel_path: str, occs: list, lang: str = "python") -> bytes:
    buf = _field_bytes(1, rel_path.encode("utf-8"))
    for line_0, sym, roles in occs:
        buf += _field_bytes(2, _encode_occ(line_0, sym, roles))
    buf += _field_bytes(4, lang.encode("utf-8"))
    return buf


def _encode_index(docs: list) -> bytes:
    return b"".join(_field_bytes(2, d) for d in docs)


class TestScipOverlay(unittest.TestCase):
    def test_wire_reader_decodes_synthetic_index(self):
        sym_id = "scip-python python pkg 1.0 `billing`/charge()."
        blob = _encode_index([
            _encode_doc("billing.py", [(0, sym_id, 1)]),
            _encode_doc("checkout.py", [(1, sym_id, 0)]),
        ])
        docs = decode_scip_index(blob)
        self.assertEqual(len(docs), 2)
        self.assertEqual(docs[0]["relative_path"], "billing.py")
        self.assertEqual(docs[0]["occurrences"][0], (0, sym_id, 1))
        self.assertEqual(docs[1]["occurrences"][0], (1, sym_id, 0))
        self.assertTrue(docs[0]["doc_hash"])

    def test_overlay_adds_scip_edges_and_persists_in_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "billing.py"), "w", encoding="utf-8") as f:
                f.write("def charge(amount):\n    return amount * 100\n")
            with open(os.path.join(tmp, "checkout.py"), "w", encoding="utf-8") as f:
                f.write("def submit(total):\n    return total\n")
            with open(os.path.join(tmp, "other.py"), "w", encoding="utf-8") as f:
                f.write("def helper():\n    return 0\n")

            sym_id = "scip-python python pkg 1.0 `billing`/charge()."
            scip_file = os.path.join(tmp, "index.scip")
            with open(scip_file, "wb") as f:
                f.write(_encode_index([
                    _encode_doc("billing.py", [(0, sym_id, 1)]),
                    _encode_doc("checkout.py", [(1, sym_id, 0)]),
                ]))

            g = CodeGraph(tmp, use_disk_cache=True)
            g.scan(force=True)
            summary = apply_scip_overlay(g, [scip_file])
            self.assertEqual(summary["scip_files_covered"], 2)
            self.assertEqual(summary["scip_defs"], 1)
            self.assertEqual(summary["scip_edges_added"], 1)

            caller = next(k for k in g.file_symbols["checkout.py"] if k.endswith("submit"))
            target = next(k for k in g.file_symbols["billing.py"] if k.endswith("charge"))
            self.assertIn(target, g.edges.get(caller, set()))
            self.assertEqual(g.edge_provenance.get((caller, target)), "scip")
            self.assertNotIn("other.py", g.scip_doc_hashes)

            # Reload from SQLite and verify provenance + scip_doc_hashes survived.
            g2 = CodeGraph(tmp, use_disk_cache=True)
            self.assertEqual(g2.edge_provenance.get((caller, target)), "scip")
            self.assertIn("billing.py", g2.scip_doc_hashes)
            self.assertNotIn("other.py", g2.scip_doc_hashes)


if __name__ == "__main__":
    unittest.main()
