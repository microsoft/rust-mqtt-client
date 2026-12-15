# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import redirect_stderr
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fork_validation as approval
from pr_checks import CHECKS, select_checks, verify_checks


REPOSITORY = "owner/repository"
HEAD, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40


class ForkValidationTests(unittest.TestCase):
    def setUp(self):
        self.pull = {
            "number": 17, "state": "open", "mergeable": True, "changed_files": 1,
            "created_at": "2026-12-01T09:00:00Z",
            "merge_commit_sha": MERGE,
            "head": {"sha": HEAD, "ref": "contribution", "repo": {"id": 77}},
            "base": {"sha": BASE, "repo": {"id": 42, "full_name": REPOSITORY}},
        }
        self.comment = {
            "id": 29, "body": f"/ok-to-test {HEAD}",
            "issue_url": f"https://api.github.com/repos/{REPOSITORY}/issues/17",
            "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T10:00:00Z",
            "user": {"id": 7, "login": "maintainer"},
        }
        self.event = {
            "repository": {"full_name": REPOSITORY, "default_branch": "main"},
            "action": "created", "issue": {"number": 17, "pull_request": {}},
            "comment": deepcopy(self.comment), "sender": {"id": 7},
        }
        self.branch = approval.validation_branch(17, HEAD, BASE, 29)
        self.run = {
            "id": 101, "workflow_id": 19, "path": ".github/workflows/approved-fork-ai-validation.yaml",
            "head_branch": self.branch, "head_sha": MERGE, "event": "workflow_dispatch",
            "repository": {"id": 42}, "head_repository": {"id": 42},
            "actor": {"login": "github-actions[bot]"},
            "created_at": "2026-12-01T10:01:00Z", "status": "completed", "conclusion": "success",
        }
        self.jobs = [
            {"id": index, "name": name, "conclusion": "success"}
            for index, name in enumerate((
                "Validate maintainer authorization", "Verify results",
                *(f"{CHECKS[check]} / {phase}" for check, phases in approval.AI_JOBS.items() for phase in phases),
            ), 1)
        ]
        self.jobs += [
            {"id": 40 + index, "name": f"Release preparation / {name}", "conclusion": "skipped"}
            for index, name in enumerate(("tags", "write_release_notes"))
        ]
        self.sources = [{
            "id": 202, "status": "completed", "head_repository": {"id": 77},
            "repository": {"id": 42, "full_name": REPOSITORY}, "conclusion": "failure",
            "head_sha": HEAD, "head_branch": "contribution", "path": ".github/workflows/pr.yaml",
            "workflow_id": 9, "event": "pull_request", "pull_requests": [{"number": 17}],
        }]
        self.source_jobs = [{
            "id": 303, "run_id": 202, "name": "Required PR checks", "conclusion": "failure",
            "started_at": "2026-12-01T10:01:30Z",
            "steps": [{"name": f"{approval.GATE_BASE_STEP}{BASE}"}],
        }]
        self.results = [{
            "context": f"{approval.RESULT_CONTEXT} #17", "state": "success",
            "creator": {"login": "github-actions[bot]"},
            "target_url": f"https://github.com/{REPOSITORY}/actions/runs/101",
            "created_at": "2026-12-01T10:02:00Z",
        }]
        self.files = [{"filename": ".github/scripts/github_api.py"}]
        self.permission = "write"
        self.parents = [BASE, HEAD]
        self.comparison_status = "ahead"
        self.refs = []
        self.mutations = []
        self.dispatch_response = {"workflow_run_id": 101}
        self.status_created_at = "2026-12-01T10:02:00Z"
        self.api_patch = patch.object(approval, "api", side_effect=self.api)
        self.items_patch = patch.object(approval, "items", side_effect=self.items)
        self.api_patch.start()
        self.items_patch.start()
        self.addCleanup(self.api_patch.stop)
        self.addCleanup(self.items_patch.stop)
        self.stdout = io.StringIO()
        output = patch("sys.stdout", new=self.stdout)
        output.start()
        self.addCleanup(output.stop)
        errors = patch("sys.stderr", new=io.StringIO())
        errors.start()
        self.addCleanup(errors.stop)
        environment = patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""})
        environment.start()
        self.addCleanup(environment.stop)

    def api(self, repository, endpoint, method="GET", payload=None):
        self.assertEqual(repository, REPOSITORY)
        if method != "GET":
            self.mutations.append((endpoint, method, payload))
            if endpoint == "git/refs":
                self.refs.append({"ref": payload["ref"], "object": {"sha": payload["sha"]}})
            if endpoint == "actions/workflows/approved-fork-ai-validation.yaml/dispatches":
                return deepcopy(self.dispatch_response)
            if endpoint == f"statuses/{HEAD}":
                result = {
                    **payload, "creator": {"login": "github-actions[bot]"},
                    "created_at": self.status_created_at,
                }
                self.results.insert(0, result)
                return deepcopy(result)
            return None
        if endpoint == "pulls/17":
            return deepcopy(self.pull)
        if endpoint == f"git/commits/{MERGE}":
            return {"parents": [{"sha": sha} for sha in self.parents]}
        if endpoint == "issues/comments/29":
            return deepcopy(self.comment)
        if endpoint == "collaborators/maintainer/permission":
            return {"permission": self.permission}
        if endpoint == "actions/workflows/pr.yaml":
            return {"id": 9}
        if endpoint == "actions/workflows/approved-fork-ai-validation.yaml":
            return {"id": 19}
        if endpoint == "actions/runs/101":
            return deepcopy(self.run)
        if endpoint == "actions/runs/202":
            return deepcopy(self.sources[0])
        if endpoint == "actions/jobs/303":
            return {**self.source_jobs[0], "run_id": 202}
        if endpoint.startswith(f"compare/{BASE}..."):
            return {"status": self.comparison_status, "merge_base_commit": {"sha": BASE}}
        if endpoint.startswith("git/matching-refs/heads/ci-approved/"):
            return deepcopy(self.refs)
        self.fail(f"Unexpected API read: {endpoint}")

    def items(self, repository, endpoint, key=None, **query):
        self.assertEqual(repository, REPOSITORY)
        if endpoint == "pulls/17/files":
            return deepcopy(self.files)
        if endpoint == "actions/runs/101/jobs":
            return deepcopy(self.jobs)
        if endpoint == "actions/runs/202/jobs":
            return deepcopy(self.source_jobs)
        if endpoint == f"commits/{HEAD}/pulls":
            return [deepcopy(self.pull)]
        if endpoint == f"commits/{HEAD}/statuses":
            return deepcopy(self.results)
        if endpoint == f"commits/{HEAD}/check-runs":
            return [
                {
                    "app": {"slug": "github-actions"}, "conclusion": job["conclusion"],
                    "details_url": f"https://github.com/{REPOSITORY}/actions/runs/202/job/{job['id']}",
                }
                for job in self.source_jobs if job["name"] == "Required PR checks"
            ]
        self.fail(f"Unexpected paginated read: {endpoint}")

    def test_approval_promotes_only_the_exact_merge_and_dispatches_no_publishing_workflow(self):
        self.results = []
        approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations[0], (
            "git/refs", "POST", {"ref": f"refs/heads/{self.branch}", "sha": MERGE},
        ))
        self.assertEqual(self.mutations[1], (
            "actions/workflows/approved-fork-ai-validation.yaml/dispatches", "POST", {
                "ref": self.branch,
                "return_run_details": True,
                "inputs": {
                    "fork_pr": "17", "approved_head": HEAD, "approved_base": BASE,
                    "approval_comment": "29",
                },
            },
        ))
        self.assertEqual(self.mutations[2][0], f"statuses/{HEAD}")
        self.assertEqual(self.mutations[2][2]["state"], "pending")
        self.assertEqual(self.mutations[2][2]["target_url"], self.results[0]["target_url"])
        self.assertEqual(self.mutations[3][0], "issues/17/comments")
        self.assertEqual(len(self.mutations), 4)

    def test_dispatch_must_return_a_native_run_id_before_publishing_progress(self):
        self.results = []
        self.dispatch_response = None
        with self.assertRaisesRegex(ValueError, "dispatched validation run ID"):
            approval.authorize(REPOSITORY, self.event)
        self.assertFalse(any(
            endpoint.startswith(("statuses/", "issues/")) for endpoint, _, _ in self.mutations
        ))

    def test_permission_and_exact_commit_are_checked_before_any_writes(self):
        for permission in ("read", "triage", "none"):
            with self.subTest(permission=permission):
                self.permission = permission
                with self.assertRaisesRegex(ValueError, "write access"):
                    approval.authorize(REPOSITORY, self.event)
        self.permission = "write"
        self.pull["head"]["sha"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "stale"):
            approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations, [])

    def test_edited_or_reused_comments_and_spoofed_senders_do_not_authorize_runs(self):
        for field, value, message in (
            ("updated_at", "2026-12-01T11:00:00Z", "Edited"),
            ("issue_url", f"https://api.github.com/repos/{REPOSITORY}/issues/18", "another PR"),
            ("body", f"/ok-to-test {'d' * 40}", "exact head"),
        ):
            previous = self.comment[field]
            with self.subTest(field=field):
                self.comment[field] = value
                with self.assertRaisesRegex(ValueError, message):
                    approval.authorize(REPOSITORY, self.event)
            self.comment[field] = previous
        self.event["sender"]["id"] = 8
        with self.assertRaisesRegex(ValueError, "did not author"):
            approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations, [])

    def test_only_a_complete_unambiguous_command_is_accepted(self):
        for command in (
            "/ok-to-test", "/ok-to-test main", f"/ok-to-test {HEAD}; echo bad",
            f"/ok-to-test {HEAD}\nmore commands", f"/ok-to-test {HEAD.upper()}",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.event["comment"]["body"] = command
                approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations, [])

    def test_dry_runs_do_not_create_branches_comments_or_dispatches(self):
        self.pull["head"]["repo"]["id"] = 42
        approval.authorize(REPOSITORY, self.event, dry_run=True)
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.refs, [])
        with self.assertRaisesRegex(ValueError, "already have"):
            approval.authorize(REPOSITORY, self.event)

    def test_merge_parent_and_complete_file_inventories_are_required(self):
        self.parents = [BASE, "d" * 40]
        with self.assertRaisesRegex(ValueError, "test merge"):
            approval.authorize(REPOSITORY, self.event)
        self.parents = [BASE, HEAD]
        self.pull["changed_files"] = 2
        with self.assertRaisesRegex(ValueError, "inventory is incomplete"):
            approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations, [])

    def test_merge_readiness_is_refetched_even_with_a_cached_sha(self):
        for merge in (None, MERGE):
            with self.subTest(merge=merge):
                self.pull.update(mergeable=None, merge_commit_sha=merge)

                def finish_merge(_):
                    self.pull.update(mergeable=True, merge_commit_sha=MERGE)

                with patch.object(approval.time, "sleep", side_effect=finish_merge) as sleep:
                    pull = approval.pull_snapshot(REPOSITORY, 17, HEAD, BASE)
                self.assertIs(pull["mergeable"], True)
                sleep.assert_called_once_with(2)
        self.assertEqual(self.mutations, [])

    def test_pending_merge_is_bounded_and_conflicts_do_not_use_a_null_sha(self):
        self.pull.update(mergeable=None, merge_commit_sha=None)
        with patch.object(approval.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "still computing.*retry"):
                approval.authorize(REPOSITORY, self.event)
        self.assertEqual(sleep.call_count, 4)
        self.pull["mergeable"] = False
        with self.assertRaisesRegex(ValueError, "merge conflicts"):
            approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations, [])

    def test_both_sides_of_renames_select_the_original_authenticated_requirement(self):
        self.files = [{
            "filename": "doc/archived.txt", "previous_filename": ".github/scripts/prepare_release.py",
        }]
        self.assertEqual(approval.required_ai(REPOSITORY, self.pull), ["release_preparation"])

    def test_native_stack_merge_base_must_contain_the_exact_approved_target(self):
        self.parents = ["d" * 40, HEAD]
        approval.pull_snapshot(REPOSITORY, 17, HEAD, BASE)
        self.comparison_status = "diverged"
        with self.assertRaisesRegex(ValueError, "does not contain"):
            approval.pull_snapshot(REPOSITORY, 17, HEAD, BASE)
        self.assertEqual(self.mutations, [])

    def test_existing_approval_refs_are_never_moved(self):
        self.refs = [{"ref": f"refs/heads/{self.branch}", "object": {"sha": "d" * 40}}]
        with self.assertRaisesRegex(ValueError, "will not be moved"):
            approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations, [])
        self.refs[0]["object"]["sha"] = MERGE
        approval.authorize(REPOSITORY, self.event)
        self.assertFalse(any(endpoint == "git/refs" for endpoint, _, _ in self.mutations))

    def test_dispatch_requires_matching_approval_ref_and_real_merge_snapshot(self):
        event = {"inputs": {
            "fork_pr": "17", "approved_head": HEAD, "approved_base": BASE, "approval_comment": "29",
        }}
        approval.validate_dispatch(REPOSITORY, event, MERGE, f"refs/heads/{self.branch}")
        for sha, ref in ((HEAD, f"refs/heads/{self.branch}"), (MERGE, "refs/heads/main")):
            with self.subTest(sha=sha, ref=ref), self.assertRaises(ValueError):
                approval.validate_dispatch(REPOSITORY, event, sha, ref)
        self.assertEqual(self.mutations, [])

    def test_cli_dispatch_selects_only_required_ai_jobs_after_validating_the_snapshot(self):
        for path, selected in (
            (".github/scripts/github_api.py", {
                "advisory_review": "true", "release_preparation": "true",
            }),
            (".github/scripts/review_advisories.py", {
                "advisory_review": "true", "release_preparation": "false",
            }),
            (".github/scripts/prepare_release.py", {
                "advisory_review": "false", "release_preparation": "true",
            }),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as directory:
                self.files = [{"filename": path}]
                event = Path(directory) / "event.json"
                output = Path(directory) / "output"
                event.write_text(json.dumps({"inputs": {
                    "fork_pr": "17", "approved_head": HEAD,
                    "approved_base": BASE, "approval_comment": "29",
                }}))
                with patch.dict(os.environ, {
                    "GITHUB_SHA": MERGE, "GITHUB_REF": f"refs/heads/{self.branch}",
                }), patch("sys.argv", [
                    "fork_validation.py", "dispatch", "--repository", REPOSITORY,
                    "--event", str(event), "--output", str(output),
                ]):
                    self.assertEqual(approval.main(), 0)
                self.assertEqual(
                    dict(line.split("=", 1) for line in output.read_text().splitlines()),
                    selected,
                )
        self.assertEqual(self.mutations, [])

    def test_cli_dispatch_does_not_select_jobs_for_an_invalid_ref_or_no_ai_requirement(self):
        for ref, path, message in (
            ("refs/heads/main", ".github/scripts/github_api.py", "approved PR snapshot"),
            (f"refs/heads/{self.branch}", "doc/development.md", "does not require"),
        ):
            with self.subTest(ref=ref, path=path), tempfile.TemporaryDirectory() as directory:
                self.files = [{"filename": path}]
                event = Path(directory) / "event.json"
                output = Path(directory) / "output"
                event.write_text(json.dumps({"inputs": {
                    "fork_pr": "17", "approved_head": HEAD,
                    "approved_base": BASE, "approval_comment": "29",
                }}))
                errors = io.StringIO()
                with patch.dict(os.environ, {
                    "GITHUB_SHA": MERGE, "GITHUB_REF": ref,
                }), patch("sys.argv", [
                    "fork_validation.py", "dispatch", "--repository", REPOSITORY,
                    "--event", str(event), "--output", str(output),
                ]), redirect_stderr(errors):
                    self.assertEqual(approval.main(), 1)
                self.assertIn(message, errors.getvalue())
                self.assertFalse(output.exists())
        self.assertEqual(self.mutations, [])

    def test_evidence_is_read_only_and_requires_all_selected_real_ai_jobs(self):
        self.assertEqual(approval.evidence(REPOSITORY, 17, HEAD, BASE), {
            "run_id": 101, "checks": ["advisory_review", "release_preparation"],
        })
        for job in (item for item in self.jobs if item["conclusion"] == "success"):
            with self.subTest(name=job["name"]):
                job["conclusion"] = "skipped"
                with self.assertRaisesRegex(approval.AuthorizationError, "expected success, got skipped"):
                    approval.evidence(REPOSITORY, 17, HEAD, BASE)
                job["conclusion"] = "success"
        self.assertEqual(self.mutations, [])

    def test_successful_runs_that_execute_production_release_jobs_are_rejected(self):
        for name in ("tags", "write_release_notes"):
            job = next(item for item in self.jobs if item["name"].endswith(f" / {name}"))
            job["conclusion"] = "success"
            with self.subTest(name=name), self.assertRaisesRegex(
                approval.AuthorizationError, "expected skipped, got success",
            ):
                approval.verify_run(REPOSITORY, self.run)
            job["conclusion"] = "skipped"
        self.assertEqual(self.mutations, [])

    def test_skipped_writer_must_be_unique_and_belong_to_the_release_caller(self):
        writer = next(job for job in self.jobs if job["name"].endswith(" / tags"))
        self.jobs.remove(writer)
        self.jobs.append({**writer, "id": 98, "name": "Unrelated workflow / tags"})
        with self.assertRaisesRegex(approval.AuthorizationError, "tags.*found 0"):
            approval.verify_run(REPOSITORY, self.run)
        self.jobs.extend([writer, {**writer, "id": 99}])
        with self.assertRaisesRegex(approval.AuthorizationError, "tags.*found 2"):
            approval.verify_run(REPOSITORY, self.run)
        self.assertEqual(self.mutations, [])

    def test_replaying_a_comment_cannot_authorize_a_different_base(self):
        previous = approval.validation_branch(17, HEAD, "d" * 40, 29)
        self.refs = [{"ref": f"refs/heads/{previous}", "object": {"sha": MERGE}}]
        with self.assertRaisesRegex(ValueError, "already approved another base"):
            approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.mutations, [])

    def test_unrelated_or_unsuccessful_runs_cannot_supply_authorization(self):
        for field, value in (
            ("head_sha", "d" * 40), ("actor", {"login": "contributor"}),
            ("repository", {"id": 77}), ("head_repository", {"id": 77}),
            ("path", ".github/workflows/fake.yaml"), ("workflow_id", 10),
            ("path", ".github/workflows/pr.yaml"), ("workflow_id", 9),
            ("created_at", "2026-12-01T09:00:00Z"),
            ("conclusion", "failure"), ("status", "in_progress"),
        ):
            previous = self.run[field]
            with self.subTest(field=field):
                self.run[field] = value
                with self.assertRaises(ValueError):
                    approval.verify_run(REPOSITORY, self.run)
            self.run[field] = previous
        self.results = []
        with self.assertRaisesRegex(ValueError, f"/ok-to-test {HEAD}"):
            approval.evidence(REPOSITORY, 17, HEAD, BASE)
        self.assertEqual(self.mutations, [])

    def test_a_green_status_is_only_a_pointer_and_cannot_replace_successful_native_jobs(self):
        self.run["conclusion"] = "failure"
        with self.assertRaisesRegex(ValueError, "must finish successfully"):
            approval.evidence(REPOSITORY, 17, HEAD, BASE)
        self.run["conclusion"] = "success"
        self.results[0]["target_url"] = "https://example.invalid/fake-success"
        with self.assertRaisesRegex(ValueError, "native validation run"):
            approval.evidence(REPOSITORY, 17, HEAD, BASE)
        self.results[0]["creator"]["login"] = "contributor"
        with self.assertRaisesRegex(ValueError, "no successful maintainer-authorized run"):
            approval.evidence(REPOSITORY, 17, HEAD, BASE)
        self.assertEqual(self.mutations, [])

    def test_a_successful_native_run_for_another_pr_cannot_satisfy_this_gate(self):
        other = {**self.pull, "number": 18}
        with patch.object(approval, "verify_run", return_value=(other, ["advisory_review"])):
            with self.assertRaisesRegex(ValueError, "another PR snapshot"):
                approval.evidence(REPOSITORY, 17, HEAD, BASE)
        self.assertEqual(self.mutations, [])

    def test_a_new_head_base_or_revoked_maintainer_access_invalidates_old_results(self):
        for side in ("head", "base"):
            original = self.pull[side]["sha"]
            with self.subTest(side=side):
                self.pull[side]["sha"] = "d" * 40
                with self.assertRaisesRegex(ValueError, "stale"):
                    approval.evidence(REPOSITORY, 17, HEAD, BASE)
            self.pull[side]["sha"] = original
        self.permission = "read"
        with self.assertRaisesRegex(ValueError, "write access"):
            approval.evidence(REPOSITORY, 17, HEAD, BASE)
        self.assertEqual(self.mutations, [])

    def test_completion_retries_only_the_failed_original_gate_after_proven_success(self):
        self.source_jobs.append({"id": 304, "name": "Source static checks", "conclusion": "failure"})
        approval.complete(REPOSITORY, 101)
        self.assertEqual([endpoint for endpoint, _, _ in self.mutations], [
            f"statuses/{HEAD}", "actions/jobs/303/rerun", "issues/17/comments",
        ])

    def test_completion_waits_for_the_approved_run_before_publishing_proof(self):
        self.run.update(status="in_progress", conclusion=None)

        def finish_run(_):
            self.assertEqual(self.mutations, [])
            self.run.update(status="completed", conclusion="success")

        with patch.object(approval.time, "sleep", side_effect=finish_run) as sleep:
            approval.complete(REPOSITORY, 101)
        sleep.assert_called_once_with(2)
        self.assertEqual([endpoint for endpoint, _, _ in self.mutations], [
            f"statuses/{HEAD}", "actions/jobs/303/rerun", "issues/17/comments",
        ])

    def test_completion_wait_is_bounded_and_never_publishes_pending_proof(self):
        self.run.update(status="in_progress", conclusion=None)
        with patch.object(approval.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "still running.*completion workflow"):
                approval.complete(REPOSITORY, 101)
        self.assertEqual(sleep.call_count, 29)
        self.assertEqual(self.mutations, [])

    def test_stale_base_evidence_requires_a_fresh_pr_event(self):
        self.pull["base"]["sha"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "fresh PR run"):
            approval.evidence(REPOSITORY, 17, HEAD, BASE)
        self.assertEqual(self.mutations, [])

    def test_completion_does_not_retry_a_stale_or_unverifiable_event_base(self):
        for steps in (
            [{"name": f"{approval.GATE_BASE_STEP}{'d' * 40}"}],
            [],
            [{"name": f"{approval.GATE_BASE_STEP}{BASE}"}] * 2,
            [{"name": f"{approval.GATE_BASE_STEP}invalid"}],
        ):
            with self.subTest(steps=steps):
                self.source_jobs[0]["steps"] = steps
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    approval.complete(REPOSITORY, 202)
                self.assertIn("fresh PR run", output.getvalue())
                self.assertEqual(self.mutations, [])

    def test_completion_dry_runs_do_not_post_comments_or_re_request_jobs(self):
        approval.complete(REPOSITORY, 101, dry_run=True)
        approval.complete(REPOSITORY, 202, dry_run=True)
        self.run["conclusion"] = "failure"
        with self.assertRaisesRegex(ValueError, "did not succeed"):
            approval.complete(REPOSITORY, 101, dry_run=True)
        self.assertEqual(self.mutations, [])

    def test_original_completion_reconciles_a_gate_failed_while_the_run_was_active(self):
        self.sources[0]["status"] = "in_progress"
        approval.complete(REPOSITORY, 101)
        self.assertFalse(any(endpoint.endswith("/rerun") for endpoint, _, _ in self.mutations))
        self.sources[0]["status"] = "completed"
        self.mutations.clear()
        approval.complete(REPOSITORY, 202)
        self.assertEqual(
            [endpoint for endpoint, _, _ in self.mutations], ["actions/jobs/303/rerun"],
        )
        self.source_jobs[0]["started_at"] = "2026-12-01T10:03:00Z"
        self.mutations.clear()
        approval.complete(REPOSITORY, 202)
        self.assertEqual(self.mutations, [])

    def test_original_completion_catches_a_failure_after_the_approved_scan(self):
        self.source_jobs[0]["conclusion"] = None
        approval.complete(REPOSITORY, 101)
        self.assertFalse(any(endpoint.endswith("/rerun") for endpoint, _, _ in self.mutations))
        self.source_jobs[0]["conclusion"] = "failure"
        self.mutations.clear()
        approval.complete(REPOSITORY, 202)
        self.assertEqual(
            [endpoint for endpoint, _, _ in self.mutations], ["actions/jobs/303/rerun"],
        )

    def test_original_completion_before_approval_stays_blocked_with_fork_association_fallback(self):
        self.results = []
        self.sources[0]["pull_requests"] = []
        approval.complete(REPOSITORY, 202)
        self.assertEqual([endpoint for endpoint, _, _ in self.mutations], [f"statuses/{HEAD}"])
        self.assertEqual(self.results[0]["state"], "pending")
        self.assertIn("/ok-to-test", self.results[0]["description"])
        self.mutations.clear()
        approval.complete(REPOSITORY, 101)
        self.assertEqual([endpoint for endpoint, _, _ in self.mutations], [
            f"statuses/{HEAD}", "actions/jobs/303/rerun", "issues/17/comments",
        ])

    def test_original_completion_ignores_same_repository_and_rejects_other_workflows(self):
        self.sources[0]["head_repository"]["id"] = 42
        approval.complete(REPOSITORY, 202)
        self.assertEqual(self.mutations, [])
        self.sources[0]["head_repository"]["id"] = 77
        self.sources[0]["path"] = ".github/workflows/other.yaml"
        with self.assertRaisesRegex(ValueError, "PR coordinator"):
            approval.complete(REPOSITORY, 202)
        self.assertEqual(self.mutations, [])

    def test_approval_dispatch_completion_and_original_gate_share_the_same_snapshot(self):
        self.results = []
        self.files.append({"filename": "Makefile"})
        self.pull["changed_files"] = len(self.files)
        approval.authorize(REPOSITORY, self.event)
        dispatch = next(
            payload for endpoint, _, payload in self.mutations if endpoint.endswith("/dispatches")
        )
        approval.validate_dispatch(
            REPOSITORY, {"inputs": dispatch["inputs"]},
            self.refs[0]["object"]["sha"], f"refs/heads/{dispatch['ref']}",
        )
        approval.complete(REPOSITORY, self.run["id"])
        proof = approval.evidence(REPOSITORY, 17, HEAD, BASE)
        selected = select_checks([entry["filename"] for entry in self.files])
        results = {
            check: "success" if selected[check] and check not in approval.AI_JOBS else "skipped"
            for check in CHECKS
        }
        selection = {check: str(selected[check]).lower() for check in CHECKS}
        verify_checks("success", selection, results, authorized_checks=proof["checks"])
        for check in ("workflow_lint", "workflow_components", "fixture_lifecycle", "generated_workflow_drift"):
            with self.subTest(check=check), self.assertRaisesRegex(ValueError, "did not match"):
                verify_checks(
                    "success", selection, {**results, check: "skipped"}, authorized_checks=proof["checks"],
                )
        self.assertTrue(all(
            endpoint.startswith(("git/refs", "actions/workflows/", "actions/jobs/", "issues/", "statuses/"))
            for endpoint, _, _ in self.mutations
        ))

    def test_failed_validation_never_retries_or_marks_the_original_gate_successful(self):
        self.run["conclusion"] = "failure"
        with self.assertRaisesRegex(ValueError, "did not succeed"):
            approval.complete(REPOSITORY, 101)
        self.assertEqual(
            [endpoint for endpoint, _, _ in self.mutations],
            [f"statuses/{HEAD}", "issues/17/comments"],
        )
        self.assertIn("remains blocked", self.mutations[-1][2]["body"])

    def test_completion_never_retries_another_fork_or_a_still_running_gate(self):
        original = self.sources[0]
        for changes in (
            {"head_repository": {"id": 99}},
            {"status": "in_progress"}, {"head_sha": "d" * 40},
            {"pull_requests": [{"number": 18}]},
        ):
            with self.subTest(changes=changes):
                self.sources = [{**original, **changes}]
                self.mutations.clear()
                self.results = []
                approval.complete(REPOSITORY, 101)
                self.assertEqual(
                    [endpoint for endpoint, _, _ in self.mutations],
                    [f"statuses/{HEAD}", "issues/17/comments"],
                )

    def test_progress_transitions_are_idempotent_and_preserve_the_proof_publication_time(self):
        self.results = []
        self.run.update(status="in_progress", conclusion=None)
        approval.complete(REPOSITORY, 202)
        count = len(self.mutations)
        approval.complete(REPOSITORY, 202)
        self.assertEqual(len(self.mutations), count)

        approval.authorize(REPOSITORY, self.event)
        self.assertEqual(self.results[0]["state"], "pending")
        self.assertIn("awaiting", self.results[0]["description"])
        self.assertTrue(self.results[0]["target_url"].endswith("/101"))
        self.run.update(status="completed", conclusion="failure")
        with self.assertRaisesRegex(ValueError, "did not succeed"):
            approval.complete(REPOSITORY, 101)
        self.assertEqual(self.results[0]["state"], "failure")
        count = len(self.mutations)
        with self.assertRaises(ValueError):
            approval.complete(REPOSITORY, 101)
        self.assertEqual(len(self.mutations), count)

        self.run["conclusion"] = "success"
        approval.complete(REPOSITORY, 101)
        self.assertEqual(self.results[0]["state"], "success")
        count = len(self.mutations)
        self.source_jobs[0]["started_at"] = "2026-12-01T10:03:00Z"
        self.status_created_at = "2026-12-01T10:04:00Z"
        approval.complete(REPOSITORY, 101)
        self.assertEqual(len(self.mutations), count)
        self.assertEqual(self.results[0]["created_at"], "2026-12-01T10:02:00Z")

    def test_progress_does_not_replace_existing_verified_success_for_the_snapshot(self):
        for state in ("pending", "failure"):
            with self.subTest(state=state):
                result, changed = approval.publish_result_status(
                    REPOSITORY, self.pull, state, "Another validation attempt",
                    f"https://github.com/{REPOSITORY}/actions/runs/999",
                )
                self.assertFalse(changed)
                self.assertEqual(result["state"], "success")
        self.assertEqual(self.mutations, [])

    def test_missing_approval_has_an_actionable_gate_annotation_and_summary(self):
        self.results = []
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                with self.assertRaisesRegex(ValueError, f"/ok-to-test {HEAD}"):
                    approval.evidence(REPOSITORY, 17, HEAD, BASE)
            text = summary.read_text()
        self.assertIn(f"/ok-to-test {HEAD}", text)
        self.assertIn("Advisory risk review, Release preparation", text)
        self.assertIn("skipped by design, not optional", text)
        self.assertIn("::error title=AI checks need maintainer /ok-to-test::", self.stdout.getvalue())
        self.assertEqual(self.mutations, [])

    def test_verified_ai_results_get_a_passing_summary_without_replacing_ordinary_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                result = approval.evidence(REPOSITORY, 17, HEAD, BASE)
            text = summary.read_text()
        self.assertEqual(set(result), {"run_id", "checks"})
        self.assertIn("AI checks passed", text)
        self.assertIn("every ordinary selected validator must still pass", text)
        self.assertIn(f"https://github.com/{REPOSITORY}/actions/runs/101", text)
        self.assertNotIn("::error", self.stdout.getvalue())
        self.assertEqual(self.mutations, [])

    def test_original_stale_run_reports_the_snapshot_problem_without_retry_or_repeated_updates(self):
        self.results = []
        self.source_jobs[0]["steps"] = [{"name": f"{approval.GATE_BASE_STEP}{'d' * 40}"}]
        approval.complete(REPOSITORY, 202)
        self.assertEqual(self.results[0]["state"], "pending")
        self.assertIn("snapshot changed", self.results[0]["description"])
        self.assertEqual([endpoint for endpoint, _, _ in self.mutations], [f"statuses/{HEAD}"])
        approval.complete(REPOSITORY, 202)
        self.assertEqual(len(self.mutations), 1)

    def test_gate_distinguishes_waiting_failed_and_unpublished_success_without_accepting_status(self):
        self.results[0]["state"] = "pending"
        for status, conclusion, expected in (
            ("in_progress", None, "Authorized; awaiting AI check results"),
            ("completed", "failure", "Approved AI checks failed"),
            ("completed", "success", "AI checks finished; verifying results"),
        ):
            with self.subTest(status=status, conclusion=conclusion), tempfile.TemporaryDirectory() as directory:
                self.run.update(status=status, conclusion=conclusion)
                summary = Path(directory) / "summary"
                with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                    with self.assertRaises(ValueError):
                        approval.evidence(REPOSITORY, 17, HEAD, BASE)
                text = summary.read_text()
                self.assertIn(expected, text)
                self.assertIn(f"https://github.com/{REPOSITORY}/actions/runs/101", text)
                self.assertNotIn("A maintainer can authorize this revision", text)
        self.assertEqual(self.mutations, [])

    def test_stale_snapshot_reports_fresh_run_instructions_and_read_errors_are_not_approval_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            self.pull["base"]["sha"] = "d" * 40
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                with self.assertRaisesRegex(ValueError, "stale"):
                    approval.evidence(REPOSITORY, 17, HEAD, BASE)
            self.assertIn("fresh PR run", summary.read_text())
            self.assertNotIn(f"```text\n/ok-to-test {HEAD}", summary.read_text())

            summary.unlink()
            self.pull["base"]["sha"] = BASE
            self.stdout.seek(0)
            self.stdout.truncate()
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), \
                 patch.object(approval, "api", side_effect=RuntimeError("GitHub down\n::notice::unsafe <script>")):
                with self.assertRaisesRegex(RuntimeError, "GitHub down"):
                    approval.evidence(REPOSITORY, 17, HEAD, BASE)
            self.assertIn("Cannot verify AI authorization", summary.read_text())
            self.assertIn("&lt;script&gt;", summary.read_text())
            self.assertIn("%0A::notice::unsafe", self.stdout.getvalue())
            self.assertNotIn("\n::notice::unsafe", self.stdout.getvalue())
        self.assertEqual(self.mutations, [])

    def test_cli_forces_no_writes_when_invoked_by_a_pr(self):
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps(self.event))
            with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}), patch("sys.argv", [
                "fork_validation.py", "authorize", "--repository", REPOSITORY,
                "--event", str(event), "--dry-run", "false",
            ]):
                self.assertEqual(approval.main(), 0)
        self.assertEqual(self.mutations, [])

    def test_cli_completion_rejects_non_controller_events(self):
        errors = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}), patch("sys.argv", [
            "fork_validation.py", "complete", "--repository", REPOSITORY, "--run-id", "101",
        ]), redirect_stderr(errors):
            self.assertEqual(approval.main(), 1)
        self.assertIn("trusted completion handler", errors.getvalue())
        self.assertEqual(self.mutations, [])

    def test_cli_completion_binds_both_protected_event_routes(self):
        for event_name, payload in (
            ("workflow_dispatch", {"inputs": {"completion_run_id": "101"}}),
            ("workflow_run", {"workflow_run": {"id": 101}}),
        ):
            for rejection in (None, "run", "repository", "ref"):
                with self.subTest(event=event_name, rejection=rejection), tempfile.TemporaryDirectory() as directory:
                    event = {
                        "repository": {"full_name": REPOSITORY, "default_branch": "main"},
                        **payload,
                    }
                    if rejection == "repository":
                        event["repository"]["full_name"] = "other/repository"
                    event_file = Path(directory) / "event.json"
                    event_file.write_text(json.dumps(event))
                    errors = io.StringIO()
                    with patch.dict(os.environ, {
                        "GITHUB_EVENT_NAME": event_name,
                        "GITHUB_EVENT_PATH": str(event_file),
                        "GITHUB_REF": "refs/heads/untrusted" if rejection == "ref" else "refs/heads/main",
                    }), patch("sys.argv", [
                        "fork_validation.py", "complete", "--repository", REPOSITORY,
                        "--run-id", "102" if rejection == "run" else "101", "--dry-run", "false",
                    ]), patch.object(approval, "complete") as complete, redirect_stderr(errors):
                        self.assertEqual(approval.main(), int(rejection is not None))
                    if rejection is None:
                        complete.assert_called_once_with(REPOSITORY, 101, dry_run=False)
                    else:
                        complete.assert_not_called()
                        self.assertIn("trusted default-branch completion event", errors.getvalue())
        self.assertEqual(self.mutations, [])


if __name__ == "__main__":
    unittest.main()
