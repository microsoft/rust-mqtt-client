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
import tomllib

import report_workflow_failure as workflow


CHANNELS = {
    "msrv": ("MSRV", "high", "Triage immediately: this is a supported Rust version."),
    "stable": ("stable", "high", "Triage immediately: this is a supported Rust version."),
    "beta": ("beta", "medium", "Investigate before this Rust release becomes stable."),
    "nightly": ("nightly", "low", "Investigate as an early warning; immediate resolution is not required."),
}


def test_suite(channel, deps="latest"):
    if channel not in CHANNELS:
        raise ValueError(f"Unknown Rust test channel: {channel}")
    suite = "canary" if channel in {"beta", "nightly"} else "build"
    if deps not in {"latest", "minimal"} or (suite == "canary" and deps != "latest"):
        raise ValueError(f"Unsupported {suite} dependency resolution: {deps}")
    return suite


def informational(channel):
    suite = test_suite(channel)
    dry_run = os.environ.get("DRY_RUN", "false")
    if dry_run not in {"true", "false"}:
        raise ValueError("DRY_RUN must be true or false")
    validation = os.environ.get("GITHUB_EVENT_NAME") == "pull_request" or dry_run == "true"
    return validation and suite == "canary"


def record_snapshot(workspace, directory, channel, rust, deps, outcome, attempt):
    suite = test_suite(channel, deps)
    if attempt < 1:
        raise ValueError("The producer attempt must be positive")
    directory.mkdir(parents=True, exist_ok=True)
    compiler_file = directory / "rustc.txt"
    compiler = compiler_file.read_text().strip() if compiler_file.exists() else ""
    lock = workspace / "Cargo.lock"
    dependencies = {"status": "unavailable", "resolution": deps}
    if lock.exists():
        contents = lock.read_bytes()
        (directory / "Cargo.lock").write_bytes(contents)
        dependencies.update(status="recorded", lock_sha256=hashlib.sha256(contents).hexdigest())
    snapshot = {
        "channel": channel, "rust": rust, "producer_attempt": attempt,
        "compiler": {"status": "recorded", "verbose": compiler} if compiler else {"status": "unavailable"},
        "dependencies": dependencies,
        "test": {"outcome": outcome, "informational": informational(channel)},
    }
    (directory / "metadata.json").write_text(json.dumps(snapshot, sort_keys=True, indent=2) + "\n")
    policy = "informational in PR/dry-run validation" if snapshot["test"]["informational"] else "required"
    summary = (
        f"## {suite.title()}: {CHANNELS[channel][0]} ({deps} deps)\n\n"
        f"Tests: **{outcome}** ({policy}).\n\n"
        f"Compiler:\n```text\n{compiler or 'Unavailable; see failed setup steps.'}\n```\n\n"
        f"Dependency lock: `{dependencies.get('lock_sha256', 'unavailable')}`.\n"
    )
    if destination := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(destination).open("a") as output:
            output.write(summary)
    else:
        print(summary)
    if outcome == "failure" and snapshot["test"]["informational"]:
        print(f"::warning::{CHANNELS[channel][0]} tests failed; informational in PR/dry-run validation.")
    if outcome != "skipped" and (not compiler or not (directory / "test-output.txt").is_file()):
        raise ValueError("Executed tests lack compiler or test-output evidence")
    if outcome == "success" and dependencies["status"] != "recorded":
        raise ValueError("Successful tests lack dependency evidence")
    return snapshot


def read_snapshot(repository, run_id, directory, channel, rust, deps, producer):
    suite = test_suite(channel, deps)
    attempt = producer.get("run_attempt")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("Native job metadata does not identify a positive producer attempt")
    artifact = f"{suite}-{channel}-{deps}-{attempt}"
    destination = directory / artifact
    workflow.gh(
        "run", "download", str(run_id), "--repo", repository,
        "--name", artifact, "--dir", str(destination),
    )
    snapshot = json.loads((destination / "metadata.json").read_text())
    if not isinstance(snapshot, dict) or (
        snapshot.get("channel"), snapshot.get("rust"), snapshot.get("producer_attempt")
    ) != (channel, rust, attempt) or type(snapshot.get("producer_attempt")) is not int:
        raise ValueError("Rust test diagnostics do not match the failed native producer")
    for field, value in (("compiler", "verbose"), ("dependencies", "lock_sha256")):
        section = snapshot.get(field)
        if not isinstance(section, dict) or not isinstance(section.get("status"), str) or (
            section["status"] not in {"recorded", "unavailable"}
        ):
            raise ValueError(f"Invalid Rust test {field} evidence")
        if section["status"] == "recorded" and (
            not isinstance(section.get(value), str) or not section[value].strip()
        ):
            raise ValueError(f"Missing recorded Rust test {field} evidence")
    if snapshot["dependencies"].get("resolution") != deps:
        raise ValueError("Rust test diagnostics do not match the dependency resolution")
    if snapshot["compiler"]["status"] == "recorded":
        if (destination / "rustc.txt").read_text().strip() != snapshot["compiler"]["verbose"]:
            raise ValueError("Recorded compiler evidence does not match rustc.txt")
    if snapshot["dependencies"]["status"] == "recorded":
        digest = hashlib.sha256((destination / "Cargo.lock").read_bytes()).hexdigest()
        if digest != snapshot["dependencies"]["lock_sha256"]:
            raise ValueError("Recorded dependency hash does not match Cargo.lock")
    test = snapshot.get("test")
    if not isinstance(test, dict) or not isinstance(test.get("outcome"), str) or test["outcome"] not in {
        "success", "failure", "skipped", "cancelled",
    } or type(test.get("informational")) is not bool:
        raise ValueError("Invalid Rust test outcome evidence")
    native_tests = [step for step in producer["steps"] if step["name"] == "Test"]
    if len(native_tests) > 1:
        raise ValueError("Native producer has ambiguous Test steps")
    expected = native_tests[0]["conclusion"] if native_tests else "skipped"
    if expected == "timed_out":
        expected = "failure"
    if test["outcome"] != expected:
        raise ValueError("Recorded test outcome does not match the native producer")
    if test["outcome"] != "skipped" and not (destination / "test-output.txt").is_file():
        raise ValueError("Executed tests lack recorded test-output evidence")
    return snapshot


