"""Measure the AC-2 operator acceptance target on 50–100 real source posts.

Supply one UTF-8 CSV or JSONL record per distinct ingested source post.
Required fields:
  source_post_id       Nonempty string identifying the source post.
  operator_acceptable  JSON boolean, or true/false in CSV. Record false when
                       there was no draft. Include those posts in the sample.
Optional field:
  critic_score         Numeric 1–10 inclusive. Omit, leave blank (CSV), or
                       use null (JSONL) for unscored posts, including no draft.

The JSON report compares scores with operator labels at each cutoff. Below a
Tier 2 cutoff, a draft may still be suitable for human review. Exit status is
0 if operator acceptance reaches 70%, 1 if it falls short, 2 for invalid input.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

REQUIRED = {"source_post_id", "operator_acceptable"}
FIELDS = REQUIRED | {"critic_score"}


def unique_fields(pairs: list[tuple]) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate field")
    return record


def read_labels(path: Path) -> dict[str, tuple[bool, float | None]]:
    is_csv = path.suffix.lower() == ".csv"
    if not is_csv and path.suffix.lower() != ".jsonl":
        raise ValueError("expected a .csv or .jsonl file")
    labels = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if is_csv:
            records = csv.DictReader(stream, strict=True)
            header = records.fieldnames or []
            if set(header) not in (REQUIRED, FIELDS) or len(header) != len(set(header)):
                raise ValueError("CSV header must contain the documented fields")
        else:
            records = (json.loads(line, object_pairs_hook=unique_fields) for line in stream)
        for index, row in enumerate(records, 1):
            if not isinstance(row, dict) or row.keys() not in (REQUIRED, FIELDS):
                raise ValueError(f"record {index}: expected the documented fields")
            if is_csv and None in row.values():
                raise ValueError(f"record {index}: missing CSV cell")
            post_id = row["source_post_id"]
            if not isinstance(post_id, str) or not post_id.strip() or post_id != post_id.strip():
                raise ValueError(f"record {index}: expected a nonempty source_post_id without padding")
            if post_id in labels:
                raise ValueError(f"record {index}: duplicate source_post_id")
            acceptable = row["operator_acceptable"]
            if is_csv:
                acceptable = {"true": True, "false": False}.get(acceptable)
            if not isinstance(acceptable, bool):
                raise ValueError(f"record {index}: operator_acceptable must be true or false")
            score = row.get("critic_score")
            if is_csv and score is not None:
                score = None if score == "" else float(score)
            if score is not None and (type(score) not in (int, float) or not 1 <= score <= 10):
                raise ValueError(f"record {index}: critic_score must be a number from 1 to 10")
            labels[post_id] = acceptable, score
            if len(labels) > 100:
                raise ValueError("expected 50–100 unique source posts")
    if len(labels) < 50:
        raise ValueError("expected 50–100 unique source posts")
    return labels


def evaluate(labels: dict[str, tuple[bool, float | None]]) -> dict:
    total = len(labels)
    accepted = sum(acceptable for acceptable, _ in labels.values())
    rated = [(post_id, acceptable, score) for post_id, (acceptable, score) in sorted(labels.items())
             if score is not None]
    cutoffs = {}
    for name, cutoff in (("retain_for_review", 7), ("tier2_active", 8.5), ("tier2_away", 9)):
        below = [post_id for post_id, accepted_by_operator, score in rated
                 if accepted_by_operator and score < cutoff]
        above = [post_id for post_id, accepted_by_operator, score in rated
                 if not accepted_by_operator and score >= cutoff]
        cutoffs[name] = {"minimum_score": cutoff, "disagreements": len(below) + len(above),
                         "acceptable_below_cutoff": below, "unacceptable_at_or_above_cutoff": above}
    return {"source_posts": total, "operator_acceptable": accepted,
            "acceptance_percent": round(100 * accepted / total, 2),
            "ac2_acceptance_passed": 100 * accepted >= 70 * total,
            "critic_rated": len(rated), "critic_cutoffs": cutoffs}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dataset", type=Path, help="operator-labelled .csv or .jsonl file")
    args = parser.parse_args()
    try:
        report = evaluate(read_labels(args.dataset))
    except (OSError, ValueError, csv.Error, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))
    return 0 if report["ac2_acceptance_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
