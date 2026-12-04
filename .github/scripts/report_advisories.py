#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from github_api import gh
from issue_reporting import (
    annotate_failure, ensure_labels, failure_state, latest_failure_state, publish_changed_failure,
    update_issue_metadata, workflow_authored,
)


ADVISORY_CODES = {"vulnerability", "unsound", "unmaintained", "notice"}
ADVISORY_CHECK_CODES = ADVISORY_CODES | {
    "yanked",
    "advisory-ignored",
    "yanked-ignored",
    "index-failure",
    "index-cache-load-failure",
    "advisory-not-detected",
    "patched",
    "yanked-not-detected",
    "unknown-advisory",
}
REPORT_START = "<!-- dependency-advisory-report:start -->"
REPORT_END = "<!-- dependency-advisory-report:end -->"
REPORT_LIMIT = 50000
RESOLUTIONS = ("latest", "minimal")
ADVISORY_LABEL = "dependency-advisory"
ADVISORY_ISSUE_TYPE = "Task"
REVIEW_LABEL = "copilot-risk-review"
REVIEW_STATE = re.compile(r"<!-- dependency-advisory-review:(\{[^\n]*\}) -->")
REVIEW_WORKFLOW_ID = "advisory-risk-review"


@dataclass
class Issue:
    key: str
    title: str
    report: str
    review: dict | None = None
    report_complete: bool = True


@dataclass
class Scan:
    findings: list[dict]
    unused_ignores: set[str]


def from_review_workflow(body):
    for marker in re.findall(r"<!--\s*gh-aw-agentic-workflow:(.*?)-->", body, re.DOTALL):
        workflow_ids = []
        for field in marker.split(","):
            name, separator, value = field.partition(":")
            if separator and name.strip() == "workflow_id":
                workflow_ids.append(value.strip())
        if workflow_ids == [REVIEW_WORKFLOW_ID]:
            return True
    return False


def completed_review(comments, state):
    if not state["report_complete"]:
        return False
    for comment in comments:
        body = comment["body"]
        # Warn-mode comments can be published without a successful safety verdict.
        if (
            not workflow_authored(comment)
            or not from_review_workflow(body)
            or re.search(r"<!--\s*gh-aw-threat-(?:detected|engine-error)\s*-->", body)
        ):
            continue
        for block in re.findall(r"```json\s*\n(.*?)\n```", body, re.DOTALL):
            try:
                data = json.loads(block)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and (
                data.get("advisory_key") == state["advisory_key"]
                and data.get("fingerprint") == state["fingerprint"]
                and isinstance(data.get("source_revision"), str)
                and re.fullmatch(r"[0-9a-f]{40}", data["source_revision"])
            ):
                return True
    return False


def tracking_key(body):
    match = re.search(r"<!-- dependency-advisory:([^\r\n]+?) -->", body)
    return match.group(1) if match else None


def scan_comment_marker(key):
    return f"<!-- dependency-advisory-scan:{key} -->"


def review_state(body, expected_key=None):
    matches = REVIEW_STATE.findall(body)
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Multiple dependency review states in one issue")
    state = json.loads(matches[0])
    if not re.fullmatch(r"[0-9a-f]{64}", state["fingerprint"]):
        raise ValueError("Invalid dependency review fingerprint")
    if not re.fullmatch(r"[0-9a-f]{40}", state["source_revision"]):
        raise ValueError("Invalid dependency review source revision")
    if not isinstance(state["advisory_key"], str):
        raise ValueError("Invalid dependency review advisory key")
    if not isinstance(state["report_complete"], bool):
        raise ValueError("Invalid dependency review report completeness")
    if expected_key is not None and state["advisory_key"] != expected_key:
        raise ValueError("Dependency review metadata does not match the tracking issue")
    return state


def attach_review_state(issues, findings, repository):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    source = subprocess.check_output(
        ["git", "ls-tree", "-r", "HEAD", "--", "src", "Cargo.toml", "build.rs"], text=True
    )
    for issue in issues:
        if issue.key not in findings:
            continue
        semantic_findings = []
        for resolution, fields in findings[issue.key]:
            semantic_fields = dict(fields)
            if "labels" in fields:
                semantic_fields["labels"] = [
                    {name: value for name, value in label.items() if name not in {"line", "column"}}
                    for label in fields["labels"]
                ]
            semantic_findings.append((resolution, semantic_fields))
        fingerprint = hashlib.sha256(json.dumps(
            {"source": source, "findings": semantic_findings}, sort_keys=True
        ).encode()).hexdigest()
        issue.review = {
            "advisory_key": issue.key,
            "fingerprint": fingerprint,
            "source_revision": revision,
            "report_complete": issue.report_complete,
        }
        state = json.dumps(issue.review, sort_keys=True, separators=(",", ":"))
        issue.report = (
            f"<!-- dependency-advisory-review:{state} -->\n"
            f"**Source revision:** [{revision[:12]}]"
            f"(https://github.com/{repository}/tree/{revision})\n\n{issue.report}"
        )


