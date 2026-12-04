#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
import os
from pathlib import Path
import sys

from issue_reporting import (
    FAILURE_STATE, InvalidFailureState, annotate_failure, failure_state, publish_changed_failure,
    workflow_authored,
)
from report_advisories import gh, issue_comments


def scoped_jobs(jobs, reporter):
    reporters = [
        job for job in jobs
        if job["name"] == reporter or job["name"].endswith(f" / {reporter}")
    ]
    if len(reporters) != 1:
        raise ValueError("Cannot identify the unique native reporting job")
    prefix = reporters[0]["name"][:-len(reporter)]
    return [
        {**job, "name": job["name"][len(prefix):]}
        for job in jobs
        if job["name"].startswith(prefix) and job["id"] != reporters[0]["id"]
    ]


def failed_jobs(jobs, reporter):
    failures = []
    for job in scoped_jobs(jobs, reporter):
        if job["status"] != "completed" or job["conclusion"] in {"success", "skipped", "neutral"}:
            continue
        failures.append({
            "job": job["name"],
            "conclusion": job["conclusion"],
            "steps": [
                {"name": step["name"], "conclusion": step["conclusion"]}
                for step in job["steps"]
                if step["conclusion"] not in {"success", "skipped", None}
            ],
        })
    if not failures:
        raise ValueError("No completed failures belong to the reporting workflow")
    return sorted(failures, key=lambda item: item["job"])


def ensure_reporting_allowed():
    if os.environ.get("GITHUB_EVENT_NAME") == "pull_request" or os.environ.get("DRY_RUN") == "true":
        raise ValueError("PR and dry-run validation cannot publish workflow failure issues")


def workflow_jobs(repository, run_id):
    if run_id < 1:
        raise ValueError("The workflow run ID must be positive")
    ensure_reporting_allowed()
    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/actions/runs/{run_id}/jobs",
        "-f", "filter=latest", "-f", "per_page=100",
    ))
    return [job for page in pages for job in page["jobs"]]


def publish(repository, identity, title, labels, issue_type, evidence, run_url, *, report=None):
    ensure_reporting_allowed()
    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/issues", "-f", "state=all", "-f", "per_page=100",
    ))
    matches = []
    for page in pages:
        for issue in page:
            if "pull_request" in issue or not workflow_authored(issue):
                continue
            try:
                state = failure_state(issue.get("body"), identity)
            except InvalidFailureState as error:
                if error.identity == identity or issue["title"] == title:
                    raise
                print(
                    f"Warning: ignoring unidentified malformed failure state on issue "
                    f"#{issue['number']} while looking for {identity}: {error}",
                    file=sys.stderr,
                )
                continue
            if state is not None or (
                issue["title"] == title and FAILURE_STATE.search(issue.get("body") or "") is None
            ):
                matches.append(issue)
    opened = [issue for issue in matches if issue["state"] == "open"]
    if len(opened) > 1:
        raise ValueError("Multiple open tracking issues match the workflow failure")
    issue = opened[0] if opened else max(matches, key=lambda item: item["id"], default=None)
    if labels:
        pages = json.loads(gh(
            "api", "--method", "GET", "--paginate", "--slurp",
            f"repos/{repository}/labels", "-f", "per_page=100",
        ))
        existing = {label["name"].casefold() for page in pages for label in page}
        for label in labels:
            if label.casefold() not in existing:
                description = (
                    "A CI check failed and needs investigation" if label == "ci-failure"
                    else f"Failure reported by {label}"
                )
                gh(
                    "label", "create", label, "--repo", repository,
                    "--color", "b60205" if label == "ci-failure" else "1d76db",
                    "--description", description,
                )
    details = json.dumps(evidence if report is None else report, sort_keys=True, indent=2)
    if len(details) > 48000:
        details = details[:48000] + "\n[Truncated; see the workflow diagnostics.]"
    body = (
        "## Workflow failure\n\n"
        f"```text\n{details}\n```\n\n"
        f"[Workflow run and diagnostics]({run_url})"
    )
    if issue is None:
        payload = {
            "title": title, "body": annotate_failure(body, identity, evidence), "labels": labels,
        }
        if issue_type:
            payload["type"] = issue_type
        created = json.loads(gh(
            "api", "--method", "POST", f"repos/{repository}/issues", "--input", "-",
            body=json.dumps(payload),
        ))
        print(f"Created failure issue #{created['number']}.")
        return
    if issue["state"] == "closed":
        gh("issue", "reopen", str(issue["number"]), "--repo", repository)
    publish_changed_failure(
        gh, repository, issue, issue_comments(repository, issue["number"]),
        identity=identity, evidence=evidence, body=body,
    )
    updates = [
        argument for label in labels for argument in ("--add-label", label)
    ]
    if updates:
        gh("issue", "edit", str(issue["number"]), "--repo", repository, *updates)


def main():
    parser = argparse.ArgumentParser(description="Report materially changed workflow failures.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--reporter-job", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--label", action="append", default=[])
    parser.add_argument("--issue-type")
    parser.add_argument("--evidence-file", type=Path)
    args = parser.parse_args()
    try:
        evidence = {"failed_checks": failed_jobs(
            workflow_jobs(args.repository, args.run_id), args.reporter_job,
        )}
        if args.evidence_file is not None:
            evidence["details"] = json.loads(args.evidence_file.read_text())
        publish(
            args.repository, args.identity, args.title, args.label, args.issue_type, evidence,
            f"https://github.com/{args.repository}/actions/runs/{args.run_id}",
        )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Workflow failure reporting failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
