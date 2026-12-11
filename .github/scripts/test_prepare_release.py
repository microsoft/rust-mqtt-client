# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import prepare_release


REPOSITORY = "owner/repository"
MANIFEST = '[package]\nname = "ms-mqtt-client"\nversion = "{}"\n\n[dependencies]\nbytes = "1"\n'


class ReleasePreparationTests(unittest.TestCase):
    def test_release_and_fork_tools_do_not_import_advisory_reporting(self):
        for module in ("prepare_release", "fork_validation"):
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, "-B", "-c",
                     "import importlib,sys; importlib.import_module(sys.argv[1]); "
                     "assert not {'report_advisories','issue_reporting'} & sys.modules.keys()",
                     module],
                    cwd=Path(__file__).parent, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        previous = Path.cwd()
        os.chdir(directory.name)
        self.addCleanup(os.chdir, previous)
        context = ExitStack()
        self.addCleanup(context.close)
        context.enter_context(redirect_stdout(io.StringIO()))
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Release test")
        self.git("config", "user.email", "release@example.invalid")
        self.base = self.commit_version("0.1.1")
        self.refs = {}
        self.releases = []
        self.mutations = []
        self.fail_release = False
        context.enter_context(patch.object(prepare_release, "gh", side_effect=self.github))

    def git(self, *arguments):
        return subprocess.run(
            ["git", *arguments], capture_output=True, text=True, check=True,
        ).stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def commit_version(self, version):
        Path("Cargo.toml").write_text(MANIFEST.format(version))
        return self.commit(f"Version {version}")

    def github(self, *arguments, body=None):
        self.assertEqual(arguments[0], "api")
        endpoint = next(
            argument.removeprefix(f"repos/{REPOSITORY}/")
            for argument in arguments if argument.startswith(f"repos/{REPOSITORY}/")
        )
        if endpoint.startswith("git/matching-refs/tags/"):
            tag = endpoint.removeprefix("git/matching-refs/tags/")
            return json.dumps([
                {"ref": f"refs/tags/{name}", "object": {"type": "commit", "sha": sha}}
                for name, sha in self.refs.items() if name.startswith(tag)
            ])
        if endpoint == "releases" and body is None:
            self.assertIn("--paginate", arguments)
            return json.dumps([[], self.releases])
        payload = json.loads(body)
        self.mutations.append((endpoint, payload))
        if endpoint == "git/refs":
            self.refs[payload["ref"].removeprefix("refs/tags/")] = payload["sha"]
            return json.dumps(payload)
        if endpoint == "releases":
            if self.fail_release:
                raise RuntimeError("Release creation failed")
            if any(
                item["tag_name"] == payload["tag_name"] and not item["draft"]
                for item in self.releases
            ):
                raise RuntimeError("Release already exists")
            self.assertTrue(payload["draft"])
            self.assertNotIn("generate_release_notes", payload)
            self.assertEqual(self.refs[payload["tag_name"]], payload["target_commitish"])
            payload.update(id=len(self.releases) + 1, published_at=None)
            self.releases.append(payload)
            return json.dumps(payload)
        self.fail(f"Unexpected GitHub request: {arguments}")

    def test_tags_bump_commit_not_later_branch_tip_and_retries_without_changes(self):
        bump = self.commit_version("0.1.2")
        Path("source.rs").write_text("// A later, non-version change.\n")
        tip = self.commit("Later source change")
        self.assertEqual(prepare_release.release_push(REPOSITORY, self.base, tip), [("v0.1.2", bump)])
        self.assertEqual(self.refs, {"v0.1.2": bump})
        self.assertEqual(self.releases, [])
        self.releases.append({"tag_name": "v0.1.2", "body": "Human-edited notes", "draft": False})
        mutations = len(self.mutations)
        prepare_release.release_push(REPOSITORY, self.base, tip)
        self.assertEqual(len(self.mutations), mutations)
        self.assertEqual(self.releases[0]["body"], "Human-edited notes")
        self.assertFalse(self.releases[0]["draft"])

    def test_unchanged_root_version_and_branch_creation_do_nothing(self):
        Path("Cargo.toml").write_text(MANIFEST.format("0.1.1").replace('bytes = "1"', 'bytes = "2"'))
        dependency_update = self.commit("Dependency version changed")
        self.assertEqual(prepare_release.release_push(REPOSITORY, self.base, dependency_update), [])
        self.assertEqual(prepare_release.release_push(REPOSITORY, "0" * 40, dependency_update), [])
        self.assertEqual(prepare_release.release_push(REPOSITORY, dependency_update, "0" * 40), [])
        self.assertEqual(self.mutations, [])

    def test_workflow_dry_run_preserves_push_range_and_uses_tested_parent_otherwise(self):
        first = self.commit_version("0.1.2")
        tip = self.commit_version("0.1.3")
        workflow = Path(__file__).resolve().parents[1] / "workflows/release-preparation.md"
        step = workflow.read_text().split("      - name: Plan dry-run notes", 1)[1]
        script = textwrap.dedent(
            step.split("        run: |\n", 1)[1].split("\n  tags:", 1)[0],
        )
        with tempfile.TemporaryDirectory() as directory:
            interpreter = Path(directory) / "python3"
            interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$RECORDED_ARGUMENTS"\n')
            interpreter.chmod(0o700)
            recorded = Path(directory) / "arguments"
            for event, before in (("push", self.base), ("pull_request", first), ("workflow_dispatch", first)):
                with self.subTest(event=event):
                    subprocess.run(
                        ["bash", "-e", "-c", script], capture_output=True, text=True, check=True,
                        env={
                            **os.environ,
                            "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}",
                            "GITHUB_EVENT_NAME": event,
                            "GITHUB_REF": "refs/heads/main",
                            "GITHUB_REPOSITORY": REPOSITORY,
                            "GITHUB_OUTPUT": str(Path(directory) / "output"),
                            "DRY_RUN": "true", "BEFORE_SHA": self.base, "AFTER_SHA": tip,
                            "RECORDED_ARGUMENTS": str(recorded),
                        },
                    )
                    arguments = recorded.read_text().splitlines()
                    self.assertEqual(arguments[arguments.index("--before") + 1], before)
                    self.assertEqual(arguments[arguments.index("--after") + 1], tip)
        self.assertEqual(self.mutations, [])

    def test_version_detection_ignores_keys_inside_multiline_descriptions(self):
        for index, delimiter in enumerate(('"""', "'''")):
            with self.subTest(delimiter=delimiter):
                self.git("checkout", "-b", f"multiline-description-{index}", self.base)
                manifest = MANIFEST.format("0.1.1").replace(
                    "\n\n[dependencies]",
                    f'\ndescription = {delimiter}\nversion = "9.0.0"\n{delimiter}\n\n[dependencies]',
                )
                Path("Cargo.toml").write_text(manifest)
                unchanged = self.commit("Add a multiline package description")
                self.assertEqual(prepare_release.release_push(REPOSITORY, self.base, unchanged), [])
                Path("Cargo.toml").write_text(
                    manifest.replace('version = "0.1.1"', 'version = "0.1.2"', 1),
                )
                bump = self.commit("Bump the actual package version")
                self.assertEqual(prepare_release.version_bumps(self.base, bump), [("0.1.2", bump)])
        self.assertEqual(self.mutations, [])

    def test_version_requires_a_package_version_string(self):
        for manifest in (
            '[package]\nname = "ms-mqtt-client"\n',
            '[package]\nversion = 1\n',
            '[package.version]\nworkspace = true\n',
        ):
            with self.subTest(manifest=manifest), patch.object(
                prepare_release, "git", return_value=manifest,
            ), self.assertRaisesRegex(ValueError, "string \\[package\\].version"):
                prepare_release.version_at(self.base)

    def test_recovery_after_tag_succeeds_but_draft_creation_fails(self):
        bump = self.commit_version("0.1.2")
        notes = self.notes_output([{
            "tag": "v0.1.2", "features": [], "fixes": ["Connections no longer stall."],
            "design_changes": [],
        }])
        prepare_release.release_push(REPOSITORY, self.base, bump)
        self.fail_release = True
        with self.assertRaisesRegex(RuntimeError, "Release creation failed"):
            prepare_release.finalize_notes(REPOSITORY, self.base, bump, notes)
        self.assertEqual(self.refs, {"v0.1.2": bump})
        self.assertEqual(self.releases, [])
        self.fail_release = False
        prepare_release.release_push(REPOSITORY, self.base, bump)
        prepare_release.finalize_notes(REPOSITORY, self.base, bump, notes)
        self.assertEqual(len(self.releases), 1)
        self.assertEqual(
            len([endpoint for endpoint, _ in self.mutations if endpoint == "git/refs"]), 1,
        )

    def test_conflicting_tag_is_never_moved(self):
        bump = self.commit_version("0.1.2")
        self.refs["v0.1.2"] = self.base
        with self.assertRaisesRegex(ValueError, "different commit"):
            prepare_release.release_push(REPOSITORY, self.base, bump)
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.refs["v0.1.2"], self.base)

    def test_existing_annotated_tag_is_resolved_without_matching_a_longer_tag(self):
        bump = self.commit_version("0.1.2")
        refs = [
            {"ref": "refs/tags/v0.1.20", "object": {"type": "commit", "sha": self.base}},
            {"ref": "refs/tags/v0.1.2", "object": {"type": "tag", "sha": "a" * 40}},
        ]
        with patch.object(prepare_release, "api", side_effect=[
            refs, {"object": {"type": "commit", "sha": bump}},
        ]):
            self.assertEqual(prepare_release.tag_commit(REPOSITORY, "v0.1.2"), bump)

    def test_multi_commit_push_creates_each_bump_in_order(self):
        first = self.commit_version("0.1.2")
        second = self.commit_version("0.2.0-rc.1")
        self.assertEqual(
            prepare_release.release_push(REPOSITORY, self.base, second),
            [("v0.1.2", first), ("v0.2.0-rc.1", second)],
        )
        prepare_release.finalize_notes(REPOSITORY, self.base, second, self.notes_output([
            {"tag": tag, "features": [], "fixes": [], "design_changes": []}
            for tag in ("v0.1.2", "v0.2.0-rc.1")
        ]))
        self.assertEqual([item["prerelease"] for item in self.releases], [False, True])

    def test_numeric_prerelease_order_and_promotion_to_stable(self):
        self.commit_version("0.2.0-rc.9")
        self.commit_version("0.2.0-rc.10")
        stable = self.commit_version("0.2.0")
        prepare_release.release_push(REPOSITORY, self.base, stable)
        prepare_release.finalize_notes(REPOSITORY, self.base, stable, self.notes_output([
            {"tag": tag, "features": [], "fixes": [], "design_changes": []}
            for tag in ("v0.2.0-rc.9", "v0.2.0-rc.10", "v0.2.0")
        ]))
        self.assertEqual([item["prerelease"] for item in self.releases], [True, True, False])

    def test_merge_uses_first_parent_history_and_tags_the_merge_commit(self):
        self.git("checkout", "-b", "bump")
        head = self.commit_version("0.1.2")
        self.git("checkout", "main")
        Path("source.rs").write_text("// Main advanced while the PR was open.\n")
        self.commit("Main advanced")
        self.git("merge", "--no-ff", "bump", "-m", "Merge version bump")
        merged = self.git("rev-parse", "HEAD")
        self.assertNotEqual(head, merged)
        self.assertEqual(prepare_release.release_push(REPOSITORY, self.base, merged), [("v0.1.2", merged)])

    def test_fast_forward_from_second_parent_is_rejected_before_tag_creation(self):
        self.git("checkout", "-b", "bump")
        self.commit_version("0.1.2")
        self.git("checkout", "main")
        Path("source.rs").write_text("// Main advanced while the PR was open.\n")
        previous_tip = self.commit("Main advanced")
        self.git("checkout", "bump")
        self.git("merge", "--no-ff", "main", "-m", "Merge main into version-bump branch")
        merged = self.git("rev-parse", "HEAD")
        self.git("checkout", "main")
        self.git("merge", "--ff-only", "bump")
        with self.assertRaisesRegex(ValueError, "first-parent"):
            prepare_release.release_push(REPOSITORY, previous_tip, merged)
        self.assertEqual(self.mutations, [])

    def test_invalid_or_decreasing_version_fails_before_creating_metadata(self):
        bump = self.commit_version("0.1.2")
        for index, version in enumerate(("0.1.0", "0.1.1", "0.1.2-rc.01", "not-a-version")):
            with self.subTest(version=version):
                self.git("checkout", "-b", f"invalid-version-{index}", bump)
                invalid = self.commit_version(version)
                with self.assertRaises(ValueError):
                    prepare_release.release_push(REPOSITORY, self.base, invalid)
                self.assertEqual(self.mutations, [])
        with self.assertRaisesRegex(ValueError, "fast-forward"):
            prepare_release.release_push(REPOSITORY, bump, self.base)
        with self.assertRaisesRegex(ValueError, "commit SHAs"):
            prepare_release.release_push(REPOSITORY, self.base, "main")

    def notes_output(self, entries):
        return {"items": [{"type": "write_release_notes", "notes": json.dumps(entries)}]}

    def test_previous_release_and_user_facing_note_sections(self):
        self.refs["v0.1.1"] = self.base
        self.releases.append({
            "id": 1, "tag_name": "v0.1.1", "draft": False,
            "published_at": "2026-11-01T10:00:00Z", "body": "Previous published notes.",
        })
        bump = self.commit_version("0.1.2")
        releases = prepare_release.release_push(REPOSITORY, self.base, bump)
        self.assertEqual(prepare_release.prepare_notes(REPOSITORY, releases), [{
            "tag": "v0.1.2", "source_revision": bump,
            "previous_tag": "v0.1.1", "previous_revision": self.base,
        }])
        notes = {
            "tag": "v0.1.2",
            "features": ["Applications can publish messages over WebSocket connections."],
            "fixes": ["Reconnecting no longer loses pending publish acknowledgements."],
            "design_changes": ["Configure reconnect behavior when creating the client."],
        }
        self.assertEqual(len(self.releases), 1)
        prepare_release.finalize_notes(REPOSITORY, self.base, bump, self.notes_output([notes]))
        self.assertEqual(self.releases[-1]["body"], (
            "## Features\n\n"
            "- Applications can publish messages over WebSocket connections.\n\n"
            "## Fixes\n\n"
            "- Reconnecting no longer loses pending publish acknowledgements.\n\n"
            "## Design Changes\n\n"
            "- Configure reconnect behavior when creating the client."
        ))
        self.assertTrue(self.releases[-1]["draft"])
        self.assertEqual(prepare_release.prepare_notes(REPOSITORY, releases), [])
        mutations = len(self.mutations)
        prepare_release.finalize_notes(REPOSITORY, self.base, bump, self.notes_output([notes]))
        self.assertEqual(len(self.mutations), mutations)

    def test_baseline_uses_most_recent_publication_including_prereleases_not_drafts(self):
        self.refs.update({"v0.1.0": self.base, "v0.2.0-rc.1": self.base})
        self.releases.extend([
            {
                "id": 1, "tag_name": "v0.1.0", "draft": False,
                "published_at": "2026-10-01T00:00:00Z",
            },
            {
                "id": 2, "tag_name": "v0.2.0-rc.1", "draft": False,
                "published_at": "2026-11-01T00:00:00Z",
            },
            {"id": 3, "tag_name": "v0.3.0", "draft": True, "published_at": None},
        ])
        bump = self.commit_version("0.2.0")
        releases = prepare_release.release_push(REPOSITORY, self.base, bump)
        self.assertEqual(prepare_release.prepare_notes(REPOSITORY, releases)[0]["previous_tag"], "v0.2.0-rc.1")

    def test_published_historical_sample_ignores_later_publications(self):
        sample = self.commit_version("0.1.2")
        newer = self.commit_version("0.1.3")
        unpublished = self.commit_version("0.1.4")
        self.refs.update({"v0.1.1": self.base, "v0.1.2": sample, "v0.1.3": newer})
        self.releases.extend([
            {
                "tag_name": "v0.1.1", "draft": False,
                "published_at": "2026-10-01T00:00:00Z",
            },
            {
                "tag_name": "v0.1.2", "draft": False,
                "published_at": "2026-11-01T00:00:00Z",
            },
            {
                "tag_name": "v0.1.3", "draft": False,
                "published_at": "2026-12-01T00:00:00Z",
            },
        ])
        for has_previous in (True, False):
            with self.subTest(has_previous=has_previous):
                queue = prepare_release.prepare_notes(
                    REPOSITORY, [("v0.1.2", sample)], dry_run=True,
                )
                self.assertEqual(queue, [{
                    "tag": "v0.1.2", "source_revision": sample,
                    "previous_tag": "v0.1.1" if has_previous else None,
                    "previous_revision": self.base if has_previous else None,
                }])
                if has_previous:
                    self.releases.pop(0)
        self.assertEqual(
            prepare_release.prepare_notes(
                REPOSITORY, [("v0.1.4", unpublished)],
            )[0]["previous_revision"],
            newer,
        )
        self.assertEqual(self.mutations, [])

    def test_staged_creation_and_existing_releases_are_preserved(self):
        bump = self.commit_version("0.1.2")
        releases = prepare_release.release_push(REPOSITORY, self.base, bump)
        self.assertIsNone(prepare_release.prepare_notes(REPOSITORY, releases)[0]["previous_revision"])
        output = self.notes_output([{
            "tag": "v0.1.2", "features": [], "fixes": ["Connections no longer stall."],
            "design_changes": [],
        }])
        mutations = len(self.mutations)
        prepare_release.finalize_notes(REPOSITORY, self.base, bump, output, dry_run=True)
        self.assertEqual(len(self.mutations), mutations)
        self.assertEqual(self.releases, [])
        self.releases.append({"tag_name": "v0.1.2", "body": "Maintainer-authored notes."})
        for draft in (True, False):
            with self.subTest(draft=draft):
                self.releases[0].update(body="Maintainer-authored notes.", draft=draft)
                prepare_release.finalize_notes(REPOSITORY, self.base, bump, output)
                self.assertEqual(len(self.mutations), mutations)
                self.assertEqual(self.releases[0]["body"], "Maintainer-authored notes.")

    def test_dry_run_plans_missing_tags_and_validates_notes_without_writes(self):
        bump = self.commit_version("0.1.2")
        planned = prepare_release.release_push(REPOSITORY, self.base, bump, dry_run=True)
        self.assertEqual(planned, [("v0.1.2", bump)])
        self.assertEqual(prepare_release.prepare_notes(REPOSITORY, planned, dry_run=True), [{
            "tag": "v0.1.2", "source_revision": bump,
            "previous_tag": None, "previous_revision": None,
        }])
        notes = self.notes_output([{
            "tag": "v0.1.2", "features": [], "fixes": ["Connections no longer stall."],
            "design_changes": [],
        }])
        prepare_release.finalize_notes(REPOSITORY, self.base, bump, notes, dry_run=True)
        self.assertEqual(self.refs, {})
        self.assertEqual(self.releases, [])
        self.assertEqual(self.mutations, [])

    def test_dry_run_rechecks_existing_release_and_rejects_conflicting_tag(self):
        bump = self.commit_version("0.1.2")
        self.refs["v0.1.2"] = bump
        existing = {
            "id": 1, "tag_name": "v0.1.2", "draft": False,
            "published_at": "2026-11-01T10:00:00Z", "body": "Maintainer-authored notes.",
        }
        self.releases.append(existing.copy())
        self.assertTrue(prepare_release.prepare_notes(
            REPOSITORY, [("v0.1.2", bump)], dry_run=True,
        ))
        with self.assertRaisesRegex(ValueError, "omitted release notes"):
            prepare_release.finalize_notes(
                REPOSITORY, self.base, bump, self.notes_output([]), dry_run=True,
            )
        self.refs["v0.1.2"] = self.base
        with self.assertRaisesRegex(ValueError, "different commit"):
            prepare_release.release_push(REPOSITORY, self.base, bump, dry_run=True)
        self.assertEqual(self.releases, [existing])
        self.assertEqual(self.mutations, [])

    def test_workflow_only_pr_uses_historical_sample_and_cannot_disable_dry_run(self):
        bump = self.commit_version("0.1.2")
        Path("workflow.yaml").write_text("name: Updated workflow\n")
        head = self.commit("Workflow-only change")
        output = Path("job-output")
        arguments = [
            "--repository", REPOSITORY, "--before", bump, "--after", head,
            "--dry-run", "false",
        ]
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}), patch(
            "sys.argv", ["prepare_release.py", "prepare", *arguments, "--output", str(output)],
        ):
            self.assertEqual(prepare_release.main(), 0)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["dry_run"], "true")
        self.assertEqual((values["before"], values["after"]), (self.base, bump))
        self.assertEqual(json.loads(values["queue"])[0]["source_revision"], bump)
        notes = Path("notes.json")
        notes.write_text(json.dumps(self.notes_output([{
            "tag": "v0.1.2", "features": [], "fixes": [], "design_changes": [],
        }])))
        with patch.dict(os.environ, {
            "GITHUB_EVENT_NAME": "pull_request", "GH_AW_DETECTION_CONCLUSION": "success",
            "GH_AW_AGENT_OUTPUT": str(notes),
        }), patch("sys.argv", [
            "prepare_release.py", "finalize", "--repository", REPOSITORY,
            "--before", values["before"], "--after", values["after"], "--dry-run", "false",
        ]):
            self.assertEqual(prepare_release.main(), 0)
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.refs, {})
        self.assertEqual(self.releases, [])

    def test_validation_requires_an_available_version_bump_sample(self):
        with self.assertRaisesRegex(ValueError, "requires a version-bump sample"):
            prepare_release.validation_revisions(REPOSITORY, self.base, self.base)
        self.assertEqual(self.mutations, [])

    def test_validation_skips_invalid_history_but_keeps_its_own_range_strict(self):
        bump = self.commit_version("0.1.2")
        for index, version in enumerate(("0.1.1", "not-a-version")):
            with self.subTest(version=version):
                self.git("checkout", "-b", f"invalid-history-{index}", bump)
                invalid = self.commit_version(version)
                if version == "not-a-version":
                    before = self.commit_version("0.1.2")
                else:
                    before = invalid
                Path("workflow.yaml").write_text("name: Workflow-only validation\n")
                head = self.commit("Workflow-only change")
                errors = io.StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(
                        prepare_release.validation_revisions(REPOSITORY, before, head),
                        (self.base, bump),
                    )
                self.assertIn("Skipping invalid historical version-bump sample", errors.getvalue())
                with self.assertRaises(ValueError):
                    prepare_release.validation_revisions(REPOSITORY, bump, invalid)
        self.assertEqual(self.mutations, [])

    def test_validation_skips_missing_historical_manifests_but_not_its_own_range(self):
        bump = self.commit_version("0.1.2")
        Path("Cargo.toml").unlink()
        deleted = self.commit("Remove manifest")
        Path("Cargo.toml").write_text(MANIFEST.format("0.1.2"))
        restored = self.commit("Restore manifest")
        Path("workflow.yaml").write_text("name: Workflow-only validation\n")
        head = self.commit("Workflow-only change")
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(
                prepare_release.validation_revisions(REPOSITORY, restored, head),
                (self.base, bump),
            )
        self.assertIn("missing Cargo.toml", errors.getvalue())
        with self.assertRaises(RuntimeError):
            prepare_release.validation_revisions(REPOSITORY, bump, deleted)
        self.assertEqual(self.mutations, [])

    def test_validation_skips_conflicting_historical_tags_but_not_its_own_range(self):
        bump = self.commit_version("0.1.2")
        self.refs["v0.1.2"] = bump
        reverted = self.commit_version("0.1.1")
        restored = self.commit_version("0.1.2")
        Path("workflow.yaml").write_text("name: Workflow-only validation\n")
        head = self.commit("Workflow-only change")
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(
                prepare_release.validation_revisions(REPOSITORY, restored, head),
                (self.base, bump),
            )
        self.assertIn("different commit", errors.getvalue())
        self.assertEqual(
            prepare_release.validation_revisions(REPOSITORY, reverted, restored),
            (reverted, restored),
        )
        with self.assertRaisesRegex(ValueError, "different commit"):
            prepare_release.release_push(REPOSITORY, reverted, restored, dry_run=True)
        self.assertEqual(self.refs, {"v0.1.2": bump})
        self.assertEqual(self.mutations, [])

    def test_validation_does_not_suppress_git_or_api_failures(self):
        self.commit_version("0.1.2")
        before = self.commit_version("0.1.3")
        Path("workflow.yaml").write_text("name: Workflow-only validation\n")
        head = self.commit("Workflow-only change")
        original_git = prepare_release.git

        def fail_tree_read(*arguments):
            if arguments[0] == "ls-tree":
                raise RuntimeError("Historical tree read failed")
            return original_git(*arguments)

        with patch.object(prepare_release, "git", side_effect=fail_tree_read):
            with self.assertRaisesRegex(RuntimeError, "Historical tree read failed"):
                prepare_release.validation_revisions(REPOSITORY, before, head)
        with patch.object(prepare_release, "gh", side_effect=RuntimeError("API unavailable")):
            with self.assertRaisesRegex(RuntimeError, "API unavailable"):
                prepare_release.validation_revisions(REPOSITORY, before, head)
        with patch.object(prepare_release, "gh", side_effect=["invalid JSON", "[]"]):
            with self.assertRaises(json.JSONDecodeError):
                prepare_release.validation_revisions(REPOSITORY, before, head)
        self.assertEqual(self.mutations, [])

    def test_production_plan_does_not_create_tags_before_the_write_job(self):
        bump = self.commit_version("0.1.2")
        output = Path("job-output")
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "push"}), patch("sys.argv", [
            "prepare_release.py", "plan", "--repository", REPOSITORY,
            "--before", self.base, "--after", bump, "--output", str(output),
        ]):
            self.assertEqual(prepare_release.main(), 0)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["dry_run"], "false")
        self.assertEqual(values["has_notes"], "true")
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.refs, {})

    def test_concurrent_release_creation_and_publication_cannot_be_overwritten(self):
        bump = self.commit_version("0.1.2")
        prepare_release.release_push(REPOSITORY, self.base, bump)
        output = self.notes_output([{
            "tag": "v0.1.2", "features": [], "fixes": ["Connections no longer stall."],
            "design_changes": [],
        }])
        original_lookup = prepare_release.tag_commit

        def publish_during_tag_lookup(repository, tag):
            self.releases.append({
                "tag_name": tag, "body": "Maintainer-authored and published.", "draft": False,
            })
            return original_lookup(repository, tag)

        with patch.object(prepare_release, "tag_commit", side_effect=publish_during_tag_lookup):
            prepare_release.finalize_notes(REPOSITORY, self.base, bump, output)
        self.assertEqual(self.releases, [{
            "tag_name": "v0.1.2", "body": "Maintainer-authored and published.", "draft": False,
        }])
        prepare_release.finalize_notes(REPOSITORY, self.base, bump, output)
        self.assertEqual(self.releases[0]["body"], "Maintainer-authored and published.")
        self.assertFalse(self.releases[0]["draft"])

    def test_successful_duplicate_draft_creation_fails_and_preserves_manual_notes(self):
        bump = self.commit_version("0.1.2")
        prepare_release.release_push(REPOSITORY, self.base, bump)
        output = self.notes_output([{
            "tag": "v0.1.2", "features": [], "fixes": ["Connections no longer stall."],
            "design_changes": [],
        }])
        manual = {
            "id": 100, "tag_name": "v0.1.2", "draft": True, "body": "Maintainer-authored notes.",
        }
        original_api = prepare_release.api

        def race_during_creation(repository, endpoint, **payload):
            if endpoint == "releases" and payload:
                self.releases.append(manual.copy())
            return original_api(repository, endpoint, **payload)

        with patch.object(prepare_release, "api", side_effect=race_during_creation):
            with self.assertRaisesRegex(ValueError, "Multiple GitHub releases.*before retrying"):
                prepare_release.finalize_notes(REPOSITORY, self.base, bump, output)
        self.assertEqual(len(self.releases), 2)
        self.assertEqual(self.releases[0], manual)
        self.assertEqual(self.releases[1]["body"], "## Fixes\n\n- Connections no longer stall.")
        self.releases.pop()
        mutations = len(self.mutations)
        prepare_release.finalize_notes(REPOSITORY, self.base, bump, output)
        self.assertEqual(self.releases, [manual])
        self.assertEqual(len(self.mutations), mutations)

    def test_notes_cannot_target_another_release_or_omit_missing_releases(self):
        bump = self.commit_version("0.1.2")
        prepare_release.release_push(REPOSITORY, self.base, bump)
        notes = {"features": [], "fixes": [], "design_changes": []}
        mutations = len(self.mutations)
        for entries in (
            [], [{"tag": "v0.1.1", **notes}],
            [{"tag": "v0.1.2", **notes}, {"tag": "v0.1.2", **notes}],
        ):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                prepare_release.finalize_notes(REPOSITORY, self.base, bump, self.notes_output(entries))
        with self.assertRaisesRegex(ValueError, "exactly one"):
            prepare_release.finalize_notes(REPOSITORY, self.base, bump, {"items": []})
        self.refs["v0.1.2"] = self.base
        with self.assertRaisesRegex(ValueError, "no longer points"):
            prepare_release.finalize_notes(
                REPOSITORY, self.base, bump, self.notes_output([{"tag": "v0.1.2", **notes}]),
            )
        self.assertEqual(len(self.mutations), mutations)

    def test_cli_handoff_requires_detection_success_before_reading_notes(self):
        bump = self.commit_version("0.1.2")
        arguments = [
            "--repository", REPOSITORY, "--before", self.base, "--after", bump,
        ]
        output = Path("job-output")
        summary = Path("step-summary")
        with patch.dict(os.environ, {
            "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_EVENT_NAME": "push",
        }), patch(
            "sys.argv", ["prepare_release.py", "prepare", *arguments, "--output", str(output)],
        ):
            self.assertEqual(prepare_release.main(), 0)
        self.assertEqual(summary.read_text(), (
            "## Release preparation\n\n"
            f"- [v0.1.2](https://github.com/{REPOSITORY}/releases/tag/v0.1.2) at `{bump}`\n"
            "\nCrate publication and GitHub release publication remain manual.\n"
        ))
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["has_notes"], "true")
        self.assertEqual(json.loads(values["queue"])[0]["source_revision"], bump)
        for verdict in (None, "", "warning", "failure", "skipped"):
            with self.subTest(verdict=verdict):
                environment = {"GH_AW_DETECTION_CONCLUSION": verdict} if verdict is not None else {}
                errors = io.StringIO()
                with patch.dict(os.environ, environment, clear=True), patch(
                    "sys.argv", ["prepare_release.py", "finalize", *arguments],
                ), patch.object(
                    Path, "read_text", side_effect=AssertionError("Unapproved agent notes were read"),
                ), redirect_stderr(errors):
                    self.assertEqual(prepare_release.main(), 1)
                self.assertIn("successful threat-detection verdict", errors.getvalue())
        self.assertEqual(self.releases, [])
        notes = Path("notes.json")
        notes.write_text(json.dumps(self.notes_output([{
            "tag": "v0.1.2", "features": [], "fixes": ["Connections no longer stall."],
            "design_changes": [],
        }])))
        with patch.dict(os.environ, {
            "GITHUB_EVENT_NAME": "push", "GH_AW_DETECTION_CONCLUSION": "success",
            "GH_AW_AGENT_OUTPUT": str(notes),
        }), patch("sys.argv", ["prepare_release.py", "finalize", *arguments]):
            self.assertEqual(prepare_release.main(), 0)
        self.assertEqual(self.releases[0]["body"], "## Fixes\n\n- Connections no longer stall.")