def graph_lines(node, depth=0):
    package = node["Krate"]
    if not all(isinstance(package[key], str) for key in ("name", "version")):
        raise ValueError("Invalid dependency graph package")
    label = f"{package['name']} v{package['version']}"
    if package.get("kind") in ("dev", "build"):
        label += f" ({package['kind']} dependency)"
    if node.get("repeat"):
        label += " (already shown)"
    lines = ["  " * depth + ("<- " if depth else "") + label]
    for parent in node.get("parents", []):
        lines.extend(graph_lines(parent, depth + 1))
    return lines


def finding_key(fields):
    package = fields["graphs"][0]["Krate"]
    if fields["code"] == "yanked":
        return f"yanked:{package['name']}:{package['version']}"
    advisory = fields["advisory"]
    if not re.fullmatch(r"RUSTSEC-\d{4}-\d{4,}", advisory["id"]):
        raise ValueError(f"Unsupported advisory identifier: {advisory['id']}")
    if advisory["package"] != package["name"]:
        raise ValueError("Advisory package does not match the dependency graph")
    for name in ("title", "description", "date"):
        if not isinstance(advisory[name], str):
            raise ValueError(f"Invalid advisory {name}")
    for name in ("aliases", "references"):
        values = advisory.get(name, [])
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError(f"Invalid advisory {name}")
    return advisory["id"]


def read_advisories(directory, allow_empty=False):
    reports = [
        json.loads(line)
        for line in (directory / "advisories.jsonl").read_text().splitlines()
        if line.strip()
    ]
    if not reports and not allow_empty:
        raise ValueError("Missing complete advisory data from cargo-deny")
    advisories = {}
    for report in reports:
        if not isinstance(report["vulnerabilities"], list) or not isinstance(report["warnings"], dict):
            raise ValueError("Unsupported cargo-deny 0.22.2 audit report")
        entries = list(report["vulnerabilities"])
        for warnings in report["warnings"].values():
            if not isinstance(warnings, list):
                raise ValueError("Invalid audit warning collection")
            entries.extend(warnings)
        for entry in entries:
            metadata = entry["advisory"]
            package = entry["package"]
            affected = entry["affected"]
            versions = entry["versions"]
            if affected is not None and not isinstance(affected, dict):
                raise ValueError("Invalid advisory affected-data snapshot")
            if not isinstance(versions, dict) or not all(
                isinstance(versions[name], list)
                and all(isinstance(value, str) for value in versions[name])
                for name in ("patched", "unaffected")
            ):
                raise ValueError("Invalid advisory version-range snapshot")
            snapshot = {"advisory": metadata, "affected": affected, "versions": versions}
            key = (metadata["id"], package["name"], package["version"])
            if key in advisories and advisories[key] != snapshot:
                raise ValueError(f"Conflicting advisory snapshots for {key}")
            advisories[key] = snapshot
    return advisories


