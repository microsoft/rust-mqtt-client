#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

from report_advisories import gh


NOTE_SECTIONS = (
    ("features", "Features"),
    ("fixes", "Fixes"),
    ("design_changes", "Design Changes"),
)


def git(*arguments):
    result = subprocess.run(["git", *arguments], capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"Git command failed: {result.stderr.strip()}")
    return result.stdout.strip()


def version_key(version):
    match = re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
        version,
    )
    if match is None:
        raise ValueError(f"Invalid release version: {version!r}")
    prerelease = []
    for identifier in match[4].split(".") if match[4] else []:
        if identifier.isdecimal():
            if len(identifier) > 1 and identifier.startswith("0"):
                raise ValueError(f"Prerelease numbers must not have leading zeros: {version}")
            prerelease.append((0, int(identifier)))
        else:
            prerelease.append((1, identifier))
    return tuple(int(match[index]) for index in (1, 2, 3)) + (
        (0, tuple(prerelease)) if match[4] else (1,),
    )


def version_at(commit):
    manifest = tomllib.loads(git("show", f"{commit}:Cargo.toml"))
    package = manifest.get("package")
    if not isinstance(package, dict) or not isinstance(package.get("version"), str):
        raise ValueError(f"Cargo.toml at {commit} must have a string [package].version")
    version = package["version"]
    version_key(version)
    return version


def api(repository, endpoint, **payload):
    arguments = ["api", f"repos/{repository}/{endpoint}"]
    if payload:
        arguments += ["--method", "POST", "--input", "-"]
    return json.loads(gh(*arguments, body=json.dumps(payload) if payload else None))


def repository_releases(repository):
    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/releases", "-f", "per_page=100",
    ))
    return [item for page in pages for item in page]


def find_release(releases, tag):
    matches = [item for item in releases if item["tag_name"] == tag]
    if len(matches) > 1:
        raise ValueError(
            f"Multiple GitHub releases found for {tag}; inspect and remove unwanted duplicate "
            "drafts before retrying"
        )
    return matches[0] if matches else None


def tag_commit(repository, tag):
    refs = [
        ref for ref in api(repository, f"git/matching-refs/tags/{tag}")
        if ref["ref"] == f"refs/tags/{tag}"
    ]
    if not refs:
        return None
    if len(refs) != 1:
        raise ValueError(f"Multiple refs found for {tag}")
    target = refs[0]["object"]
    while target["type"] == "tag":
        target = api(repository, f"git/tags/{target['sha']}")["object"]
    if target["type"] != "commit":
        raise ValueError(f"Tag {tag} does not reference a commit")
    return target["sha"]


def ensure_tag(repository, version, commit, dry_run=False):
    tag = f"v{version}"
    existing = tag_commit(repository, tag)
    if existing is not None and existing != commit:
        raise ValueError(f"Tag {tag} points to a different commit; it will not be moved")
    if existing is None:
        if dry_run:
            print(f"Dry run: would create tag {tag} at {commit}.")
            return tag
        api(repository, "git/refs", ref=f"refs/tags/{tag}", sha=commit)
    if tag_commit(repository, tag) != commit:
        raise ValueError(f"Tag {tag} does not point to version-bump commit {commit}")

    print(f"Release tag {tag} points to version-bump commit {commit}.")
    return tag


def version_bumps(before, after):
    if any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (before, after)):
        raise ValueError("Push boundaries must be full, lowercase commit SHAs")
    if before == "0" * 40 or after == "0" * 40:
        print("Branch creation/deletion is not a version bump; no release metadata was created.")
        return []
    if git("merge-base", before, after) != before:
        raise ValueError("Release preparation requires a fast-forward push")

    bumps = []
    commits = git("rev-list", "--first-parent", "--reverse", f"{before}..{after}").splitlines()
    parent = before
    for commit in commits:
        if git("rev-parse", f"{commit}^") != parent:
            raise ValueError("The previous branch tip must be on the new tip's first-parent chain")
        previous = version_at(parent)
        version = version_at(commit)
        parent = commit
        if previous == version:
            continue
        if version_key(version) <= version_key(previous):
            raise ValueError(f"The crate version must increase at {commit}: {previous} -> {version}")
        bumps.append((version, commit))
    if not bumps:
        print("The crate version is unchanged; no release metadata was created.")
    return bumps


