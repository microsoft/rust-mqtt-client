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
import tomllib
import unittest
from unittest.mock import patch

import rust_tests


class RustWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = self.workflow_text("rust-tests.yaml")
        self.next_job_id = 10
        environment = patch.dict(os.environ, {
            "GITHUB_EVENT_NAME": "schedule", "DRY_RUN": "false",
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def workflow_text(self, name):
        return (Path(__file__).parents[1] / "workflows" / name).read_text()

    def test_supported_and_prerelease_signals_share_one_read_only_workload(self):
        matrices = {}
        for prerelease in (False, True):
            axes = {}
            for axis in ("rust", "deps"):
                expression = re.search(
                    rf"(?m)^        {axis}: (.+)$", self.workflow,
                ).group(1)
                alternatives = re.fullmatch(
                    r"\$\{\{ fromJSON\(inputs.prerelease && '([^']+)' \|\| '([^']+)'\) \}\}",
                    expression,
                ).groups()
                axes[axis] = json.loads(alternatives[0 if prerelease else 1])
            matrices[prerelease] = {
                (rust["version"], deps) for rust in axes["rust"] for deps in axes["deps"]
            }
        manifest = tomllib.loads((Path(__file__).parents[2] / "Cargo.toml").read_text())
        self.assertEqual(matrices[False], {
            (rust, deps)
            for rust in (manifest["package"]["rust-version"], "stable")
            for deps in ("latest", "minimal")
        })
        self.assertEqual(matrices[True], {("beta", "latest"), ("nightly", "latest")})
        for name in ("source.yaml", "build.yaml", "canary.yaml"):
            caller = self.workflow_text(name).split("\n  test:\n", 1)[1].split("\n  notify:\n", 1)[0]
            with self.subTest(workflow=name):
                self.assertIn("uses: ./.github/workflows/rust-tests.yaml", caller)
                self.assertEqual("prerelease: true" in caller, name == "canary.yaml")
                if name == "source.yaml":
                    self.assertIn("dry_run: true", caller)
        self.assertNotIn("issues: write", self.workflow)
        self.assertNotIn("GH_TOKEN", self.workflow)

    def test_only_prerelease_tests_are_informational_and_only_during_validation(self):
        for event, dry_run in (
            ("schedule", "false"), ("workflow_dispatch", "false"),
            ("pull_request", "false"), ("workflow_dispatch", "true"),
        ):
            for channel in rust_tests.CHANNELS:
                with self.subTest(event=event, dry_run=dry_run, channel=channel), \
                     patch.dict(os.environ, {"GITHUB_EVENT_NAME": event, "DRY_RUN": dry_run}):
                    self.assertEqual(
                        rust_tests.informational(channel),
                        (event == "pull_request" or dry_run == "true") and channel in {"beta", "nightly"},
                    )

    def test_snapshot_retains_real_failure_compiler_and_exact_resolved_lock(self):
        with tempfile.TemporaryDirectory() as temporary, \
             patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}), \
             redirect_stdout(io.StringIO()) as output:
            root = Path(temporary)
            directory = root / "diagnostics"
            directory.mkdir()
            compiler = "rustc 1.99.0-beta.1 (example)\nhost: x86_64-unknown-linux-gnu\n"
            lock = b'version = 4\n[[package]]\nname = "example"\nversion = "1.2.3"\n'
            (directory / "rustc.txt").write_text(compiler)
            (directory / "test-output.txt").write_text("a real test failure\n")
            (root / "Cargo.lock").write_bytes(lock)
            snapshot = rust_tests.record_snapshot(root, directory, "beta", "beta", "latest", "failure", 1)
            self.assertEqual(snapshot["test"], {"outcome": "failure", "informational": True})
            self.assertEqual(snapshot["compiler"]["verbose"], compiler.strip())
            self.assertEqual(snapshot["dependencies"]["lock_sha256"], hashlib.sha256(lock).hexdigest())
            self.assertEqual(snapshot["dependencies"]["resolution"], "latest")
            self.assertEqual((directory / "Cargo.lock").read_bytes(), lock)
            self.assertEqual(json.loads((directory / "metadata.json").read_text()), snapshot)
            self.assertIn("::warning::", output.getvalue())

    def test_missing_setup_evidence_is_explicit_and_never_accepted_as_success(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            snapshot = rust_tests.record_snapshot(
                root, root / "diagnostics", "stable", "stable", "minimal", "skipped", 1,
            )
            self.assertEqual(snapshot["compiler"]["status"], "unavailable")
            self.assertEqual(snapshot["dependencies"]["status"], "unavailable")
            self.assertEqual(snapshot["test"]["outcome"], "skipped")
            with self.assertRaisesRegex(ValueError, "tests lack"):
                rust_tests.record_snapshot(
                    root, root / "diagnostics", "stable", "stable", "minimal", "success", 1,
                )

    def native_job(self, rust, steps, attempt=1, deps="latest"):
        self.next_job_id += 1
        suite = "canary" if rust in {"beta", "nightly"} else "build"
        name = re.search(
            r"(?m)^    name: (.+)$", self.workflow.split("\n  test:\n", 1)[1],
        ).group(1).replace("${{ matrix.rust.version }}", rust).replace("${{ matrix.deps }}", deps)
        return {
            "id": self.next_job_id, "name": f"{suite.title()} / Tests / {name}",
            "run_attempt": attempt, "status": "completed", "conclusion": "failure",
            "steps": [{"name": step, "conclusion": "failure"} for step in steps],
        }

    def run_report(self, job, *, missing=False, corrupt=False, additional=()):
        calls = []
        suite = job["name"].split(" / ", 1)[0].lower()

        def download(*arguments):
            calls.append(arguments)
            name = arguments[arguments.index("--name") + 1]
            if missing:
                raise RuntimeError(f"No artifact {name} in run 123")
            artifact_suite, channel, deps, attempt = name.split("-")
            self.assertEqual(artifact_suite, suite)
            corruption = corrupt.get(channel) if isinstance(corrupt, dict) else corrupt
            destination = Path(arguments[arguments.index("--dir") + 1])
            destination.mkdir(parents=True)
            (destination / "rustc.txt").write_text("rustc exact-version\n")
            (destination / "test-output.txt").write_text("captured test output\n")
            lock = b"version = 4\n"
            (destination / "Cargo.lock").write_bytes(lock)
            snapshot = {
                "channel": channel, "rust": "1.88" if channel == "msrv" else channel,
                "producer_attempt": int(attempt),
                "compiler": {"status": "recorded", "verbose": "rustc exact-version"},
                "dependencies": {
                    "status": "recorded", "resolution": deps,
                    "lock_sha256": hashlib.sha256(lock).hexdigest(),
                },
                "test": {
                    "outcome": "failure" if any(step["name"] == "Test" for step in job["steps"]) else "skipped",
                    "informational": False,
                },
            }
            if corruption == "attempt":
                snapshot["producer_attempt"] -= 1
            elif corruption == "shape":
                snapshot["compiler"] = {}
            elif corruption == "status_type":
                snapshot["compiler"]["status"] = []
            elif corruption == "outcome_type":
                snapshot["test"]["outcome"] = {}
            elif corruption == "outcome_value":
                snapshot["test"]["outcome"] = "success"
            elif corruption == "resolution":
                snapshot["dependencies"]["resolution"] = "minimal" if deps == "latest" else "latest"
            elif corruption == "missing_compiler":
                (destination / "rustc.txt").unlink()
            elif corruption == "missing_lock":
                (destination / "Cargo.lock").unlink()
            elif corruption == "missing_output":
                (destination / "test-output.txt").unlink()
            elif corruption == "wrong_compiler":
                (destination / "rustc.txt").write_text("a different compiler\n")
            elif corruption == "wrong_lock":
                (destination / "Cargo.lock").write_bytes(b"a different dependency lock\n")
            (destination / "metadata.json").write_text(json.dumps(snapshot))
            return ""

        wrapper = self.workflow_text(f"{suite}.yaml")
        reporting_name = re.search(
            r"(?m)^    name: (.+)$", wrapper.split("\n  notify:\n", 1)[1],
        ).group(1)
        reporting_argument = re.search(r'--reporter-job "([^"]+)"', wrapper).group(1)
        reporter = {
            "id": 2, "name": f"{suite.title()} / {reporting_name}",
            "status": "in_progress", "conclusion": None, "steps": [],
        }
        unrelated = {
            **job, "id": 3, "name": "Source / Test (rust stable)",
        }
        with tempfile.TemporaryDirectory() as temporary, \
             patch.object(rust_tests.workflow, "workflow_jobs", return_value=[job, *additional, reporter, unrelated]), \
             patch.object(rust_tests.workflow, "gh", side_effect=download), \
             patch.object(rust_tests.workflow, "publish") as publisher, \
             redirect_stderr(io.StringIO()):
            result = rust_tests.report_failures(
                "owner/repository", 123, Path(temporary), "1.88", reporting_argument, suite,
            )
        return result, publisher.call_args_list, calls

    def test_each_arm_has_its_own_bug_and_supported_or_prerelease_urgency(self):
        for rust, channel, priority in (
            ("1.88", "msrv", "high"), ("stable", "stable", "high"),
            ("beta", "beta", "medium"), ("nightly", "nightly", "low"),
        ):
            with self.subTest(channel=channel):
                result, reports, _ = self.run_report(self.native_job(rust, ["Test"]))
                self.assertEqual(result, 0)
                self.assertEqual(len(reports), 1)
                suite = "canary" if channel in {"beta", "nightly"} else "build"
                arm = channel if suite == "canary" else f"{channel}:latest"
                self.assertEqual(reports[0].args[1], f"workflow:{suite}:{arm}:checks")
                self.assertEqual(set(reports[0].args[3]), {
                    "ci-failure", f"workflow:{suite}", f"priority:{priority}",
                })
                self.assertEqual(reports[0].args[4], "Bug")
                self.assertNotIn("compiler", reports[0].args[5])
                self.assertEqual(
                    reports[0].kwargs["report"]["diagnostics"]["compiler"]["verbose"],
                    "rustc exact-version",
                )

    def test_build_dependency_endpoints_have_distinct_artifacts_and_issue_identities(self):
        identities = []
        for deps in ("latest", "minimal"):
            result, reports, downloads = self.run_report(self.native_job("stable", ["Test"], deps=deps))
            self.assertEqual(result, 0)
            self.assertIn(f"build-stable-{deps}-1", downloads[0])
            identities.append(reports[0].args[1])
            self.assertEqual(
                reports[0].kwargs["report"]["diagnostics"]["dependencies"]["resolution"], deps,
            )
        self.assertEqual(identities, [
            "workflow:build:stable:latest:checks", "workflow:build:stable:minimal:checks",
        ])

    def test_reporting_ignores_failures_from_the_other_workflow(self):
        for rust, unrelated_rust in (("stable", "beta"), ("nightly", "1.88")):
            with self.subTest(rust=rust):
                result, reports, downloads = self.run_report(
                    self.native_job(rust, ["Test"]),
                    additional=[self.native_job(unrelated_rust, ["Test"])],
                )
                self.assertEqual(result, 0)
                self.assertEqual(len(reports), 1)
                self.assertEqual(len(downloads), 1)

    def test_check_and_infrastructure_failures_do_not_share_an_issue_or_labels(self):
        result, reports, _ = self.run_report(
            self.native_job("stable", ["Test", "Preserve diagnostics"]),
        )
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

    def test_notification_retry_uses_the_native_producer_not_its_own_attempt(self):
        with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "3"}):
            result, reports, downloads = self.run_report(self.native_job("stable", ["Test"], attempt=1))
        self.assertEqual(result, 0)
        self.assertIn("build-stable-latest-1", downloads[0])
        self.assertEqual(reports[0].kwargs["report"]["diagnostics"]["producer_attempt"], 1)

    def test_new_producer_missing_or_mismatched_evidence_is_not_a_stale_success(self):
        cases = [{"missing": True}] + [
            {"corrupt": case} for case in (
                "attempt", "shape", "status_type", "outcome_type", "outcome_value", "resolution",
                "missing_compiler", "missing_lock", "missing_output", "wrong_compiler", "wrong_lock",
            )
        ]
        for options in cases:
            with self.subTest(options=options):
                result, reports, downloads = self.run_report(
                    self.native_job("stable", ["Test"], attempt=2), **options,
                )
                self.assertEqual(result, 1)
                self.assertIn("build-stable-latest-2", downloads[0])
                self.assertEqual(len(reports), 2)
                self.assertEqual(reports[1].args[5]["diagnostics"], "unavailable")
                self.assertIn("infrastructure", reports[1].args[3])

    def test_pr_and_dry_run_reporting_stop_before_any_github_call(self):
        for environment in ({"GITHUB_EVENT_NAME": "pull_request"}, {"DRY_RUN": "true"}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment), \
                 patch.object(rust_tests.workflow, "gh") as github:
                for suite in ("build", "canary"):
                    wrapper = self.workflow_text(f"{suite}.yaml")
                    condition = wrapper.split("\n  notify:\n", 1)[1].split("    if: ", 1)[1].splitlines()[0]
                    self.assertIn("github.event_name != 'pull_request'", condition)
                    self.assertIn("inputs.dry_run != true", condition)
                    with self.assertRaisesRegex(ValueError, "cannot publish"):
                        rust_tests.report_failures(
                            "owner/repository", 123, Path("unused"), "1.88",
                            f"Report {suite.title()} failures", suite,
                        )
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
        self.assertIn("canary-nightly-latest-1", downloads[1])

    def test_workflow_tolerates_only_the_test_step_using_the_selected_policy(self):
        text = self.workflow
        self.assertNotRegex(text, r"(?m)^    continue-on-error:")
        test = text.split("    - name: Test\n", 1)[1].split("\n    - name:", 1)[0]
        self.assertIn("continue-on-error: ${{ steps.policy.outputs.informational == 'true' }}", test)
        self.assertIn("make -j test 2>&1 | tee", test)
        self.assertIn("shell: bash", test)
        self.assertIn("steps.test.outcome", text)