def read_scan(directory):
    status = int((directory / "exit-code.txt").read_text())
    if status not in (0, 1):
        raise ValueError(f"Scanner exited abnormally with status {status}")
    events = [
        json.loads(line)
        for line in (directory / "diagnostics.jsonl").read_text().splitlines()
        if line.strip()
    ]
    if any(event["type"] not in {"diagnostic", "summary", "log"} for event in events):
        raise ValueError("Unsupported scanner event type")
    summaries = [event["fields"] for event in events if event["type"] == "summary"]
    if len(summaries) != 1:
        raise ValueError("Missing or duplicate scanner completion summary")
    diagnostics = [
        event["fields"]
        for event in events
        if event["type"] == "diagnostic" and event["fields"]["severity"] == "error"
    ]
    errors = summaries[0]["advisories"]["errors"]
    if type(errors) is not int or errors < 0:
        raise ValueError("Invalid scanner error count")
    if errors != len(diagnostics) or status != int(errors > 0):
        raise ValueError("Scanner status, summary, and diagnostics disagree")
    warnings = summaries[0]["advisories"]["warnings"]
    if type(warnings) is not int or warnings < 0:
        raise ValueError("Invalid scanner warning count")
    # Configuration warnings share this stream but are not in the check summary.
    if warnings != sum(
        event["type"] == "diagnostic"
        and event["fields"]["severity"] == "warning"
        and event["fields"].get("code") in ADVISORY_CHECK_CODES
        for event in events
    ):
        raise ValueError("Scanner warning summary and diagnostics disagree")

    unused_ignores = set()
    for event in events:
        if event["type"] == "diagnostic" and event["fields"].get("code") == "index-failure":
            raise ValueError(f"Scanner index failure: {event['fields']['message']}")
        if event["type"] == "diagnostic" and event["fields"]["severity"] == "bug":
            raise ValueError(f"Scanner bug: {event['fields']['message']}")
        if event["type"] == "log" and event["fields"]["level"].lower() == "error":
            raise ValueError(f"Scanner error: {event['fields']['message']}")
        if event["type"] == "diagnostic" and event["fields"].get("code") == "advisory-not-detected":
            advisory = event["fields"]["labels"][0]["span"]
            if not isinstance(advisory, str) or not re.fullmatch(r"RUSTSEC-\d{4}-\d{4,}", advisory):
                raise ValueError(f"Invalid unused advisory identifier: {advisory}")
            unused_ignores.add(advisory)
    # cargo-deny 0.22 emits no audit records when no advisory matched the graph.
    notes = summaries[0]["advisories"]["notes"]
    if type(notes) is not int or notes < 0:
        raise ValueError("Invalid scanner note count")
    matched_advisories = notes > 0 or any(
        event["type"] == "diagnostic"
        and event["fields"].get("code") in ADVISORY_CODES | {"advisory-ignored", "patched"}
        for event in events
    )
    advisories = read_advisories(directory, allow_empty=not matched_advisories)
    findings = []
    for fields in diagnostics:
        if fields["code"] not in ADVISORY_CODES | {"yanked"}:
            raise ValueError(f"Scanner diagnostic {fields['code']}: {fields['message']}")
        notes = fields.get("notes", [])
        if not isinstance(notes, list) or not all(
            isinstance(note, str) for note in notes
        ):
            raise ValueError("Invalid scanner diagnostic notes")
        finding_key(fields)
        for graph in fields["graphs"]:
            graph_lines(graph)
        finding = dict(fields)
        if fields["code"] in ADVISORY_CODES:
            package = fields["graphs"][0]["Krate"]
            key = (fields["advisory"]["id"], package["name"], package["version"])
            if key not in advisories:
                raise ValueError(f"Missing complete advisory snapshot for {key}")
            snapshot = advisories[key]
            if snapshot["advisory"] != fields["advisory"]:
                raise ValueError(f"Diagnostic and audit advisory metadata disagree for {key}")
            finding["applicability"] = {
                "affected": snapshot["affected"], "versions": snapshot["versions"],
            }
            finding["advisory_snapshot"] = hashlib.sha256(
                json.dumps(snapshot, sort_keys=True).encode()
            ).hexdigest()
        findings.append(finding)
    return Scan(findings, unused_ignores)


def validate_ignored_advisories(root):
    scans = [
        read_scan(root / f"dependency-advisories-{resolution}")
        for resolution in RESOLUTIONS
    ]
    unused = set.intersection(*(scan.unused_ignores for scan in scans))
    if unused:
        raise ValueError(
            "Remove unused deny.toml advisory ignores; neither the latest nor "
            "minimum-direct dependency graph needs them: " + ", ".join(sorted(unused))
        )


def collect_scans(root, scan_result):
    findings = {}
    failures = []
    for resolution in RESOLUTIONS:
        try:
            scan = read_scan(root / f"dependency-advisories-{resolution}")
            for fields in scan.findings:
                findings.setdefault(finding_key(fields), []).append((resolution, fields))
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            failures.append(f"{resolution}: {error}")
    if scan_result != "success" and not findings and not failures:
        failures.append(
            f"Scan job result was {scan_result} despite clean reports; "
            "inspect setup and artifact upload steps."
        )
    return findings, failures


def bounded(text, limit=12000):
    if len(text) <= limit:
        return text
    text = text[:limit]
    open_fence = None
    for fence in re.findall(r"(?m)^(`{3,}|~{3,})", text):
        if open_fence is None:
            open_fence = fence
        elif fence[0] == open_fence[0] and len(fence) >= len(open_fence):
            open_fence = None
    if open_fence:
        text += "\n" + open_fence
    return text + "\n[Truncated; see the full scan artifact linked from the run.]"


