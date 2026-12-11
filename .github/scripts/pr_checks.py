#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


ROUTING_INPUTS = {
    ".github/workflows/pr.yaml", ".github/scripts/pr_checks.py",
    ".github/workflows/fork-validation.yaml", ".github/scripts/fork_validation.py",
    ".github/workflows/approved-fork-ai-validation.yaml",
}
AI_CHECKS = {"advisory_review", "release_preparation"}
CHECKS = {
    "static": "Static Checks",
    "build": "Build",
    "interop": "Interop",
    "automation": "Automation validation",
    "links": "Internal links",
    "canary": "Canary Build self-validation",
    "advisories": "Dependency advisories",
    "advisory_review": "Advisory risk review",
    "release_preparation": "Release preparation",
    "fork_authorization": "Fork authorization self-validation",
}
BUILD_INPUTS = {"Cargo.toml", "Cargo.lock", "build.rs", "rust-toolchain.toml", ".python-version", "Makefile"}
PACKAGE_INPUTS = {".gitignore", ".gitattributes"}
FAILURE_REPORT_INPUTS = {
    ".github/scripts/issue_reporting.py", ".github/scripts/report_workflow_failure.py",
    ".github/scripts/github_api.py",
}
STATIC_INPUTS = {
    ".github/workflows/static-checks.yaml",
    ".github/workflows/fuzz.yaml",
    "rustfmt.toml",
    ".rustfmt.toml",
    "clippy.toml",
    ".clippy.toml",
    "deny.toml",
}
AGENTIC_INPUTS = {
    ".github/workflows/advisory-risk-review.md",
    ".github/workflows/advisory-risk-review.lock.yml",
    ".github/workflows/release-preparation.md",
    ".github/workflows/release-preparation.lock.yml",
    ".github/aw/actions-lock.json",
}
PR_INPUTS = {
    "build": {".github/workflows/standard-build-test.yaml", *FAILURE_REPORT_INPUTS},
    "links": {".github/workflows/internal-links.yaml"},
    "automation": {
        ".github/workflows/automation.yaml", ".github/workflows/interop.yaml",
        ".github/workflows/internal-links.yaml", ".github/workflows/external-links.yaml",
        ".python-version", "Makefile", *AGENTIC_INPUTS,
    },
    "canary": {
        ".github/workflows/canary-build-test.yaml", "Cargo.toml", "Cargo.lock",
        "rust-toolchain.toml", ".python-version", "Makefile", *FAILURE_REPORT_INPUTS,
    },
    "advisories": {
        ".github/workflows/advisories.yaml", ".github/scripts/report_advisories.py",
        "Cargo.toml", "Cargo.lock", "deny.toml", "rust-toolchain.toml", ".python-version",
        ".github/scripts/issue_reporting.py",
        ".github/scripts/github_api.py",
    },
    "advisory_review": {
        ".github/workflows/advisory-risk-review.md",
        ".github/workflows/advisory-risk-review.lock.yml",
        ".github/aw/actions-lock.json", ".github/scripts/review_advisories.py",
        ".github/scripts/report_advisories.py", ".python-version",
        ".github/scripts/issue_reporting.py",
        ".github/scripts/github_api.py",
    },
    "release_preparation": {
        ".github/workflows/release-preparation.md",
        ".github/workflows/release-preparation.lock.yml",
        ".github/aw/actions-lock.json", ".github/scripts/prepare_release.py",
        ".github/scripts/github_api.py", ".python-version", "Cargo.toml",
    },
    "fork_authorization": {
        ".github/scripts/test_fork_validation.py", ".github/scripts/github_api.py",
        ".python-version",
    },
}

AUTOMATION_GROUPS = ("lint", "scripts", "fixtures", "agentic")
AUTOMATION_INPUTS = {
    ".github/workflows/automation.yaml", ".python-version", "Makefile", *ROUTING_INPUTS,
}
LINT_INPUTS = {
    ".github/scripts/lint_automation.py", ".github/requirements-lint.txt", *AUTOMATION_INPUTS,
}


