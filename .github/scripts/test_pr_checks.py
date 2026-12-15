# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest

from pr_checks import CHECKS, select_checks, verify_checks


SCRIPT = Path(__file__).with_name("pr_checks.py").resolve()


class PRSelectionTests(unittest.TestCase):
    def assert_selection(self, paths, expected, **options):
        self.assertEqual(
            select_checks(paths, **options),
            {check: check in expected for check in CHECKS},
        )

    def test_source_changes_select_all_brokers(self):
        for path, expected in (
            ("src/client.rs", {"static", "build", "interop", "links"}),
            ("tests/simple.rs", {"static", "build", "interop", "links"}),
            ("Makefile", {
                "static", "build", "interop", "links", "canary",
                "workflow_lint", "workflow_components", "fixture_lifecycle", "generated_workflow_drift",
            }),
        ):
            with self.subTest(path=path):
                self.assert_selection([path], expected)

    def test_interop_inputs_select_all_brokers(self):
        for path, expected in (
            ("tests/interop/common/mod.rs", {"static", "build", "interop", "links"}),
            ("tests/interop/fixtures/brokers/emqx/compose.yaml", {"interop", "links"}),
            ("tests/interop/fixtures/brokers/hivemq-ce/extensions/custom-counter/pom.xml", {"interop", "links"}),
            (".github/workflows/interop.yaml", {"interop", "workflow_lint", "workflow_components", "links"}),
            (".python-version", set(CHECKS) - {"generated_workflow_drift"}),
            ("Cargo.toml", {
                "static", "build", "interop", "links", "canary", "advisories",
                "release_preparation", "workflow_components",
            }),
            (".cargo/config.toml", {"static", "build", "interop", "links", "canary", "advisories"}),
            ("rust-toolchain.toml", {"static", "build", "interop", "links", "canary", "advisories"}),
            (".github/workflows/pr.yaml", set(CHECKS)),
            (".github/workflows/approved-fork-ai-validation.yaml", set(CHECKS)),
            (".github/scripts/pr_checks.py", set(CHECKS)),
        ):
            with self.subTest(path=path):
                self.assert_selection([path], expected)

    def test_static_and_fuzz_inputs_do_not_start_brokers(self):
        for path, expected in (
            (".github/workflows/static-checks.yaml", {"static", "workflow_lint", "workflow_components", "links"}),
            (".gitignore", {"static", "build", "links"}),
            (".gitattributes", {"static", "build", "links"}),
            ("rustfmt.toml", {"static", "links"}),
            (".rustfmt.toml", {"static", "links"}),
            ("clippy.toml", {"static", "links"}),
            (".clippy.toml", {"static", "links"}),
            ("deny.toml", {"static", "links", "advisories"}),
            ("examples/scenario_1_simple.rs", {"static", "build", "links"}),
            ("fuzz/fuzz_targets/packet_decode.rs", {"static", "build", "links"}),
            ("fuzz/Cargo.toml", {"static", "build", "links"}),
            (".github/workflows/fuzz.yaml", {"static", "workflow_lint", "workflow_components", "links"}),
        ):
            with self.subTest(path=path):
                self.assert_selection([path], expected)

    def test_workflow_checks_select_only_their_consumers(self):
        workflow = {"workflow_lint", "workflow_components", "links"}
        generated = {"workflow_components", "generated_workflow_drift", "links"}
        for path, expected in (
            (".github/workflows/workflow-and-script-lint.yaml", workflow),
            (".github/workflows/workflow-component-tests.yaml", workflow),
            (".github/workflows/fixture-lifecycle-tests.yaml", workflow | {"fixture_lifecycle"}),
            (".github/workflows/generated-workflow-drift-check.yaml", workflow | {"generated_workflow_drift"}),
            (".github/workflows/internal-links.yaml", workflow),
            (".github/workflows/external-links.yaml", workflow),
            (".github/workflows/standard-build-test.yaml", workflow | {"build"}),
            (".github/workflows/canary-build-test.yaml", workflow | {"canary"}),
            (".github/workflows/advisories.yaml", workflow | {"advisories"}),
            (".azure_pipelines/release.yml", {"workflow_lint", "links"}),
            ("scripts/install-build-deps.sh", {"workflow_lint", "links"}),
            ("scripts/tool.py", {"workflow_lint", "links"}),
            (".github/requirements-lint.txt", {"workflow_lint", "links"}),
            (".github/workflows/advisory-risk-review.md", generated | {"advisory_review"}),
            (".github/workflows/advisory-risk-review.lock.yml", generated | {"advisory_review"}),
            (".github/workflows/release-preparation.md", generated | {"release_preparation"}),
            (".github/workflows/release-preparation.lock.yml", generated | {"release_preparation"}),
            (".github/aw/actions-lock.json", {
                "generated_workflow_drift", "links", "advisory_review", "release_preparation",
            }),
            (".github/scripts/report_advisories.py", workflow | {"advisories", "advisory_review"}),
            (".github/scripts/review_advisories.py", workflow | {"advisory_review"}),
            (".github/scripts/prepare_release.py", workflow | {"release_preparation"}),
            (".github/scripts/report_workflow_failure.py", workflow | {"build", "interop", "canary"}),
            (".github/scripts/issue_reporting.py", workflow | {
                "build", "interop", "canary", "advisories", "advisory_review",
            }),
            (".github/scripts/github_api.py", set(CHECKS) - {"static", "fixture_lifecycle", "generated_workflow_drift"}),
            (".github/scripts/test_fork_validation.py", workflow | {"fork_authorization"}),
            (".github/scripts/external_link_evidence.py", workflow),
        ):
            with self.subTest(path=path):
                self.assert_selection([path], expected)

    def test_docs_and_component_test_changes_do_not_start_builds_or_brokers(self):
        self.assert_selection(["README.md", "doc/dependency-policy.md"], {"links"})
        self.assert_selection([".github/scripts/test_pr_checks.py"], {"workflow_lint", "workflow_components", "links"})
        self.assert_selection([".github/dependabot.yml"], {"links"})

    def test_every_pr_selects_links_without_recognized_changed_paths(self):
        for paths in ([], [".editorconfig"], ["assets/diagram.svg"]):
            for trusted_pr in (True, False):
                with self.subTest(paths=paths, trusted_pr=trusted_pr):
                    self.assert_selection(paths, {"links"}, trusted_pr=trusted_pr)

    def test_fixture_tests_need_no_broker_but_runtime_edits_need_both_suites(self):
        test = "tests/interop/fixtures/test_fixtures.py"
        offline = {"workflow_lint", "fixture_lifecycle", "links"}
        self.assert_selection([test], offline)
        for path in (
            "tests/interop/fixtures/run_command.py",
            "tests/interop/fixtures/run_interop.py",
            "tests/interop/fixtures/proxy.py",
            "tests/interop/fixtures/lib.sh",
            "tests/interop/fixtures/brokers/aio-mq/diagnostics.sh",
        ):
            with self.subTest(path=path):
                self.assert_selection([path], offline | {"interop"})
                self.assert_selection([path, test], offline | {"interop"})

    def test_forks_keep_required_ai_validation_selected_instead_of_accepting_less(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assert_selection(
                [".github/scripts/report_advisories.py"],
                {
                    "workflow_lint", "workflow_components", "links", "advisories", "advisory_review",
                },
                trusted_pr=False,
            )
        self.assertIn("Required PR checks will fail", output.getvalue())
        self.assert_selection(["src/client.rs"], {"static", "build", "interop", "links"}, trusted_pr=False)

    def test_pushes_run_the_affected_checks_but_not_pr_only_dry_runs(self):
        self.assert_selection(
            [".github/scripts/pr_checks.py"], {
                "static", "build", "interop", "workflow_lint", "workflow_components",
                "fixture_lifecycle", "generated_workflow_drift",
            }, event="push",
        )
        self.assert_selection(
            [".github/workflows/release-preparation.md"], {"workflow_components", "generated_workflow_drift"},
            event="push",
        )
        self.assert_selection(
            [".github/scripts/report_advisories.py"], {"workflow_lint", "workflow_components"}, event="push",
        )
        self.assert_selection(
            ["tests/interop/fixtures/test_fixtures.py"], {"workflow_lint", "fixture_lifecycle"}, event="push",
        )

    def test_interop_selection_does_not_depend_on_path_order(self):
        for paths in (
            ["src/client.rs", "tests/interop/fixtures/test_fixtures.py"],
            ["tests/interop/fixtures/test_fixtures.py", "src/client.rs"],
        ):
            with self.subTest(paths=paths):
                self.assert_selection(paths, {
                    "static", "build", "interop", "workflow_lint", "fixture_lifecycle", "links",
                })


class WorkflowBoundaryTests(unittest.TestCase):
    PUSH_WORKFLOWS = (
        "static-checks.yaml", "standard-build-test.yaml", "interop.yaml",
        "workflow-and-script-lint.yaml", "workflow-component-tests.yaml",
        "fixture-lifecycle-tests.yaml", "generated-workflow-drift-check.yaml",
    )

    def workflow(self, name):
        return (SCRIPT.parents[1] / "workflows" / name).read_text()

    def test_post_merge_validation_covers_main_and_release_branches(self):
        for name in ("pr.yaml", "internal-links.yaml"):
            with self.subTest(workflow=name):
                events = self.workflow(name).split("\non:\n", 1)[1].split("\nconcurrency:\n", 1)[0]
                push = re.search(r"(?m)^  push:\n((?:    .*\n)+)", events).group(1)
                branches = re.search(r"(?m)^    branches: \[(.+)\]$", push).group(1)
                self.assertCountEqual(shlex.split(branches.replace(",", " ")), ["main", "release/**"])

    def execution_group(self, name, caller, event, ref, number=None, dry_run=False, run_id=1):
        group = re.search(r"(?m)^  group: (.+)$", self.workflow(name)).group(1)
        validation = event == "pull_request" or dry_run
        values = {
            "github.repository": "owner/repository",
            "github.workflow": caller,
            "github.event_name": event,
            "github.event.pull_request.number || github.ref": str(number or ref),
            "github.event_name == 'push' && github.run_id || github.event.pull_request.number || github.ref":
                str(run_id if event == "push" else number or ref),
            "github.event_name == 'pull_request' || inputs.dry_run == true": str(validation).lower(),
            "(github.event_name == 'pull_request' || inputs.dry_run == true) && format('dry-run-{0}-{1}-', github.workflow, github.event_name) || ''":
                f"dry-run-{caller}-{event}-" if validation else "",
        }
        return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", lambda match: values[match[1].strip()], group).casefold()

    def test_reusable_execution_groups_isolate_callers_and_pull_requests(self):
        approved = "refs/heads/ci-approved/pr-42/head/base/comment"
        groups = []
        for name in (
            *self.PUSH_WORKFLOWS, "canary-build-test.yaml", "internal-links.yaml", "advisories.yaml",
        ):
            standalone = re.search(r"(?m)^name: (.+)$", self.workflow(name)).group(1).strip("'\"")
            with self.subTest(workflow=name):
                called = self.execution_group(name, "PR", "workflow_dispatch", approved, dry_run=True)
                manual = self.execution_group(name, standalone, "workflow_dispatch", approved, dry_run=True)
                self.assertNotEqual(called, manual)
                self.assertNotEqual(
                    self.execution_group(name, "PR", "pull_request", "refs/pull/42/merge", number=42),
                    self.execution_group(name, "PR", "pull_request", "refs/pull/43/merge", number=43),
                )
                groups.append(called)
        groups.append(self.execution_group("pr.yaml", "PR", "workflow_dispatch", approved))
        self.assertEqual(len(set(groups)), len(groups))

    def test_incremental_pushes_are_isolated_but_updates_to_one_pr_share_a_group(self):
        for name in ("pr.yaml", *self.PUSH_WORKFLOWS):
            for ref in ("refs/heads/main", "refs/heads/release/0.1"):
                with self.subTest(workflow=name, ref=ref):
                    self.assertNotEqual(
                        self.execution_group(name, "PR", "push", ref, run_id=101),
                        self.execution_group(name, "PR", "push", ref, run_id=102),
                    )
            with self.subTest(workflow=name, pr=42):
                self.assertEqual(
                    self.execution_group(name, "PR", "pull_request", "refs/pull/42/merge", number=42, run_id=101),
                    self.execution_group(name, "PR", "pull_request", "refs/pull/42/merge", number=42, run_id=102),
                )

    def test_execution_groups_isolate_main_push_manual_modes_and_schedules(self):
        ref = "refs/heads/main"
        self.assertNotEqual(
            self.execution_group("standard-build-test.yaml", "PR", "push", ref, dry_run=True),
            self.execution_group("standard-build-test.yaml", "Standard build", "workflow_dispatch", ref, dry_run=True),
        )
        self.assertNotEqual(
            self.execution_group("pr.yaml", "PR", "push", ref),
            self.execution_group("pr.yaml", "PR", "workflow_dispatch", ref),
        )
        for name in ("standard-build-test.yaml", "canary-build-test.yaml", "interop.yaml"):
            caller = re.search(r"(?m)^name: (.+)$", self.workflow(name)).group(1).strip("'\"")
            with self.subTest(workflow=name):
                groups = {
                    self.execution_group(name, caller, "schedule", ref),
                    self.execution_group(name, caller, "workflow_dispatch", ref),
                    self.execution_group(name, caller, "workflow_dispatch", ref, dry_run=True),
                    self.execution_group(name, caller, "workflow_dispatch", "refs/heads/other"),
                }
                self.assertEqual(len(groups), 4)
        publishing = self.execution_group("advisories.yaml", "Dependency advisories", "schedule", ref)
        self.assertEqual(
            publishing,
            self.execution_group("advisories.yaml", "Dependency advisories", "workflow_dispatch", ref),
        )
        self.assertNotEqual(
            publishing,
            self.execution_group("advisories.yaml", "Dependency advisories", "workflow_dispatch", ref, dry_run=True),
        )

    def test_reporting_and_issue_review_queues_retain_pending_work(self):
        for name in ("standard-build-test.yaml", "canary-build-test.yaml", "interop.yaml"):
            notify = self.workflow(name).split("\n  notify:\n", 1)[1]
            lock = notify.split("\n    concurrency:\n", 1)[1].split("\n\n", 1)[0]
            with self.subTest(workflow=name):
                self.assertIn("cancel-in-progress: false", lock)
                self.assertIn("queue: max", lock)
                self.assertNotIn("github.event_name", lock)
                self.assertNotIn("github.workflow", lock)
        for name in ("advisory-risk-review.md", "advisory-risk-review.lock.yml"):
            lock = re.search(r"(?m)^concurrency:\n((?:  .*\n)+)", self.workflow(name)).group(1)
            with self.subTest(workflow=name):
                self.assertIn("cancel-in-progress: false", lock)
                self.assertIn("queue: max", lock)
                self.assertIn("'production'", lock)

    def test_supported_build_and_fuzz_compile_coverage(self):
        manifest = tomllib.loads((SCRIPT.parents[2] / "Cargo.toml").read_text())
        expected = {
            (rust, deps)
            for rust in (manifest["package"]["rust-version"], "stable")
            for deps in ("latest", "minimal")
        }
        test = self.workflow("standard-build-test.yaml").split("\n  test:\n", 1)[1].split("\n  notify:\n", 1)[0]
        axes = {
            axis: json.loads(re.search(rf"(?m)^        {axis}: (.+)$", test).group(1))
            for axis in ("rust", "deps")
        }
        self.assertEqual({(rust, deps) for rust in axes["rust"] for deps in axes["deps"]}, expected)
        self.assertIn("RUSTUP_TOOLCHAIN: ${{ matrix.rust }}", test)
        self.assertIn("if: matrix.deps == 'minimal'", test)
        self.assertNotIn("continue-on-error", test)
        self.assertIn("cargo check --manifest-path fuzz/Cargo.toml", self.workflow("static-checks.yaml"))

    def test_minimum_resolution_uses_the_same_pinned_auxiliary_toolchain(self):
        pins = set()
        for name in ("standard-build-test.yaml", "advisories.yaml"):
            workflow = self.workflow(name)
            with self.subTest(workflow=name):
                pin = re.search(r"(?m)^  MINIMUM_RESOLVER_TOOLCHAIN: (nightly-\d{4}-\d{2}-\d{2})$", workflow)
                self.assertIsNotNone(pin)
                pins.add(pin.group(1))
                self.assertIn(
                    'rustup toolchain install "$MINIMUM_RESOLVER_TOOLCHAIN" --profile minimal',
                    workflow,
                )
                self.assertIn(
                    'cargo +"$MINIMUM_RESOLVER_TOOLCHAIN" generate-lockfile -Z direct-minimal-versions',
                    workflow,
                )
        self.assertEqual(len(pins), 1)

    def test_pr_calls_static_checks_and_build_as_siblings_and_requires_both(self):
        coordinator = self.workflow("pr.yaml")
        static = coordinator.split("\n  static:\n", 1)[1].split("\n  build:\n", 1)[0]
        self.assertIn("uses: ./.github/workflows/static-checks.yaml", static)
        self.assertIn("if: needs.changes.outputs.static == 'true'", static)
        call = coordinator.split("\n  build:\n", 1)[1].split("\n  interop:\n", 1)[0]
        self.assertIn("uses: ./.github/workflows/standard-build-test.yaml", call)
        self.assertIn("if: needs.changes.outputs.build == 'true'", call)
        self.assertIn("dry_run: true", call)
        self.assertIn("      build: ${{ steps.select.outputs.build }}", coordinator)
        required = coordinator.split("\n  required:\n", 1)[1]
        prerequisites = re.search(r"(?m)^    needs: \[([^\]]+)\]", required).group(1).replace(",", " ").split()
        for check in ("static", "build"):
            self.assertIn(check, prerequisites)
            self.assertIn(f"{check.upper()}_REQUIRED: ${{{{ needs.changes.outputs.{check} }}}}", required)
            self.assertIn(f"{check.upper()}_RESULT: ${{{{ needs.{check}.result }}}}", required)
            self.assertIn(f'--{check} "${check.upper()}_REQUIRED"', required)
            self.assertIn(f'--{check}-result "${check.upper()}_RESULT"', required)
        reusable = self.workflow("standard-build-test.yaml").split("  workflow_call:\n", 1)[1].split("  schedule:\n", 1)[0]
        self.assertIn("required: true", reusable)
        self.assertIn("type: boolean", reusable)

    def test_self_validation_results_reach_the_required_gate(self):
        coordinator = self.workflow("pr.yaml")
        validators = {"canary", "advisory_review", "release_preparation", "fork_authorization"}
        required = coordinator.split("\n  required:\n", 1)[1]
        prerequisites = re.search(r"(?m)^    needs: \[([^\]]+)\]", required).group(1).replace(",", " ").split()
        for check in validators:
            with self.subTest(check=check):
                self.assertIn(f"{check}_self", prerequisites)
                self.assertIn(f"{check.upper()}_RESULT: ${{{{ needs.{check}_self.result }}}}", required)

    def test_package_verification_uses_every_compiler_with_latest_dependencies(self):
        for name in ("standard-build-test.yaml", "canary-build-test.yaml"):
            package = self.workflow(name).split("    - name: Verify crate packages\n", 1)[1]
            package = package.split("\n    - name:", 1)[0].split("\n  notify:", 1)[0]
            with self.subTest(workflow=name):
                self.assertIn("RUSTUP_TOOLCHAIN: ${{ matrix.rust }}", package)
                self.assertIn("cargo package --locked", package)
                self.assertIn("cargo package --locked --features websockets", package)
                self.assertNotIn("--allow-dirty", package)
                if name == "standard-build-test.yaml":
                    self.assertIn("if: matrix.deps == 'latest'", package)
                else:
                    self.assertNotRegex(package, r"(?m)^      if:")

    def test_build_workflows_retain_diagnostics_outside_sources_for_each_matrix_leg(self):
        for kind in ("standard", "canary"):
            test = self.workflow(f"{kind}-build-test.yaml").split("\n  test:\n", 1)[1].split("\n  notify:\n", 1)[0]
            sections = re.split(r"(?m)^    - name: (.+)\n", test)
            steps = dict(zip(sections[1::2], sections[2::2]))
            directory = f"$RUNNER_TEMP/{kind}-diagnostics"
            with self.subTest(workflow=kind):
                compiler = steps["Record compiler"]
                self.assertIn("RUSTUP_TOOLCHAIN: ${{ matrix.rust }}", compiler)
                self.assertIn(f'rustc -Vv | tee "{directory}/rustc.txt"', compiler)
                for step, log in (
                    ("Run Rust tests", "test-output.txt"),
                    ("Verify crate packages", "package-output.txt"),
                ):
                    self.assertIn("shell: bash", steps[step])
                    self.assertIn(f'2>&1 | tee "{directory}/{log}"', steps[step])
                self.assertIn(
                    f'--features websockets 2>&1 | tee -a "{directory}/package-output.txt"',
                    steps["Verify crate packages"],
                )
                lock = steps["Preserve resolved dependencies"]
                self.assertIn("if: always() && hashFiles('Cargo.lock') != ''", lock)
                self.assertIn(f'cp Cargo.lock "{directory}/Cargo.lock"', lock)
                upload = steps["Preserve diagnostics"]
                self.assertIn("if: always()", upload)
                self.assertIn(f"path: ${{{{ runner.temp }}}}/{kind}-diagnostics/", upload)
                self.assertIn("if-no-files-found: error", upload)
                artifact = re.search(r"(?m)^        name: (.+)$", upload).group(1)
                self.assertIn("${{ github.run_attempt }}", artifact)
                compilers = json.loads(re.search(r"(?m)^        rust: (.+)$", test).group(1))
                dependencies = re.search(r"(?m)^        deps: (.+)$", test)
                dependencies = json.loads(dependencies.group(1)) if dependencies else [None]
                names = {
                    artifact.replace("${{ matrix.rust }}", rust).replace("${{ matrix.deps }}", deps or "")
                    for rust in compilers for deps in dependencies
                }
                self.assertEqual(len(names), len(compilers) * len(dependencies))
                self.assertTrue(all("${{ matrix." not in name for name in names))

    def test_canary_tests_only_future_compilers_and_reports_are_guarded(self):
        canary = self.workflow("canary-build-test.yaml")
        compilers = json.loads(re.search(r"(?m)^        rust: (.+)$", canary).group(1))
        self.assertEqual(set(compilers), {"beta", "nightly"})
        test = canary.split("\n  test:\n", 1)[1].split("\n  notify:\n", 1)[0]
        self.assertNotIn("continue-on-error", canary)
        self.assertNotIn("inputs.dry_run", test)
        self.assertNotIn("github.event_name", test)
        branch_guard = "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
        for name in ("standard-build-test.yaml", "canary-build-test.yaml", "interop.yaml", "fuzz.yaml"):
            producers, notify = self.workflow(name).split("\n  notify:\n", 1)
            condition = re.search(r"(?m)^    if: (.+(?:\n      .+)*)$", notify).group(1)
            with self.subTest(workflow=name):
                self.assertIn("failure()", condition)
                self.assertIn(branch_guard, condition)
                self.assertNotIn(branch_guard, producers)
                if name != "fuzz.yaml":
                    self.assertIn("github.event_name != 'pull_request'", condition)
                    self.assertIn("inputs.dry_run != true", condition)
                self.assertIn("issues: write", notify)

    def test_failure_reporters_check_branch_case_before_calling_publishers(self):
        publishers = (
            'python3() { echo "publisher invoked" >&2; }\n'
            'gh() { echo "publisher invoked" >&2; }\n'
        )
        for name in ("standard-build-test.yaml", "canary-build-test.yaml", "interop.yaml", "fuzz.yaml"):
            notify = self.workflow(name).split("\n  notify:\n", 1)[1]
            publishing = notify.split("    - name: Open or update tracking issue\n", 1)[1]
            self.assertIn("DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}", publishing)
            script = textwrap.dedent(publishing.split("      run: |\n", 1)[1])
            for default_branch, ref, allowed in (
                ("main", "refs/heads/main", True),
                ("main", "refs/heads/Main", False),
                ("main", "refs/heads/MAIN", False),
                ("main", "refs/heads/topic", False),
                ("main", "refs/heads/release/0.1", False),
                ("main", "refs/tags/main", False),
                ("Trunk", "refs/heads/Trunk", True),
                ("Trunk", "refs/heads/trunk", False),
            ):
                with self.subTest(workflow=name, default_branch=default_branch, ref=ref):
                    result = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", publishers + script],
                        env={
                            **os.environ,
                            "DEFAULT_BRANCH": default_branch, "GITHUB_REF": ref,
                            "GITHUB_REPOSITORY": "owner/repository", "GITHUB_RUN_ID": "123",
                            "CANARY_CHANNEL": "beta", "PRIORITY": "medium", "RUN_URL": "run",
                        },
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0 if allowed else 1, result.stdout + result.stderr)
                    self.assertEqual("publisher invoked" in result.stderr, allowed)
                    if not allowed:
                        self.assertIn("::error::", result.stdout)

    def test_internal_links_are_unconditionally_offline_and_read_only(self):
        internal = self.workflow("internal-links.yaml")
        arguments = re.findall(r"^        args: (.+)$", internal, re.MULTILINE)
        self.assertEqual(len(arguments), 1)
        self.assertNotIn("${{", arguments[0])
        options = shlex.split(arguments[0])
        self.assertIn("--offline", options)
        self.assertIn("--include-fragments", options)
        self.assertNotIn("inputs:", internal)
        self.assertNotIn("issues: write", internal)
        self.assertIn("    uses: ./.github/workflows/internal-links.yaml\n", self.workflow("pr.yaml"))

    def test_external_checks_and_reporting_are_schedule_only_not_pr_callees(self):
        external = self.workflow("external-links.yaml")
        events = external.split("\non:\n", 1)[1].split("\nconcurrency:\n", 1)[0]
        self.assertEqual(re.findall(r"^  (\w+):", events, re.MULTILINE), ["schedule"])
        jobs = external.split("\njobs:\n", 1)[1]
        for job in re.split(r"^  \w+:\n", jobs, flags=re.MULTILINE)[1:]:
            with self.subTest(job=job.splitlines()[0]):
                conditions = re.findall(r"^    if: (.+)$", job, re.MULTILINE)
                self.assertEqual(len(conditions), 1)
                self.assertIn(conditions[0], {
                    "github.event_name == 'schedule'",
                    "failure() && github.event_name == 'schedule'",
                })
        self.assertNotIn("external-links.yaml", self.workflow("pr.yaml"))
        self.assertNotIn("lycheeverse/lychee-action@", self.workflow("canary-build-test.yaml"))