def validation_revisions(repository, before, after):
    if version_bumps(before, after):
        return before, after
    for commit in git("log", "--first-parent", "--format=%H", after, "--", "Cargo.toml").splitlines():
        parents = git("rev-list", "--parents", "-n", "1", commit).split()
        if len(parents) < 2:
            continue
        if not all(
            git("ls-tree", "--full-tree", "--name-only", revision, "--", "Cargo.toml")
            for revision in (parents[1], commit)
        ):
            print(
                f"Skipping invalid historical version-bump sample {commit}: missing Cargo.toml",
                file=sys.stderr,
            )
            continue
        try:
            releases = release_push(repository, parents[1], commit, dry_run=True)
        except json.JSONDecodeError:
            raise
        except ValueError as error:
            print(f"Skipping invalid historical version-bump sample {commit}: {error}", file=sys.stderr)
            continue
        if releases:
            print(
                f"Dry run: this change has no version bump; validating the historical "
                f"version-bump sample {commit} without changing its tag or release."
            )
            return parents[1], commit
    raise ValueError("Dry-run validation requires a version-bump sample in repository history")


def release_push(repository, before, after, dry_run=False):
    return [
        (ensure_tag(repository, version, commit, dry_run=dry_run), commit)
        for version, commit in version_bumps(before, after)
    ]


def prepare_notes(repository, releases, dry_run=False):
    if not releases:
        return []
    existing = repository_releases(repository)
    queue = []
    for tag, commit in releases:
        current = find_release(existing, tag)
        if current is not None and not dry_run:
            print(f"Preserving existing notes and visibility for {tag}.")
            continue
        published = [
            item for item in existing
            if not item["draft"] and item["published_at"] and item["tag_name"] != tag
        ]
        if dry_run and current is not None and not current["draft"]:
            published = [
                item for item in published if item["published_at"] < current["published_at"]
            ]
        previous = max(published, key=lambda item: item["published_at"]) if published else None
        previous_tag = previous["tag_name"] if previous else None
        previous_commit = tag_commit(repository, previous_tag) if previous_tag else None
        if previous_tag and previous_commit is None:
            raise ValueError(f"Previous release tag {previous_tag} is missing")
        queue.append({
            "tag": tag, "source_revision": commit,
            "previous_tag": previous_tag, "previous_revision": previous_commit,
        })
    return queue


def render_notes(notes):
    if not isinstance(notes, dict) or set(notes) != {key for key, _ in NOTE_SECTIONS}:
        raise ValueError("Notes must contain only features, fixes, and design_changes arrays")
    sections = []
    for key, title in NOTE_SECTIONS:
        bullets = notes[key]
        if not isinstance(bullets, list):
            raise ValueError(f"{title} must be an array of short bullet strings")
        for bullet in bullets:
            if (
                not isinstance(bullet, str) or not bullet or bullet != bullet.strip()
                or len(bullet) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in bullet)
                or bullet.startswith(("- ", "* ", "#", ">", "```"))
                or "<" in bullet or ">" in bullet
            ):
                raise ValueError(f"{title} bullets must be single-line text, 1-200 characters")
        if bullets:
            sections.append(f"## {title}\n\n" + "\n".join(f"- {bullet}" for bullet in bullets))
    return "\n\n".join(sections) if sections else "No user-facing changes."


