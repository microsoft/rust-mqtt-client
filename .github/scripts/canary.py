#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import report_workflow_failure as workflow


CHANNELS = {
    "beta": ("medium", "Investigate before this Rust release becomes stable."),
    "nightly": ("low", "Investigate as an early warning; immediate resolution is not required."),
}
CHECK_STEPS = {"Test": "test", "Verify crate packages": "package"}


def record_snapshot(workspace, directory, channel, outcome, package_outcome, attempt, informational):
    if channel not in CHANNELS:
        raise ValueError(f"Unknown Canary channel: {channel}")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("The producer attempt must be positive")
    if type(informational) is not bool:
        raise ValueError("The caller's informational policy must be a boolean")
    directory.mkdir(parents=True, exist_ok=True)
    compiler_file = directory / "rustc.txt"
    compiler = compiler_file.read_text().strip() if compiler_file.exists() else ""
    lock = workspace / "Cargo.lock"
    dependencies = {"status": "unavailable"}
    if lock.exists():
        contents = lock.read_bytes()
        (directory / "Cargo.lock").write_bytes(contents)
        dependencies.update(status="recorded", lock_sha256=hashlib.sha256(contents).hexdigest())
    snapshot = {
        "channel": channel, "producer_attempt": attempt,
        "compiler": {"status": "recorded", "verbose": compiler} if compiler else {"status": "unavailable"},
        "dependencies": dependencies,
        "test": {"outcome": outcome, "informational": informational},
        "package": {"outcome": package_outcome, "informational": informational},
    }
    (directory / "metadata.json").write_text(json.dumps(snapshot, sort_keys=True, indent=2) + "\n")
    policy = "informational for this run" if informational else "required"
    summary = (
        f"## Canary Build: {channel}\n\n"
        f"Tests: **{outcome}** ({policy}).\n\n"
        f"Package verification: **{package_outcome}** ({policy}).\n\n"
        f"Compiler:\n```text\n{compiler or 'Unavailable; see failed setup steps.'}\n```\n\n"
        f"Dependency lock: `{dependencies.get('lock_sha256', 'unavailable')}`.\n"
    )
    if destination := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(destination).open("a") as output:
            output.write(summary)
    else:
        print(summary)
    for step, field in CHECK_STEPS.items():
        check_outcome = snapshot[field]["outcome"]
        if check_outcome == "failure" and informational:
            print(f"::warning::{channel} {step} failed; informational in PR/dry-run validation.")
        if check_outcome != "skipped" and (not compiler or not (directory / f"{field}-output.txt").is_file()):
            raise ValueError(f"Executed {field} checks lack compiler or output evidence")
        if check_outcome == "success" and dependencies["status"] != "recorded":
            raise ValueError(f"Successful {field} checks lack dependency evidence")
    return snapshot


def read_snapshot(repository, run_id, directory, channel, producer):
    attempt = producer.get("run_attempt")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("Native job metadata does not identify a positive producer attempt")
    artifact = f"canary-{channel}-{attempt}"
    destination = directory / artifact
    workflow.gh(
        "run", "download", str(run_id), "--repo", repository,
        "--name", artifact, "--dir", str(destination),
    )
    snapshot = json.loads((destination / "metadata.json").read_text())
    if not isinstance(snapshot, dict) or (
        snapshot.get("channel"), snapshot.get("producer_attempt")
    ) != (channel, attempt) or type(snapshot.get("producer_attempt")) is not int:
        raise ValueError("Canary diagnostics do not match the failed native producer")
    for field, value in (("compiler", "verbose"), ("dependencies", "lock_sha256")):
        section = snapshot.get(field)
        if not isinstance(section, dict) or not isinstance(section.get("status"), str) or (
            section["status"] not in {"recorded", "unavailable"}
        ):
            raise ValueError(f"Invalid Canary {field} evidence")
        if section["status"] == "recorded" and (
            not isinstance(section.get(value), str) or not section[value].strip()
        ):
            raise ValueError(f"Missing recorded Canary {field} evidence")
    if snapshot["compiler"]["status"] == "recorded":
        if (destination / "rustc.txt").read_text().strip() != snapshot["compiler"]["verbose"]:
            raise ValueError("Recorded compiler evidence does not match rustc.txt")
    if snapshot["dependencies"]["status"] == "recorded":
        digest = hashlib.sha256((destination / "Cargo.lock").read_bytes()).hexdigest()
        if digest != snapshot["dependencies"]["lock_sha256"]:
            raise ValueError("Recorded dependency hash does not match Cargo.lock")
    for name, field in CHECK_STEPS.items():
        check = snapshot.get(field)
        if not isinstance(check, dict) or not isinstance(check.get("outcome"), str) or check["outcome"] not in {
            "success", "failure", "skipped", "cancelled",
        } or type(check.get("informational")) is not bool:
            raise ValueError(f"Invalid Canary {field} outcome evidence")
        native_checks = [step for step in producer["steps"] if step["name"] == name]
        if len(native_checks) > 1:
            raise ValueError(f"Native producer has ambiguous {name} steps")
        expected = native_checks[0]["conclusion"] if native_checks else "skipped"
        if expected == "timed_out":
            expected = "failure"
        if check["outcome"] != expected:
            raise ValueError(f"Recorded {field} outcome does not match the native producer")
        if check["outcome"] != "skipped" and not (destination / f"{field}-output.txt").is_file():
            raise ValueError(f"Executed {field} checks lack recorded output evidence")
    return snapshot


