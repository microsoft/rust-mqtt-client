# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
from pathlib import Path
import sys


def failure_evidence(report):
    """Keep URL/status identities, not source positions or request timing."""
    failures = set()
    for key in ("error_map", "timeout_map"):
        responses = report.get(key)
        if not isinstance(responses, dict):
            raise ValueError(f"Lychee report has no valid {key}")
        for entries in responses.values():
            if not isinstance(entries, list):
                raise ValueError(f"Lychee {key} must contain response lists")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("Lychee failure must be a response object")
                url, status = entry.get("url"), entry.get("status")
                if not isinstance(url, str) or not url or not isinstance(status, dict) or not status:
                    raise ValueError("Lychee failure must contain a URL and status")
                failures.add(json.dumps(
                    {"url": url, "status": status}, sort_keys=True, allow_nan=False,
                ))
    return [json.loads(failure) for failure in sorted(failures)]


def main():
    parser = argparse.ArgumentParser(description="Extract stable lychee failure evidence.")
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text())
        if not isinstance(report, dict):
            raise ValueError("Lychee report must be an object")
        if type(report.get("total")) is not int or report["total"] < 0:
            raise ValueError("Lychee report has no valid total URL count")
        if report["total"] == 0:
            raise ValueError("External link scan found no URLs")
        print(json.dumps(failure_evidence(report), sort_keys=True, separators=(",", ":")))
    except (OSError, ValueError) as error:
        print(f"External link evidence failed: {error}", file=sys.stderr)
        print(json.dumps({"evidence_error": str(error)}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
