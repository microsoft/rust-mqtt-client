# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import redirect_stderr, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from threading import Barrier, Lock
import unittest
from unittest.mock import Mock, patch

import github_api
from issue_reporting import (
    annotate_failure, ensure_labels, issue_comments, publish_changed_failure, update_issue_metadata,
)
import report_workflow_failure as workflow


IDENTITY = "workflow:test"


def issue(body, state="open"):
    return {
        "id": 1, "number": 1, "created_at": "2026-01-01T00:00:00Z",
        "user": {"login": "github-actions[bot]"}, "state": state,
        "title": "Workflow failed", "body": body,
    }


class IssueCommentTests(unittest.TestCase):
    def test_paginated_comments_preserve_latest_data_for_duplicate_ids(self):
        first = {"id": 1, "body": "original"}
        second = {"id": 2, "body": "second"}
        updated = {**first, "body": "updated"}
        third = {"id": 3, "body": "third"}
        github = Mock(return_value=json.dumps([[first, second], [updated, third]]))

        self.assertEqual(
            issue_comments(github, "owner/repository", 42),
            [updated, second, third],
        )
        github.assert_called_once_with(
            "api", "--method", "GET", "--paginate", "--slurp",
            "repos/owner/repository/issues/42/comments", "-f", "per_page=100",
        )


class FailureCommentTests(unittest.TestCase):
    def publish(self, current, comments, evidence, github, **options):
        with redirect_stdout(io.StringIO()):
            return publish_changed_failure(
                github, "owner/repository", current, comments,
                identity=IDENTITY, evidence=evidence, body="Changed report", **options,
            )

    def test_unchanged_evidence_does_not_post_for_another_run(self):
        current = issue(annotate_failure("Run: first", IDENTITY, {"test": "failed"}))
        github = Mock(return_value="[[]]")
        self.assertFalse(self.publish(current, [], {"test": "failed"}, github))
        self.assertFalse(any(
            call.args[:3] == ("api", "--method", "POST") for call in github.call_args_list
        ))

    def test_latest_state_not_any_historical_match_controls_reporting(self):
        current = issue(annotate_failure("Initial", IDENTITY, ["first"]))
        comments = [
            {**current, "id": 3, "created_at": "2026-01-03T00:00:00Z",
             "body": annotate_failure("Latest", IDENTITY, ["first"])},
            {**current, "id": 2, "created_at": "2026-01-02T00:00:00Z",
             "body": annotate_failure("Older", IDENTITY, ["second"])},
        ]
        github = Mock(return_value="[[]]")
        self.assertTrue(self.publish(current, comments, ["second"], github))
        self.assertEqual(sum(
            call.args[:3] == ("api", "--method", "POST") for call in github.call_args_list
        ), 1)

    def test_human_metadata_cannot_suppress_a_bot_report(self):
        current = issue(annotate_failure("Previous", IDENTITY, ["previous"]))
        forged = {
            **current, "id": 2, "user": {"login": "human"},
            "body": annotate_failure("Copied marker", IDENTITY, ["new"]),
        }
        github = Mock(return_value="[[]]")
        self.assertTrue(self.publish(current, [forged], ["new"], github))
        self.assertEqual(sum(
            call.args[:3] == ("api", "--method", "POST") for call in github.call_args_list
        ), 1)

    def test_recurrence_after_closure_is_reported_again(self):
        current = issue(annotate_failure("Old failure", IDENTITY, ["same"]), state="closed")
        github = Mock(return_value="[[]]")
        self.assertTrue(self.publish(current, [], ["same"], github))
        self.assertEqual(sum(
            call.args[:3] == ("api", "--method", "POST") for call in github.call_args_list
        ), 1)

    def test_invalid_generated_state_is_not_treated_as_unchanged(self):
        for body in (
            "Missing generated state",
            '<!-- ci-failure-state:{"identity":"workflow:test","fingerprint":"bad"} -->',
            f'<!-- ci-failure-state:{json.dumps({"identity": IDENTITY, "fingerprint": "a" * 64})} -->',
        ):
            github = Mock()
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, "generated failure-report state"):
                self.publish(issue(body), [], ["same"], github)
            github.assert_not_called()

    def test_foreign_state_cannot_block_an_unchanged_owned_report(self):
        current = issue(annotate_failure("Previous", IDENTITY, ["same"]))
        foreign = {
            **current, "id": 2, "created_at": "2026-01-02T00:00:00Z",
            "body": '<!-- ci-failure-state:{"identity":"workflow:other","fingerprint":"bad"} -->',
        }
        github = Mock(return_value="[[]]")
        self.assertFalse(self.publish(current, [foreign], ["same"], github))
        self.assertFalse(any(
            call.args[:3] == ("api", "--method", "POST") for call in github.call_args_list
        ))


class WorkflowFailureTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "DRY_RUN": "false"})
        environment.start()
        self.addCleanup(environment.stop)

    def test_job_evidence_is_scoped_to_its_reusable_invocation(self):
        jobs = [
            {"id": 1, "name": "Source static checks / Lint source and dependencies",
             "status": "completed", "conclusion": "failure",
             "steps": [{"name": "Unrelated failure", "conclusion": "failure"}]},
            {"id": 2, "name": "Interop / Test (broker)", "status": "completed",
             "conclusion": "failure", "steps": [{"name": "Run live tests", "conclusion": "failure"}]},
            {"id": 3, "name": "Interop / Report interop failures", "status": "in_progress",
             "conclusion": None, "steps": []},
        ]
        expected = [{
            "job": "Test (broker)", "conclusion": "failure",
            "steps": [{"name": "Run live tests", "conclusion": "failure"}],
        }]
        self.assertEqual(workflow.failed_jobs(jobs, "Report interop failures"), expected)
        changed_metadata = deepcopy(jobs)
        for job in changed_metadata:
            job["id"] += 100
            job["started_at"] = "2026-01-02T00:00:00Z"
            job["run_attempt"] = 2
        self.assertEqual(workflow.failed_jobs(changed_metadata, "Report interop failures"), expected)
        jobs[1]["steps"][0]["name"] = "Start fixtures"
        self.assertNotEqual(workflow.failed_jobs(jobs, "Report interop failures"), expected)

    def test_job_filter_accepts_healthy_jobs_but_rejects_missing_ambiguous_or_incomplete_jobs(self):
        producer = {
            "id": 1, "name": "Caller / Test target", "status": "completed",
            "conclusion": "success", "steps": [],
        }
        reporter = {
            "id": 2, "name": "Caller / Report failure", "status": "in_progress",
            "conclusion": None, "steps": [],
        }
        foreign = {**producer, "id": 3, "name": "Other / Test target", "conclusion": "failure"}
        for conclusion in ("success", "skipped", "neutral"):
            with self.subTest(conclusion=conclusion):
                jobs = [{**producer, "conclusion": conclusion}, reporter, foreign]
                self.assertEqual(workflow.failed_jobs(jobs, "Report failure", "Test target"), [])
        for jobs, target in (
            ([reporter, foreign], "Test target"),
            ([producer, {**producer, "id": 4}, reporter], "Test target"),
            ([{**producer, "status": "in_progress"}, reporter], "Test target"),
            ([{**producer, "conclusion": None}, reporter], "Test target"),
            ([{**producer, "conclusion": ""}, reporter], "Test target"),
            ([producer, reporter], " "),
        ):
            with self.subTest(jobs=jobs, target=target), self.assertRaises(ValueError):
                workflow.failed_jobs(jobs, "Report failure", target)
        with self.assertRaisesRegex(ValueError, "No completed failures"):
            workflow.failed_jobs([producer, reporter], "Report failure")

    def test_canary_yaml_uses_generic_reports_for_channel_priority_scope_and_failure_kind(self):
        text = (Path(__file__).parents[1] / "workflows/canary-build-test.yaml").read_text()
        tests, notify = text.split("\n  notify:\n", 1)
        policy = dict(re.findall(r"- \{ rust: (\w+), priority: (\w+) \}", notify))
        compilers = json.loads(re.search(r"(?m)^        rust: (.+)$", tests).group(1))
        self.assertEqual(policy, {"beta": "medium", "nightly": "low"})
        self.assertEqual(set(compilers), set(policy))
        producer_name = re.search(r"(?m)^    name: (.+)$", tests.split("\n  test:\n", 1)[1]).group(1)
        reporter_name = re.search(r"(?m)^    name: (.+)$", notify).group(1)
        script = notify.split("      run: |\n", 1)[1]
        command = shlex.split(script[script.index("python3 "):].replace("\\\n", " "))
        self.assertEqual(command[:3], ["python3", "-B", ".github/scripts/report_workflow_failure.py"])
        for channel, conclusion in (("beta", "failure"), ("nightly", "failure"), ("nightly", "success")):
            with self.subTest(channel=channel, conclusion=conclusion):
                environment = {
                    "GITHUB_REPOSITORY": "owner/repository", "GITHUB_RUN_ID": "123",
                    "CANARY_CHANNEL": channel, "PRIORITY": policy[channel],
                }
                with patch.dict(os.environ, environment):
                    arguments = ["report_workflow_failure.py", *map(os.path.expandvars, command[3:])]
                jobs = [
                    {
                        "id": 1, "name": "Caller / " + producer_name.replace("${{ matrix.rust }}", "beta"),
                        "status": "completed", "conclusion": "failure",
                        "steps": [
                            {"name": "Verify crate packages", "conclusion": "failure"},
                            {"name": "Preserve diagnostics", "conclusion": "failure"},
                        ],
                    },
                    {
                        "id": 2, "name": "Caller / " + producer_name.replace("${{ matrix.rust }}", "nightly"),
                        "status": "completed", "conclusion": conclusion,
                        "steps": [{"name": "Run Rust tests", "conclusion": conclusion}],
                    },
                    {
                        "id": 3, "name": "Caller / " + reporter_name.replace("${{ matrix.rust }}", channel),
                        "status": "in_progress", "conclusion": None, "steps": [],
                    },
                    {
                        "id": 4, "name": "Other / " + producer_name.replace("${{ matrix.rust }}", channel),
                        "status": "completed", "conclusion": "failure",
                        "steps": [{"name": "Unrelated failure", "conclusion": "failure"}],
                    },
                ]
                with patch.object(sys, "argv", arguments), \
                     patch.object(workflow, "workflow_jobs", return_value=jobs), \
                     patch.object(workflow, "publish") as publisher, redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(workflow.main(), 0)
                expected = [] if conclusion == "success" else (
                    ["checks", "infrastructure"] if channel == "beta" else ["checks"]
                )
                self.assertEqual(len(publisher.call_args_list), len(expected))
                for report, kind in zip(publisher.call_args_list, expected):
                    self.assertEqual(report.args[1], f"workflow:canary:{channel}:{kind}")
                    self.assertEqual(report.args[2], f"Canary build: {channel} {kind} failed")
                    self.assertEqual(set(report.args[3]), {
                        "ci-failure", "workflow:canary", f"priority:{policy[channel]}",
                        *({"infrastructure"} if kind == "infrastructure" else set()),
                    })
                    self.assertEqual(report.args[4], "Bug")
                    self.assertEqual(report.kwargs["infrastructure"], kind == "infrastructure")
                    self.assertEqual(
                        [failure["job"] for failure in report.args[5]["failed_checks"]],
                        [producer_name.replace("${{ matrix.rust }}", channel)],
                    )
                    self.assertEqual(
                        [step["name"] for step in report.args[5]["failed_checks"][0]["steps"]],
                        ["Preserve diagnostics"] if kind == "infrastructure" else (
                            ["Verify crate packages"] if channel == "beta" else ["Run Rust tests"]
                        ),
                    )
                if conclusion == "success":
                    self.assertIn("no failures; no issue reported", output.getvalue())

    def test_separate_infrastructure_reports_job_level_failures_without_step_data(self):
        jobs = [
            {"id": 1, "name": "Test job", "status": "completed", "conclusion": "failure", "steps": []},
            {"id": 2, "name": "Report failure", "status": "in_progress", "conclusion": None, "steps": []},
        ]
        arguments = [
            "report_workflow_failure.py", "--repository", "owner/repository", "--run-id", "1",
            "--identity", IDENTITY, "--reporter-job", "Report failure", "--title", "Pipeline",
            "--job", "Test job", "--check-step", "Test", "--separate-infrastructure",
        ]
        with patch.object(sys, "argv", arguments), \
             patch.object(workflow, "workflow_jobs", return_value=jobs), \
             patch.object(workflow, "publish") as publisher:
            self.assertEqual(workflow.main(), 0)
        publisher.assert_called_once()
        self.assertEqual(publisher.call_args.args[1], f"{IDENTITY}:infrastructure")
        self.assertEqual(publisher.call_args.args[5]["failed_checks"][0]["steps"], [])
        self.assertTrue(publisher.call_args.kwargs["infrastructure"])

    def test_separate_infrastructure_requires_check_names_before_github_calls(self):
        arguments = [
            "report_workflow_failure.py", "--repository", "owner/repository", "--run-id", "1",
            "--identity", IDENTITY, "--reporter-job", "Report failure", "--title", "Pipeline",
            "--separate-infrastructure",
        ]
        with patch.object(sys, "argv", arguments), patch.object(workflow, "gh") as github, \
             redirect_stderr(io.StringIO()):
            self.assertEqual(workflow.main(), 1)
        github.assert_not_called()

    def test_foreign_corrupt_state_does_not_block_discovery_or_creation(self):
        foreign_marker = '{"identity":"workflow:other","fingerprint":"bad"}'
        unknown_marker = '{"fingerprint":}'
        for markers, warning, title in (
            ((), False, "Workflow failed"),
            ((foreign_marker,), False, "Unrelated"),
            (('{"identity":"workflow:other","future_schema":true}',), False, "Unrelated"),
            ((foreign_marker,), False, "Workflow failed"),
            (('{"identity":"workflow:other","fingerprint":}',), True, "Unrelated"),
            (('{"fingerprint":"bad"}',), True, "Unrelated"),
            ((foreign_marker, unknown_marker), False, "Workflow failed"),
            ((unknown_marker, foreign_marker), False, "Workflow failed"),
            ((json.dumps({"identity": "", "fingerprint": "a" * 64}),), True, "Unrelated"),
            ((unknown_marker,), True, "Workflow failed"),
            (('{"fingerprint":"bad"}',), True, "Workflow failed"),
            (('{"identity":"workflow:test","fingerprint":}',), True, "Workflow failed"),
            ((json.dumps({"identity": "", "fingerprint": "a" * 64}),), True, "Workflow failed"),
        ):
            for existing in (False, True):
                current = {
                    **issue(annotate_failure("Previous", IDENTITY, ["same"])),
                    "title": "Maintainer-renamed tracking issue",
                }
                foreign = {
                    **issue("\n".join(f"<!-- ci-failure-state:{raw} -->" for raw in markers)),
                    "number": 2, "id": 2,
                    "title": title,
                }
                posts = []

                def github(*arguments, body=None):
                    if arguments[:3] == ("api", "--method", "GET"):
                        if "repos/owner/repository/issues" in arguments:
                            return json.dumps([[foreign, *([current] if existing else [])]])
                        if "repos/owner/repository/issues/1/events" in arguments:
                            return "[[]]"
                    if arguments[:3] == ("api", "--method", "POST"):
                        posts.append(json.loads(body))
                        return json.dumps(issue(posts[-1]["body"]))
                    raise AssertionError(arguments)

                with self.subTest(markers=markers, existing=existing, title=title), \
                     patch.object(workflow, "gh", side_effect=github), \
                     patch.object(workflow, "issue_comments", return_value=[]), \
                     redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                    workflow.publish(
                        "owner/repository", IDENTITY, "Workflow failed", [], None, ["same"], "run",
                    )
                self.assertEqual(len(posts), 0 if existing else 1)
                self.assertEqual(bool(errors.getvalue()), warning)
                if warning:
                    self.assertIn("unidentified malformed failure state on issue #2", errors.getvalue())

    def test_owned_corrupt_state_still_fails_before_mutation(self):
        valid = annotate_failure("Previous", IDENTITY, ["same"])
        unidentified = '<!-- ci-failure-state:{"fingerprint":} -->'
        missing_identity = '<!-- ci-failure-state:{"fingerprint":"bad"} -->'
        for body, title in (
            ('<!-- ci-failure-state:{"identity":"workflow:test","fingerprint":"bad"} -->', "Renamed"),
            (f'<!-- ci-failure-state:{json.dumps({"identity": IDENTITY, "fingerprint": "a" * 64})} -->', "Renamed"),
            (f"{valid}\n{valid}", "Renamed"),
            (f"{valid}\n{unidentified}", "Renamed"),
            (f"{unidentified}\n{valid}", "Renamed"),
            (f"{valid}\n{missing_identity}", "Renamed"),
            (f"{missing_identity}\n{valid}", "Renamed"),
        ):
            with self.subTest(body=body, title=title), \
                 patch.object(workflow, "gh", return_value=json.dumps([[{**issue(body), "title": title}]])) as github:
                with self.assertRaisesRegex(ValueError, "generated"):
                    workflow.publish(
                        "owner/repository", IDENTITY, "Workflow failed", [], None, ["same"], "run",
                    )
                self.assertEqual(github.call_count, 1)

    def test_new_existing_changed_and_reopened_issue_lifecycle(self):
        issues, comments, posts = [], [], []

        def github(*arguments, body=None):
            if arguments[:3] == ("api", "--method", "GET"):
                return json.dumps([issues])
            if arguments[:3] == ("api", "--method", "POST"):
                payload = json.loads(body)
                if "repos/owner/repository/issues" in arguments:
                    created = issue(payload["body"])
                    issues.append(created)
                    return json.dumps(created)
                comment = {
                    **issues[0], "id": len(comments) + 2,
                    "created_at": f"2026-01-0{len(comments) + 2}T00:00:00Z",
                    "body": payload["body"],
                }
                comments.append(comment)
                posts.append(comment)
                return "{}"
            if arguments[:2] == ("issue", "reopen"):
                issues[0]["state"] = "open"
                return ""
            raise AssertionError(arguments)

        def publish(evidence, run):
            with redirect_stdout(io.StringIO()):
                workflow.publish(
                    "owner/repository", IDENTITY, "Workflow failed", [], None, evidence,
                    f"https://example.test/runs/{run}",
                )

        with patch.object(workflow, "gh", side_effect=github), \
             patch.object(workflow, "issue_comments", side_effect=lambda *args: list(comments)):
            publish(["first"], 1)
            publish(["first"], 2)
            self.assertEqual(len(issues), 1)
            self.assertEqual(len(posts), 0)
            self.assertIn("https://example.test/runs/1", issues[0]["body"])
            publish(["changed"], 3)
            publish(["changed"], 4)
            self.assertEqual(len(posts), 1)
            issues[0]["state"] = "closed"
            publish(["changed"], 5)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0]["state"], "open")
            self.assertEqual(len(posts), 2)

    def test_corrupt_owned_comment_fails_before_reopening(self):
        current = issue(annotate_failure("Previous", IDENTITY, ["same"]), state="closed")
        comment = {
            **current, "id": 2, "created_at": "2026-01-02T00:00:00Z",
            "body": f'<!-- ci-failure-state:{json.dumps({"identity": IDENTITY, "fingerprint": "a" * 64})} -->',
        }
        with patch.object(workflow, "gh", return_value=json.dumps([[current]])) as github, \
             patch.object(workflow, "issue_comments", return_value=[comment]), \
             self.assertRaisesRegex(ValueError, "generated failure-report state"):
            workflow.publish(
                "owner/repository", IDENTITY, "Workflow failed", [], None, ["same"], "run",
            )
        self.assertEqual(github.call_count, 1)

    def test_pr_execution_rejects_publication_before_any_github_call(self):
        arguments = [
            "report_workflow_failure.py", "--repository", "owner/repository", "--run-id", "1",
            "--identity", IDENTITY, "--reporter-job", "Report failure", "--title", "Failure",
        ]
        for environment in ({"GITHUB_EVENT_NAME": "pull_request"}, {"DRY_RUN": "true"}):
            with self.subTest(environment=environment), patch.object(sys, "argv", [
                *arguments, "--job", "Test job", "--check-step", "Test", "--separate-infrastructure",
            ]), patch.dict(os.environ, environment), patch.object(workflow, "gh") as github:
                self.assertEqual(workflow.main(), 1)
                with self.assertRaisesRegex(ValueError, "cannot publish"):
                    workflow.publish("owner/repository", IDENTITY, "Failure", [], "Bug", [], "run")
            github.assert_not_called()

    def test_infrastructure_label_requires_a_failed_step_outside_the_check(self):
        for step, infrastructure in (("Test", False), ("Install tools", True)):
            jobs = [
                {"id": 1, "name": "Test job", "status": "completed", "conclusion": "failure",
                 "steps": [{"name": step, "conclusion": "failure"}]},
                {"id": 2, "name": "Report failure", "status": "in_progress", "conclusion": None, "steps": []},
            ]
            arguments = [
                "report_workflow_failure.py", "--repository", "owner/repository", "--run-id", "1",
                "--identity", IDENTITY, "--reporter-job", "Report failure", "--title", "Failure",
                "--check-step", "Test", "--label", "ci-failure",
            ]
            with self.subTest(step=step), patch.object(sys, "argv", arguments), \
                 patch.object(workflow, "workflow_jobs", return_value=jobs), \
                 patch.object(workflow, "publish") as publisher:
                self.assertEqual(workflow.main(), 0)
                self.assertEqual("infrastructure" in publisher.call_args.args[3], infrastructure)

    def test_standard_build_reports_its_failed_matrix_as_one_high_priority_issue(self):
        text = (Path(__file__).parents[1] / "workflows/standard-build-test.yaml").read_text()
        notify = text.split("\n  notify:\n", 1)[1]
        script = notify.split("      run: |\n", 1)[1]
        command = shlex.split(script[script.index("python3 "):].replace("\\\n", " "))
        arguments = [
            "report_workflow_failure.py",
            *[{"$GITHUB_REPOSITORY": "owner/repository", "$GITHUB_RUN_ID": "123"}.get(word, word)
              for word in command[3:]],
        ]
        failures = [
            {"id": number, "name": f"Build / Test (Rust {rust}, {deps} deps)",
             "status": "completed", "conclusion": "failure",
             "steps": [{"name": step, "conclusion": "failure"}]}
            for number, (rust, deps, step) in enumerate((
                ("1.88", "minimum direct", "Run Rust tests"), ("stable", "latest compatible", "Verify crate packages"),
            ), start=1)
        ]
        reporter = {
            "id": 3, "name": "Build / Report standard build failures",
            "status": "in_progress", "conclusion": None, "steps": [],
        }
        unrelated = {**failures[0], "id": 4, "name": "Canary build / Test (Rust beta)"}
        with patch.object(sys, "argv", arguments), \
             patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "DRY_RUN": "false"}), \
             patch.object(workflow, "workflow_jobs", return_value=[*failures, reporter, unrelated]), \
             patch.object(workflow, "publish") as publisher:
            self.assertEqual(workflow.main(), 0)
        publisher.assert_called_once()
        report = publisher.call_args
        self.assertEqual(report.args[1], "workflow:standard")
        self.assertEqual(report.args[2], "Standard build failed")
        self.assertEqual(set(report.args[3]), {"ci-failure", "workflow:standard", "priority:high"})
        self.assertEqual(report.args[4], "Bug")
        self.assertEqual(
            {failure["job"] for failure in report.args[5]["failed_checks"]},
            {job["name"].removeprefix("Build / ") for job in failures},
        )
        for environment in ({"GITHUB_EVENT_NAME": "pull_request"}, {"DRY_RUN": "true"}):
            with self.subTest(environment=environment), patch.object(sys, "argv", arguments), \
                 patch.dict(os.environ, environment), patch.object(workflow, "gh") as github, \
                 redirect_stderr(io.StringIO()):
                self.assertEqual(workflow.main(), 1)
                github.assert_not_called()

    def test_failed_reopen_does_not_post_a_duplicate_before_retrying(self):
        current = issue(annotate_failure("Previous", IDENTITY, ["same"]), state="closed")
        comments = []
        reopen_attempts = 0

        def github(*arguments, body=None):
            nonlocal reopen_attempts
            if arguments[:3] == ("api", "--method", "GET"):
                return json.dumps([[current]])
            if arguments[:2] == ("issue", "reopen"):
                reopen_attempts += 1
                if reopen_attempts == 1:
                    raise RuntimeError("Temporary reopen failure")
                current["state"] = "open"
                return ""
            if arguments[:3] == ("api", "--method", "POST"):
                comments.append(json.loads(body))
                return "{}"
            raise AssertionError(arguments)

        with patch.object(workflow, "gh", side_effect=github), \
             patch.object(workflow, "issue_comments", return_value=[]), \
             redirect_stdout(io.StringIO()):
            arguments = ("owner/repository", IDENTITY, "Workflow failed", [], None, ["same"], "run")
            with self.assertRaises(RuntimeError):
                workflow.publish(*arguments)
            self.assertEqual(comments, [])
            workflow.publish(*arguments)
            self.assertEqual(len(comments), 1)

    def test_successful_reopen_failed_comment_retries_without_losing_recurrence(self):
        current = issue(annotate_failure("Previous", IDENTITY, ["same"]), state="closed")
        comments, events = [], []
        post_attempts = 0

        def github(*arguments, body=None):
            nonlocal post_attempts
            if arguments[:3] == ("api", "--method", "GET"):
                data = [events] if "repos/owner/repository/issues/1/events" in arguments else [[current]]
                return json.dumps(data)
            if arguments[:2] == ("issue", "reopen"):
                current["state"] = "open"
                events.append({"id": 100, "event": "reopened", "created_at": "2026-01-02T00:00:00Z"})
                return ""
            if arguments[:3] == ("api", "--method", "POST"):
                post_attempts += 1
                if post_attempts == 1:
                    raise RuntimeError("Temporary comment failure")
                comments.append({
                    **current, "id": 2, "created_at": "2026-01-02T00:00:00Z",
                    "body": json.loads(body)["body"],
                })
                return "{}"
            raise AssertionError(arguments)

        with patch.object(workflow, "gh", side_effect=github), \
             patch.object(workflow, "issue_comments", side_effect=lambda *args: list(comments)), \
             redirect_stdout(io.StringIO()):
            arguments = ("owner/repository", IDENTITY, "Workflow failed", [], None, ["same"], "run")
            with self.assertRaises(RuntimeError):
                workflow.publish(*arguments)
            self.assertEqual(current["state"], "open")
            workflow.publish(*arguments)
            workflow.publish(*arguments)
        self.assertEqual(len(comments), 1)
        self.assertEqual(post_attempts, 2)


