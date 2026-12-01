#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys


ROUTING_INPUTS = {".github/workflows/pr.yaml", ".github/scripts/pr_checks.py"}
BUILD_INPUTS = {"Cargo.toml", "Cargo.lock", "build.rs", "rust-toolchain.toml", ".python-version"}
SOURCE_INPUTS = {
    ".github/workflows/source.yaml",
    "Makefile",
    "rustfmt.toml",
    ".rustfmt.toml",
    "clippy.toml",
    ".clippy.toml",
    "deny.toml",
}


def select_checks(paths):
    source = False
    interop = False
    for path in paths:
        build_input = path in BUILD_INPUTS or path.startswith(".cargo/")
        # Interop-only Rust edits select full Source validation for formatting/Clippy,
        # which also reruns the library matrix and fuzz compile guard. Revisit this
        # broad selection if more granular checks become worthwhile.
        if (
            path in ROUTING_INPUTS | SOURCE_INPUTS
            or build_input
            or path.endswith((".rs", "/Cargo.toml", "/Cargo.lock"))
        ):
            source = True
        if (
            path in ROUTING_INPUTS
            or build_input
            or path in {"Makefile", ".github/workflows/interop.yaml"}
            or path.startswith(("src/", "tests/"))
        ):
            interop = True
    return source, interop


def select_revisions(event, base, head):
    if event not in {"pull_request", "push"}:
        raise ValueError(f"Unsupported event: {event}")
    if not all(re.fullmatch(r"[0-9a-f]{40}", revision) for revision in (base, head)):
        raise ValueError("Both base and head must be full Git commit SHAs")
    if head == "0" * 40:
        raise ValueError("The head commit must not be empty")
    if base == "0" * 40:
        if event != "push":
            raise ValueError("A pull request must have a base commit")
        subprocess.run(
            ["git", "cat-file", "-e", f"{head}^{{commit}}"],
            check=True, capture_output=True, text=True,
        )
        print("Initial branch push; selecting all source and interop checks.")
        return True, True
    separator = "..." if event == "pull_request" else ".."
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}{separator}{head}", "--"],
        check=True, capture_output=True,
    )
    return select_checks(os.fsdecode(path) for path in result.stdout.split(b"\0") if path)


def verify_checks(selection_result, source, interop, source_result, interop_result):
    if selection_result != "success":
        raise ValueError(f"Input selection did not succeed: {selection_result}")
    expected_source = {"true": "success", "false": "skipped"}.get(source)
    if expected_source is None or source_result != expected_source:
        raise ValueError(
            f"Source validation did not match its selection: selected={source}, result={source_result}"
        )
    expected_interop = {"true": "success", "false": "skipped"}.get(interop)
    if expected_interop is None or interop_result != expected_interop:
        raise ValueError(f"Interop did not match its selection: selected={interop}, result={interop_result}")


def main():
    parser = argparse.ArgumentParser(description="Select and verify source and interop checks.")
    operations = parser.add_subparsers(dest="operation", required=True)
    select = operations.add_parser("select")
    select.add_argument("--event", required=True, choices=["pull_request", "push"])
    select.add_argument("--base", required=True)
    select.add_argument("--head", required=True)
    select.add_argument("--output", required=True, type=Path)
    verify = operations.add_parser("verify")
    verify.add_argument("--selection-result", required=True)
    verify.add_argument("--source", required=True)
    verify.add_argument("--interop", required=True)
    verify.add_argument("--source-result", required=True)
    verify.add_argument("--interop-result", required=True)
    args = parser.parse_args()
    try:
        if args.operation == "select":
            source, interop = select_revisions(args.event, args.base, args.head)
            with args.output.open("a") as output:
                output.write(f"source={str(source).lower()}\ninterop={str(interop).lower()}\n")
            print(f"Selected source={str(source).lower()}, interop={str(interop).lower()}.")
        else:
            verify_checks(
                args.selection_result, args.source, args.interop,
                args.source_result, args.interop_result,
            )
            if args.source == "false" and args.interop == "false":
                print("No source or interop inputs changed; no build or broker was required.")
            else:
                print("All selected source and interop checks passed.")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
        if isinstance(detail, bytes):
            detail = os.fsdecode(detail)
        print(f"PR checks failed: {detail or error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