def lintable_path(path):
    return (
        path.endswith(".sh")
        or path == ".azure_pipelines/release.yml"
        or (
            Path(path).parent == Path(".github/workflows")
            and Path(path).suffix in {".yaml", ".yml"}
            and path not in AGENTIC_INPUTS
        )
    )


def select_automation_groups(paths):
    paths = set(paths)
    if paths & AUTOMATION_INPUTS:
        return list(AUTOMATION_GROUPS)
    groups = set()
    if paths & LINT_INPUTS or any(lintable_path(path) for path in paths):
        groups.add("lint")
    if (
        paths & (AGENTIC_INPUTS | {".github/requirements-lint.txt"})
        or any(
            path.startswith(".github/scripts/")
            or (
                Path(path).parent == Path(".github/workflows")
                and Path(path).suffix in {".yaml", ".yml", ".md"}
            )
            for path in paths
        )
    ):
        groups.add("scripts")
    if any(
        path.startswith("tests/interop/fixtures/")
        or path == ".github/workflows/interop.yaml"
        for path in paths
    ):
        groups.add("fixtures")
    if paths & AGENTIC_INPUTS:
        groups.add("agentic")
    return [group for group in AUTOMATION_GROUPS if group in groups]


def resolve_tested_revision(event, base, head, revision=None):
    revision = revision or head
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError("The tested revision must be a full Git commit SHA")
    if event == "push" and revision != head:
        raise ValueError("The tested revision must match the pushed head")
    diff_base = base
    if event == "pull_request" and revision != head:
        parents = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", revision],
            check=True, capture_output=True, text=True,
        ).stdout.split()
        if len(parents) != 3 or parents[2] != head:
            raise ValueError("The tested revision must be the tested PR merge")
        diff_base = parents[1]
    return revision, diff_base


def select_automation_plan(event, base, head, revision=None):
    revision, diff_base = resolve_tested_revision(event, base, head, revision)
    files = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "-z", revision], check=True, capture_output=True,
    )
    tracked = {os.fsdecode(path) for path in files.stdout.split(b"\0") if path}
    if base == "0" * 40:
        return list(AUTOMATION_GROUPS), None
    separator = "..." if event == "pull_request" else ".."
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{diff_base}{separator}{revision}"],
        check=True, capture_output=True,
    )
    changed = {os.fsdecode(path) for path in diff.stdout.split(b"\0") if path}
    groups = select_automation_groups(changed)
    paths = None if changed & LINT_INPUTS else sorted(
        path for path in changed & tracked if lintable_path(path)
    )
    if paths == []:
        groups = [group for group in groups if group != "lint"]
    return groups, paths


def verify_workflow_routes(paths):
    known = ROUTING_INPUTS | STATIC_INPUTS
    for inputs in PR_INPUTS.values():
        known.update(inputs)
    unknown = sorted(
        path for path in paths
        if Path(path).parent == Path(".github/workflows")
        and Path(path).suffix in {".yaml", ".yml", ".md"}
        and path not in known
    )
    if unknown:
        raise ValueError(
            f"No PR validation route registered for: {', '.join(unknown)}. "
            "Add each workflow to its validation inputs."
        )


