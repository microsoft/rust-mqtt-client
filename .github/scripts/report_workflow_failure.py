#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
import os
from pathlib import Path
import sys

from issue_reporting import (
    InvalidFailureState, annotate_failure, ensure_labels, failure_state,
    latest_failure_state, publish_changed_failure, update_issue_metadata, workflow_authored,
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


def failed_jobs(jobs, reporter, job_name=None):
    candidates = scoped_jobs(jobs, reporter)
    if job_name is not None:
        if not isinstance(job_name, str) or not job_name.strip():
            raise ValueError("The selected job name must not be empty")
        candidates = [job for job in candidates if job["name"] == job_name]
        if len(candidates) != 1:
            raise ValueError(f"Expected one native job named {job_name!r}; found {len(candidates)}")
        if (
            candidates[0]["status"] != "completed"
            or not isinstance(candidates[0]["conclusion"], str)
            or not candidates[0]["conclusion"]
        ):
            raise ValueError(f"The selected job {job_name!r} has no completed conclusion")
    failures = []
    for job in candidates:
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
    if not failures and job_name is None:
        raise ValueError("No completed failures belong to the reporting workflow")
    return sorted(failures, key=lambda item: item["job"])


def split_failures(failures, check_steps):
    groups = {}
    for kind in ("checks", "infrastructure"):
        selected = []
        for failure in failures:
            steps = [
                step for step in failure["steps"]
                if (step["name"] in check_steps) == (kind == "checks")
            ]
            if steps or (kind == "infrastructure" and not failure["steps"]):
                selected.append({**failure, "steps": steps})
        if selected:
            groups[kind] = selected
    return groups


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


def publish(
    repository, identity, title, labels, issue_type, evidence, run_url, *,
    report=None, infrastructure=None,
):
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
                if error.identity == identity:
                    raise
                print(
                    f"Warning: ignoring unidentified malformed failure state on issue "
                    f"#{issue['number']} while looking for {identity}: {error}",
                    file=sys.stderr,
                )
                continue
            if state is not None:
                matches.append(issue)
    opened = [issue for issue in matches if issue["state"] == "open"]
    if len(opened) > 1:
        raise ValueError("Multiple open tracking issues match the workflow failure")
    issue = opened[0] if opened else max(matches, key=lambda item: item["id"], default=None)
    comments = []
    if issue is not None:
        comments = issue_comments(repository, issue["number"])
        latest_failure_state(issue, comments, identity)
    ensure_labels(gh, repository, labels)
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
        gh, repository, issue, comments,
        identity=identity, evidence=evidence, body=body,
    )
    update_issue_metadata(
        gh, repository, issue, labels, issue_type, infrastructure=infrastructure,
    )


def main():
    parser = argparse.ArgumentParser(description="Report materially changed workflow failures.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--reporter-job", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--label", action="append", default=[])
    parser.add_argument("--issue-type")
    parser.add_argument("--check-step", action="append", default=[])
    parser.add_argument("--job", help="Exact native job name relative to the reporting workflow")
    parser.add_argument(
        "--separate-infrastructure", action="store_true",
        help="Split check/infrastructure issues, appending their kind to the identity and title; requires --check-step",
    )
    parser.add_argument("--evidence-file", type=Path)
    args = parser.parse_args()
    try:
        if args.separate_infrastructure and not args.check_step:
            raise ValueError("--separate-infrastructure requires at least one --check-step")
        failures = failed_jobs(
            workflow_jobs(args.repository, args.run_id), args.reporter_job, args.job,
        )
        if not failures:
            print(f"Selected job {args.job!r} has no failures; no issue reported.")
            return 0
        details = json.loads(args.evidence_file.read_text()) if args.evidence_file is not None else None
        groups = split_failures(failures, set(args.check_step)) if args.separate_infrastructure else {None: failures}
        for kind, selected in groups.items():
            evidence = {"failed_checks": selected}
            if args.evidence_file is not None:
                evidence["details"] = details
            labels = list(args.label)
            infrastructure = kind == "infrastructure" if kind is not None else (
                any(
                    not job["steps"] or any(step["name"] not in args.check_step for step in job["steps"])
                    for job in selected
                ) if args.check_step else None
            )
            if infrastructure and "infrastructure" not in labels:
                labels.append("infrastructure")
            identity = f"{args.identity}:{kind}" if kind is not None else args.identity
            title = f"{args.title} {kind} failed" if kind is not None else args.title
            publish(
                args.repository, identity, title, labels, args.issue_type, evidence,
                f"https://github.com/{args.repository}/actions/runs/{args.run_id}",
                infrastructure=infrastructure,
            )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Workflow failure reporting failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