def render_finding(key, occurrences, run_url):
    fields = occurrences[0][1]
    package = fields["graphs"][0]["Krate"]
    lines = [
        "## Dependency finding",
        "",
        "> This is a dependency-version match requiring applicability review, "
        "not confirmation that this library is exploitable.",
        "",
        f"- **Dependency:** `{package['name']}`",
        f"- **Finding:** `{key}`",
        "- **Classification:** " + ", ".join(sorted({
            occurrence["code"] for _, occurrence in occurrences
        })),
        "- **Resolved versions:** " + ", ".join(
            f"{resolution}: `{occurrence['graphs'][0]['Krate']['version']}`"
            for resolution, occurrence in occurrences
        ),
        f"- **Latest scan:** [workflow run and complete artifacts]({run_url})",
    ]
    if fields["code"] == "yanked":
        title = f"Dependency issue requires triage: {package['name']} {package['version']} (yanked)"
        lines.extend([
            f"- **Source:** [crates.io registry]"
            f"(https://crates.io/crates/{package['name']}/{package['version']})",
            "",
            "### Registry finding",
            "",
            fields["message"],
            "",
            "The resolved version is yanked. Review the registry and upstream releases "
            "for a supported replacement; this is not itself a RustSec advisory.",
        ])
    else:
        title = f"Dependency advisory requires triage: {key} ({package['name']})"
        lines.extend([
            f"- **Advisory:** [{key}](https://rustsec.org/advisories/{key})",
            "- **Database:** [RustSec advisory database]"
            "(https://github.com/RustSec/advisory-db)",
        ])
        snapshots = {}
        for resolution, occurrence in occurrences:
            snapshots.setdefault(occurrence["advisory_snapshot"], []).append((resolution, occurrence))
        if len(snapshots) > 1:
            lines.extend([
                "",
                "> These resolutions captured different advisory payloads. "
                "Assess each snapshot below.",
            ])
        for captured in snapshots.values():
            snapshot = captured[0][1]
            advisory = snapshot["advisory"]
            lines.extend([
                "", "### Advisory snapshot: " + ", ".join(sorted({
                    resolution for resolution, _ in captured
                })), "",
                f"- **Classification:** {snapshot['code']}",
                f"- **Advisory date:** {advisory['date']}",
                f"- **Aliases:** {', '.join(advisory.get('aliases', [])) or 'None reported'}",
                f"- **CVSS vector:** {advisory.get('cvss') or 'Not provided by the advisory'}",
                f"- **Captured advisory payload SHA-256:** `{snapshot['advisory_snapshot']}`",
            ])
            if advisory.get("url"):
                lines.append(f"- **Upstream announcement/fix:** {advisory['url']}")
            lines.extend(["", f"#### {advisory['title']}", "", advisory["description"]])
            references = advisory.get("references", [])
            if references:
                lines.extend(["", "#### Upstream references", ""])
                lines.extend(f"- {reference}" for reference in references)
            lines.extend([
                "", "#### Applicability captured by this scan", "", "```json",
                json.dumps(snapshot["applicability"], sort_keys=True, indent=2), "```",
            ])
    lines.extend(["", "### Affected resolutions and dependency paths", ""])
    for resolution, occurrence in occurrences:
        root = occurrence["graphs"][0]["Krate"]
        lines.extend([
            f"#### {resolution}: `{root['name']} {root['version']}`",
            "",
            "Each indented parent depends on the package above it.",
            "",
            "```text",
            "\n\n".join("\n".join(graph_lines(graph)) for graph in occurrence["graphs"]),
            "```",
            "",
        ])
        lines.extend(note for note in occurrence.get("notes", []) if note.startswith("Solution:"))
        lines.append("")
    lines.append(
        "An upstream patched version is remediation guidance, not an automatic "
        "requirement to raise this library's dependency floor."
    )
    return Issue(key, title, "\n".join(lines))


