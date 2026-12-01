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


def api(repository, endpoint, *, method=None, **payload):
    arguments = ["api", f"repos/{repository}/{endpoint}"]
    if method or payload:
        arguments += ["--method", method or "POST", "--input", "-"]
    return json.loads(gh(*arguments, body=json.dumps(payload) if payload else None))


def repository_releases(repository):
    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/releases", "-f", "per_page=100",
    ))
    return [item for page in pages for item in page]


def release_for_tag(releases, tag):
    matches = [item for item in releases if item["tag_name"] == tag]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one GitHub release for {tag}; found {len(matches)}")
    return matches[0]


def pending_notes(commit):
    return (
        f"<!-- release-notes:pending:{commit} -->\n\n"
        "Release notes are awaiting AI drafting and maintainer review."
    )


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

    releases = [item for item in repository_releases(repository) if item["tag_name"] == tag]
    if len(releases) > 1:
        raise ValueError(f"Multiple GitHub releases found for {tag}")
    if releases:
        print(f"Reusing the existing GitHub release for {tag}; notes and visibility are unchanged.")
    else:
        api(
            repository, "releases", tag_name=tag, target_commitish=commit, name=tag, draft=True,
            prerelease="-" in version.split("+", 1)[0], body=pending_notes(commit),
        )
        print(f"Created draft GitHub release {tag} at {commit}.")
    return tag


def version_bumps(before, after):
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
    return bumps


def release_push(repository, before, after):
    return [
        (ensure_release(repository, version, commit), commit)
        for version, commit in version_bumps(before, after)
    ]


def prepare_notes(repository, releases):
    if not releases:
        return []
    existing = repository_releases(repository)
    queue = []
    for tag, commit in releases:
        current = release_for_tag(existing, tag)
        if not current["draft"] or current["body"] != pending_notes(commit):
            print(f"Preserving existing notes and visibility for {tag}.")
            continue
        published = [
            item for item in existing
            if not item["draft"] and item["published_at"] and item["tag_name"] != tag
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


def preview_notes(repository):
    published = sorted(
        (
            item for item in repository_releases(repository)
            if not item["draft"] and item["published_at"]
        ),
        key=lambda item: item["published_at"], reverse=True,
    )
    if len(published) < 2:
        raise ValueError("A preview requires two published GitHub releases to compare")
    current, previous = published[:2]
    commit = tag_commit(repository, current["tag_name"])
    previous_commit = tag_commit(repository, previous["tag_name"])
    if not commit or not previous_commit:
        raise ValueError("Both preview release tags must reference existing commits")
    return [{
        "tag": current["tag_name"], "source_revision": commit,
        "previous_tag": previous["tag_name"], "previous_revision": previous_commit,
    }]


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


def proposed_notes(output, expected, output_type="write_release_notes"):
    items = [
        item for item in output["items"] if item["type"] == output_type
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
    return bodies


def finalize_preview(repository, output, destination):
    queue = preview_notes(repository)
    bodies = proposed_notes(output, {item["tag"] for item in queue}, "preview_release_notes")
    if set(bodies) != {item["tag"] for item in queue}:
        raise ValueError("The agent omitted release preview notes")
    body = "\n\n".join(bodies[item["tag"]] for item in queue)
    destination.write_text(body + "\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            current = queue[0]
            summary.write(
                f"# Release-note preview: {current['previous_tag']} to {current['tag']}\n\n"
                "Preview only; no tags or releases were created or modified.\n\n"
                f"{body}\n"
            )
    print(body)


def finalize_notes(repository, before, after, output, staged=False):
    expected = {f"v{version}": commit for version, commit in version_bumps(before, after)}
    bodies = proposed_notes(output, expected)
    releases = repository_releases(repository)
    for tag, commit in expected.items():
        current = release_for_tag(releases, tag)
        if current["draft"] and current["body"] == pending_notes(commit) and tag not in bodies:
            raise ValueError(f"The agent omitted pending release notes for {tag}")
    for tag, body in bodies.items():
        current = release_for_tag(releases, tag)
        commit = expected[tag]
        if tag_commit(repository, tag) != commit:
            raise ValueError(f"Tag {tag} no longer points to version-bump commit {commit}")
        if not current["draft"] or current["body"] != pending_notes(commit):
            print(f"Preserving {tag}: its notes or publication status changed.")
            continue
        if staged:
            print(f"Staged notes for {tag}:\n{body}")
            continue
        api(repository, f"releases/{current['id']}", method="PATCH", body=body)
        print(f"Updated draft release notes for {tag}; publication remains manual.")


def verify_notes(repository, before, after):
    releases = repository_releases(repository)
    for version, commit in version_bumps(before, after):
        current = release_for_tag(releases, f"v{version}")
        if current["draft"] and current["body"] == pending_notes(commit):
            raise ValueError(f"Notes for v{version} are still pending; retry the workflow")


def main():
    parser = argparse.ArgumentParser(description="Create tags and draft notes for version bumps.")
    parser.add_argument(
        "operation", choices=["prepare", "finalize", "verify", "preview", "preview-result"],
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--before", default="")
    parser.add_argument("--after", default="")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.operation == "preview-result":
            if args.output is None:
                raise ValueError("--output is required for a release-note preview")
            finalize_preview(
                args.repository, json.loads(Path(os.environ["GH_AW_AGENT_OUTPUT"]).read_text()),
                args.output,
            )
            return 0
        if args.operation in {"prepare", "finalize", "verify"} and not (args.before and args.after):
            raise ValueError("--before and --after are required outside preview mode")
        if args.operation == "finalize":
            finalize_notes(
                args.repository, args.before, args.after,
                json.loads(Path(os.environ["GH_AW_AGENT_OUTPUT"]).read_text()),
                staged=os.environ.get("GH_AW_SAFE_OUTPUTS_STAGED") == "true",
            )
            return 0
        if args.operation == "verify":
            verify_notes(args.repository, args.before, args.after)
            return 0
        releases = []
        if args.operation == "preview":
            queue = preview_notes(args.repository)
        else:
            releases = release_push(args.repository, args.before, args.after)
            queue = prepare_notes(args.repository, releases)
        if args.output:
            with args.output.open("a") as output:
                output.write(f"has_notes={str(bool(queue)).lower()}\n")
                output.write("queue=" + json.dumps(queue, separators=(",", ":")) + "\n")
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
