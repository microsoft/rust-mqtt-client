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

    def test_owners_define_coverage_and_policy_while_sharing_one_read_only_job(self):
        matrices = {}
        manifest = tomllib.loads((Path(__file__).parents[2] / "Cargo.toml").read_text())
        supported = {
            (rust, deps)
            for rust in (manifest["package"]["rust-version"], "stable")
            for deps in ("latest", "minimal")
        }
        for name in ("source", "build", "canary"):
            caller = self.workflow_text(f"{name}.yaml").split("\n  test:\n", 1)[1].split("\n  notify:\n", 1)[0]
            rusts = json.loads(re.search(r"(?m)^        rust: (.+)$", caller).group(1))
            if name == "canary":
                self.assertIn("      deps: latest\n", caller)
                dependencies = ["latest"]
            else:
                dependencies = json.loads(re.search(r"(?m)^        deps: (.+)$", caller).group(1))
                self.assertIn("      deps: ${{ matrix.deps }}\n", caller)
            matrices[name] = {(rust, deps) for rust in rusts for deps in dependencies}
            with self.subTest(workflow=name):
                self.assertIn("uses: ./.github/workflows/rust-tests.yaml", caller)
                self.assertIn("      rust: ${{ matrix.rust }}\n", caller)
                self.assertIn(f"      artifact_prefix: {name}\n", caller)
                policy = re.search(r"(?m)^      informational: (.+)$", caller).group(1)
                self.assertEqual(
                    policy,
                    "${{ github.event_name == 'pull_request' || inputs.dry_run == true }}"
                    if name == "canary" else "false",
                )
        self.assertEqual(matrices["source"], supported)
        self.assertEqual(matrices["build"], supported)
        self.assertEqual(matrices["canary"], {("beta", "latest"), ("nightly", "latest")})
        self.assertNotIn("strategy:", self.workflow)
        self.assertNotIn("matrix.", self.workflow)
        self.assertNotIn("prerelease", self.workflow)
        self.assertNotIn("dry_run", self.workflow)
        self.assertNotIn("issues: write", self.workflow)
        self.assertNotIn("GH_TOKEN", self.workflow)

    def test_snapshot_preserves_evidence_and_obeys_explicit_policy_instead_of_inferring_it(self):
        for rust, informational in (("beta", False), ("stable", True), ("custom-toolchain", True)):
            with self.subTest(rust=rust), tempfile.TemporaryDirectory() as temporary, \
                 patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}), \
                 redirect_stdout(io.StringIO()) as output:
                root = Path(temporary)
                directory = root / "diagnostics"
                directory.mkdir()
                compiler = "rustc exact-version\nhost: x86_64-unknown-linux-gnu\n"
                lock = b'version = 4\n[[package]]\nname = "example"\nversion = "1.2.3"\n'
                (directory / "rustc.txt").write_text(compiler)
                (directory / "test-output.txt").write_text("a real test failure\n")
                (root / "Cargo.lock").write_bytes(lock)
                snapshot = rust_tests.record_snapshot(
                    root, directory, rust, "latest", "failure", 1, informational,
                )
                self.assertEqual(snapshot["test"], {"outcome": "failure", "informational": informational})
                self.assertEqual(snapshot["compiler"]["verbose"], compiler.strip())
                self.assertEqual(snapshot["dependencies"]["lock_sha256"], hashlib.sha256(lock).hexdigest())
                self.assertEqual(snapshot["dependencies"]["resolution"], "latest")
                self.assertEqual((directory / "Cargo.lock").read_bytes(), lock)
                self.assertEqual(json.loads((directory / "metadata.json").read_text()), snapshot)
                self.assertEqual("::warning::" in output.getvalue(), informational)

    def test_missing_setup_evidence_is_explicit_and_never_accepted_as_success(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            snapshot = rust_tests.record_snapshot(
                root, root / "diagnostics", "stable", "minimal", "skipped", 1, False,
            )
            self.assertEqual(snapshot["compiler"]["status"], "unavailable")
            self.assertEqual(snapshot["dependencies"]["status"], "unavailable")
            self.assertEqual(snapshot["test"]["outcome"], "skipped")
            with self.assertRaisesRegex(ValueError, "tests lack"):
                rust_tests.record_snapshot(
                    root, root / "diagnostics", "stable", "minimal", "success", 1, False,
                )

    def native_job(self, rust, steps, attempt=1, deps="latest", owner="build"):
        self.next_job_id += 1
        name = re.search(
            r"(?m)^    name: (.+)$", self.workflow.split("\n  test:\n", 1)[1],
        ).group(1).replace("${{ inputs.rust }}", rust).replace("${{ inputs.deps }}", deps)
        return {
            "id": self.next_job_id, "name": f"{owner.title()} / Tests / {name}",
            "run_attempt": attempt, "status": "completed", "conclusion": "failure",
            "steps": [{"name": step, "conclusion": "failure"} for step in steps],
        }

    def run_report(self, job, *, priorities="high", missing=False, corrupt=False, additional=()):
        calls = []
        owner = job["name"].split(" / ", 1)[0].lower()

        def download(*arguments):
            calls.append(arguments)
            name = arguments[arguments.index("--name") + 1]
            if missing:
                raise RuntimeError(f"No artifact {name} in run 123")
            self.assertTrue(name.startswith(f"{owner}-"))
            rust, deps, attempt = name.removeprefix(f"{owner}-").rsplit("-", 2)
            corruption = corrupt.get(rust) if isinstance(corrupt, dict) else corrupt
            destination = Path(arguments[arguments.index("--dir") + 1])
            destination.mkdir(parents=True)
            (destination / "rustc.txt").write_text("rustc exact-version\n")
            (destination / "test-output.txt").write_text("captured test output\n")
            lock = b"version = 4\n"
            (destination / "Cargo.lock").write_bytes(lock)
            snapshot = {
                "rust": rust,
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
            elif corruption == "rust":
                snapshot["rust"] = "another-toolchain"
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

        reporting_argument = f"Report {owner.title()} failures"
        reporter = {
            "id": 2, "name": f"{owner.title()} / {reporting_argument}",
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
                "owner/repository", 123, Path(temporary), reporting_argument, owner, priorities,
            )
        return result, publisher.call_args_list, calls

    def test_each_arm_has_its_own_bug_with_caller_owned_urgency(self):
        for owner, rust, priority in (
            ("build", "1.88", "high"), ("build", "stable", "high"),
            ("canary", "beta", "medium"), ("canary", "nightly", "low"),
        ):
            wrapper = self.workflow_text(f"{owner}.yaml")
            configured = re.search(r"--priorities '([^']+)'", wrapper)
            priorities = json.loads(configured[1]) if configured else re.search(
                r"--priority (\w+)", wrapper,
            )[1]
            with self.subTest(rust=rust):
                result, reports, _ = self.run_report(
                    self.native_job(rust, ["Test"], owner=owner), priorities=priorities,
                )
                self.assertEqual(result, 0)
                self.assertEqual(len(reports), 1)
                self.assertEqual(reports[0].args[1], f"workflow:{owner}:{rust}:latest:checks")
                self.assertEqual(set(reports[0].args[3]), {
                    "ci-failure", f"workflow:{owner}", f"priority:{priority}",
                })
                self.assertEqual(reports[0].args[4], "Bug")
                self.assertNotIn("compiler", reports[0].args[5])
                self.assertEqual(
                    reports[0].kwargs["report"]["diagnostics"]["compiler"]["verbose"],
                    "rustc exact-version",
                )

    def test_new_caller_and_toolchain_need_no_shared_component_changes(self):
        result, reports, downloads = self.run_report(
            self.native_job("custom-toolchain", ["Test"], owner="example"),
            priorities={"custom-toolchain": "low"},
        )
        self.assertEqual(result, 0)
        self.assertEqual(reports[0].args[1], "workflow:example:custom-toolchain:latest:checks")
        self.assertIn("priority:low", reports[0].args[3])
        self.assertIn("example-custom-toolchain-latest-1", downloads[0])

    def test_missing_priority_is_an_error_not_an_inferred_channel_policy(self):
        for priorities in ({}, {"nightly": []}, "invalid"):
            with self.subTest(priorities=priorities), self.assertRaisesRegex(ValueError, "caller-supplied priority"):
                self.run_report(self.native_job("nightly", ["Test"]), priorities=priorities)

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
                    additional=[self.native_job(unrelated_rust, ["Test"], owner="unrelated")],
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
                "attempt", "rust", "shape", "status_type", "outcome_type", "outcome_value", "resolution",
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
                            "owner/repository", 123, Path("unused"),
                            f"Report {suite.title()} failures", suite, "high",
                        )
                github.assert_not_called()

    def test_malformed_evidence_does_not_skip_other_failed_arms(self):
        result, reports, downloads = self.run_report(
            self.native_job("beta", ["Test"], owner="canary"), corrupt={"beta": "status_type"},
            additional=[self.native_job("nightly", ["Test"], owner="canary")],
        )
        self.assertEqual(result, 1)
        self.assertEqual([report.args[1] for report in reports], [
            "workflow:canary:beta:latest:checks",
            "workflow:canary:beta:latest:infrastructure",
            "workflow:canary:nightly:latest:checks",
        ])
        self.assertIn("canary-nightly-latest-1", downloads[1])

    def test_workflow_tolerates_only_the_test_step_using_the_selected_policy(self):
        text = self.workflow
        self.assertNotRegex(text, r"(?m)^    continue-on-error:")
        test = text.split("    - name: Test\n", 1)[1].split("\n    - name:", 1)[0]
        self.assertIn("continue-on-error: ${{ inputs.informational }}", test)
        self.assertIn("make -j test 2>&1 | tee", test)
        self.assertIn("shell: bash", test)
        self.assertIn("steps.test.outcome", text)
