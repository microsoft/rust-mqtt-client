# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from pr_checks import select_checks, verify_checks


SCRIPT = Path(__file__).with_name("pr_checks.py").resolve()


class PRSelectionTests(unittest.TestCase):
    def test_source_changes_select_all_brokers(self):
        for path in ("src/client.rs", "tests/simple.rs", "Makefile"):
            with self.subTest(path=path):
                self.assertEqual(select_checks([path]), (True, True))

    def test_interop_inputs_select_all_brokers(self):
        for path, source in (
            ("tests/interop/common/mod.rs", True),
            ("tests/interop/fixtures/brokers/emqx/compose.yaml", False),
            (".github/workflows/interop.yaml", False),
            (".python-version", True),
            ("Cargo.toml", True),
            (".cargo/config.toml", True),
            ("rust-toolchain.toml", True),
            (".github/workflows/pr.yaml", True),
            (".github/scripts/pr_checks.py", True),
        ):
            with self.subTest(path=path):
                self.assertEqual(select_checks([path]), (source, True))

    def test_static_and_fuzz_inputs_do_not_start_brokers(self):
        for path in (
            ".github/workflows/source.yaml", "clippy.toml", "deny.toml",
            "examples/scenario_1_simple.rs", "fuzz/fuzz_targets/packet_decode.rs",
            "fuzz/Cargo.toml",
        ):
            with self.subTest(path=path):
                self.assertEqual(select_checks([path]), (True, False))

    def test_unrelated_changes_select_neither_domain(self):
        self.assertEqual(select_checks([
            "README.md", "doc/dependency-policy.md",
            ".github/scripts/test_pr_checks.py", ".github/workflows/links.yaml",
        ]), (False, False))

    def test_interop_selection_does_not_depend_on_path_order(self):
        for paths in (
            ["src/client.rs", "tests/interop/fixtures/proxy.py"],
            ["tests/interop/fixtures/proxy.py", "src/client.rs"],
        ):
            with self.subTest(paths=paths):
                self.assertEqual(select_checks(paths), (True, True))


class PRResultTests(unittest.TestCase):
    def test_accepts_successful_selected_and_intentionally_skipped_workflows(self):
        for source, source_result in (("true", "success"), ("false", "skipped")):
            for interop, interop_result in (("true", "success"), ("false", "skipped")):
                with self.subTest(source=source, interop=interop):
                    verify_checks("success", source, interop, source_result, interop_result)

    def test_rejects_failed_selection_and_missing_outputs(self):
        for result in ("failure", "cancelled", "skipped", ""):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "Input selection"):
                verify_checks(result, "false", "false", "skipped", "skipped")
        for source, interop in (
            ("", "false"), ("false", ""), ("true", "invalid"), ("true", "mosquitto"),
            ("true", "all"), ("false", "none"),
        ):
            with self.subTest(source=source, interop=interop), self.assertRaises(ValueError):
                verify_checks("success", source, interop, "success", "success")

    def test_rejects_failed_cancelled_or_unexpectedly_skipped_workflows(self):
        for result in ("failure", "cancelled", "skipped", ""):
            with self.subTest(source=result), self.assertRaisesRegex(ValueError, "Source validation"):
                verify_checks("success", "true", "true", result, "success")
            with self.subTest(interop=result), self.assertRaisesRegex(ValueError, "Interop"):
                verify_checks("success", "true", "true", "success", result)
        with self.assertRaisesRegex(ValueError, "Source validation"):
            verify_checks("success", "false", "false", "success", "skipped")
        with self.assertRaisesRegex(ValueError, "Interop"):
            verify_checks("success", "false", "false", "skipped", "success")


class PRRevisionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.repository = self.directory / "repository"
        self.repository.mkdir()
        self.output = self.directory / "outputs"
        self.environment = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Infrastructure test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Infrastructure test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        self.git("-c", "init.defaultBranch=main", "init", "--quiet")
        self.initial = self.commit("README.md", "Initial documentation.\n")

    def git(self, *arguments):
        return subprocess.check_output(
            ["git", *arguments], cwd=self.repository, env=self.environment,
            text=True, stderr=subprocess.PIPE,
        ).strip()

    def commit(self, path, text):
        target = self.repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "Test fixture")
        return self.git("rev-parse", "HEAD")

    def select(self, event, base, head):
        self.output.unlink(missing_ok=True)
        result = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT), "select",
                "--event", event, "--base", base, "--head", head,
                "--output", str(self.output),
            ],
            cwd=self.repository, env=self.environment,
            capture_output=True, text=True, check=False,
        )
        return result

    def test_pr_diff_excludes_changes_made_only_on_the_base_branch(self):
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit("src/client.rs", "Library change.\n")
        self.git("checkout", "--quiet", "main")
        base = self.commit("Cargo.toml", "Dependency change on main.\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "source=true\ninterop=true\n")
        result = self.select("push", self.initial, base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "source=true\ninterop=true\n")

    def test_docs_only_pr_needs_no_source_or_interop_execution(self):
        head = self.commit("README.md", "Updated documentation.\n")
        result = self.select("pull_request", self.initial, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "source=false\ninterop=false\n")
        selected = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        result = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT), "verify",
                "--selection-result", "success", "--source", selected["source"],
                "--interop", selected["interop"],
                "--source-result", "skipped", "--interop-result", "skipped",
            ],
            cwd=self.repository, env=self.environment,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no build or broker was required", result.stdout)

    def test_renaming_an_interop_test_still_selects_its_old_inputs(self):
        base = self.commit("tests/interop/suite.rs", "Interop test.\n")
        target = self.repository / "doc/archived.txt"
        target.parent.mkdir()
        (self.repository / "tests/interop/suite.rs").rename(target)
        head = self.commit("README.md", "Archive an old test.\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "source=true\ninterop=true\n")

    def test_initial_push_checks_everything_and_invalid_revisions_fail(self):
        result = self.select("push", "0" * 40, self.initial)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "source=true\ninterop=true\n")
        for event, base, head in (
            ("pull_request", "0" * 40, self.initial),
            ("pull_request", "invalid", self.initial),
            ("pull_request", "f" * 40, self.initial),
            ("push", self.initial, "0" * 40),
        ):
            with self.subTest(event=event, base=base, head=head):
                result = self.select(event, base, head)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("PR checks failed:", result.stderr)
                self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