def report_failures(repository, run_id, directory, reporter):
    jobs = workflow.workflow_jobs(repository, run_id)
    failures = workflow.failed_jobs(jobs, reporter)
    producers = {job["name"]: job for job in workflow.scoped_jobs(jobs, reporter)}
    incomplete = False
    for failure in failures:
        match = re.fullmatch(r"Test \(rust ([^)]+)\)", failure["job"])
        if match is None or match[1] not in CHANNELS:
            raise ValueError(f"Cannot classify the failed Canary arm: {failure['job']}")
        channel = match[1]
        priority, guidance = CHANNELS[channel]
        try:
            snapshot = read_snapshot(
                repository, run_id, directory, channel, producers[failure["job"]],
            )
            diagnostics_error = None
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Canary {channel} diagnostics unavailable: {error}", file=sys.stderr)
            snapshot = {"status": "unavailable", "error": str(error)}
            diagnostics_error = "unavailable"
            incomplete = True
        checks = [step for step in failure["steps"] if step["name"] in CHECK_STEPS]
        infrastructure = [step for step in failure["steps"] if step["name"] not in CHECK_STEPS]
        groups = {}
        if checks:
            groups["checks"] = checks
        if infrastructure or not checks or diagnostics_error:
            groups["infrastructure"] = infrastructure
        for kind, steps in groups.items():
            evidence = {"failed_checks": [{**failure, "steps": steps}]}
            if kind == "infrastructure" and diagnostics_error:
                evidence["diagnostics"] = diagnostics_error
            labels = ["ci-failure", "workflow:canary", f"priority:{priority}"]
            if kind == "infrastructure":
                labels.append("infrastructure")
            workflow.publish(
                repository, f"workflow:canary:{channel}:{kind}",
                f"Canary Build: {channel} {kind} failed", labels, "Bug", evidence,
                f"https://github.com/{repository}/actions/runs/{run_id}",
                report={
                    **evidence, "diagnostics": snapshot,
                    "triage": guidance, "classification": kind,
                    "dependency_resolution": "Latest compatible dependencies; no committed root lockfile.",
                },
            )
    return 1 if incomplete else 0


def main():
    parser = argparse.ArgumentParser(description="Capture Canary diagnostics and report prerelease failures.")
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    record.add_argument("--channel", choices=CHANNELS, required=True)
    record.add_argument("--informational", choices=("true", "false"), required=True)
    record.add_argument("--test-outcome", choices=("success", "failure", "skipped", "cancelled"), required=True)
    record.add_argument("--package-outcome", choices=("success", "failure", "skipped", "cancelled"), required=True)
    record.add_argument("--attempt", type=int, required=True)
    record.add_argument("--directory", type=Path, required=True)
    report = commands.add_parser("report")
    report.add_argument("--repository", required=True)
    report.add_argument("--run-id", type=int, required=True)
    report.add_argument("--reporter-job", required=True)
    report.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "record":
            record_snapshot(
                Path.cwd(), args.directory, args.channel, args.test_outcome, args.package_outcome, args.attempt,
                args.informational == "true",
            )
        else:
            return report_failures(
                args.repository, args.run_id, args.directory, args.reporter_job,
            )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Canary {args.command} failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
