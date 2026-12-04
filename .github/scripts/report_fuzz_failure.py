#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import hashlib
from pathlib import Path
import re
import sys

import report_workflow_failure as workflow


def reproducer_hashes(directory):
    hashes = set()
    for path in directory.rglob("*"):
        if path.is_file():
            if not path.resolve().is_relative_to(directory.resolve()):
                raise ValueError("A fuzz reproducer points outside its artifact")
            hashes.add(hashlib.sha256(path.read_bytes()).hexdigest())
    if not hashes:
        raise ValueError("The fuzz artifact contains no reproducer")
    return sorted(hashes)


def report(repository, run_id, directory):
    jobs = workflow.workflow_jobs(repository, run_id)
    failures = workflow.failed_jobs(jobs, "Report crash")
    producers = {job["name"]: job for job in workflow.scoped_jobs(jobs, "Report crash")}
    signatures = {}
    incomplete = False
    for failure in failures:
        if not any(step["name"] == "Fuzz" for step in failure["steps"]):
            continue
        producer = producers[failure["job"]]
        try:
            target = re.fullmatch(r"Fuzz \(([A-Za-z0-9_-]+)\)", failure["job"])
            attempt = producer.get("run_attempt")
            if target is None or type(attempt) is not int or attempt < 1:
                raise ValueError("Cannot identify the failed fuzz producer")
            artifact = f"fuzz-crash-{target[1]}-{attempt}"
            destination = directory / artifact
            workflow.gh(
                "run", "download", str(run_id), "--repo", repository,
                "--name", artifact, "--dir", str(destination),
            )
            signatures[failure["job"]] = {"reproducer_sha256": reproducer_hashes(destination)}
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Fuzz signature unavailable for {failure['job']}: {error}", file=sys.stderr)
            # Unknown signatures must not suppress a different producer's finding.
            signatures[failure["job"]] = {"signature_unavailable": True, "producer_job": producer["id"]}
            incomplete = True
    infrastructure = workflow.has_infrastructure_failure(failures, {"Fuzz"})
    labels = ["ci-failure", "workflow:fuzz"]
    if infrastructure:
        labels.append("infrastructure")
    workflow.publish(
        repository, "workflow:fuzz", "Fuzz workflow failed", labels, "Bug",
        {"failed_checks": failures, "crash_signatures": signatures},
        f"https://github.com/{repository}/actions/runs/{run_id}",
        infrastructure=infrastructure,
        legacy_titles=("Fuzzing found a crash",),
    )
    return int(incomplete)


def main():
    parser = argparse.ArgumentParser(description="Report fuzz failures without hiding distinct reproducers.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    try:
        return report(args.repository, args.run_id, args.directory)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Fuzz failure reporting failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
