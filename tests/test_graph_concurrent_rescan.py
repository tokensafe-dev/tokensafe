"""Readers running while a rescan publishes new graph versions.

Every rescan renames the functions of two files in lockstep (generation N).
Readers on other threads must never raise, and every answer must come from one
graph version: file_symbols keys all present in symbols, and both files at the
same generation.
"""

import os
import re
import shutil
import tempfile
import threading
import time
import unittest

from tokensafe.graph_engine import CodeGraph

_GEN_RE = re.compile(r"gen(\d+)_")


def _write_generation(root: str, gen: int, stamp: float) -> None:
    for name, other in (("a.py", "b"), ("b.py", "a")):
        body = [f"from {other} import {other}_gen{gen}_main\n\n"]
        for i in range(30):
            body.append(f"def {name[0]}_gen{gen}_f{i}(x):\n    return {other}_gen{gen}_main(x) + {i}\n\n")
        body.append(f"def {name[0]}_gen{gen}_main(x):\n    return x\n")
        path = os.path.join(root, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("".join(body))
        # Explicit, strictly increasing mtimes: the rescan must see every change.
        os.utime(path, (stamp, stamp))


class ConcurrentRescanTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="ts_graph_rescan_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        os.makedirs(os.path.join(self.root, ".git"))
        self.stamp = time.time() - 10_000
        _write_generation(self.root, 0, self.stamp)
        self.graph = CodeGraph(self.root, use_disk_cache=False)
        self.graph.scan()

    def _generations(self, names):
        return {int(m.group(1)) for n in names for m in [_GEN_RE.search(n)] if m}

    def test_readers_see_one_version_while_rescans_publish(self):
        graph = self.graph
        stop = threading.Event()
        errors, checks = [], [0]
        lock = threading.Lock()

        def rescanner():
            gen = 0
            try:
                while not stop.is_set() and gen < 10:
                    gen += 1
                    self.stamp += 1
                    _write_generation(self.root, gen, self.stamp)
                    graph.scan()
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(f"scan: {type(exc).__name__}: {exc}")
            finally:
                stop.set()

        def snapshot_reader():
            while not stop.is_set():
                try:
                    with graph.snapshot():
                        names = []
                        for rel in ("a.py", "b.py"):
                            for key in graph.file_symbols.get(rel, []):
                                sym = graph.symbols[key]  # KeyError on a torn version
                                names.append(sym.name)
                                for dep in graph.edges.get(key, ()):
                                    pass
                        gens = self._generations(names)
                        if len(gens) != 1:
                            errors.append(f"mixed generations in one snapshot: {sorted(gens)}")
                    with lock:
                        checks[0] += 1
                except Exception as exc:
                    errors.append(f"snapshot reader: {type(exc).__name__}: {exc}")

        def method_reader():
            while not stop.is_set():
                try:
                    slice_a = graph.get_static_oumv_slice(level="L1", target="a.py")
                    gens = self._generations([str(slice_a)])
                    if len(gens) > 1:
                        errors.append(f"oumv slice mixed generations: {sorted(gens)}")
                    hubs = graph.get_god_nodes(top_n=3)
                    if not isinstance(hubs, list):
                        errors.append("god nodes did not return a list")
                    graph.get_import_neighborhood("a.py")
                    graph.get_static_impact("a.py")
                    surface_gens = self._generations([graph.graph_guided_skeletonize(
                        os.path.join(self.root, "b.py"), None, include_deps=True, dep_mode="signature"
                    ) or ""])
                    if len(surface_gens) > 1:
                        errors.append(f"skeleton mixed generations: {sorted(surface_gens)}")
                    with lock:
                        checks[0] += 1
                except Exception as exc:
                    errors.append(f"method reader: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=rescanner)]
        threads += [threading.Thread(target=snapshot_reader) for _ in range(2)]
        threads += [threading.Thread(target=method_reader) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        self.assertFalse(any(t.is_alive() for t in threads), "a thread hung")
        self.assertEqual(errors[:5], [])
        self.assertGreater(checks[0], 10, "readers barely ran during the rescans")

        # The final version is complete and current.
        with graph.snapshot():
            names = [graph.symbols[k].name for rel in ("a.py", "b.py") for k in graph.file_symbols[rel]]
        self.assertEqual(self._generations(names), {10})

    def test_a_pinned_reader_keeps_its_version_across_a_publish(self):
        graph = self.graph
        with graph.snapshot():
            before = sorted(graph.file_symbols["a.py"])
            done = threading.Event()

            def rescan():
                self.stamp += 1
                _write_generation(self.root, 1, self.stamp)
                graph.scan()
                done.set()

            threading.Thread(target=rescan).start()
            self.assertTrue(done.wait(30))
            # Still the pinned version, and its containers still agree.
            self.assertEqual(sorted(graph.file_symbols["a.py"]), before)
            self.assertTrue(all(k in graph.symbols for k in before))
            self.assertEqual(self._generations(graph.symbols[k].name for k in before), {0})
        # Unpinned: the new version.
        self.assertEqual(self._generations(graph.symbols[k].name for k in graph.file_symbols["a.py"]), {1})

    def test_scan_inside_a_pinned_reader_publishes_the_newest_version(self):
        graph = self.graph
        with graph.snapshot():
            self.stamp += 1
            _write_generation(self.root, 2, self.stamp)
            self.assertEqual(graph.scan(), 2)
            # The scan read the current version (not the pinned one) as its base.
            self.assertEqual(self._generations(graph.symbols[k].name for k in graph.file_symbols["a.py"]), {0})
        self.assertEqual(self._generations(graph.symbols[k].name for k in graph.file_symbols["a.py"]), {2})
        self.assertEqual(graph.scan(), 0)


if __name__ == "__main__":
    unittest.main()
