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


def validate_name(value, description):
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value) is None:
        raise ValueError(f"Invalid {description}: {value!r}")


def validate_resolution(rust, deps):
    validate_name(rust, "Rust toolchain")
    if deps not in {"latest", "minimal"}:
        raise ValueError(f"Unsupported dependency resolution: {deps}")


def artifact_name(prefix, rust, deps, attempt):
    validate_name(prefix, "artifact namespace")
    validate_resolution(rust, deps)
    if type(attempt) is not int or attempt < 1:
        raise ValueError("The producer attempt must be positive")
    return f"{prefix}-{rust}-{deps}-{attempt}"


def priority_for(rust, priorities):
    priority = priorities.get(rust) if isinstance(priorities, dict) else priorities
    if not isinstance(priority, str) or priority not in {"high", "medium", "low"}:
        raise ValueError(f"No valid caller-supplied priority for Rust {rust}")
    return priority


def record_snapshot(workspace, directory, rust, deps, outcome, attempt, informational):
    validate_resolution(rust, deps)
    if type(attempt) is not int or attempt < 1:
        raise ValueError("The producer attempt must be positive")
    if type(informational) is not bool:
        raise ValueError("The caller's informational policy must be a boolean")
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
        "rust": rust, "producer_attempt": attempt,
        "compiler": {"status": "recorded", "verbose": compiler} if compiler else {"status": "unavailable"},
        "dependencies": dependencies,
        "test": {"outcome": outcome, "informational": informational},
    }
    (directory / "metadata.json").write_text(json.dumps(snapshot, sort_keys=True, indent=2) + "\n")
    policy = "informational for this run" if informational else "required"
    summary = (
        f"## Rust {rust} ({deps} deps)\n\n"
        f"Tests: **{outcome}** ({policy}).\n\n"
        f"Compiler:\n```text\n{compiler or 'Unavailable; see failed setup steps.'}\n```\n\n"
        f"Dependency lock: `{dependencies.get('lock_sha256', 'unavailable')}`.\n"
    )
    if destination := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(destination).open("a") as output:
            output.write(summary)
    else:
        print(summary)
    if outcome == "failure" and informational:
        print(f"::warning::Rust {rust} tests failed; the caller marked this run informational.")
    if outcome != "skipped" and (not compiler or not (directory / "test-output.txt").is_file()):
        raise ValueError("Executed tests lack compiler or test-output evidence")
    if outcome == "success" and dependencies["status"] != "recorded":
        raise ValueError("Successful tests lack dependency evidence")
    return snapshot


def read_snapshot(repository, run_id, directory, prefix, rust, deps, producer):
    attempt = producer.get("run_attempt")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("Native job metadata does not identify a positive producer attempt")
    artifact = artifact_name(prefix, rust, deps, attempt)
    destination = directory / artifact
    workflow.gh(
        "run", "download", str(run_id), "--repo", repository,
        "--name", artifact, "--dir", str(destination),
    )
    snapshot = json.loads((destination / "metadata.json").read_text())
    if not isinstance(snapshot, dict) or (
        snapshot.get("rust"), snapshot.get("producer_attempt")
    ) != (rust, attempt) or type(snapshot.get("producer_attempt")) is not int:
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


def report_failures(repository, run_id, directory, reporter, name, priorities):
    validate_name(name, "workflow namespace")
    jobs = workflow.workflow_jobs(repository, run_id)
    failures = workflow.failed_jobs(jobs, reporter)
    producers = {job["name"]: job for job in workflow.scoped_jobs(jobs, reporter)}
    incomplete = False
    for failure in failures:
        match = re.fullmatch(
            r"Test \(rust ([^,]+), (latest|minimal) deps\)",
            failure["job"].rsplit(" / ", 1)[-1],
        )
        if match is None:
            raise ValueError(f"Cannot classify the failed Rust test job: {failure['job']}")
        rust, deps = match.groups()
        priority = priority_for(rust, priorities)
        try:
            snapshot = read_snapshot(
                repository, run_id, directory, name, rust, deps, producers[failure["job"]],
            )
            diagnostics_error = None
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Rust {rust} ({deps} deps) diagnostics unavailable: {error}", file=sys.stderr)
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
            labels = ["ci-failure", f"workflow:{name}", f"priority:{priority}"]
            if kind == "infrastructure":
                labels.append("infrastructure")
            workflow.publish(
                repository, f"workflow:{name}:{rust}:{deps}:{kind}",
                f"{name.title()}: rust {rust}, {deps} deps {kind} failed", labels, "Bug", evidence,
                f"https://github.com/{repository}/actions/runs/{run_id}",
                report={
                    **evidence, "diagnostics": snapshot,
                    "priority": priority, "classification": kind,
                    "dependency_resolution": (
                        "Minimum direct dependencies; transitive dependencies resolve normally."
                        if deps == "minimal" else
                        "Latest compatible dependencies; no committed root lockfile."
                    ),
                },
            )
    return 1 if incomplete else 0


def main():
    parser = argparse.ArgumentParser(description="Capture and report caller-configured Rust test evidence.")
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    record.add_argument("--rust", required=True)
    record.add_argument("--deps", choices=("latest", "minimal"), required=True)
    record.add_argument("--informational", choices=("true", "false"), required=True)
    record.add_argument("--test-outcome", choices=("success", "failure", "skipped", "cancelled"), required=True)
    record.add_argument("--attempt", type=int, required=True)
    record.add_argument("--directory", type=Path, required=True)
    report = commands.add_parser("report")
    report.add_argument("--workflow", required=True)
    priorities = report.add_mutually_exclusive_group(required=True)
    priorities.add_argument("--priority", choices=("high", "medium", "low"))
    priorities.add_argument("--priorities", type=json.loads)
    report.add_argument("--repository", required=True)
    report.add_argument("--run-id", type=int, required=True)
    report.add_argument("--reporter-job", required=True)
    report.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "record":
            record_snapshot(
                Path.cwd(), args.directory, args.rust, args.deps, args.test_outcome, args.attempt,
                args.informational == "true",
            )
        else:
            return report_failures(
                args.repository, args.run_id, args.directory, args.reporter_job, args.workflow,
                args.priority if args.priority is not None else args.priorities,
            )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Rust test {args.command} failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