class NoteFormatTests(unittest.TestCase):
    def test_empty_sections_are_omitted_without_a_generated_changelog(self):
        self.assertEqual(prepare_release.render_notes({
            "features": [], "fixes": ["Connections no longer stall."], "design_changes": [],
        }), "## Fixes\n\n- Connections no longer stall.")
        self.assertEqual(prepare_release.render_notes({
            "features": [], "fixes": [], "design_changes": [],
        }), "No user-facing changes.")

    def test_only_short_single_line_bullets_and_known_sections_are_accepted(self):
        notes = {"features": [], "fixes": [], "design_changes": []}
        self.assertEqual(
            prepare_release.render_notes({**notes, "fixes": ["A" * 200]}), "## Fixes\n\n- " + "A" * 200,
        )
        for bullet in ("", "A" * 201, "two\nlines", "- Already prefixed", "## Heading", "<b>HTML</b>"):
            with self.subTest(bullet=bullet), self.assertRaises(ValueError):
                prepare_release.render_notes({**notes, "fixes": [bullet]})
        for invalid in (
            {**notes, "infrastructure": ["Update CI."]}, {**notes, "features": "not an array"},
            {"features": [], "fixes": []},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                prepare_release.render_notes(invalid)


if __name__ == "__main__":
    unittest.main()
