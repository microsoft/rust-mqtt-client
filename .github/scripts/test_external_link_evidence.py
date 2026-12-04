# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from copy import deepcopy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import external_link_evidence as external
from external_link_evidence import failure_evidence


class ExternalLinkEvidenceTests(unittest.TestCase):
    def report(self):
        return {
            "total": 1,
            "error_map": {"README.md": [{
                "url": "https://example.test/missing",
                "status": {"text": "404 Not Found", "details": "404 Not Found"},
                "span": {"line": 5, "column": 1}, "duration": {"secs": 1},
            }]},
            "timeout_map": {},
        }

    def test_same_url_status_ignores_timing_positions_and_duplicate_sources(self):
        first = self.report()
        second = deepcopy(first)
        entry = second["error_map"].pop("README.md")[0]
        entry["span"] = {"line": 100, "column": 5}
        entry["duration"] = {"secs": 99}
        second["error_map"]["doc/renamed.md"] = [entry, deepcopy(entry)]
        second["run_url"] = "https://example.test/runs/2"
        self.assertEqual(failure_evidence(first), failure_evidence(second))

    def test_changed_url_status_and_timeout_sets_change_evidence(self):
        first = self.report()
        for field, value in (
            ("url", "https://example.test/other"),
            ("status", {"text": "503 Service Unavailable"}),
        ):
            changed = deepcopy(first)
            changed["error_map"]["README.md"][0][field] = value
            self.assertNotEqual(failure_evidence(first), failure_evidence(changed))
        changed = deepcopy(first)
        changed["timeout_map"] = {
            "README.md": [{"url": "https://example.test/slow", "status": {"text": "Timeout"}}],
        }
        self.assertNotEqual(failure_evidence(first), failure_evidence(changed))

    def test_invalid_failure_maps_are_errors(self):
        for report in ({}, {"error_map": [], "timeout_map": {}}, {
            "error_map": {"README.md": [{"url": "https://example.test/missing"}]},
            "timeout_map": {},
        }):
            with self.subTest(report=report), self.assertRaises(ValueError):
                failure_evidence(report)

    def test_cli_fails_empty_scans_and_emits_reportable_parse_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            for content, message in (
                ("", "Expecting value"),
                (json.dumps({"total": 0, "error_map": {}, "timeout_map": {}}), "no URLs"),
                (json.dumps({"error_map": {}, "timeout_map": {}}), "total URL count"),
            ):
                path.write_text(content)
                output, errors = io.StringIO(), io.StringIO()
                with self.subTest(content=content), \
                     patch.object(sys, "argv", ["external_link_evidence.py", str(path)]), \
                     redirect_stdout(output), redirect_stderr(errors):
                    self.assertEqual(external.main(), 1)
                    self.assertIn(message, json.loads(output.getvalue())["evidence_error"])
                    self.assertIn("External link evidence failed", errors.getvalue())

    def test_successful_nonempty_scan_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            path.write_text(json.dumps({"total": 1, "error_map": {}, "timeout_map": {}}))
            output = io.StringIO()
            with patch.object(sys, "argv", ["external_link_evidence.py", str(path)]), \
                 redirect_stdout(output):
                self.assertEqual(external.main(), 0)
            self.assertEqual(json.loads(output.getvalue()), [])

    def test_notification_publishes_native_evidence_after_extraction_error(self):
        workflow = Path(__file__).parents[1] / "workflows/external-links.yaml"
        notification = workflow.read_text().split("    - name: Open or update tracking issue\n", 1)[1]
        script = textwrap.dedent(notification.split("      run: |\n", 1)[1])
        fake_python = """
        python3() {
            case "$*" in
                *external_link_evidence.py*)
                    printf '%s\\n' '{"evidence_error":"invalid JSON"}'
                    return 1
                    ;;
                *report_workflow_failure.py*)
                    printf published > "$PUBLISH_MARKER"
                    ;;
                *) return 99 ;;
            esac
        }
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "external-link-report").mkdir()
            (root / "external-link-report/out.json").write_text("")
            marker = root / "published"
            result = subprocess.run(
                ["bash", "-e", "-c", textwrap.dedent(fake_python) + script],
                cwd=root, env={
                    **os.environ, "RUNNER_TEMP": directory, "PUBLISH_MARKER": str(marker),
                    "GITHUB_REPOSITORY": "example/repository", "GITHUB_RUN_ID": "1",
                }, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertTrue(marker.exists(), result.stdout + result.stderr)
            self.assertEqual(
                json.loads((root / "external-link-evidence.json").read_text()),
                {"evidence_error": "invalid JSON"},
            )

    def test_retries_use_the_actual_producers_failure_evidence(self):
        workflow = (Path(__file__).parents[1] / "workflows/external-links.yaml").read_text()
        upload = workflow.split("    - name: Preserve failure evidence\n", 1)[1].split("  notify:", 1)[0]
        download = workflow.split("    - name: Download failure evidence\n", 1)[1].split(
            "    - name: Open or update tracking issue\n", 1,
        )[0]
        uploaded = re.search(r"(?m)^        name: (.+)$", upload).group(1)
        downloaded = re.search(r"(?m)^        name: (.+)$", download).group(1)
        output = re.search(r"(?m)^      report_artifact: (.+)$", workflow).group(1)
        original_output = output.replace("${{ github.run_attempt }}", "1")
        producer_artifacts = {uploaded.replace("${{ github.run_attempt }}", "1"): "URL evidence"}
        notifier_retry = downloaded.replace(
            "${{ needs.links.outputs.report_artifact }}", original_output,
        ).replace("${{ github.run_attempt }}", "2")
        self.assertIn(notifier_retry, producer_artifacts)

        retried_output = output.replace("${{ github.run_attempt }}", "2")
        after_producer_retry = downloaded.replace(
            "${{ needs.links.outputs.report_artifact }}", retried_output,
        ).replace("${{ github.run_attempt }}", "3")
        self.assertNotIn(after_producer_retry, producer_artifacts)
        producer_artifacts[uploaded.replace("${{ github.run_attempt }}", "2")] = "New URL evidence"
        self.assertEqual(producer_artifacts[after_producer_retry], "New URL evidence")
