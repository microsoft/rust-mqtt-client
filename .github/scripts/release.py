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

from report_advisories import gh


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
    manifest = git("show", f"{commit}:Cargo.toml")
    package = re.search(
        r"(?ms)^\[package\][ \t]*(?:#[^\r\n]*)?\r?\n(.*?)(?=^\[|\Z)", manifest,
    )
    if package is None:
        raise ValueError(f"Cargo.toml at {commit} has no [package] table")
    versions = re.findall(
        r"""(?m)^[ \t]*version[ \t]*=[ \t]*(["'])([^"'\r\n]+)\1[ \t]*(?:#[^\r\n]*)?\r?$""",
        package[1],
    )
    if len(versions) != 1:
        raise ValueError(f"Cargo.toml at {commit} must have one literal [package].version")
    version = versions[0][1]
    version_key(version)
    return version


def api(repository, endpoint, **payload):
    arguments = ["api", f"repos/{repository}/{endpoint}"]
    if payload:
        arguments += ["--method", "POST", "--input", "-"]
    return json.loads(gh(*arguments, body=json.dumps(payload) if payload else None))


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


def ensure_release(repository, version, commit):
    tag = f"v{version}"
    existing = tag_commit(repository, tag)
    if existing is not None and existing != commit:
        raise ValueError(f"Tag {tag} points to a different commit; it will not be moved")
    if existing is None:
        api(repository, "git/refs", ref=f"refs/tags/{tag}", sha=commit)
    if tag_commit(repository, tag) != commit:
        raise ValueError(f"Tag {tag} does not point to version-bump commit {commit}")

    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/releases", "-f", "per_page=100",
    ))
    releases = [item for page in pages for item in page if item["tag_name"] == tag]
    if len(releases) > 1:
        raise ValueError(f"Multiple GitHub releases found for {tag}")
    if releases:
        print(f"Reusing the existing GitHub release for {tag}; notes and visibility are unchanged.")
    else:
        api(
            repository, "releases", tag_name=tag, target_commitish=commit, name=tag, draft=True,
            prerelease="-" in version.split("+", 1)[0], generate_release_notes=True,
            body=f"Version-bump commit: [{commit}](https://github.com/{repository}/commit/{commit}).",
        )
        print(f"Created draft GitHub release {tag} at {commit}.")
    return tag


def release_push(repository, before, after):
    if any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (before, after)):
        raise ValueError("Push boundaries must be full, lowercase commit SHAs")
    if before == "0" * 40 or after == "0" * 40:
        print("Branch creation/deletion is not a version bump; no release metadata was created.")
        return []
    if git("merge-base", before, after) != before:
        raise ValueError("Release metadata requires a fast-forward push")

    bumps = []
    commits = git("rev-list", "--first-parent", "--reverse", f"{before}..{after}").splitlines()
    for commit in commits:
        previous = version_at(git("rev-parse", f"{commit}^"))
        version = version_at(commit)
        if previous == version:
            continue
        if version_key(version) <= version_key(previous):
            raise ValueError(f"The crate version must increase at {commit}: {previous} -> {version}")
        bumps.append((version, commit))
    if not bumps:
        print("The crate version is unchanged; no release metadata was created.")
    return [(ensure_release(repository, version, commit), commit) for version, commit in bumps]


def main():
    parser = argparse.ArgumentParser(description="Create tags and draft notes for version bumps.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--before", required=True)
    parser.add_argument("--after", required=True)
    args = parser.parse_args()
    try:
        releases = release_push(args.repository, args.before, args.after)
        if os.environ.get("GITHUB_STEP_SUMMARY") and releases:
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
                summary.write("## Release metadata\n\n")
                for tag, commit in releases:
                    summary.write(
                        f"- [{tag}](https://github.com/{args.repository}/releases/tag/{tag})"
                        f" at `{commit}`\n"
                    )
                summary.write("\nCrate publication and GitHub release publication remain manual.\n")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        print(f"Release metadata failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