def render_issues(findings, failures, run_url):
    issues = [
        render_finding(key, occurrences, run_url)
        for key, occurrences in sorted(findings.items())
    ]
    if failures:
        issues.append(Issue(
            "scan-failure",
            "Dependency advisory scan failed",
            "## Dependency advisory infrastructure failure\n\n"
            "One or more scans did not complete successfully. This is **not a clean "
            "security scan** and is separate from Canary test failures.\n\n"
            f"[Workflow logs and available artifacts]({run_url})\n\n"
            "```text\n" + bounded("\n".join(failures)) + "\n```",
        ))
    for issue in issues:
        # Escape upstream control markers before measuring the published evidence.
        issue.report = issue.report.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
        issue.report_complete = len(issue.report) <= REPORT_LIMIT
        if not issue.report_complete:
            issue.report = (
                "> **Manual assessment required:** Complete scan evidence exceeds this comment's "
                "size limit. Automated review is deferred; use the full scan artifacts linked below.\n\n"
                + bounded(issue.report, limit=REPORT_LIMIT)
            )
    return issues


def scan_failure_evidence(report):
    header, fence, details = re.sub(
        r"(?m)^\[Workflow logs and available artifacts\]\([^\r\n]*\)\n", "", report,
    ).partition("```text\n")
    # Preserve the v1 canonical banner when the displayed workflow is renamed.
    header = header.replace("separate from Canary test failures.", "separate from Nightly test failures.", 1)
    return (header + fence + details).strip()


def issue_body(issue, repository):
    marker = f"<!-- dependency-advisory:{issue.key} -->"
    body = (
        f"{marker}\n"
        "> Initial scan report. Material changes are reported in follow-up comments; "
        "this issue body is not rewritten.\n\n"
        f"{REPORT_START}\n{issue.report}\n{REPORT_END}\n\n"
    )
    if issue.key == "scan-failure":
        body += (
            "## Maintainer follow-up\n\n"
            "- [ ] Inspect the failed scan/setup/reporting steps.\n"
            "- [ ] Restore scanning and confirm a complete subsequent run.\n"
        )
        return annotate_failure(
            body, "dependency-advisory:scan-failure", scan_failure_evidence(issue.report),
        )
    return body + (
        "## Maintainer assessment\n\n"
        "- [ ] Assign a maintainer and assess direct/transitive API reachability, "
        "supported features/targets, and triggering conditions.\n"
        "- [ ] If applicable, link the fix or mitigation; update a dependency floor "
        "only when necessary for safe library operation.\n"
        "- [ ] If not applicable, add a reviewed `deny.toml` exception "
        "with a specific reason.\n"
        "- [ ] Confirm the expected result in a subsequent scan before closing.\n\n"
        "**Assessment / resolution:**\n\n"
        "Keep maintainer reasoning here. Changed scan findings and Copilot analysis "
        "appear in separate comments below.\n\n"
        "Do not disclose newly discovered vulnerabilities in public comments. "
        f"Follow the [security policy](https://github.com/{repository}/blob/main/SECURITY.md).\n"
    )


def issue_comments(repository, number):
    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/issues/{number}/comments", "-f", "per_page=100",
    ))
    return list({comment["id"]: comment for page in pages for comment in page}.values())


def current_scan(issue, comments):
    if not workflow_authored(issue):
        raise ValueError(f"Tracking issue #{issue['number']} is not workflow-authored")
    key = tracking_key(issue["body"] or "")
    if key is None:
        raise ValueError(f"Tracking issue #{issue['number']} lacks an advisory identity")
    marker = scan_comment_marker(key)
    reports = [
        comment for comment in comments
        if workflow_authored(comment) and (comment["body"] or "").startswith(marker)
    ]
    published = max(
        reports, key=lambda comment: (comment["created_at"], comment["id"]),
    ) if reports else issue
    body = published["body"] or ""
    match = re.search(
        re.escape(REPORT_START) + r"\n(.*?)\n" + re.escape(REPORT_END),
        body, re.DOTALL,
    )
    if match is None:
        raise ValueError(f"Invalid generated scan report for {key}")
    if key == "scan-failure" and failure_state(body, "dependency-advisory:scan-failure") is None:
        raise ValueError(f"Missing generated failure-report state for {key}")
    return {**published, "body": match.group(1)}


def ensure_review_labels(repository):
    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/labels", "-f", "per_page=100",
    ))
    existing = {label["name"].casefold() for page in pages for label in page}
    definitions = {
        ADVISORY_LABEL: ("5319e7", "Dependency finding requiring applicability triage"),
        REVIEW_LABEL: ("fbca04", "Queue a comment-only Copilot dependency risk assessment"),
    }
    for name, (color, description) in definitions.items():
        if name not in existing:
            gh(
                "label", "create", name, "--repo", repository,
                "--color", color, "--description", description,
            )


