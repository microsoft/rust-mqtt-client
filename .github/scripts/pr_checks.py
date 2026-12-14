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
# These subjects also prefix the native job names checked by fork authorization.
CHECKS = {
    "static": "Source static checks",
    "build": "Build",
    "interop": "Interop",
    "workflow_lint": "Workflow and script static checks",
    "workflow_components": "Workflow components",
    "fixture_lifecycle": "Fixture lifecycle",
    "generated_workflow_drift": "Generated workflows",
    "links": "Internal links",
    "canary": "Canary build",
    "advisories": "Dependency advisories",
    "advisory_review": "Advisory risk review",
    "release_preparation": "Release preparation",
    "fork_authorization": "Fork authorization",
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
    "interop": {".github/workflows/interop.yaml", *FAILURE_REPORT_INPUTS},
    "links": {".github/workflows/internal-links.yaml"},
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

TESTED_INPUTS = {
    "workflow_lint": {
        ".github/workflows/workflow-and-script-lint.yaml", ".github/scripts/lint_workflows_and_scripts.py",
        ".github/requirements-lint.txt", ".python-version", "Makefile",
    },
    "workflow_components": {
        ".github/workflows/workflow-component-tests.yaml", ".github/workflows/external-links.yaml",
        "Cargo.toml", ".python-version", "Makefile",
    },
    "fixture_lifecycle": {
        ".github/workflows/fixture-lifecycle-tests.yaml", ".python-version", "Makefile",
    },
    "generated_workflow_drift": {
        ".github/workflows/generated-workflow-drift-check.yaml", "Makefile", *AGENTIC_INPUTS,
    },
}
PUSH_CHECKS = {"static", "build", "interop", *TESTED_INPUTS}
FIXTURES = Path("tests/interop/fixtures")


def workflow_definition(path):
    file = Path(path)
    return file.parent == Path(".github/workflows") and file.suffix in {".yaml", ".yml", ".md"}


def is_fixture_test(path):
    return path.parent == FIXTURES and path.match("test_*.py")


def lint_tool(path):
    if path.endswith(".py"):
        return "ruff"
    if path.endswith(".sh"):
        return "shellcheck"
    if path == ".azure_pipelines/release.yml":
        return "yamllint"
    if workflow_definition(path) and path.endswith((".yaml", ".yml")) and path not in AGENTIC_INPUTS:
        return "actionlint"
    return None


def resolve_tested_revision(event, base, head, revision=None):
    if revision is None:
        revision = head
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


def changed_paths(comparison):
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", comparison, "--"],
        check=True, capture_output=True,
    )
    return {os.fsdecode(path) for path in diff.stdout.split(b"\0") if path}


def verify_workflow_routes(paths):
    known = ROUTING_INPUTS | STATIC_INPUTS
    for inputs in (*PR_INPUTS.values(), *TESTED_INPUTS.values()):
        known.update(inputs)
    unknown = sorted(path for path in paths if workflow_definition(path) and path not in known)
    if unknown:
        raise ValueError(
            f"No PR validation route registered for: {', '.join(unknown)}. "
            "Add each workflow to its validation inputs."
        )


def select_checks(paths, event="pull_request", trusted_pr=True):
    """Select from a file inventory without a separate test merge, e.g. fork authorization."""
    selected, _ = select_plan(paths, event, trusted_pr)
    return selected