def select_checks(paths, event="pull_request", trusted_pr=True):
    if event not in {"pull_request", "push"}:
        raise ValueError(f"Unsupported event: {event}")
    # The scheduled fuzz workflow is planned for replacement by OneFuzz.
    # PR fuzz validation stays limited to the compile guard; no smoke run.
    paths = set(paths)
    selected = dict.fromkeys(CHECKS, False)
    selected["links"] = event == "pull_request"
    selected["automation"] = bool(select_automation_groups(paths))
    for path in paths:
        if path in ROUTING_INPUTS:
            selected = dict.fromkeys(CHECKS, True)
            break
        build_input = path in BUILD_INPUTS or path.startswith(".cargo/")
        source_input = (
            build_input
            or path in PACKAGE_INPUTS
            or path.endswith((".rs", "/Cargo.toml", "/Cargo.lock"))
        )
        if source_input or path in STATIC_INPUTS:
            selected["static"] = True
        if source_input:
            selected["build"] = True
        if (
            build_input
            or path in FAILURE_REPORT_INPUTS
            or path == ".github/workflows/interop.yaml"
            or path.startswith(("src/", "tests/"))
        ):
            selected["interop"] = True
        for check, inputs in PR_INPUTS.items():
            if path in inputs:
                selected[check] = True
        if path.startswith(".cargo/"):
            selected["canary"] = True
            selected["advisories"] = True
    if event == "push":
        return {
            check: enabled and check in {"static", "build", "interop", "automation"}
            for check, enabled in selected.items()
        }
    if not trusted_pr and (selected["advisory_review"] or selected["release_preparation"]):
        print(
            "Fork PR: authenticated AI self-validation is required but cannot run with "
            "the fork token. Required PR checks will fail until a maintainer obtains "
            "successful same-repository validation; reduced coverage is not sufficient."
        )
    return selected


def select_revisions(event, base, head, trusted_pr, tested_revision=None):
    if event not in {"pull_request", "push"}:
        raise ValueError(f"Unsupported event: {event}")
    if not all(re.fullmatch(r"[0-9a-f]{40}", revision) for revision in (base, head)):
        raise ValueError("Both base and head must be full Git commit SHAs")
    if head == "0" * 40:
        raise ValueError("The head commit must not be empty")
    revision, _ = resolve_tested_revision(event, base, head, tested_revision)
    workflows = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "-z", f"{revision}^{{commit}}", "--", ".github/workflows"],
        check=True, capture_output=True,
    )
    verify_workflow_routes(
        os.fsdecode(path) for path in workflows.stdout.split(b"\0") if path
    )
    if base == "0" * 40:
        if event != "push":
            raise ValueError("A pull request must have a base commit")
        subprocess.run(
            ["git", "cat-file", "-e", f"{head}^{{commit}}"],
            check=True, capture_output=True, text=True,
        )
        print("Initial branch push; selecting Static Checks, Build, Interop, and Automation.")
        return {check: check in {"static", "build", "interop", "automation"} for check in CHECKS}
    separator = "..." if event == "pull_request" else ".."
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}{separator}{head}", "--"],
        check=True, capture_output=True,
    )
    return select_checks(
        (os.fsdecode(path) for path in result.stdout.split(b"\0") if path),
        event=event, trusted_pr=trusted_pr,
    )


def verify_checks(selection_result, selected, results, authorized_checks=()):
    if selection_result != "success":
        raise ValueError(f"Input selection did not succeed: {selection_result}")
    if set(selected) != set(CHECKS) or set(results) != set(CHECKS):
        raise ValueError("Selection and results must contain every known PR validation workflow")
    if not set(authorized_checks).issubset(AI_CHECKS):
        raise ValueError("Authorization may satisfy only authenticated AI validation")
    for check, label in CHECKS.items():
        if check in authorized_checks:
            if selected[check] != "true" or results[check] != "skipped":
                raise ValueError("External authorization must match a selected, skipped AI validator")
            continue
        expected = {"true": "success", "false": "skipped"}.get(selected[check])
        if expected is None or results[check] != expected:
            if (
                check in {"advisory_review", "release_preparation"}
                and selected[check] == "true" and results[check] == "skipped"
            ):
                raise ValueError(
                    f"{label} is required but did not run. Authenticated AI validation "
                    "requires a same-repository branch or a maintainer-authorized run; "
                    "limited automation checks do not satisfy this requirement."
                )
            raise ValueError(
                f"{label} did not match its selection: "
                f"selected={selected[check]}, result={results[check]}"
            )