class PRResultTests(unittest.TestCase):
    def test_accepts_successful_selected_and_intentionally_skipped_workflows(self):
        for required in (set(), set(CHECKS), {"links", "generated_workflow_drift", "advisory_review"}):
            with self.subTest(required=required):
                verify_checks(
                    "success",
                    {check: str(check in required).lower() for check in CHECKS},
                    {check: "success" if check in required else "skipped" for check in CHECKS},
                )

    def test_rejects_failed_selection_and_missing_outputs(self):
        for result in ("failure", "cancelled", "skipped", ""):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "Input selection"):
                verify_checks(result, {}, {})
        for check in CHECKS:
            for selection in ("", "invalid", "all", "none"):
                selected = dict.fromkeys(CHECKS, "true")
                selected[check] = selection
                with self.subTest(check=check, selection=selection), self.assertRaises(ValueError):
                    verify_checks("success", selected, dict.fromkeys(CHECKS, "success"))
            selected = dict.fromkeys(CHECKS, "true")
            del selected[check]
            with self.subTest(missing=check), self.assertRaisesRegex(ValueError, "every known"):
                verify_checks("success", selected, dict.fromkeys(CHECKS, "success"))
        with self.assertRaisesRegex(ValueError, "every known"):
            verify_checks("success", dict.fromkeys(CHECKS, "true"), {})

    def test_rejects_failed_cancelled_or_unexpectedly_skipped_workflows(self):
        for check in CHECKS:
            for result in ("failure", "cancelled", "skipped", ""):
                results = dict.fromkeys(CHECKS, "success")
                results[check] = result
                with self.subTest(check=check, result=result), self.assertRaises(ValueError):
                    verify_checks("success", dict.fromkeys(CHECKS, "true"), results)
            results = dict.fromkeys(CHECKS, "skipped")
            results[check] = "success"
            with self.subTest(unexpected=check), self.assertRaises(ValueError):
                verify_checks("success", dict.fromkeys(CHECKS, "false"), results)

    def test_successful_limited_fork_checks_cannot_replace_required_ai_validation(self):
        selected = select_checks([".github/scripts/report_advisories.py"])
        results = {
            check: "success" if required else "skipped"
            for check, required in selected.items()
        }
        results["advisory_review"] = results["release_preparation"] = "skipped"
        with self.assertRaisesRegex(ValueError, "maintainer-authorized run"):
            verify_checks(
                "success", {check: str(required).lower() for check, required in selected.items()},
                results,
            )

    def test_proven_authorized_runs_satisfy_only_selected_skipped_ai_checks(self):
        selected = select_checks([".github/scripts/github_api.py"])
        results = {
            check: "success" if required and check not in {"advisory_review", "release_preparation"}
            else "skipped"
            for check, required in selected.items()
        }
        selected = {check: str(required).lower() for check, required in selected.items()}
        authorized = ["advisory_review", "release_preparation"]
        verify_checks("success", selected, results, authorized_checks=authorized)
        with self.assertRaises(ValueError):
            verify_checks("success", selected, results, authorized_checks=["static"])
        with self.assertRaises(ValueError):
            verify_checks("success", selected, results, authorized_checks=authorized[:1])
        for result in ("failure", "cancelled", "success"):
            with self.subTest(result=result), self.assertRaises(ValueError):
                verify_checks(
                    "success", selected, {**results, "advisory_review": result},
                    authorized_checks=authorized,
                )


