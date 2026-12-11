#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
import os
from pathlib import Path
import sys

from github_api import gh
from issue_reporting import issue_comments
from report_advisories import (
    ADVISORY_LABEL, REVIEW_LABEL, REVIEW_WORKFLOW_ID, completed_review, current_scan,
    review_state, tracking_key, workflow_authored,
)


MAX_REVIEWS = 5


def clear_queue(repository, number):
    gh("issue", "edit", str(number), "--repo", repository, "--remove-label", REVIEW_LABEL)


def prepare(repository, output, issue_number="", dry_run=False):
    if issue_number:
        if not issue_number.isdecimal() or int(issue_number) < 1:
            raise ValueError("Invalid issue number")
        issues = [json.loads(gh("api", f"repos/{repository}/issues/{issue_number}"))]
    else:
        labels = ADVISORY_LABEL if dry_run else f"{ADVISORY_LABEL},{REVIEW_LABEL}"
        pages = json.loads(gh(
            "api", "--method", "GET", "--paginate", "--slurp",
            f"repos/{repository}/issues", "-f", f"state={'all' if dry_run else 'open'}",
            "-f", f"labels={labels}", "-f", "per_page=100",
        ))
        issues = [issue for page in pages for issue in page]
    queue = []
    has_more_reviews = False
    unique_issues = {issue["number"]: issue for issue in issues}
    for issue in sorted(unique_issues.values(), key=lambda item: item["number"]):
        labels = {label["name"].casefold() for label in issue["labels"]}
        required_labels = {ADVISORY_LABEL} if dry_run else {ADVISORY_LABEL, REVIEW_LABEL}
        if (
            "pull_request" in issue
            or (not dry_run and issue["state"] != "open")
            or not workflow_authored(issue)
            or not required_labels.issubset(labels)
        ):
            print(f"Skipping issue #{issue['number']}: not an eligible workflow-created finding.")
            continue
        comments = issue_comments(gh, repository, issue["number"])
        try:
            published = current_scan(issue, comments)
            state = review_state(published["body"] or "", tracking_key(issue["body"] or ""))
            if state is None:
                raise ValueError(f"Issue #{issue['number']} lacks dependency review metadata")
        except (ValueError, KeyError, TypeError) as error:
            if not dry_run or issue_number:
                raise
            print(
                f"Skipping issue #{issue['number']} as a dry-run sample: unusable saved report "
                f"({error}). Its labels are unchanged.",
                file=sys.stderr,
            )
            continue
        if not state["report_complete"]:
            print(
                f"Skipping issue #{issue['number']}: its scan evidence exceeds the report "
                "size limit. Its labels are unchanged. Review the full scan files in Actions.",
                file=sys.stderr,
            )
            continue
        if not dry_run and completed_review(comments, state):
            clear_queue(repository, issue["number"])
            print(f"Reusing completed assessment for issue #{issue['number']}.")
            continue
        if len(queue) == MAX_REVIEWS:
            has_more_reviews = True
            print(f"Deferring issue #{issue['number']}: the per-run review limit is {MAX_REVIEWS}.")
            continue
        queue.append({"issue_number": issue["number"], "report_url": published["html_url"], **state})
        if dry_run:
            break
    if dry_run and not queue:
        raise ValueError("Test review requires an existing finding with a complete saved scan report")
    with output.open("a") as stream:
        stream.write(f"has_reviews={str(bool(queue)).lower()}\n")
        stream.write(f"has_more_reviews={str(has_more_reviews).lower()}\n")
        stream.write("queue=" + json.dumps(queue, separators=(",", ":")) + "\n")
    if dry_run:
        print(f"Selected {len(queue)} finding(s) for a test review; issue labels are unchanged.")
    else:
        print(f"Queued {len(queue)} dependency risk assessment(s).")


