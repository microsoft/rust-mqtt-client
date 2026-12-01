# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import release


REPOSITORY = "owner/repository"
MANIFEST = '[package]\nname = "ms-mqtt-client"\nversion = "{}"\n\n[dependencies]\nbytes = "1"\n'


class ReleaseTests(unittest.TestCase):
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
        context.enter_context(patch.object(release, "gh", side_effect=self.github))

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
            self.assertTrue(payload["draft"])
            self.assertTrue(payload["generate_release_notes"])
            self.assertEqual(self.refs[payload["tag_name"]], payload["target_commitish"])
            self.releases.append(payload)
            return json.dumps(payload)
        self.fail(f"Unexpected GitHub request: {arguments}")

    def test_tags_bump_commit_not_later_branch_tip_and_retries_without_changes(self):
        bump = self.commit_version("0.1.2")
        Path("source.rs").write_text("// A later, non-version change.\n")
        tip = self.commit("Later source change")
        self.assertEqual(release.release_push(REPOSITORY, self.base, tip), [("v0.1.2", bump)])
        self.assertEqual(self.refs, {"v0.1.2": bump})
        self.releases[0].update(body="Human-edited notes", draft=False)
        mutations = len(self.mutations)
        release.release_push(REPOSITORY, self.base, tip)
        self.assertEqual(len(self.mutations), mutations)
        self.assertEqual(self.releases[0]["body"], "Human-edited notes")
        self.assertFalse(self.releases[0]["draft"])

    def test_unchanged_root_version_and_branch_creation_do_nothing(self):
        Path("Cargo.toml").write_text(MANIFEST.format("0.1.1").replace('bytes = "1"', 'bytes = "2"'))
        dependency_update = self.commit("Dependency version changed")
        self.assertEqual(release.release_push(REPOSITORY, self.base, dependency_update), [])
        self.assertEqual(release.release_push(REPOSITORY, "0" * 40, dependency_update), [])
        self.assertEqual(release.release_push(REPOSITORY, dependency_update, "0" * 40), [])
        self.assertEqual(self.mutations, [])

    def test_recovery_after_tag_succeeds_but_draft_creation_fails(self):
        bump = self.commit_version("0.1.2")
        self.fail_release = True
        with self.assertRaisesRegex(RuntimeError, "Release creation failed"):
            release.release_push(REPOSITORY, self.base, bump)
        self.assertEqual(self.refs, {"v0.1.2": bump})
        self.assertEqual(self.releases, [])
        self.fail_release = False
        release.release_push(REPOSITORY, self.base, bump)
        self.assertEqual(len(self.releases), 1)
        self.assertEqual(
            len([endpoint for endpoint, _ in self.mutations if endpoint == "git/refs"]), 1,
        )

    def test_conflicting_tag_is_never_moved(self):
        bump = self.commit_version("0.1.2")
        self.refs["v0.1.2"] = self.base
        with self.assertRaisesRegex(ValueError, "different commit"):
            release.release_push(REPOSITORY, self.base, bump)
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.refs["v0.1.2"], self.base)

    def test_existing_annotated_tag_is_resolved_without_matching_a_longer_tag(self):
        bump = self.commit_version("0.1.2")
        refs = [
            {"ref": "refs/tags/v0.1.20", "object": {"type": "commit", "sha": self.base}},
            {"ref": "refs/tags/v0.1.2", "object": {"type": "tag", "sha": "a" * 40}},
        ]
        with patch.object(release, "api", side_effect=[
            refs, {"object": {"type": "commit", "sha": bump}},
        ]):
            self.assertEqual(release.tag_commit(REPOSITORY, "v0.1.2"), bump)

    def test_multi_commit_push_creates_each_bump_in_order(self):
        first = self.commit_version("0.1.2")
        second = self.commit_version("0.2.0-rc.1")
        self.assertEqual(
            release.release_push(REPOSITORY, self.base, second),
            [("v0.1.2", first), ("v0.2.0-rc.1", second)],
        )
        self.assertEqual([item["prerelease"] for item in self.releases], [False, True])

    def test_numeric_prerelease_order_and_promotion_to_stable(self):
        self.commit_version("0.2.0-rc.9")
        self.commit_version("0.2.0-rc.10")
        stable = self.commit_version("0.2.0")
        release.release_push(REPOSITORY, self.base, stable)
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
        self.assertEqual(release.release_push(REPOSITORY, self.base, merged), [("v0.1.2", merged)])

    def test_invalid_or_decreasing_version_fails_before_creating_metadata(self):
        bump = self.commit_version("0.1.2")
        for index, version in enumerate(("0.1.0", "0.1.2-rc.01", "not-a-version")):
            with self.subTest(version=version):
                self.git("checkout", "-b", f"invalid-version-{index}", bump)
                invalid = self.commit_version(version)
                with self.assertRaises(ValueError):
                    release.release_push(REPOSITORY, self.base, invalid)
                self.assertEqual(self.mutations, [])
        with self.assertRaisesRegex(ValueError, "fast-forward"):
            release.release_push(REPOSITORY, bump, self.base)
        with self.assertRaisesRegex(ValueError, "commit SHAs"):
            release.release_push(REPOSITORY, self.base, "main")


if __name__ == "__main__":
    unittest.main()