class PRRevisionTests(unittest.TestCase):
    def test_helper_only_changes_select_scoped_lint_and_component_tests(self):
        helper = ".github/scripts/external_link_evidence.py"
        head = self.commit(helper, "# Reporting helper\n")
        for event, additional in (("pull_request", {"links"}), ("push", set())):
            with self.subTest(event=event):
                result = self.select(event, self.initial, head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_selected({"workflow_lint", "workflow_components"} | additional, [helper])

    def test_moving_runtime_code_into_or_out_of_fixtures_keeps_both_checks(self):
        fixture = "tests/interop/fixtures/run_command.py"
        other = "moved script.py"
        base = self.commit(fixture, "# Fixture helper\n")
        for source, target in ((fixture, other), (other, fixture)):
            with self.subTest(target=target):
                self.git("mv", source, target)
                self.git("commit", "--quiet", "-m", "Move fixture helper")
                head = self.git("rev-parse", "HEAD")
                result = self.select("pull_request", base, head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_selected({"workflow_lint", "fixture_lifecycle", "interop", "links"}, [target])
                base = head

    def test_deleting_a_standalone_script_does_not_schedule_empty_lint(self):
        base = self.commit("scripts/removed.sh", "#!/bin/bash\ntrue\n")
        self.git("rm", "scripts/removed.sh")
        head = self.commit("README.md", "Remove an unused script.\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"links"})

    def test_lint_paths_include_only_existing_changed_files(self):
        self.commit("scripts/unchanged.sh", "#!/bin/bash\ntrue\n")
        base = self.commit("scripts/removed.py", "# Old script\n")
        self.git("rm", "scripts/removed.py")
        self.commit("scripts/changed.py", "# Python script\n")
        head = self.commit("scripts/changed.sh", "#!/bin/bash\ntrue\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"workflow_lint", "links"}, ["scripts/changed.py", "scripts/changed.sh"])

    def test_lint_setup_edits_request_full_lint(self):
        base = self.commit("scripts/unchanged.sh", "#!/bin/bash\ntrue\n")
        for path, expected in (
            (".github/requirements-lint.txt", {"workflow_lint", "links"}),
            (".github/workflows/workflow-and-script-lint.yaml", {"workflow_lint", "workflow_components", "links"}),
            (".github/scripts/pr_checks.py", set(CHECKS)),
        ):
            with self.subTest(path=path):
                head = self.commit(path, "# Linter change\n")
                result = self.select("pull_request", base, head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_selected(expected, lint_paths=None)
                base = head

    def test_full_lint_uses_the_merge_inventory_after_base_deletes_a_script(self):
        self.commit(".python-version", (SCRIPT.parents[2] / ".python-version").read_text())
        self.commit(".github/workflows/release-preparation.lock.yml", "name: generated\n")
        self.commit("scripts/removed.sh", "#!/bin/bash\ntrue\n")
        self.git("checkout", "--quiet", "-b", "feature")
        driver = ".github/scripts/lint_workflows_and_scripts.py"
        head = self.commit(driver, "# Validator change\n")
        self.git("checkout", "--quiet", "main")
        self.git("rm", "scripts/removed.sh")
        self.git("commit", "--quiet", "-m", "Remove script on target branch")
        base = self.git("rev-parse", "HEAD")
        self.git("merge", "--quiet", "--no-ff", "feature", "-m", "Test merge")
        result = self.select("pull_request", base, head, tested_revision=self.git("rev-parse", "HEAD"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"workflow_lint", "workflow_components", "links"}, lint_paths=None)

        ruff = self.directory / "ruff"
        ruff.write_text(
            f"#!{sys.executable}\nimport sys\n"
            "from pathlib import Path\n"
            "Path('checked').write_text('\\n'.join(sys.argv[sys.argv.index('--') + 1:]))\n"
        )
        ruff.chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT.parents[2] / driver), "--all"],
            env={**self.environment, "PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"},
            cwd=self.repository, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.repository / "checked").read_text(), driver)

    def test_changed_script_renamed_by_the_base_is_linted_at_its_merge_path(self):
        self.commit("scripts/original.sh", "#!/bin/bash\ntrue\n")
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit("scripts/original.sh", "#!/bin/bash\necho changed\n")
        self.git("checkout", "--quiet", "main")
        self.git("mv", "scripts/original.sh", "scripts/renamed.sh")
        self.git("commit", "--quiet", "-m", "Rename script on target")
        base = self.git("rev-parse", "HEAD")
        self.git("merge", "--quiet", "--no-ff", "feature", "-m", "Test merge")
        merge = self.git("rev-parse", "HEAD")
        result = self.select("pull_request", base, head, tested_revision=merge)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"workflow_lint", "links"}, ["scripts/renamed.sh"])

    def test_tested_checks_follow_a_target_side_move_to_fixtures(self):
        self.commit(".github/scripts/helper.py", "# Helper\nvalue = 1\n")
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit(".github/scripts/helper.py", "# Helper\nvalue = 2\n")
        self.git("checkout", "--quiet", "main")
        (self.repository / "tests/interop/fixtures").mkdir(parents=True)
        self.git("mv", ".github/scripts/helper.py", "tests/interop/fixtures/helper.py")
        self.git("commit", "--quiet", "-m", "Move helper on target")
        base = self.git("rev-parse", "HEAD")
        self.git("merge", "--quiet", "--no-ff", "feature", "-m", "Test merge")
        result = self.select("pull_request", base, head, tested_revision=self.git("rev-parse", "HEAD"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected(
            {"workflow_lint", "fixture_lifecycle", "interop", "links"}, ["tests/interop/fixtures/helper.py"],
        )

    def test_target_rename_can_turn_a_fixture_test_into_runtime_code(self):
        original = "tests/interop/fixtures/test_helper.py"
        runtime = "tests/interop/fixtures/helper.py"
        initial = self.commit(original, "def value():\n    return 1\n")
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit(original, "def value():\n    return 2\n")
        result = self.select("pull_request", initial, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"workflow_lint", "fixture_lifecycle", "links"}, [original])

        self.git("checkout", "--quiet", "main")
        self.git("mv", original, runtime)
        base = self.commit("tests/interop/fixtures/run_interop.py", "from helper import value\n")
        self.git("merge", "--quiet", "--no-ff", "feature", "-m", "Test merge")
        result = self.select(
            "pull_request", base, head, trusted_pr=False, tested_revision=self.git("rev-parse", "HEAD"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"workflow_lint", "fixture_lifecycle", "interop", "links"}, [runtime])

    def test_stacked_merge_uses_its_first_parent_without_expanding_fork_ai_scope(self):
        original = ".github/scripts/helper.py"
        moved = ".github/scripts/prepare_release.py"
        base = self.commit(original, "# Helper\nvalue = 1\n")
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit(original, "# Helper\nvalue = 2\n")
        self.git("checkout", "--quiet", "main")
        self.git("mv", original, moved)
        self.commit(".github/aw/actions-lock.json", "{}\n")
        self.git("merge", "--quiet", "--no-ff", "feature", "-m", "Test merge")
        result = self.select(
            "pull_request", base, head, trusted_pr=False, tested_revision=self.git("rev-parse", "HEAD"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"workflow_lint", "workflow_components", "links"}, [moved])

    def test_invalid_tested_revisions_fail_before_emitting_a_plan(self):
        head = self.commit(".github/scripts/helper.py", "# Helper\n")
        for event, revision in (
            ("pull_request", "not-a-commit"),
            ("pull_request", self.initial),
            ("push", self.initial),
        ):
            with self.subTest(event=event, revision=revision):
                result = self.select(event, self.initial, head, tested_revision=revision)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.output.exists())

    def test_workflow_inventory_uses_the_tested_merge_after_a_target_workflow_rename(self):
        self.commit(".github/workflows/old.yaml", "name: Previous workflow\n")
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit("src/lib.rs", "// Source change\n")
        self.git("checkout", "--quiet", "main")
        self.git("mv", ".github/workflows/old.yaml", ".github/workflows/workflow-component-tests.yaml")
        self.git("commit", "--quiet", "-m", "Rename workflow on target")
        base = self.git("rev-parse", "HEAD")
        self.git("merge", "--quiet", "--no-ff", "feature", "-m", "Test merge")
        result = self.select("pull_request", base, head, tested_revision=self.git("rev-parse", "HEAD"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"static", "build", "interop", "links"})

    def test_unmapped_workflows_in_the_tested_merge_fail_even_if_absent_from_the_pr_head(self):
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit("src/lib.rs", "// Source change\n")
        self.git("checkout", "--quiet", "main")
        base = self.commit(".github/workflows/unregistered.yaml", "name: Unregistered workflow\n")
        self.git("merge", "--quiet", "--no-ff", "feature", "-m", "Test merge")
        result = self.select(
            "pull_request", base, head, tested_revision=self.git("rev-parse", "HEAD"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No PR validation route registered", result.stderr)
        self.assertIn(".github/workflows/unregistered.yaml", result.stderr)
        self.assertFalse(self.output.exists())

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
            "GIT_AUTHOR_NAME": "Automation test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Automation test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "GITHUB_STEP_SUMMARY": str(self.directory / "summary"),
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

    def select(self, event, base, head, trusted_pr=True, tested_revision=None):
        self.output.unlink(missing_ok=True)
        result = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT), "select",
                "--event", event, "--base", base, "--head", head,
                "--trusted-pr", str(trusted_pr).lower(),
                "--output", str(self.output),
                *(["--tested-revision", tested_revision] if tested_revision is not None else []),
            ],
            cwd=self.repository, env=self.environment,
            capture_output=True, text=True, check=False,
        )
        return result

    def assert_selected(self, expected, lint_paths=()):
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        scope = outputs.pop("lint_paths")
        if lint_paths is None:
            self.assertEqual(scope, "")
        else:
            self.assertEqual(json.loads(scope), list(lint_paths))
        self.assertEqual(outputs, {check: str(check in expected).lower() for check in CHECKS})

    def test_pr_diff_excludes_changes_made_only_on_the_base_branch(self):
        self.git("checkout", "--quiet", "-b", "feature")
        head = self.commit("src/client.rs", "Library change.\n")
        self.git("checkout", "--quiet", "main")
        base = self.commit("Cargo.toml", "Dependency change on main.\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"static", "build", "interop", "links"})
        result = self.select("push", self.initial, base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"static", "build", "interop", "workflow_components"})

    def test_docs_only_pr_needs_no_static_build_or_interop_execution(self):
        head = self.commit("README.md", "Updated documentation.\n")
        result = self.select("pull_request", self.initial, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"links"})

    def test_canary_validation_does_not_report_that_no_build_was_required(self):
        head = self.commit(".github/workflows/canary-build-test.yaml", "name: Canary build\n")
        result = self.select("pull_request", self.initial, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        selected = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.assertEqual(selected["canary"], "true")
        self.assertEqual(selected["build"], "false")
        arguments = [
            sys.executable, "-B", str(SCRIPT), "verify", "--selection-result", "success",
        ]
        for check in CHECKS:
            option = check.replace("_", "-")
            arguments += [
                f"--{option}", selected[check], f"--{option}-result",
                "success" if selected[check] == "true" else "skipped",
            ]
        result = subprocess.run(
            arguments,
            cwd=self.repository, env=self.environment,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("no build or broker was required", result.stdout)

    def test_standard_build_workflow_selects_itself_including_for_forks(self):
        head = self.commit(".github/workflows/standard-build-test.yaml", "name: Standard build\n")
        for trusted_pr in (True, False):
            with self.subTest(trusted_pr=trusted_pr):
                result = self.select("pull_request", self.initial, head, trusted_pr=trusted_pr)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_selected(
                    {"build", "workflow_lint", "workflow_components", "links"},
                    [".github/workflows/standard-build-test.yaml"],
                )

    def test_renaming_an_interop_test_still_selects_its_old_inputs(self):
        base = self.commit("tests/interop/suite.rs", "Interop test.\n")
        target = self.repository / "doc/archived.txt"
        target.parent.mkdir()
        (self.repository / "tests/interop/suite.rs").rename(target)
        head = self.commit("README.md", "Archive an old test.\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"static", "build", "interop", "links"})

    def test_deleted_workflow_still_selects_its_self_validation(self):
        base = self.commit(".github/workflows/canary-build-test.yaml", "name: Canary build\n")
        (self.repository / ".github/workflows/canary-build-test.yaml").unlink()
        head = self.commit("README.md", "Remove an old workflow.\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"links", "canary", "workflow_components"})

    def test_unmapped_workflows_fail_before_router_changes_can_select_everything(self):
        mapped = self.commit(".github/workflows/internal-links.yaml", "name: Internal links\n")
        result = self.select("pull_request", self.initial, mapped)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected(
            {"workflow_lint", "workflow_components", "links"}, [".github/workflows/internal-links.yaml"],
        )
        for suffix in (".yaml", ".yml", ".md"):
            path = f".github/workflows/unregistered{suffix}"
            self.commit(path, "name: Unregistered workflow\n")
            head = self.commit(".github/scripts/pr_checks.py", f"Router edit with {suffix}.\n")
            for trusted_pr in (True, False):
                with self.subTest(path=path, trusted_pr=trusted_pr):
                    result = self.select(
                        "pull_request", self.initial, head, trusted_pr=trusted_pr,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("No PR validation route registered", result.stderr)
                    self.assertIn(path, result.stderr)
                    self.assertFalse(self.output.exists())

    def test_external_workflow_uses_offline_configuration_validation_including_forks(self):
        head = self.commit(".github/workflows/external-links.yaml", "name: External links\n")
        for trusted_pr in (True, False):
            with self.subTest(trusted_pr=trusted_pr):
                result = self.select("pull_request", self.initial, head, trusted_pr=trusted_pr)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_selected(
                    {"workflow_lint", "workflow_components", "links"}, [".github/workflows/external-links.yaml"],
                )

    def test_renamed_workflow_requires_a_route_for_its_new_name(self):
        base = self.commit(".github/workflows/canary-build-test.yaml", "name: Canary build\n")
        self.git("mv", ".github/workflows/canary-build-test.yaml", ".github/workflows/renamed.yaml")
        head = self.commit("README.md", "Rename a workflow.\n")
        result = self.select("pull_request", base, head)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".github/workflows/renamed.yaml", result.stderr)
        self.assertFalse(self.output.exists())

    def test_removed_unmapped_workflow_does_not_need_a_registration(self):
        base = self.commit(".github/workflows/retired.yaml", "name: Retired workflow\n")
        self.git("rm", ".github/workflows/retired.yaml")
        head = self.commit("README.md", "Remove an unregistered workflow.\n")
        result = self.select("pull_request", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({"links", "workflow_components"})

    def test_initial_push_rejects_an_unmapped_workflow(self):
        head = self.commit(".github/workflows/new.yaml", "name: New workflow\n")
        result = self.select("push", "0" * 40, head)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".github/workflows/new.yaml", result.stderr)
        self.assertFalse(self.output.exists())

    def test_unlisted_link_target_renames_and_deletions_select_links(self):
        self.commit("assets/target.json", "{}\n")
        base = self.commit("README.md", "[Target](assets/target.json)\n")
        for arguments in (
            ("mv", "assets/target.json", "assets/renamed.json"),
            ("rm", "assets/renamed.json"),
        ):
            with self.subTest(operation=arguments[0]):
                self.git(*arguments)
                self.git("commit", "--quiet", "-m", "Change an unlisted link target")
                head = self.git("rev-parse", "HEAD")
                result = self.select("pull_request", base, head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_selected({"links"})
                base = head

    def test_fork_cli_records_required_ai_validation_and_fails_the_result_gate(self):
        head = self.commit(".github/scripts/github_api.py", "Shared GitHub client change.\n")
        result = self.select("pull_request", self.initial, head, trusted_pr=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected(
            set(CHECKS) - {"static", "fixture_lifecycle", "generated_workflow_drift"},
            [".github/scripts/github_api.py"],
        )
        summary = Path(self.environment["GITHUB_STEP_SUMMARY"]).read_text()
        self.assertIn("Required PR checks will fail", summary)
        self.assertIn("normal workflow approval", summary)
        selected = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        arguments = [
            sys.executable, "-B", str(SCRIPT), "verify", "--selection-result", "success",
        ]
        for check in CHECKS:
            option = check.replace("_", "-")
            arguments += [
                f"--{option}", selected[check], f"--{option}-result",
                "success" if selected[check] == "true" and check not in {"advisory_review", "release_preparation"}
                else "skipped",
            ]
        result = subprocess.run(
            arguments, cwd=self.repository, env=self.environment,
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("maintainer-authorized run", result.stderr)

    def test_cli_accepts_a_verified_ai_proof_but_rejects_malformed_evidence(self):
        head = self.commit(".github/scripts/github_api.py", "Shared GitHub client change.\n")
        selected = self.select("pull_request", self.initial, head, trusted_pr=False)
        self.assertEqual(selected.returncode, 0, selected.stderr)
        selection = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        proof = self.directory / "proof.json"
        arguments = [
            sys.executable, "-B", str(SCRIPT), "verify", "--selection-result", "success",
            "--authorized-checks", str(proof),
        ]
        for check in CHECKS:
            option = check.replace("_", "-")
            arguments += [
                f"--{option}", selection[check], f"--{option}-result",
                "success" if selection[check] == "true" and check not in {"advisory_review", "release_preparation"}
                else "skipped",
            ]
        for document, expected in (
            ({"run_id": 101, "checks": ["advisory_review", "release_preparation"]}, 0),
            ({"run_id": True, "checks": ["advisory_review", "release_preparation"]}, 1),
            ({"run_id": 101, "checks": ["static"]}, 1),
            ({"run_id": 101, "checks": ["advisory_review", "advisory_review"]}, 1),
        ):
            with self.subTest(document=document):
                proof.write_text(json.dumps(document))
                result = subprocess.run(
                    arguments, cwd=self.repository, env=self.environment,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_initial_push_selects_all_push_checks_and_invalid_revisions_fail(self):
        result = self.select("push", "0" * 40, self.initial)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_selected({
            "static", "build", "interop", "workflow_lint", "workflow_components",
            "fixture_lifecycle", "generated_workflow_drift",
        }, lint_paths=None)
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