def publish_issues(issues, repository):
    if not issues:
        return
    if len({issue.key for issue in issues}) != len(issues):
        raise ValueError("Duplicate advisory keys in the report")
    if any(issue.review for issue in issues):
        ensure_review_labels(repository)
    pages = json.loads(gh(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/issues", "-f", "state=all", "-f", "per_page=100",
    ))
    existing = {
        item["number"]: item
        for page in pages for item in page
        if "pull_request" not in item and workflow_authored(item)
    }.values()
    for issue in issues:
        labels = ["dependencies", "ci-failure", "workflow:advisories"]
        labels.extend([ADVISORY_LABEL] if issue.review else ["infrastructure"])
        ensure_labels(gh, repository, labels)
        issue_type = ADVISORY_ISSUE_TYPE if issue.review else "Bug"
        matches = [item for item in existing if tracking_key(item["body"] or "") == issue.key]
        if len(matches) > 1:
            raise ValueError(f"Multiple tracking issues match {issue.key}")
        if not matches:
            payload = {
                "title": issue.title, "body": issue_body(issue, repository),
                "labels": [*labels, *([REVIEW_LABEL] if issue.review else [])], "type": issue_type,
            }
            current = json.loads(gh(
                "api", "--method", "POST", f"repos/{repository}/issues",
                "--input", "-", body=json.dumps(payload),
            ))
            print(f"Created {issue.key}: {current['html_url']}")
        else:
            current = matches[0]
        number = str(current["number"])
        comments = issue_comments(repository, number)
        if issue.key == "scan-failure":
            latest_failure_state(current, comments, "dependency-advisory:scan-failure")
        published = current_scan(current, comments)
        changed = published["body"].strip() != issue.report.strip()
        state = issue.review
        if issue.review:
            previous = review_state(published["body"], issue.key)
            if previous is None:
                raise ValueError(f"Issue #{number} lacks dependency review metadata")
            changed = previous["fingerprint"] != issue.review["fingerprint"]
            if not changed:
                state = previous
        # Queue the work before publishing its fingerprint so interrupted updates can retry.
        if issue.review:
            updates = ["--add-label", ADVISORY_LABEL]
            if changed or not completed_review(comments, state):
                updates.extend(["--add-label", REVIEW_LABEL])
            gh("issue", "edit", number, "--repo", repository, *updates)
        if current["state"] == "closed":
            gh("issue", "reopen", number, "--repo", repository)
        comment_body = (
            f"{scan_comment_marker(issue.key)}\n"
            "## Updated dependency finding\n\n"
            "This report supersedes the earlier scan details. Keep maintainer "
            "notes in the issue description.\n\n"
            f"{REPORT_START}\n{issue.report}\n{REPORT_END}"
        )
        if issue.key == "scan-failure":
            publish_changed_failure(
                gh, repository, current, comments,
                identity="dependency-advisory:scan-failure",
                evidence=scan_failure_evidence(issue.report), body=comment_body,
            )
        elif changed:
            gh(
                "api", "--method", "POST", f"repos/{repository}/issues/{number}/comments",
                "--input", "-", body=json.dumps({"body": comment_body}),
            )
        if matches:
            update_issue_metadata(gh, repository, current, labels, issue_type)
        print(f"Updated {issue.key}: {current['html_url']}")


def report(reports, repository, run_url, scan_result, summary, dry_run=False):
    findings, failures = collect_scans(reports, scan_result)
    issues = render_issues(findings, failures, run_url)
    if findings:
        attach_review_state(issues, findings, repository)
    with summary.open("a") as output:
        output.write("# Dependency advisory scans\n\n")
        if dry_run:
            output.write(
                "Dry-run mode: no GitHub issues, comments, or labels are changed.\n\n"
            )
        output.write(f"Unhandled dependency findings: **{len(findings)}**\n\n")
        for issue in issues:
            output.write(f"## {issue.title}\n\n{issue.report}\n\n")
        if not issues:
            output.write("Both dependency resolutions completed with no unhandled findings.\n")
    if not dry_run:
        publish_issues(issues, repository)
    return int(bool(issues))


def main():
    parser = argparse.ArgumentParser(description="Report standalone dependency advisory scans.")
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--scan-result", choices=["success", "failure", "cancelled", "skipped"], required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument(
        "--dry-run", choices=["true", "false"], default="false",
        help="Validate scan reporting without creating or changing GitHub issues",
    )
    args = parser.parse_args()
    try:
        return report(
            args.reports, args.repository, args.run_url, args.scan_result, args.summary,
            dry_run=args.dry_run == "true",
        )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Dependency advisory reporting failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
