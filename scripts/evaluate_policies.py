"""Print a policy regression report and exit nonzero on failures. No paid inference."""

import argparse
import json
from pathlib import Path

from incident_desk.evaluation.benchmark import benchmark, compare, compare_labels, review_sheet


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="Earlier JSON from the same frozen suite")
    parser.add_argument("--review-sheet", action="store_true", help="Emit unlabelled cases only")
    parser.add_argument("--review", type=Path, help="Sheet with external labels for every case")
    parser.add_argument("--output", type=Path, help="Write a new JSON file instead of stdout")
    args = parser.parse_args()
    if args.review_sheet and (args.review or args.baseline):
        parser.error("Export the review sheet separately from the comparison")
    try:
        report = benchmark()
        if args.baseline:
            report["comparison"] = compare(json.loads(args.baseline.read_bytes()), report)
        if args.review:
            report["external"] = compare_labels(report, json.loads(args.review.read_bytes()))
        data = review_sheet(report) if args.review_sheet else report
        text = json.dumps(data, indent=2, ensure_ascii=False)
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                print(text, file=output)
        else:
            print(text)
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as error:
        parser.error(f"Cannot verify or write the experiment ({type(error).__name__})")
    return 0 if report["gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