class IssueMetadataTests(unittest.TestCase):
    def test_automation_owned_infrastructure_is_cleared_on_check_only_recurrence(self):
        event = {
            "id": 7, "created_at": "2026-01-01T00:00:00Z", "event": "labeled",
            "label": {"name": "infrastructure"}, "actor": {"login": "github-actions[bot]"},
        }
        for state in ("open", "closed"):
            current = {
                **issue("Owned report", state=state), "type": {"name": "Bug"},
                "labels": [{"name": "infrastructure"}],
            }
            github = Mock(return_value=json.dumps([[event]]))
            with self.subTest(state=state):
                update_issue_metadata(
                    github, "owner/repository", current, [], "Bug", infrastructure=False,
                )
                self.assertEqual(github.call_args.args[-2:], ("--remove-label", "infrastructure"))

    def test_human_infrastructure_triage_is_not_reversed_by_automation(self):
        for present, desired, event_name in ((True, False, "labeled"), (False, True, "unlabeled")):
            current = {
                **issue("Owned report"), "type": {"name": "Bug"},
                "labels": [{"name": "infrastructure"}] if present else [],
            }
            event = {
                "id": 7, "created_at": "2026-01-01T00:00:00Z", "event": event_name,
                "label": {"name": "infrastructure"}, "actor": {"login": "maintainer"},
            }
            github = Mock(return_value=json.dumps([[event]]))
            with self.subTest(present=present, desired=desired):
                update_issue_metadata(
                    github, "owner/repository", current,
                    ["infrastructure"] if desired else [], "Bug", infrastructure=desired,
                )
                self.assertEqual(github.call_count, 1)

    def test_existing_triage_is_preserved_when_origin_labels_are_aligned(self):
        current = {
            **issue("Owned report"), "type": {"name": "Task"},
            "labels": [{"name": name} for name in (
                "priority:low", "maintainer-triaged",
            )],
        }
        github = Mock()
        update_issue_metadata(
            github, "owner/repository", current,
            ["ci-failure", "workflow:canary", "priority:high"], "Bug",
        )
        self.assertEqual(github.call_count, 1)
        arguments = github.call_args.args
        self.assertIn("workflow:canary", arguments)
        self.assertNotIn("--remove-label", arguments)
        self.assertNotIn("priority:high", arguments)
        self.assertNotIn("priority:low", arguments)
        self.assertNotIn("maintainer-triaged", arguments)

    def test_untyped_issue_gets_the_default_type_without_rewriting_its_body(self):
        github = Mock()
        update_issue_metadata(github, "owner/repository", issue("Maintainer notes"), [], "Bug")
        self.assertEqual(github.call_args.args[:3], ("api", "--method", "PATCH"))
        self.assertEqual(json.loads(github.call_args.kwargs["body"]), {"type": "Bug"})