def report_failures(repository, run_id, directory, msrv, reporter, suite):
    if suite not in {"build", "canary"}:
        raise ValueError(f"Unknown Rust test suite: {suite}")
    jobs = workflow.workflow_jobs(repository, run_id)
    failures = workflow.failed_jobs(jobs, reporter)
    producers = {job["name"]: job for job in workflow.scoped_jobs(jobs, reporter)}
    selectors = {msrv: "msrv", "stable": "stable"} if suite == "build" else {
        "beta": "beta", "nightly": "nightly",
    }
    incomplete = False
    for failure in failures:
        match = re.fullmatch(r"Tests / Test \(rust ([^,]+), (latest|minimal) deps\)", failure["job"])
        if match is None or match[1] not in selectors:
            raise ValueError(f"Cannot classify the failed {suite.title()} arm: {failure['job']}")
        rust, deps = match.groups()
        channel = selectors[rust]
        test_suite(channel, deps)
        label, priority, guidance = CHANNELS[channel]
        try:
            snapshot = read_snapshot(
                repository, run_id, directory, channel, rust, deps, producers[failure["job"]],
            )
            diagnostics_error = None
        except (OSError, ValueError, RuntimeError) as error:
            print(f"{suite.title()} {channel} ({deps} deps) diagnostics unavailable: {error}", file=sys.stderr)
            snapshot = {"status": "unavailable", "error": str(error)}
            diagnostics_error = "unavailable"
            incomplete = True
        checks = [step for step in failure["steps"] if step["name"] == "Test"]
        infrastructure = [step for step in failure["steps"] if step["name"] != "Test"]
        groups = {}
        if checks:
            groups["checks"] = checks
        if infrastructure or not checks or diagnostics_error:
            groups["infrastructure"] = infrastructure
        for kind, steps in groups.items():
            evidence = {"failed_checks": [{**failure, "steps": steps}]}
            if kind == "infrastructure" and diagnostics_error:
                evidence["diagnostics"] = diagnostics_error
            labels = ["ci-failure", f"workflow:{suite}", f"priority:{priority}"]
            if kind == "infrastructure":
                labels.append("infrastructure")
            arm = f"{channel}:{deps}" if suite == "build" else channel
            description = f"{label}, {deps} deps" if suite == "build" else label
            workflow.publish(
                repository, f"workflow:{suite}:{arm}:{kind}",
                f"{suite.title()}: {description} {kind} failed", labels, "Bug", evidence,
                f"https://github.com/{repository}/actions/runs/{run_id}",
                report={
                    **evidence, "diagnostics": snapshot,
                    "triage": guidance, "classification": kind,
                    "dependency_resolution": (
                        "Minimum direct dependencies; transitive dependencies resolve normally."
                        if deps == "minimal" else
                        "Latest compatible dependencies; no committed root lockfile."
                    ),
                },
            )
    return 1 if incomplete else 0


def main():
    parser = argparse.ArgumentParser(description="Apply shared Rust test and failure-reporting policy.")
    commands = parser.add_subparsers(dest="command", required=True)
    policy = commands.add_parser("policy")
    policy.add_argument("--channel", choices=CHANNELS, required=True)
    record = commands.add_parser("record")
    record.add_argument("--channel", choices=CHANNELS, required=True)
    record.add_argument("--rust", required=True)
    record.add_argument("--deps", choices=("latest", "minimal"), required=True)
    record.add_argument("--test-outcome", choices=("success", "failure", "skipped", "cancelled"), required=True)
    record.add_argument("--attempt", type=int, required=True)
    record.add_argument("--directory", type=Path, required=True)
    report = commands.add_parser("report")
    report.add_argument("--suite", choices=("build", "canary"), required=True)
    report.add_argument("--repository", required=True)
    report.add_argument("--run-id", type=int, required=True)
    report.add_argument("--reporter-job", required=True)
    report.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "policy":
            print(f"informational={str(informational(args.channel)).lower()}")
        elif args.command == "record":
            record_snapshot(
                Path.cwd(), args.directory, args.channel, args.rust, args.deps, args.test_outcome, args.attempt,
            )
        else:
            msrv = tomllib.loads(Path("Cargo.toml").read_text())["package"]["rust-version"]
            return report_failures(
                args.repository, args.run_id, args.directory, msrv, args.reporter_job, args.suite,
            )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Rust test {args.command} failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
