# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from issue_reporting import failure_fingerprint
import report_fuzz_failure as fuzz


class FuzzEvidenceTests(unittest.TestCase):
    def report(self, producer, contents, *, missing=False, step="Fuzz"):
        job = {
            "id": producer, "name": "Fuzz (topics)", "run_attempt": producer,
            "status": "completed", "conclusion": "failure",
            "steps": [{"name": step, "conclusion": "failure"}],
        }
        reporter = {"id": 99, "name": "Report crash", "status": "in_progress", "steps": []}

        def download(*arguments):
            self.assertIn(f"fuzz-crash-topics-{producer}", arguments)
            if missing:
                raise RuntimeError("Artifact unavailable")
            directory = Path(arguments[arguments.index("--dir") + 1])
            directory.mkdir(parents=True)
            (directory / f"crash-{producer}").write_bytes(contents)
            return ""

        with tempfile.TemporaryDirectory() as temporary, \
             patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "99"}), \
             patch.object(fuzz.workflow, "workflow_jobs", return_value=[job, reporter]), \
             patch.object(fuzz.workflow, "gh", side_effect=download) as github, \
             patch.object(fuzz.workflow, "publish") as publisher, redirect_stderr(io.StringIO()):
            result = fuzz.report("owner/repository", 123, Path(temporary))
            if step != "Fuzz":
                github.assert_not_called()
        return result, publisher.call_args

    def test_same_input_reuses_signature_but_distinct_inputs_change_evidence(self):
        fingerprints = []
        for producer, data in ((1, b""), (2, b""), (3, b"different crashing input")):
            result, publication = self.report(producer, data)
            self.assertEqual(result, 0)
            fingerprints.append(failure_fingerprint("workflow:fuzz", publication.args[5]))
        self.assertEqual(fingerprints[0], fingerprints[1])
        self.assertNotEqual(fingerprints[1], fingerprints[2])

    def test_missing_signature_stays_visible_per_producer_and_fails_reporting(self):
        fingerprints = []
        for producer in (1, 2):
            result, publication = self.report(producer, b"", missing=True)
            self.assertEqual(result, 1)
            fingerprints.append(failure_fingerprint("workflow:fuzz", publication.args[5]))
        self.assertNotEqual(fingerprints[0], fingerprints[1])

    def test_setup_failure_is_classified_without_requiring_a_reproducer(self):
        result, publication = self.report(1, b"", step="Install nightly Rust")
        self.assertEqual(result, 0)
        self.assertEqual(publication.args[5]["crash_signatures"], {})
        self.assertTrue(publication.kwargs["infrastructure"])
        self.assertEqual(publication.args[2], "Fuzz workflow failed")

    def test_pr_entry_point_rejects_publication_before_any_github_call(self):
        with patch.object(sys, "argv", [
            "report_fuzz_failure.py", "--repository", "owner/repository", "--run-id", "123",
            "--directory", "unused",
        ]), patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}), \
             patch.object(fuzz.workflow, "gh") as github, redirect_stderr(io.StringIO()):
            self.assertEqual(fuzz.main(), 1)
            github.assert_not_called()