class LabelCreationTests(unittest.TestCase):
    duplicate = {
        "message": "Validation Failed",
        "errors": [{"resource": "Label", "field": "name", "code": "already_exists"}],
    }

    def response(self, body, returncode=0, stderr=""):
        return subprocess.CompletedProcess([], returncode, json.dumps(body), stderr)

    def test_concurrent_creators_confirm_and_reuse_one_label(self):
        readers = Barrier(2)
        state_lock = Lock()
        labels = {}
        confirmations = []

        def run(arguments, input=None, **options):
            method = arguments[arguments.index("--method") + 1]
            endpoint = next(word for word in arguments if word.startswith("repos/"))
            if method == "GET" and endpoint.endswith("/labels"):
                with state_lock:
                    snapshot = list(labels.values())
                readers.wait(timeout=10)
                return self.response([snapshot])
            if method == "POST" and endpoint.endswith("/labels"):
                label = json.loads(input)
                with state_lock:
                    if label["name"] in labels:
                        return self.response(self.duplicate, 1, "gh: Validation Failed (HTTP 422)")
                    labels[label["name"]] = label
                return self.response(label)
            if method == "GET" and endpoint.endswith("/labels/workflow%3Acanary"):
                with state_lock:
                    confirmations.append(endpoint)
                    return self.response(labels["workflow:canary"])
            raise AssertionError(arguments)

        with patch.object(github_api.subprocess, "run", side_effect=run), \
             redirect_stdout(io.StringIO()), ThreadPoolExecutor(max_workers=2) as executor:
            requests = [
                executor.submit(ensure_labels, github_api.gh, "owner/repository", ["workflow:canary"])
                for _ in range(2)
            ]
            for request in requests:
                request.result(timeout=10)
        self.assertEqual(set(labels), {"workflow:canary"})
        self.assertEqual(len(confirmations), 1)

    def test_duplicate_creation_does_not_overwrite_concurrent_metadata(self):
        with patch.object(github_api.subprocess, "run", side_effect=[
            self.response([[]]),
            self.response(self.duplicate, 1, "gh: Validation Failed (HTTP 422)"),
            self.response({"name": "CI-FAILURE", "color": "aabbcc", "description": "Maintainer text"}),
        ]) as run, redirect_stdout(io.StringIO()):
            ensure_labels(github_api.gh, "owner/repository", ["ci-failure"])
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args.args[0], [
            "gh", "api", "--method", "GET", "repos/owner/repository/labels/ci-failure",
        ])

    def test_unrelated_label_failures_are_not_hidden(self):
        failures = [
            self.response({"message": "Forbidden"}, 1, "gh: Forbidden (HTTP 403)"),
            self.response({
                "errors": [{"resource": "Label", "field": "name", "code": "invalid"}],
            }, 1, "gh: Validation Failed (HTTP 422)"),
            self.response({
                "errors": [*self.duplicate["errors"], {"resource": "Label", "field": "color", "code": "invalid"}],
            }, 1, "gh: Validation Failed (HTTP 422)"),
            subprocess.CompletedProcess([], 1, "", "Network failure"),
        ]
        for failure in failures:
            with self.subTest(response=failure.stdout), \
                 patch.object(github_api.subprocess, "run", side_effect=[self.response([[]]), failure]) as run, \
                 self.assertRaises(github_api.GitHubCommandError):
                ensure_labels(github_api.gh, "owner/repository", ["ci-failure"])
            self.assertEqual(run.call_count, 2)

    def test_duplicate_creation_requires_a_successful_matching_lookup(self):
        for lookup, expected in (
            (self.response({"name": "another-label"}), ValueError),
            (self.response({"message": "Not Found"}, 1, "gh: Not Found (HTTP 404)"), github_api.GitHubCommandError),
        ):
            with self.subTest(response=lookup.stdout), \
                 patch.object(github_api.subprocess, "run", side_effect=[
                     self.response([[]]),
                     self.response(self.duplicate, 1, "gh: Validation Failed (HTTP 422)"),
                     lookup,
                 ]), self.assertRaises(expected):
                ensure_labels(github_api.gh, "owner/repository", ["ci-failure"])


if __name__ == "__main__":
    unittest.main()
