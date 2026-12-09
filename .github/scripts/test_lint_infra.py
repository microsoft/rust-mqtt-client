# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import lint_infra


class InfrastructureLintTests(unittest.TestCase):
    def test_make_entry_point_forwards_scope_and_preserves_check_failures(self):
        makefile = Path(__file__).parents[2] / "Makefile"
        routed = json.dumps(["scripts/name with spaces$(REFERENCE).sh"])
        for paths, exit_code, expected in (
            (None, 0, ["--all"]),
            (routed, 0, ["--paths-json", routed]),
            ("[]", 7, ["--paths-json", "[]"]),
        ):
            with self.subTest(paths=paths, exit_code=exit_code), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                executable = root / "python3"
                executable.write_text(
                    f"#!{sys.executable}\n"
                    "import json,os,sys\n"
                    "from pathlib import Path\n"
                    "Path(os.environ['CHECK_ARGS']).write_text(json.dumps(sys.argv[1:]))\n"
                    "sys.exit(int(os.environ['CHECK_EXIT']))\n"
                )
                executable.chmod(0o755)
                arguments = root / "arguments.json"
                environment = {
                    **os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                    "CHECK_ARGS": str(arguments), "CHECK_EXIT": str(exit_code),
                }
                environment.pop("LINT_PATHS", None)
                if paths is not None:
                    environment["LINT_PATHS"] = paths
                result = subprocess.run(
                    ["make", "--no-print-directory", "-f", str(makefile), "check-infra"],
                    cwd=root, env=environment, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode == 0, exit_code == 0, result.stderr)
                self.assertEqual(
                    json.loads(arguments.read_text()),
                    ["-B", ".github/scripts/lint_infra.py", *expected],
                )

    def test_only_selected_scripts_are_checked_and_each_gets_a_syntax_check(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(lint_infra.subprocess, "run") as process, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            helper = ".github/workflows/helper.sh"
            for name in ("first.sh", "second.sh", "unselected.sh", helper):
                script = root / name
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text("#!/bin/bash\ntrue\n")
            lint_infra.lint(root, ["first.sh", "second.sh", helper])
            self.assertEqual([call.args[0] for call in process.call_args_list], [
                ["bash", "-n", "--", helper],
                ["bash", "-n", "--", "first.sh"],
                ["bash", "-n", "--", "second.sh"],
                ["shellcheck", "--external-sources", "--source-path=SCRIPTDIR", "--", helper, "first.sh", "second.sh"],
            ])

    def test_schema_exceptions_require_the_exact_supported_feature_and_value(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            file = root / "workflow.yaml"
            for source, kind, message, accepted in (
                ("queue: max", "syntax-check", 'unexpected key "queue" for "concurrency" section.', True),
                ("queue: invalid", "syntax-check", 'unexpected key "queue" for "concurrency" section.', False),
                ("copilot-requests: write", "permissions", 'unknown permission scope "copilot-requests".', True),
                ("copilot-requests: invalid", "permissions", 'unknown permission scope "copilot-requests".', False),
                ("cache-mode: none", "syntax-check", 'unexpected key "cache-mode" for "job" section.', True),
                ("cache-mode: write", "syntax-check", 'unexpected key "cache-mode" for "job" section.', False),
                ("cache-mode: invalid", "syntax-check", 'unexpected key "cache-mode" for "job" section.', False),
                ("cache-mode: none", "syntax-check", 'unexpected key "cache-mode" for "workflow" section.', False),
            ):
                with self.subTest(source=source):
                    file.write_text(source)
                    self.assertEqual(lint_infra.supported_github_field({
                        "filepath": "workflow.yaml", "line": 1, "kind": kind, "message": message,
                    }, root), accepted)

    def test_other_lint_errors_are_not_hidden_by_a_supported_schema_field(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(lint_infra.subprocess, "run") as process, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(temporary)
            file = root / ".github/workflows/test.yaml"
            file.parent.mkdir(parents=True)
            file.write_text("queue: max\n")
            known = {"filepath": ".github/workflows/test.yaml", "line": 1,
                     "kind": "syntax-check", "message": 'unexpected key "queue" for "concurrency" section.'}
            process.return_value = subprocess.CompletedProcess([], 1, json.dumps([
                known, {**known, "kind": "expression", "message": "Bad expression"},
            ]), "")
            with self.assertRaisesRegex(ValueError, "workflow validation failed"):
                lint_infra.lint(root, [".github/workflows/test.yaml"])

    def test_missing_diagnostics_and_unsafe_paths_never_pass(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(lint_infra.subprocess, "run") as process:
            root = Path(temporary)
            for paths in (["../outside.sh"], ["/outside.sh"], ["missing.sh"], "not-an-array"):
                with self.subTest(paths=paths), self.assertRaises(ValueError):
                    lint_infra.lint(root, paths)
            process.assert_not_called()
            file = root / ".github/workflows/test.yaml"
            file.parent.mkdir(parents=True)
            file.write_text("name: test\n")
            process.return_value = subprocess.CompletedProcess([], 1, "[]", "tool failed")
            with self.assertRaisesRegex(ValueError, "valid diagnostics"):
                lint_infra.lint(root, [".github/workflows/test.yaml"])
