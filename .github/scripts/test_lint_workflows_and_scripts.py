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

import lint_workflows_and_scripts as linter


class WorkflowAndScriptLintTests(unittest.TestCase):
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
                    ["make", "--no-print-directory", "-f", str(makefile), "lint-workflows-and-scripts"],
                    cwd=root, env=environment, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode == 0, exit_code == 0, result.stderr)
                self.assertEqual(
                    json.loads(arguments.read_text()),
                    ["-B", ".github/scripts/lint_workflows_and_scripts.py", *expected],
                )

    def test_generated_entry_point_requires_committed_artifacts_and_preserves_failures(self):
        makefile = Path(__file__).parents[2] / "Makefile"
        artifacts = (
            ".github/workflows/advisory-risk-review.lock.yml",
            ".github/workflows/release-preparation.lock.yml",
            ".github/aw/actions-lock.json",
        )
        for mode in ("success", "missing", "uncommitted", "compiler-failure", "stale", "deleted-lock"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {
                    **os.environ,
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_AUTHOR_NAME": "Automation test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                    "GIT_COMMITTER_NAME": "Automation test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
                    "CHECK_MODE": mode,
                }
                subprocess.run(
                    ["git", "init", "--quiet"], cwd=root, env=environment,
                    check=True, capture_output=True,
                )
                for artifact in artifacts[:-1] if mode in {"missing", "uncommitted"} else artifacts:
                    target = root / artifact
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("Committed artifact.\n")
                for command in (["git", "add", "."], ["git", "commit", "--quiet", "-m", "Artifacts"]):
                    subprocess.run(command, cwd=root, env=environment, check=True, capture_output=True)
                if mode == "uncommitted":
                    target = root / artifacts[-1]
                    target.parent.mkdir(parents=True)
                    target.write_text("Staged but not committed.\n")
                    subprocess.run(
                        ["git", "add", artifacts[-1]], cwd=root, env=environment,
                        check=True, capture_output=True,
                    )
                compiler = root / "compiler.py"
                compiler.write_text(
                    "import os,sys\n"
                    "from pathlib import Path\n"
                    "Path('compiled').touch()\n"
                    "mode = os.environ['CHECK_MODE']\n"
                    "if mode == 'stale':\n"
                    f"    Path({artifacts[-1]!r}).write_text('Regenerated artifact.\\n')\n"
                    "if mode == 'deleted-lock':\n"
                    f"    Path({artifacts[0]!r}).unlink()\n"
                    "sys.exit(7 if mode == 'compiler-failure' else 0)\n"
                )
                result = subprocess.run(
                    ["make", "--no-print-directory", "-f", str(makefile), "check-generated-workflow-drift",
                     f"GH_AW={sys.executable} {compiler}"],
                    cwd=root, env=environment, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode == 0, mode == "success", result.stdout + result.stderr)
                self.assertEqual((root / "compiled").exists(), mode not in {"missing", "uncommitted"})

    def test_python_only_lint_needs_no_shell_or_yaml_tools(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(linter.subprocess, "run") as process, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            (root / ".python-version").write_text("3.12\n")
            selected = "-test with spaces.py"
            (root / selected).write_text("print(missing_name)\n")
            (root / "unselected.py").touch()
            process.return_value = subprocess.CompletedProcess([], 1)
            with self.assertRaisesRegex(ValueError, "ruff"):
                linter.lint(root, [selected])
            process.assert_called_once()
            command = process.call_args.args[0]
            self.assertEqual(command[:2], ["ruff", "check"])
            self.assertEqual(command[command.index("--") + 1:], [selected])

    def test_step_scopes_preserve_literal_paths_and_omit_unselected_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workflow = ".github/workflows/test.yaml"
            helper = 'a file\nwith="quotes".py'
            (root / workflow).parent.mkdir(parents=True)
            (root / workflow).touch()
            (root / helper).touch()
            (root / "unselected.sh").touch()
            result = subprocess.run(
                [sys.executable, "-B", str(Path(linter.__file__).resolve()), "--group-by-tool",
                 "--paths-json", json.dumps([workflow, helper, helper])],
                cwd=root, capture_output=True, text=True, check=True,
            )
            outputs = dict(line.split("=", 1) for line in result.stdout.splitlines())
            self.assertEqual(
                {tool: json.loads(scope) for tool, scope in outputs.items()},
                {"actionlint": [workflow], "ruff": [helper]},
            )

    def test_mixed_lint_checks_only_selected_scripts_with_their_own_tools(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(linter.subprocess, "run") as process, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            (root / ".python-version").write_text("3.12\n")
            (root / "helper.py").touch()
            helper = ".github/workflows/helper.sh"
            selected = {"first.sh", "second.sh", helper}
            for name in ("first.sh", "second.sh", "unselected.sh", helper):
                script = root / name
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text("#!/bin/bash\ntrue\n")
            process.return_value = subprocess.CompletedProcess([], 0)
            linter.lint(root, [*selected, "helper.py"])
            for tool in ("bash", "shellcheck", "ruff"):
                commands = [call.args[0] for call in process.call_args_list if call.args[0][0] == tool]
                self.assertEqual(
                    {path for command in commands for path in command[command.index("--") + 1:]},
                    {"helper.py"} if tool == "ruff" else selected,
                )
                if tool == "bash":
                    self.assertTrue(all("-n" in command for command in commands))

    def test_lint_reports_independent_findings_and_does_not_lose_an_earlier_failure(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(linter.subprocess, "run") as process, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(temporary)
            (root / ".python-version").write_text("3.12\n")
            workflow = ".github/workflows/test.yaml"
            paths = [workflow, "script.sh", "helper.py", ".azure_pipelines/release.yml"]
            for path in paths:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).touch()
            diagnostic = {"filepath": workflow, "line": 1, "kind": "expression", "message": "Bad expression"}
            (root / workflow).write_text("name: test\n")

            def check(arguments, **kwargs):
                if arguments[0] == "actionlint":
                    return subprocess.CompletedProcess(arguments, 1, json.dumps([diagnostic]), "")
                return subprocess.CompletedProcess(arguments, int(arguments[0] == "ruff"))

            process.side_effect = check
            with self.assertRaises(ValueError) as failed:
                linter.lint(root, paths)
            self.assertIn("GitHub workflow validation failed", str(failed.exception))
            self.assertIn("ruff", str(failed.exception))
            self.assertEqual(
                {call.args[0][0] for call in process.call_args_list},
                {"actionlint", "bash", "shellcheck", "ruff", "yamllint"},
            )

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
                    self.assertEqual(linter.supported_github_field({
                        "filepath": "workflow.yaml", "line": 1, "kind": kind, "message": message,
                    }, root), accepted)

    def test_other_lint_errors_are_not_hidden_by_a_supported_schema_field(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(linter.subprocess, "run") as process, \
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
                linter.lint(root, [".github/workflows/test.yaml"])

    def test_missing_diagnostics_and_unsafe_paths_never_pass(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(linter.subprocess, "run") as process:
            root = Path(temporary)
            for paths in (["../outside.sh"], ["/outside.sh"], ["missing.sh"], "not-an-array"):
                with self.subTest(paths=paths), self.assertRaises(ValueError):
                    linter.lint(root, paths)
            process.assert_not_called()
            file = root / ".github/workflows/test.yaml"
            file.parent.mkdir(parents=True)
            file.write_text("name: test\n")
            process.return_value = subprocess.CompletedProcess([], 1, "[]", "tool failed")
            with self.assertRaisesRegex(ValueError, "valid diagnostics"):
                linter.lint(root, [".github/workflows/test.yaml"])
