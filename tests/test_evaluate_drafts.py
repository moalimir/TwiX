"""Offline calibration tests using synthetic operator labels."""
from __future__ import annotations

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from evaluate_drafts import read_labels


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.rows = [{"source_post_id": str(i), "operator_acceptable": i < 35} for i in range(50)]

    def save_jsonl(self, rows):
        path = self.folder / "labels.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def run_report(self, path):
        return subprocess.run([sys.executable, str(SCRIPTS / "evaluate_drafts.py"), str(path)],
                              text=True, capture_output=True)

    def test_formats_agree_and_cutoffs_include_boundaries(self):
        for i, score in ((0, 6.99), (1, 7), (35, 8.5), (36, 9)):
            self.rows[i]["critic_score"] = score
        csv_path = self.folder / "labels.csv"
        with csv_path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=["source_post_id", "operator_acceptable",
                                                        "critic_score"])
            writer.writeheader()
            for row in self.rows:
                writer.writerow({**row, "operator_acceptable": json.dumps(row["operator_acceptable"])})
        result = self.run_report(self.save_jsonl(self.rows[::-1]))
        self.assertEqual(result.returncode, 0, result.stderr)
        csv_result = self.run_report(csv_path)
        self.assertEqual(csv_result.returncode, 0, csv_result.stderr)
        self.assertEqual(result.stdout, csv_result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["acceptance_percent"], 70)
        self.assertTrue(report["ac2_acceptance_passed"])
        self.assertEqual(report["critic_rated"], 4)
        cutoffs = report["critic_cutoffs"]
        self.assertEqual(cutoffs["retain_for_review"]["acceptable_below_cutoff"], ["0"])
        self.assertEqual(cutoffs["tier2_active"]["unacceptable_at_or_above_cutoff"], ["35", "36"])
        self.assertEqual(cutoffs["tier2_away"]["unacceptable_at_or_above_cutoff"], ["36"])
        self.assertEqual(cutoffs["tier2_active"]["disagreements"], 4)

    def test_no_draft_counts_toward_acceptance_denominator(self):
        self.rows[0]["operator_acceptable"] = False
        result = self.run_report(self.save_jsonl(self.rows))
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["source_posts"], report["acceptance_percent"]), (50, 68))
        self.assertFalse(report["ac2_acceptance_passed"])
        self.assertEqual(report["critic_rated"], 0)

    def test_invalid_labels_fail_closed(self):
        for change in ({"source_post_id": "1"}, {"operator_acceptable": "false"},
                       {"operator_acceptable": 1}, {"source_post_id": 10}, {"source_post_id": ""},
                       {"critic_score": True}, {"critic_score": 0}, {"critic_score": 11},
                       {"critic_score": "8.5"}, {"critic_score": float("nan")}, {"extra": 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                read_labels(self.save_jsonl([{**self.rows[0], **change}, *self.rows[1:]]))
        for n in (49, 100, 101):
            rows = [{"source_post_id": str(i), "operator_acceptable": False} for i in range(n)]
            result = self.run_report(self.save_jsonl(rows))
            self.assertEqual(result.returncode, 1 if n == 100 else 2)
        for name, contents in (("bad.jsonl", '{"source_post_id":"x","source_post_id":"x"}'),
                               ("bad.csv", "source_post_id,operator_acceptable\n1,true,extra"),
                               ("bad.csv", "source_post_id,operator_acceptable\n1,maybe"),
                               ("bad.csv", "source_post_id,operator_acceptable,critic_score\n1,true,inf"),
                               ("bad.csv", "source_post_id,source_post_id\n1,2")):
            path = self.folder / name
            path.write_text(contents)
            with self.subTest(contents=contents), self.assertRaises(ValueError):
                read_labels(path)


if __name__ == "__main__":
    unittest.main()
