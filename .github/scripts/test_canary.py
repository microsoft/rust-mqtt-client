# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import canary


class CanaryTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (Path(__file__).parents[1] / "workflows/canary-build-test.yaml").read_text()
        self.next_job_id = 10
        environment = patch.dict(os.environ, {
            "GITHUB_EVENT_NAME": "schedule", "DRY_RUN": "false",
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_snapshot_retains_real_failure_compiler_and_exact_resolved_lock(self):
        for outcome, package_outcome, informational in (
            ("failure", "skipped", False), ("failure", "skipped", True),
            ("success", "failure", False), ("success", "failure", True),
        ):
            with self.subTest(outcome=outcome, package=package_outcome, informational=informational), \
                 tempfile.TemporaryDirectory() as temporary, \
                 redirect_stdout(io.StringIO()) as output:
                root = Path(temporary)
                directory = root / "diagnostics"
                directory.mkdir()
                compiler = "rustc exact-version\nhost: x86_64-unknown-linux-gnu\n"
                lock = b'version = 4\n[[package]]\nname = "example"\nversion = "1.2.3"\n'
                (directory / "rustc.txt").write_text(compiler)
                (directory / "test-output.txt").write_text("a real test failure\n")
                (directory / "package-output.txt").write_text("a real package failure\n")
                (root / "Cargo.lock").write_bytes(lock)
                snapshot = canary.record_snapshot(
                    root, directory, "beta", outcome, package_outcome, 1, informational,
                )
                self.assertEqual(snapshot["test"], {"outcome": outcome, "informational": informational})
                self.assertEqual(snapshot["package"], {"outcome": package_outcome, "informational": informational})
                self.assertEqual(snapshot["compiler"]["verbose"], compiler.strip())
                self.assertEqual(snapshot["dependencies"]["lock_sha256"], hashlib.sha256(lock).hexdigest())
                self.assertEqual((directory / "Cargo.lock").read_bytes(), lock)
                self.assertEqual(json.loads((directory / "metadata.json").read_text()), snapshot)
                self.assertEqual("::warning::" in output.getvalue(), informational)
                self.assertIn(f"Package verification: **{package_outcome}**", output.getvalue())

    def test_missing_setup_evidence_is_explicit_and_never_accepted_as_success(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            snapshot = canary.record_snapshot(root, root / "diagnostics", "beta", "skipped", "skipped", 1, False)
            self.assertEqual(snapshot["compiler"]["status"], "unavailable")
            self.assertEqual(snapshot["dependencies"]["status"], "unavailable")
            self.assertEqual(snapshot["test"]["outcome"], "skipped")
            with self.assertRaisesRegex(ValueError, "test checks lack"):
                canary.record_snapshot(root, root / "diagnostics", "beta", "success", "skipped", 1, False)

    def native_job(self, channel, steps, attempt=1):
        self.next_job_id += 1
        name = re.search(
            r"(?m)^    name: (.+)$", self.workflow.split("\n  test:\n", 1)[1],
        ).group(1).replace("${{ matrix.rust }}", channel)
        return {
            "id": self.next_job_id, "name": f"Canary Build / {name}",
            "run_attempt": attempt, "status": "completed", "conclusion": "failure",
            "steps": [{"name": step, "conclusion": "failure"} for step in steps],
        }

    def run_report(self, job, *, missing=False, corrupt=False, additional=()):
        calls = []

        def download(*arguments):
            calls.append(arguments)
            name = arguments[arguments.index("--name") + 1]
            if missing:
                raise RuntimeError(f"No artifact {name} in run 123")
            channel, attempt = name.removeprefix("canary-").rsplit("-", 1)
            corruption = corrupt.get(channel) if isinstance(corrupt, dict) else corrupt
            destination = Path(arguments[arguments.index("--dir") + 1])
            destination.mkdir(parents=True)
            (destination / "rustc.txt").write_text("rustc exact-version\n")
            (destination / "test-output.txt").write_text("captured test output\n")
            (destination / "package-output.txt").write_text("captured package output\n")
            lock = b"version = 4\n"
            (destination / "Cargo.lock").write_bytes(lock)
            snapshot = {
                "channel": channel, "producer_attempt": int(attempt),
                "compiler": {"status": "recorded", "verbose": "rustc exact-version"},
                "dependencies": {"status": "recorded", "lock_sha256": hashlib.sha256(lock).hexdigest()},
                "test": {
                    "outcome": next(
                        (step["conclusion"] for step in job["steps"] if step["name"] == "Test"), "skipped",
                    ),
                    "informational": False,
                },
                "package": {
                    "outcome": next(
                        (step["conclusion"] for step in job["steps"] if step["name"] == "Verify crate packages"),
                        "skipped",
                    ),
                    "informational": False,
                },
            }
            if corruption == "attempt":
                snapshot["producer_attempt"] -= 1
            elif corruption == "channel":
                snapshot["channel"] = "another-channel"
            elif corruption == "shape":
                snapshot["compiler"] = {}
            elif corruption == "status_type":
                snapshot["compiler"]["status"] = []
            elif corruption == "outcome_type":
                snapshot["test"]["outcome"] = {}
            elif corruption == "outcome_value":
                snapshot["test"]["outcome"] = "success"
            elif corruption == "package_shape":
                snapshot["package"] = {}
            elif corruption == "package_outcome_type":
                snapshot["package"]["outcome"] = []
            elif corruption == "package_outcome_value":
                snapshot["package"]["outcome"] = "success"
            elif corruption == "missing_compiler":
                (destination / "rustc.txt").unlink()
            elif corruption == "missing_lock":
                (destination / "Cargo.lock").unlink()
            elif corruption == "missing_output":
                (destination / "test-output.txt").unlink()
            elif corruption == "missing_package_output":
                (destination / "package-output.txt").unlink()
            elif corruption == "wrong_compiler":
                (destination / "rustc.txt").write_text("a different compiler\n")
            elif corruption == "wrong_lock":
                (destination / "Cargo.lock").write_bytes(b"a different dependency lock\n")
            (destination / "metadata.json").write_text(json.dumps(snapshot))
            return ""

        reporting_name = re.search(
            r"(?m)^    name: (.+)$", self.workflow.split("\n  notify:\n", 1)[1],
        ).group(1)
        reporting_argument = re.search(r'--reporter-job "([^"]+)"', self.workflow).group(1)
        reporter = {
            "id": 2, "name": f"Canary Build / {reporting_name}",
            "status": "in_progress", "conclusion": None, "steps": [],
        }
        unrelated = {**job, "id": 3, "name": "Static Checks / Check (pinned toolchain)"}
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(canary.workflow, "workflow_jobs", return_value=[job, *additional, reporter, unrelated]), \
             patch.object(canary.workflow, "gh", side_effect=download), \
             patch.object(canary.workflow, "publish") as publisher, \
             redirect_stderr(io.StringIO()):
            result = canary.report_failures("owner/repository", 123, Path(temporary), reporting_argument)
        return result, publisher.call_args_list, calls

    def test_each_prerelease_arm_has_its_own_bug_and_urgency(self):
        for channel, priority in (("beta", "medium"), ("nightly", "low")):
            with self.subTest(channel=channel):
                result, reports, _ = self.run_report(self.native_job(channel, ["Test"]))
                self.assertEqual(result, 0)
                self.assertEqual(len(reports), 1)
                self.assertEqual(reports[0].args[1], f"workflow:canary:{channel}:checks")
                self.assertEqual(reports[0].args[2], f"Canary Build: {channel} checks failed")
                self.assertEqual(set(reports[0].args[3]), {
                    "ci-failure", "workflow:canary", f"priority:{priority}",
                })
                self.assertEqual(reports[0].args[4], "Bug")
                self.assertNotIn("compiler", reports[0].args[5])
                self.assertEqual(
                    reports[0].kwargs["report"]["diagnostics"]["compiler"]["verbose"],
                    "rustc exact-version",
                )

    def test_check_and_infrastructure_failures_do_not_share_an_issue_or_labels(self):
        result, reports, _ = self.run_report(self.native_job("beta", ["Test", "Preserve diagnostics"]))
        self.assertEqual(result, 0)
        self.assertEqual(len(reports), 2)
        check, infrastructure = reports
        self.assertNotEqual(check.args[1], infrastructure.args[1])
        self.assertNotIn("infrastructure", check.args[3])
        self.assertIn("infrastructure", infrastructure.args[3])
        self.assertEqual(
            [step["name"] for step in infrastructure.args[5]["failed_checks"][0]["steps"]],
            ["Preserve diagnostics"],
        )
        result, reports, _ = self.run_report(self.native_job("beta", ["Install Rust beta"]))
        self.assertEqual(result, 0)
        self.assertEqual(len(reports), 1)
        self.assertIn("infrastructure", reports[0].args[3])

    def test_package_failure_is_a_check_with_its_real_outcome_not_an_infrastructure_failure(self):
        job = self.native_job("beta", ["Verify crate packages"])
        job["steps"].insert(0, {"name": "Test", "conclusion": "success"})
        result, reports, _ = self.run_report(job)
        self.assertEqual(result, 0)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].args[1], "workflow:canary:beta:checks")
        self.assertNotIn("infrastructure", reports[0].args[3])
        diagnostics = reports[0].kwargs["report"]["diagnostics"]
        self.assertEqual(diagnostics["test"]["outcome"], "success")
        self.assertEqual(diagnostics["package"]["outcome"], "failure")
        self.assertEqual(
            reports[0].args[5]["failed_checks"][0]["steps"],
            [{"name": "Verify crate packages", "conclusion": "failure"}],
        )

    def test_package_evidence_is_required_and_bound_to_the_native_package_step(self):
        for corruption in ("package_shape", "package_outcome_type", "package_outcome_value", "missing_package_output"):
            with self.subTest(corruption=corruption):
                result, reports, _ = self.run_report(
                    self.native_job("nightly", ["Verify crate packages"]), corrupt=corruption,
                )
                self.assertEqual(result, 1)
                self.assertEqual(len(reports), 2)
                self.assertEqual(reports[1].args[5]["diagnostics"], "unavailable")
                self.assertIn("infrastructure", reports[1].args[3])

    def test_notification_retry_uses_the_native_producer_not_its_own_attempt(self):
        with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "3"}):
            result, reports, downloads = self.run_report(self.native_job("beta", ["Test"], attempt=1))
        self.assertEqual(result, 0)
        self.assertIn("canary-beta-1", downloads[0])
        self.assertEqual(reports[0].kwargs["report"]["diagnostics"]["producer_attempt"], 1)

    def test_new_producer_missing_or_mismatched_evidence_is_not_a_stale_success(self):
        cases = [{"missing": True}] + [
            {"corrupt": case} for case in (
                "attempt", "channel", "shape", "status_type", "outcome_type", "outcome_value",
                "missing_compiler", "missing_lock", "missing_output", "wrong_compiler", "wrong_lock",
            )
        ]
        for options in cases:
            with self.subTest(options=options):
                result, reports, downloads = self.run_report(self.native_job("beta", ["Test"], attempt=2), **options)
                self.assertEqual(result, 1)
                self.assertIn("canary-beta-2", downloads[0])
                self.assertEqual(len(reports), 2)
                self.assertEqual(reports[1].args[5]["diagnostics"], "unavailable")
                self.assertIn("infrastructure", reports[1].args[3])

    def test_pr_and_dry_run_reporting_stop_before_any_github_call(self):
        for environment in ({"GITHUB_EVENT_NAME": "pull_request"}, {"DRY_RUN": "true"}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment), \
                 patch.object(canary.workflow, "gh") as github:
                with self.assertRaisesRegex(ValueError, "cannot publish"):
                    canary.report_failures("owner/repository", 123, Path("unused"), "Report Canary Build failures")
                github.assert_not_called()

    def test_malformed_evidence_does_not_skip_other_failed_arms(self):
        result, reports, downloads = self.run_report(
            self.native_job("beta", ["Test"]), corrupt={"beta": "status_type"},
            additional=[self.native_job("nightly", ["Test"])],
        )
        self.assertEqual(result, 1)
        self.assertEqual([report.args[1] for report in reports], [
            "workflow:canary:beta:checks",
            "workflow:canary:beta:infrastructure",
            "workflow:canary:nightly:checks",
        ])
        self.assertIn("canary-nightly-1", downloads[1])

    def test_workflow_tolerates_only_test_and_package_checks_during_validation(self):
        self.assertNotRegex(self.workflow, r"(?m)^    continue-on-error:")
        for name in ("Test", "Verify crate packages"):
            step = self.workflow.split(f"    - name: {name}\n", 1)[1].split("\n    - name:", 1)[0]
            self.assertIn(
                "continue-on-error: ${{ github.event_name == 'pull_request' || inputs.dry_run == true }}", step,
            )
            self.assertIn("shell: bash", step)
        self.assertEqual(self.workflow.count("continue-on-error:"), 2)
        test = self.workflow.split("    - name: Test\n", 1)[1].split("\n    - name:", 1)[0]
        self.assertIn("make -j test 2>&1 | tee", test)
        self.assertIn("steps.test.outcome", self.workflow)
        self.assertIn("steps.package.outcome", self.workflow)
        self.assertIn('--directory "$RUNNER_TEMP/canary-diagnostics"', self.workflow)
        self.assertIn("path: ${{ runner.temp }}/canary-diagnostics/", self.workflow)