def finalize(
    repository, queue, continuation_ref="", dry_run=False,
    staged_outcomes=None, agent_output=None,
):
    if dry_run:
        if not queue or staged_outcomes is None or agent_output is None:
            raise ValueError("Test review verification requires selected findings and assessment result files")
        outcomes = [
            json.loads(line) for line in staged_outcomes.read_text().splitlines() if line.strip()
        ]
        if any(
            not isinstance(outcome, dict)
            or outcome.get("staged") is not True
            or outcome.get("status") != "staged"
            or outcome.get("url") is not None
            for outcome in outcomes
        ):
            raise ValueError("Test review must contain only successful, unposted assessment results")
        comments = [outcome for outcome in outcomes if outcome.get("type") == "add_comment"]
        if len(comments) != len(queue):
            raise ValueError("Test review did not save one unposted assessment per selected finding")
        payload = json.loads(agent_output.read_text())
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise ValueError("Test review is missing a valid generated assessment file")
        items = payload["items"]
        expected = {request["issue_number"]: request for request in queue}
        matched = set()
        for outcome in comments:
            index = outcome.get("messageIndex")
            if type(index) is not int or not 0 <= index < len(items):
                raise ValueError("Test review result does not identify a matching generated assessment")
            item = items[index]
            if not isinstance(item, dict):
                raise ValueError("Test review result identifies an invalid generated assessment")
            number = item.get("item_number")
            if isinstance(number, str) and number.isascii() and number.isdecimal():
                number = int(number)
            request = expected.get(number) if type(number) is int else None
            if (
                item.get("type") != "add_comment"
                or request is None
                or number in matched
                or item.get("data") != {
                    key: request[key] for key in ("advisory_key", "fingerprint", "source_revision")
                }
            ):
                raise ValueError("Test review assessment does not match the selected finding")
            matched.add(number)
        print(f"Verified {len(comments)} test assessment(s); no comments were posted and no issue labels were changed.")
        return
    incomplete = []
    completed = 0
    for request in queue:
        number = request["issue_number"]
        issue = json.loads(gh("api", f"repos/{repository}/issues/{number}"))
        comments = issue_comments(gh, repository, number)
        published = current_scan(issue, comments)
        current = review_state(published["body"] or "", tracking_key(issue["body"] or ""))
        if current is None:
            raise ValueError(f"Issue #{number} lacks dependency review metadata")
        if (
            current["advisory_key"] != request["advisory_key"]
            or current["fingerprint"] != request["fingerprint"]
        ):
            print(f"Keeping issue #{number} queued: the dependency finding changed during review.")
            continue
        if not current["report_complete"] or not completed_review(comments, request):
            incomplete.append(str(number))
            continue
        clear_queue(repository, number)
        completed += 1
        print(f"Completed dependency risk assessment for issue #{number}.")
    if incomplete:
        raise ValueError(
            "No matching Copilot assessment was published for issue(s): " + ", ".join(incomplete)
        )
    if continuation_ref and queue and completed == len(queue):
        gh(
            "workflow", "run", f"{REVIEW_WORKFLOW_ID}.lock.yml",
            "--repo", repository, "--ref", continuation_ref,
        )
        print("Dispatched the next batch of queued dependency risk assessments.")


def main():
    parser = argparse.ArgumentParser(description="Prepare and finalize comment-only Copilot reviews.")
    parser.add_argument("operation", choices=["prepare", "finalize"])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--issue-number", default="")
    parser.add_argument(
        "--dry-run", choices=["true", "false"], default="false",
        help="Use test review mode to validate the workflow without changing pending-review labels",
    )
    parser.add_argument(
        "--staged-outcomes", type=Path,
        help="Framework comment-processing results, required only for a test review",
    )
    parser.add_argument(
        "--agent-output", type=Path,
        help="Generated assessment JSON, required only for a test review",
    )
    args = parser.parse_args()
    try:
        if args.operation == "prepare":
            if args.output is None:
                raise ValueError("--output is required for prepare")
            prepare(
                args.repository, args.output, args.issue_number,
                dry_run=args.dry_run == "true",
            )
        else:
            finalize(
                args.repository, json.loads(os.environ["REVIEW_QUEUE"]),
                continuation_ref=os.environ.get("REVIEW_CONTINUATION_REF", ""),
                dry_run=args.dry_run == "true",
                staged_outcomes=args.staged_outcomes,
                agent_output=args.agent_output,
            )
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        print(f"Dependency risk review failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