def main():
    parser = argparse.ArgumentParser(description="Select and verify PR validation workflows.")
    operations = parser.add_subparsers(dest="operation", required=True)
    select = operations.add_parser("select")
    select.add_argument("--event", required=True, choices=["pull_request", "push"])
    select.add_argument("--base", required=True)
    select.add_argument("--head", required=True)
    select.add_argument("--trusted-pr", required=True, choices=["true", "false"])
    select.add_argument("--output", required=True, type=Path)
    select.add_argument("--automation-output", type=Path)
    select.add_argument("--tested-revision")
    verify = operations.add_parser("verify")
    verify.add_argument("--selection-result", required=True)
    verify.add_argument("--authorized-checks", type=Path)
    for check in CHECKS:
        option = check.replace("_", "-")
        verify.add_argument(f"--{option}", required=True)
        verify.add_argument(f"--{option}-result", required=True)
    args = parser.parse_args()
    try:
        if args.operation == "select":
            selected = select_revisions(
                args.event, args.base, args.head, args.trusted_pr == "true", args.tested_revision,
            )
            if args.automation_output is not None:
                groups, paths = select_automation_plan(
                    args.event, args.base, args.head, args.tested_revision,
                )
                selected["automation"] = bool(groups)
            with args.output.open("a") as output:
                for check, enabled in selected.items():
                    output.write(f"{check}={str(enabled).lower()}\n")
            if args.automation_output is not None:
                with args.automation_output.open("a") as output:
                    output.write("automation_groups=" + json.dumps(groups) + "\n")
                    output.write("lint_paths=" + (json.dumps(paths) if paths is not None else "") + "\n")
            labels = [CHECKS[check] for check, enabled in selected.items() if enabled]
            print(f"Selected workflows: {', '.join(labels) or 'none'}.")
            if args.automation_output is not None:
                print(f"Selected automation groups: {', '.join(groups) or 'none'}.")
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
                    summary.write("## Selected PR validation\n\n")
                    summary.write("\n".join(f"- {label}" for label in labels) or "None.")
                    summary.write("\n")
                    if args.automation_output is not None and groups:
                        summary.write("\nAutomation groups: " + ", ".join(groups) + ".\n")
                    if (
                        args.event == "pull_request" and args.trusted_pr == "false"
                        and (selected["advisory_review"] or selected["release_preparation"])
                    ):
                        summary.write(
                            "\nFork PR: required authenticated AI dry runs cannot use the fork "
                            "token. **Required PR checks will fail** until successful "
                            "maintainer-authorized same-repository validation is available. "
                            "Automation validation alone "
                            "does not satisfy the gate. GitHub's normal workflow approval "
                            "does not grant the missing token permissions. A maintainer can "
                            f"authorize this exact snapshot with `/ok-to-test {args.head}`.\n"
                        )
        else:
            selected = {check: getattr(args, check) for check in CHECKS}
            results = {check: getattr(args, f"{check}_result") for check in CHECKS}
            authorized = []
            if args.authorized_checks is not None:
                proof = json.loads(args.authorized_checks.read_text())
                if (
                    not isinstance(proof, dict) or set(proof) != {"run_id", "checks"}
                    or type(proof["run_id"]) is not int or proof["run_id"] < 1
                    or not isinstance(proof["checks"], list) or not proof["checks"]
                    or any(not isinstance(check, str) for check in proof["checks"])
                    or len(set(proof["checks"])) != len(proof["checks"])
                ):
                    raise ValueError("Authorized validation evidence has an invalid shape")
                authorized = proof["checks"]
            verify_checks(args.selection_result, selected, results, authorized_checks=authorized)
            print("All selected PR validation workflows passed.")
            if all(selected[check] == "false" for check in ("static", "build", "interop")):
                print("No static, build, or interop inputs changed; no build or broker was required.")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
        if isinstance(detail, bytes):
            detail = os.fsdecode(detail)
        print(f"PR checks failed: {detail or error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
