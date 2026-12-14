#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
from pathlib import Path
import subprocess
import sys

from pr_checks import lint_tool


def supported_github_field(diagnostic, root):
    path = root / diagnostic["filepath"]
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Validator diagnostic points outside the repository")
    lines = path.read_text().splitlines()
    line = diagnostic["line"]
    if type(line) is not int or not 1 <= line <= len(lines):
        raise ValueError("Validator diagnostic has an invalid source position")
    source = lines[line - 1].strip()
    # actionlint 1.7.12 predates these GitHub features; accept only their valid values.
    return (
        diagnostic["kind"] == "permissions"
        and diagnostic["message"].startswith('unknown permission scope "copilot-requests".')
        and source == "copilot-requests: write"
    ) or (
        diagnostic["kind"] == "syntax-check"
        and diagnostic["message"].startswith('unexpected key "queue" for "concurrency" section.')
        and source == "queue: max"
    ) or (
        diagnostic["kind"] == "syntax-check"
        and diagnostic["message"].startswith('unexpected key "cache-mode" for "job" section.')
        and source == "cache-mode: none"
    )


def group_paths(root, paths):
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("Validation paths must be a JSON array of strings")
    by_tool = {}
    for path in sorted(set(paths)):
        candidate = root / path
        tool = lint_tool(path)
        if (
            Path(path).is_absolute() or ".." in Path(path).parts
            or not candidate.resolve().is_relative_to(root.resolve())
            or not candidate.is_file() or tool is None
        ):
            raise ValueError(f"Unsupported validation path: {path}")
        by_tool.setdefault(tool, []).append(path)
    return by_tool


def lint(root, paths):
    by_tool = group_paths(root, paths)
    failures = []

    def run(arguments):
        print("+ " + " ".join(arguments), flush=True)
        result = subprocess.run(arguments, cwd=root, check=False)
        if result.returncode:
            failures.append(f"{arguments[0]} exited with status {result.returncode}")

    if workflows := by_tool.get("actionlint"):
        result = subprocess.run(
            ["actionlint", "-pyflakes=", "-format", "{{json .}}", "--", *workflows],
            cwd=root, capture_output=True, text=True, check=False,
        )
        if result.returncode not in {0, 1}:
            raise RuntimeError(f"actionlint failed: {result.stderr}")
        diagnostics = json.loads(result.stdout) if result.stdout.strip() else []
        if diagnostics is None and result.returncode == 0:
            diagnostics = []
        if not isinstance(diagnostics, list) or (result.returncode and not diagnostics):
            raise ValueError(f"actionlint did not produce valid diagnostics: {result.stderr}")
        rejected = []
        for diagnostic in diagnostics:
            if supported_github_field(diagnostic, root):
                print(f"Accepted supported GitHub field: {diagnostic['filepath']}:{diagnostic['line']}")
            else:
                rejected.append(diagnostic)
                print(
                    f"{diagnostic['filepath']}:{diagnostic['line']}: {diagnostic['message']}",
                    file=sys.stderr,
                )
        if rejected:
            failures.append("GitHub workflow validation failed")
    if scripts := by_tool.get("shellcheck"):
        for script in scripts:
            run(["bash", "-n", "--", script])
        run(["shellcheck", "--external-sources", "--source-path=SCRIPTDIR", "--", *scripts])
    if python_files := by_tool.get("ruff"):
        version = (root / ".python-version").read_text().strip().replace(".", "")
        run([
            "ruff", "check", "--isolated", "--no-cache", "--no-fix", "--select", "E4,E7,E9,F",
            "--target-version", f"py{version}", "--", *python_files,
        ])
    if azure := by_tool.get("yamllint"):
        run([
            "yamllint", "--strict", "--config-data",
            "{rules: {key-duplicates: enable}}", "--", *azure,
        ])
    if failures:
        raise ValueError("; ".join(failures))
    print(f"Linted {sum(map(len, by_tool.values()))} workflow and script files.")


def main():
    parser = argparse.ArgumentParser(description="Lint workflows, scripts, and the Azure release pipeline.")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--all", action="store_true")
    inputs.add_argument("--paths-json")
    parser.add_argument("--group-by-tool", action="store_true", help="Emit JSON paths for each applicable CI step.")
    args = parser.parse_args()
    try:
        if args.all:
            result = subprocess.run(
                ["git", "ls-files", "-z"], capture_output=True, check=True,
            )
            tracked = result.stdout.decode().split("\0")
            paths = [path for path in tracked if lint_tool(path)]
        else:
            paths = json.loads(args.paths_json)
        if args.group_by_tool:
            for tool, files in group_paths(Path.cwd(), paths).items():
                print(f"{tool}={json.dumps(files)}")
        else:
            lint(Path.cwd(), paths)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Workflow and script lint failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
