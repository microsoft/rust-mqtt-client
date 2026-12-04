# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from copy import deepcopy
import unittest

from external_link_evidence import failure_evidence


class ExternalLinkEvidenceTests(unittest.TestCase):
    def report(self):
        return {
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
