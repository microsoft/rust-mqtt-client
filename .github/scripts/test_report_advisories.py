# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import report_advisories as report
from report_advisories import collect_scans, validate_ignored_advisories


FIRST = "RUSTSEC-2026-0001"
SECOND = "RUSTSEC-2026-0002"


class ReportAdvisoriesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.reports = Path(directory.name)
        self.summary = self.reports / "summary"

    def write_scan(self, resolution, unused=(), ignored=(), unhandled=()):
        directory = self.reports / f"dependency-advisories-{resolution}"
        directory.mkdir()
        advisories = {
            advisory: {
                "id": advisory,
                "package": "example",
                "title": "Example dependency vulnerability",
                "description": "A test finding requiring review.",
                "date": "2026-01-01",
            }
            for advisory in (*ignored, *unhandled)
        }
        diagnostics = [
            {
                "type": "diagnostic",
                "fields": {
                    "code": code,
                    "severity": severity,
                    "message": message,
                    "graphs": [],
                    "labels": [
                        {"span": advisory, "message": message, "line": 1, "column": 1},
                        {"span": "Reviewed exception", "message": "ignore reason"},
                    ],
                },
            }
            for advisories, code, severity, message in (
                (unused, "advisory-not-detected", "warning", "advisory was not encountered"),
                (ignored, "advisory-ignored", "note", "advisory ignored"),
            )
            for advisory in advisories
        ]
        diagnostics.extend({
            "type": "diagnostic",
            "fields": {
                "code": "vulnerability",
                "severity": "error",
                "message": "A test finding requiring review.",
                "advisory": advisories[advisory],
                "graphs": [{"Krate": {"name": "example", "version": "1.0.0"}}],
            },
        } for advisory in unhandled)
        diagnostics.append({
            "type": "summary",
            "fields": {
                "advisories": {
                    "errors": len(unhandled), "warnings": len(unused), "notes": len(ignored),
                },
            },
        })
        (directory / "diagnostics.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in diagnostics)
        )
        (directory / "advisories.jsonl").write_text(json.dumps({
            "settings": {"ignore": sorted(set(unused) | set(ignored))},
            "vulnerabilities": [
                {
                    "advisory": advisories[advisory],
                    "package": {"name": "example", "version": "1.0.0"},
                    "affected": None,
                    "versions": {"patched": [">=1.1.0"], "unaffected": []},
                }
                for advisory in (*ignored, *unhandled)
            ],
            "warnings": {},
        }) + "\n")
        (directory / "exit-code.txt").write_text(f"{int(bool(unhandled))}\n")
        return directory

    def run_report(self, dry_run=None, scan_result="success"):
        arguments = [
            "report_advisories.py",
            "--reports", str(self.reports),
            "--repository", "owner/repository",
            "--run-url", "https://github.com/owner/repository/actions/runs/123",
            "--scan-result", scan_result,
            "--summary", str(self.summary),
        ]
        if dry_run is not None:
            arguments.extend(["--dry-run", str(dry_run).lower()])
        with (
            patch.object(sys, "argv", arguments),
            patch.object(report.subprocess, "check_output", side_effect=["a" * 40, "source tree"]),
        ):
            return report.main()

    def test_dry_run_accepts_clean_scans_without_github_calls(self):
        self.write_scan("latest")
        self.write_scan("minimal")
        with patch.object(report, "gh", side_effect=AssertionError("Unexpected GitHub call")):
            self.assertEqual(self.run_report(dry_run=True), 0)
        self.assertIn("Both dependency resolutions completed", self.summary.read_text())

    def test_dry_run_reports_findings_without_github_calls(self):
        self.write_scan("latest", unhandled=(FIRST,))
        self.write_scan("minimal", unhandled=(FIRST,))
        with patch.object(report, "gh", side_effect=AssertionError("Unexpected GitHub call")):
            self.assertEqual(self.run_report(dry_run=True, scan_result="failure"), 1)
        summary = self.summary.read_text()
        self.assertIn("Unhandled dependency findings: **1**", summary)
        self.assertIn(FIRST, summary)

    def test_dry_run_reports_missing_scans_without_github_calls(self):
        self.write_scan("latest")
        with patch.object(report, "gh", side_effect=AssertionError("Unexpected GitHub call")):
            self.assertEqual(self.run_report(dry_run=True, scan_result="failure"), 1)
        self.assertIn("Dependency advisory infrastructure failure", self.summary.read_text())

    def test_dry_run_does_not_hide_failed_scan_jobs(self):
        self.write_scan("latest")
        self.write_scan("minimal")
        with patch.object(report, "gh", side_effect=AssertionError("Unexpected GitHub call")):
            self.assertEqual(self.run_report(dry_run=True, scan_result="failure"), 1)
        self.assertIn("Scan job result was failure despite clean reports", self.summary.read_text())

    def test_default_mode_still_publishes_findings(self):
        self.write_scan("latest", unhandled=(FIRST,))
        self.write_scan("minimal")
        with patch.object(report, "publish_issues") as publish:
            self.assertEqual(self.run_report(scan_result="failure"), 1)
        publish.assert_called_once()
        issues, repository = publish.call_args.args
        self.assertEqual([issue.key for issue in issues], [FIRST])
        self.assertEqual(repository, "owner/repository")

    def test_rejects_ignore_unused_by_both_resolutions(self):
        self.write_scan("latest", unused=(SECOND, FIRST))
        self.write_scan("minimal", unused=(FIRST, SECOND))
        with self.assertRaisesRegex(
            ValueError, f"Remove unused deny.toml advisory ignores.*{FIRST}, {SECOND}",
        ):
            validate_ignored_advisories(self.reports)

    def test_preserves_ignore_needed_by_either_resolution(self):
        for needed in ("latest", "minimal", "both"):
            with self.subTest(needed=needed):
                root = self.reports / needed
                root.mkdir()
                original = self.reports
                self.reports = root
                for resolution in ("latest", "minimal"):
                    if needed in (resolution, "both"):
                        self.write_scan(resolution, ignored=(FIRST,))
                    else:
                        self.write_scan(resolution, unused=(FIRST,))
                validate_ignored_advisories(root)
                self.assertEqual(collect_scans(root, "success"), ({}, []))
                self.reports = original

    def test_rejects_only_the_shared_unused_ignores(self):
        self.write_scan("latest", unused=(FIRST, SECOND))
        self.write_scan("minimal", unused=(FIRST,), ignored=(SECOND,))
        with self.assertRaises(ValueError) as error:
            validate_ignored_advisories(self.reports)
        self.assertIn(FIRST, str(error.exception))
        self.assertNotIn(SECOND, str(error.exception))

    def test_accepts_no_ignores(self):
        self.write_scan("latest")
        self.write_scan("minimal")
        validate_ignored_advisories(self.reports)

    def test_accepts_empty_audit_streams_only_after_complete_unmatched_scans(self):
        for resolution in ("latest", "minimal"):
            directory = self.write_scan(resolution)
            (directory / "advisories.jsonl").write_text("")
        validate_ignored_advisories(self.reports)
        self.assertEqual(collect_scans(self.reports, "success"), ({}, []))
        path = self.reports / "dependency-advisories-minimal" / "diagnostics.jsonl"
        path.write_text("")
        with self.assertRaisesRegex(ValueError, "scanner completion summary"):
            validate_ignored_advisories(self.reports)

    def test_empty_audit_stream_does_not_hide_matched_or_ignored_advisories(self):
        for resolution, fields in (
            ("latest", {"unhandled": (FIRST,)}),
            ("minimal", {"ignored": (FIRST,)}),
        ):
            with self.subTest(fields=fields):
                directory = self.write_scan(resolution, **fields)
                (directory / "advisories.jsonl").write_text("")
                with self.assertRaisesRegex(ValueError, "Missing complete advisory data"):
                    report.read_scan(directory)

    def test_empty_audit_stream_preserves_unused_ignore_validation(self):
        for resolution in ("latest", "minimal"):
            directory = self.write_scan(resolution, unused=(FIRST,))
            (directory / "advisories.jsonl").write_text("")
        with self.assertRaisesRegex(ValueError, f"Remove unused deny.toml advisory ignores.*{FIRST}"):
            validate_ignored_advisories(self.reports)

    def test_suppressed_advisory_notes_still_require_audit_evidence(self):
        directory = self.write_scan("latest", ignored=(FIRST,))
        path = directory / "diagnostics.jsonl"
        path.write_text(path.read_text().splitlines()[-1] + "\n")
        (directory / "advisories.jsonl").write_text("")
        with self.assertRaisesRegex(ValueError, "Missing complete advisory data"):
            report.read_scan(directory)

    def test_patched_ignore_warnings_are_part_of_the_advisory_summary(self):
        directory = self.write_scan("latest", ignored=(FIRST,))
        path = directory / "diagnostics.jsonl"
        events = [json.loads(line) for line in path.read_text().splitlines()]
        events[-1]["fields"]["advisories"]["warnings"] = 1
        events.insert(0, {
            "type": "diagnostic",
            "fields": {
                "severity": "warning",
                "code": "patched",
                "message": "ignored advisory can be fixed by updating",
            },
        })
        path.write_text("".join(json.dumps(event) + "\n" for event in events))
        self.assertEqual(report.read_scan(directory).findings, [])

    def test_configuration_warnings_do_not_affect_advisory_count(self):
        self.write_scan("latest")
        directory = self.write_scan("minimal")
        path = directory / "diagnostics.jsonl"
        warnings = [
            {
                "type": "diagnostic",
                "fields": {"severity": "warning", "message": "duplicate items detected"},
            },
            {
                "type": "diagnostic",
                "fields": {
                    "severity": "warning",
                    "code": "deprecated",
                    "message": "deprecated configuration field",
                },
            },
        ]
        path.write_text(
            "".join(json.dumps(event) + "\n" for event in warnings) + path.read_text()
        )
        validate_ignored_advisories(self.reports)

    def test_missing_scan_does_not_pass_when_other_has_no_unused_ignores(self):
        self.write_scan("latest")
        with self.assertRaises(FileNotFoundError):
            validate_ignored_advisories(self.reports)

    def test_incomplete_scan_does_not_pass(self):
        self.write_scan("latest")
        directory = self.write_scan("minimal", unused=(FIRST,))
        path = directory / "diagnostics.jsonl"
        path.write_text(path.read_text().splitlines()[0] + "\n")
        with self.assertRaisesRegex(ValueError, "scanner completion summary"):
            validate_ignored_advisories(self.reports)

    def test_missing_unused_warning_does_not_pass(self):
        self.write_scan("latest")
        directory = self.write_scan("minimal", unused=(FIRST,))
        path = directory / "diagnostics.jsonl"
        path.write_text(path.read_text().splitlines()[-1] + "\n")
        with self.assertRaisesRegex(ValueError, "warning summary and diagnostics disagree"):
            validate_ignored_advisories(self.reports)

    def test_configuration_warning_cannot_hide_missing_advisory_warning(self):
        self.write_scan("latest")
        directory = self.write_scan("minimal", unused=(FIRST,))
        path = directory / "diagnostics.jsonl"
        warning = {
            "type": "diagnostic",
            "fields": {"severity": "warning", "message": "duplicate items detected"},
        }
        path.write_text(
            json.dumps(warning) + "\n" + path.read_text().splitlines()[-1] + "\n"
        )
        with self.assertRaisesRegex(ValueError, "warning summary and diagnostics disagree"):
            validate_ignored_advisories(self.reports)

    def test_invalid_unused_advisory_does_not_pass(self):
        self.write_scan("latest", unused=("not-an-advisory",))
        self.write_scan("minimal")
        with self.assertRaisesRegex(ValueError, "Invalid unused advisory identifier"):
            validate_ignored_advisories(self.reports)


