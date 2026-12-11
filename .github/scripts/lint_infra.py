#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
from pathlib import Path
import subprocess
import sys

from pr_checks import lintable_path


def run(arguments, root):
    print("+ " + " ".join(arguments), flush=True)
    subprocess.run(arguments, cwd=root, check=True)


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


def lint(root, paths):
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("Validation paths must be a JSON array of strings")
    paths = sorted(set(paths))
    for path in paths:
        candidate = root / path
        if (
            Path(path).is_absolute() or ".." in Path(path).parts
            or not candidate.resolve().is_relative_to(root.resolve())
            or not candidate.is_file() or not lintable_path(path)
        ):
            raise ValueError(f"Unsupported validation path: {path}")
    workflows = [
        path for path in paths
        if Path(path).parent == Path(".github/workflows") and Path(path).suffix in {".yaml", ".yml"}
    ]
    if workflows:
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
            raise ValueError("GitHub workflow validation failed")
    scripts = [path for path in paths if path.endswith(".sh")]
    for script in scripts:
        run(["bash", "-n", "--", script], root)
    if scripts:
        run(["shellcheck", "--external-sources", "--source-path=SCRIPTDIR", "--", *scripts], root)
    azure = [path for path in paths if path == ".azure_pipelines/release.yml"]
    if azure:
        run([
            "yamllint", "--strict", "--config-data",
            "{rules: {key-duplicates: enable}}", "--", *azure,
        ], root)
    print(f"Validated {len(paths)} automation files.")


def main():
    parser = argparse.ArgumentParser(description="Validate routed workflow, pipeline, and Bash files.")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--all", action="store_true")
    inputs.add_argument("--paths-json")
    args = parser.parse_args()
    try:
        if args.all:
            result = subprocess.run(
                ["git", "ls-files", "-z"], capture_output=True, check=True,
            )
            paths = [path.decode() for path in result.stdout.split(b"\0") if path and lintable_path(path.decode())]
        else:
            paths = json.loads(args.paths_json)
        lint(Path.cwd(), paths)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Automation validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