def select_plan(paths, event, trusted_pr, *, tested_paths=None, tracked=None):
    if event not in {"pull_request", "push"}:
        raise ValueError(f"Unsupported event: {event}")
    paths = set(paths)
    if tested_paths is None:
        tested_paths = paths

    # Keep the original PR-file policy in sync with the protected fork controller.
    all_pr_checks = bool(paths & ROUTING_INPUTS)
    selected = dict.fromkeys(CHECKS, all_pr_checks)
    selected["links"] = event == "pull_request"
    for path in paths:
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
        if build_input or (path.startswith(("src/", "tests/")) and not is_fixture_test(Path(path))):
            selected["interop"] = True
        for check, inputs in PR_INPUTS.items():
            if path in inputs:
                selected[check] = True
        if path.startswith(".cargo/"):
            selected["canary"] = True
            selected["advisories"] = True

    # These checks consume files as they appear in the tested tree, including target-side moves.
    for check, inputs in TESTED_INPUTS.items():
        selected[check] = bool(tested_paths & (inputs | ROUTING_INPUTS))
    for path in tested_paths:
        if workflow_definition(path) or (path.startswith(".github/scripts/") and path.endswith(".py")):
            selected["workflow_components"] = True
        file = Path(path)
        if file.is_relative_to(FIXTURES):
            # The target can move a test-only edit into the live fixture runtime.
            if not is_fixture_test(file):
                selected["interop"] = True
            if path.endswith((".py", ".sh")):
                selected["fixture_lifecycle"] = True

    # A change to the lint rules or runner requires full lint (None); [] means no work.
    lint_paths = None
    if not selected["workflow_lint"]:
        existing = tested_paths if tracked is None else tested_paths & tracked
        lint_paths = sorted(path for path in existing if lint_tool(path))
        selected["workflow_lint"] = bool(lint_paths)

    if event == "push":
        selected = {check: enabled and check in PUSH_CHECKS for check, enabled in selected.items()}
    elif not trusted_pr and (selected["advisory_review"] or selected["release_preparation"]):
        print(
            "Fork PR: required AI checks cannot run with "
            "the fork token. Required PR checks will fail until a maintainer obtains "
            "successful same-repository validation; reduced coverage is not sufficient."
        )
    return selected, lint_paths


def select_revisions(event, base, head, trusted_pr, tested_revision=None):
    if event not in {"pull_request", "push"}:
        raise ValueError(f"Unsupported event: {event}")
    if not all(re.fullmatch(r"[0-9a-f]{40}", revision) for revision in (base, head)):
        raise ValueError("Both base and head must be full Git commit SHAs")
    if head == "0" * 40:
        raise ValueError("The head commit must not be empty")
    revision, diff_base = resolve_tested_revision(event, base, head, tested_revision)
    files = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "-z", f"{revision}^{{commit}}"],
        check=True, capture_output=True,
    )
    tracked = {os.fsdecode(path) for path in files.stdout.split(b"\0") if path}
    verify_workflow_routes(tracked)
    if base == "0" * 40:
        if event != "push":
            raise ValueError("A pull request must have a base commit")
        print("Initial branch push; selecting all push checks.")
        return {check: check in PUSH_CHECKS for check in CHECKS}, None
    separator = "..." if event == "pull_request" else ".."
    paths = changed_paths(f"{base}{separator}{head}")
    tested_paths = paths if revision == head else changed_paths(f"{diff_base}..{revision}")
    return select_plan(paths, event, trusted_pr, tested_paths=tested_paths, tracked=tracked)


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
                    "other PR checks do not satisfy this requirement."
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
            selected, lint_paths = select_revisions(
                args.event, args.base, args.head, args.trusted_pr == "true", args.tested_revision,
            )
            with args.output.open("a") as output:
                for check, enabled in selected.items():
                    output.write(f"{check}={str(enabled).lower()}\n")
                output.write("lint_paths=" + (json.dumps(lint_paths) if lint_paths is not None else "") + "\n")
            labels = [CHECKS[check] for check, enabled in selected.items() if enabled]
            print(f"Selected checks: {', '.join(labels) or 'none'}.")
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
                    summary.write("## Selected checks\n\n")
                    if args.event == "pull_request":
                        summary.write("Pull request checks do not open issues or publish repository changes.\n\n")
                    summary.write("\n".join(f"- {label}" for label in labels) or "None.")
                    summary.write("\n")
                    if (
                        args.event == "pull_request" and args.trusted_pr == "false"
                        and (selected["advisory_review"] or selected["release_preparation"])
                    ):
                        summary.write(
                            "\nFork PR: required AI checks cannot use the fork "
                            "token. **Required PR checks will fail** until successful "
                            "maintainer-authorized same-repository validation is available. "
                            "Other PR checks do not satisfy the gate. GitHub's normal workflow approval "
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
            print("All selected checks passed.")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
        if isinstance(detail, bytes):
            detail = os.fsdecode(detail)
        print(f"PR checks failed: {detail or error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
