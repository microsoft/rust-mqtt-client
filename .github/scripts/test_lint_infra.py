# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import lint_infra


class InfrastructureLintTests(unittest.TestCase):
    def test_only_selected_scripts_are_checked_and_each_gets_a_syntax_check(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(lint_infra.subprocess, "run") as process, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            for name in ("first.sh", "second.sh", "unselected.sh"):
                (root / name).write_text("#!/bin/bash\ntrue\n")
            lint_infra.lint(root, ["first.sh", "second.sh"])
            self.assertEqual([call.args[0] for call in process.call_args_list], [
                ["bash", "-n", "--", "first.sh"],
                ["bash", "-n", "--", "second.sh"],
                ["shellcheck", "--external-sources", "--source-path=SCRIPTDIR", "--", "first.sh", "second.sh"],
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
