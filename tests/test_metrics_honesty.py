"""Metrics honesty: heuristic baselines are estimated, never measured quota.

BATCH_EDIT/DEPLOY_PROBE multiply the payload by 8 and schema/game slices divide the
file size by 4; those are counterfactual guesses. They must be labelled estimated
and carry no artificial floor, so quota_daily (measured only) cannot count them.
"""
import os
import shutil
import sqlite3
import tempfile
import unittest

from tokensafe.mcp_server import handle_tool_call
from tokensafe.metrics import resolve_measurement


class MetricsHonestyTest(unittest.TestCase):
    def setUp(self):
        self._orig_data = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db = os.environ.get("TOKENSAFE_DB_PATH")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_metrics_honesty_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data_dir = os.path.join(self.tmp, "_data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "metrics.db")
        os.environ["TOKENSAFE_DATA_DIR"] = self.data_dir
        os.environ["TOKENSAFE_DB_PATH"] = self.db_path

    def tearDown(self):
        for name, old in (("TOKENSAFE_DATA_DIR", self._orig_data), ("TOKENSAFE_DB_PATH", self._orig_db)):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old

    def rows(self, event_type):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            return con.execute(
                "SELECT event_type, measurement, original_tokens, optimized_tokens, saved_tokens "
                "FROM events WHERE event_type = ?",
                (event_type,),
            ).fetchall()
        finally:
            con.close()

    def measured_quota(self):
        con = sqlite3.connect(self.db_path)
        try:
            return con.execute("SELECT COALESCE(SUM(measured_saved), 0) FROM quota_daily").fetchone()[0]
        finally:
            con.close()

    def test_heuristic_event_types_are_estimated(self):
        for event_type in ("BATCH_EDIT", "DEPLOY_PROBE", "SCHEMA_SLICE", "GAME_ASSET_SLICE"):
            self.assertEqual(resolve_measurement(event_type), "estimated", event_type)

    def test_proxy_image_and_wire_guard_events_are_estimated(self):
        for event_type in ("PROXY_IMAGE_DOWNSCALE", "IMAGE_DELTA", "IMAGE_PDF_PAGE",
                           "WIRE_GUARD_BLOCK", "WIRE_GUARD_QUARANTINE"):
            self.assertEqual(resolve_measurement(event_type), "estimated", event_type)

    def test_batch_edit_records_its_real_estimate_without_a_floor(self):
        with open(os.path.join(self.tmp, "a.txt"), "w", encoding="utf-8") as handle:
            handle.write("a\n")
        result = handle_tool_call(
            "apply_edits",
            {
                "cwd": self.tmp,
                "verify": "off",
                "edits": [{"path": "a.txt", "hunks": [
                    {"target": "a", "replacement": ["b"], "start_line": 1, "end_line": 1},
                ]}],
            },
        )
        self.assertNotIn("isError", result)
        rows = self.rows("BATCH_EDIT")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["measurement"], "estimated")
        # Estimated baseline is bounded by actual file size on disk, never 8x payload.
        file_tokens = max(0, os.path.getsize(os.path.join(self.tmp, "a.txt")) // 4)
        self.assertEqual(row["original_tokens"], max(row["optimized_tokens"], file_tokens))
        self.assertLess(row["original_tokens"], 1500)
        # Estimated savings never enter the measured quota ledger.
        self.assertEqual(self.measured_quota(), 0)

    def test_schema_and_game_slices_use_the_unfloored_size_estimate(self):
        scene = os.path.join(self.tmp, "scene.tscn")
        with open(scene, "w", encoding="utf-8") as handle:
            handle.write(
                '[gd_scene format=3]\n\n[node name="Root" type="Node2D"]\n\n'
                '[node name="Child" type="Sprite2D" parent="."]\n'
            )
        handle_tool_call("smart_read_file", {"cwd": self.tmp, "path": "scene.tscn"})
        game_rows = self.rows("GAME_ASSET_SLICE")
        self.assertEqual(len(game_rows), 1)
        self.assertEqual(game_rows[0]["measurement"], "estimated")
        self.assertEqual(game_rows[0]["original_tokens"], os.path.getsize(scene) // 4)
        self.assertLess(game_rows[0]["original_tokens"], 1000)

        prisma = os.path.join(self.tmp, "schema.prisma")
        with open(prisma, "w", encoding="utf-8") as handle:
            handle.write("model User {\n  id Int @id\n  name String\n}\n")
        handle_tool_call(
            "smart_read_file",
            {"cwd": self.tmp, "path": "schema.prisma", "symbol": "User"},
        )
        schema_rows = self.rows("SCHEMA_SLICE")
        self.assertEqual(len(schema_rows), 1)
        self.assertEqual(schema_rows[0]["measurement"], "estimated")
        self.assertEqual(schema_rows[0]["original_tokens"], os.path.getsize(prisma) // 4)
        self.assertLess(schema_rows[0]["original_tokens"], 1000)
        self.assertEqual(self.measured_quota(), 0)


if __name__ == "__main__":
    unittest.main()