def finalize_notes(repository, before, after, output, dry_run=False):
    expected = {f"v{version}": commit for version, commit in version_bumps(before, after)}
    items = [
        item for item in output["items"] if item["type"] == "write_release_notes"
    ]
    if len(items) != 1:
        raise ValueError("The agent must submit exactly one release-notes output")
    proposed = json.loads(items[0]["notes"])
    if not isinstance(proposed, list):
        raise ValueError("Release notes must be a JSON array")
    bodies = {}
    for note in proposed:
        if not isinstance(note, dict) or set(note) != {"tag"} | {key for key, _ in NOTE_SECTIONS}:
            raise ValueError("Each release entry must contain tag and the three note arrays")
        tag = note["tag"]
        if not isinstance(tag, str) or tag not in expected or tag in bodies:
            raise ValueError(f"Unexpected or duplicate release tag: {tag!r}")
        bodies[tag] = render_notes({key: note[key] for key, _ in NOTE_SECTIONS})
    releases = repository_releases(repository)
    for tag in expected:
        if (dry_run or find_release(releases, tag) is None) and tag not in bodies:
            raise ValueError(f"The agent omitted release notes for {tag}")
    for tag, body in bodies.items():
        commit = expected[tag]
        existing_tag = tag_commit(repository, tag)
        if existing_tag != commit and not (dry_run and existing_tag is None):
            raise ValueError(f"Tag {tag} no longer points to version-bump commit {commit}")
        if dry_run:
            print(f"Dry-run notes for {tag}:\n{body}")
            continue
        if find_release(repository_releases(repository), tag) is not None:
            print(f"Preserving {tag}: a GitHub release already exists.")
            continue
        created = api(
            repository, "releases", tag_name=tag, target_commitish=commit, name=tag, draft=True,
            prerelease="-" in tag.split("+", 1)[0], body=body,
        )
        current = find_release(repository_releases(repository), tag)
        if current is None or current["id"] != created["id"]:
            raise ValueError(
                f"Could not uniquely verify new release {created['id']} for {tag}; "
                "inspect the releases before retrying"
            )
        print(f"Created draft release notes for {tag}; publication remains manual.")


def main():
    parser = argparse.ArgumentParser(description="Create tags and draft notes for version bumps.")
    parser.add_argument("operation", choices=["plan", "prepare", "finalize"])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--before", required=True)
    parser.add_argument("--after", required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", choices=["true", "false"], default="false")
    args = parser.parse_args()
    try:
        dry_run = (
            args.dry_run == "true"
            or os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
            or os.environ.get("GH_AW_SAFE_OUTPUTS_STAGED") == "true"
        )
        if args.operation == "finalize":
            if os.environ.get("GH_AW_DETECTION_CONCLUSION") != "success":
                raise ValueError("A successful threat-detection verdict is required before reading notes")
            finalize_notes(
                args.repository, args.before, args.after,
                json.loads(Path(os.environ["GH_AW_AGENT_OUTPUT"]).read_text()),
                dry_run=dry_run,
            )
            return 0
        before, after = (
            validation_revisions(args.repository, args.before, args.after)
            if dry_run else (args.before, args.after)
        )
        releases = release_push(
            args.repository, before, after, dry_run=dry_run or args.operation == "plan",
        )
        queue = prepare_notes(args.repository, releases, dry_run=dry_run)
        if args.output:
            with args.output.open("a") as output:
                output.write(f"has_notes={str(bool(queue)).lower()}\n")
                output.write("queue=" + json.dumps(queue, separators=(",", ":")) + "\n")
                output.write(f"before={before}\nafter={after}\ndry_run={str(dry_run).lower()}\n")
        if os.environ.get("GITHUB_STEP_SUMMARY") and releases:
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
                summary.write("## Release preparation\n\n")
                for tag, commit in releases:
                    summary.write(
                        f"- [{tag}](https://github.com/{args.repository}/releases/tag/{tag})"
                        f" at `{commit}`\n"
                    )
                if dry_run:
                    summary.write("\nDry run: no tags or GitHub releases were changed.\n")
                else:
                    summary.write("\nCrate publication and GitHub release publication remain manual.\n")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        print(f"Release preparation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