class ScanFailurePublicationTests(unittest.TestCase):
    def test_current_state_is_required_before_suppression_or_reopening(self):
        repository = "owner/repository"
        failure = report.render_issues({}, ["latest: timeout"], "https://example.test/run")[0]
        changed = report.render_issues({}, ["latest: different error"], "https://example.test/run")[0]
        for status, invalid in (
            ("closed", "issue"), ("closed", "comment"),
            ("closed", "unmarked_comment"), ("open", "unmarked_comment"),
        ):
            current = {
                "number": 1, "id": 1, "state": status,
                "created_at": "2026-01-01T00:00:00Z",
                "user": {"login": "github-actions[bot]"},
                "body": report.issue_body(failure, repository),
            }
            comments = []
            if invalid == "issue":
                current["body"] = current["body"].split("\n\n<!-- ci-failure-state:", 1)[0]
            else:
                body = (
                    f"{report.scan_comment_marker('scan-failure')}\n"
                    f"{report.REPORT_START}\n{changed.report}\n{report.REPORT_END}"
                )
                if invalid == "comment":
                    state = {"identity": "dependency-advisory:scan-failure", "fingerprint": "a" * 64}
                    body += f"\n\n<!-- ci-failure-state:{json.dumps(state)} -->"
                comments.append({
                    **current, "id": 2, "created_at": "2026-01-02T00:00:00Z",
                    "body": body,
                })
            with self.subTest(status=status, invalid=invalid), \
                 patch.object(report, "gh", return_value=json.dumps([[current]])) as github, \
                 patch.object(report, "ensure_labels"), \
                 patch.object(report, "issue_comments", return_value=comments), \
                 self.assertRaisesRegex(ValueError, "generated failure-report state"):
                report.publish_issues([failure], repository)
            self.assertEqual(github.call_count, 1)

    def test_same_failure_on_another_run_does_not_comment_but_changed_failure_does(self):
        repository = "owner/repository"
        previous = report.render_issues({}, ["latest: same timeout"], "https://example.test/runs/1")[0]
        current = {
            "number": 1, "id": 1, "state": "open", "html_url": "https://example.test/issues/1",
            "created_at": "2026-01-01T00:00:00Z", "user": {"login": "github-actions[bot]"},
            "body": report.issue_body(previous, repository),
        }
        posts = []

        def github(*arguments, body=None):
            if arguments[:3] == ("api", "--method", "GET"):
                if "repos/owner/repository/labels" in arguments:
                    return json.dumps([[{"name": name} for name in (
                        "dependencies", "ci-failure", "workflow:advisories", "infrastructure",
                    )]])
                return json.dumps([[current]])
            if arguments[:3] == ("api", "--method", "PATCH"):
                current["type"] = {"name": json.loads(body)["type"]}
                return "{}"
            if arguments[:2] == ("issue", "edit"):
                current["labels"] = [{"name": name} for name in (
                    "dependencies", "ci-failure", "workflow:advisories", "infrastructure",
                )]
                return ""
            if arguments[:3] == ("api", "--method", "POST"):
                posts.append(json.loads(body))
                return "{}"
            raise AssertionError(arguments)

        with patch.object(report, "gh", side_effect=github), \
             patch.object(report, "issue_comments", return_value=[]):
            same = report.render_issues(
                {}, ["latest: same timeout"], "https://example.test/runs/2",
            )
            report.publish_issues(same, repository)
            self.assertEqual(posts, [])
            changed = report.render_issues(
                {}, ["latest: different error"], "https://example.test/runs/3",
            )
            report.publish_issues(changed, repository)
            self.assertEqual(len(posts), 1)


if __name__ == "__main__":
    unittest.main()
