"""Tests for tokensafe.trajectory (recording, incremental follow, offline HTML)."""

import json
import os
import tempfile
import unittest

from tokensafe.metrics import MetricsTracker
from tokensafe.trajectory import (
    TRAJECTORY_KIND,
    TrajectoryError,
    load_trajectory,
    record_trajectory,
    render_trajectory_html,
)


class TestTrajectory(unittest.TestCase):
    def test_record_from_transcript_and_metrics_db_and_incremental_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tr = os.path.join(tmp, "rollout.jsonl")
            db_path = os.path.join(tmp, "metrics.db")
            out_json = os.path.join(tmp, "run.json")
            out_html = os.path.join(tmp, "run.html")

            rows = [
                {
                    "type": "PLANNER_RESPONSE",
                    "timestamp": "2026-12-14T10:00:00Z",
                    "input_tokens": 500,
                    "cache_read_tokens": 2000,
                    "output_tokens": 80,
                    "tool_calls": [{"name": "tokensafe:smart_read_file"}],
                },
                {
                    "type": "TOOL_CALL",
                    "timestamp": "2026-12-14T10:00:05Z",
                    "tool": "tokensafe:smart_read_file",
                },
            ]
            with open(tr, "w", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r) + "\n")

            tracker = MetricsTracker(db_path=db_path)
            tracker.record_event(
                session_id="s1",
                event_type="AST_SKELETON",
                original_tokens=2000,
                optimized_tokens=300,
                details={"tool": "smart_read_file"},
                measurement="measured",
            )

            doc1 = record_trajectory(
                transcript_path=tr,
                metrics_db_path=db_path,
                session_id="s1",
                project="demo-repo",
                label="tokensafe-arm",
                output_path=out_json,
                site_path=out_html,
            )
            self.assertEqual(doc1["kind"], TRAJECTORY_KIND)
            self.assertEqual(doc1["sources"]["transcript"], "ok")
            self.assertEqual(doc1["sources"]["metrics_db"], "ok")
            self.assertEqual(doc1["sources"]["study"], "missing")
            self.assertEqual(doc1["totals"]["turns"], 1)
            self.assertEqual(doc1["totals"]["saved_measured_tokens"], 1700)
            self.assertEqual(doc1["recorder"]["snapshots"], 1)
            self.assertEqual(doc1["totals"]["wall_seconds"], 5.0)
            self.assertTrue(os.path.isfile(out_html))

            # Incremental re-record with one extra turn appends snapshot and preserves first_recorded_at
            with open(tr, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-12-14T10:00:12Z",
                        "input_tokens": 600,
                        "cache_read_tokens": 2200,
                        "output_tokens": 50,
                    }) + "\n"
                )
            doc2 = record_trajectory(
                transcript_path=tr,
                metrics_db_path=db_path,
                session_id="s1",
                project="demo-repo",
                output_path=out_json,
            )
            self.assertEqual(doc2["recorder"]["snapshots"], 2)
            self.assertEqual(doc2["recorder"]["first_recorded_at"], doc1["recorder"]["first_recorded_at"])
            self.assertEqual(len(doc2["samples"]), 2)
            self.assertEqual(doc2["totals"]["turns"], 2)

            # Writing a different session to the same trajectory file refuses
            with self.assertRaises(TrajectoryError):
                record_trajectory(
                    transcript_path=tr,
                    metrics_db_path=db_path,
                    session_id="other-session",
                    output_path=out_json,
                )

    def test_render_html_single_comparison_and_empty_dropzone_without_external_deps(self) -> None:
        empty_html = render_trajectory_html([], title="Empty Viewer")
        self.assertIn("Load JSON", empty_html)
        self.assertNotIn("http://", empty_html)
        self.assertNotIn("https://", empty_html)

        with tempfile.TemporaryDirectory() as tmp:
            a = record_trajectory(project="repo", label="plain", output_path=os.path.join(tmp, "a.json"))
            b = record_trajectory(project="repo", label="tokensafe", output_path=os.path.join(tmp, "b.json"))
            loaded_a = load_trajectory(os.path.join(tmp, "a.json"))
            loaded_b = load_trajectory(os.path.join(tmp, "b.json"))
            cmp_html = render_trajectory_html([loaded_a, loaded_b], title="A/B Compare")
            self.assertIn("Side-by-Side Comparison", cmp_html)
            self.assertIn("plain", cmp_html)
            self.assertIn("tokensafe", cmp_html)


if __name__ == "__main__":
    unittest.main()
