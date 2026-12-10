# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import hashlib
import json
import re
from urllib.parse import quote

from github_api import GitHubCommandError


FAILURE_STATE = re.compile(r"(?m)^<!-- ci-failure-state:(\{[^\n]*\}) -->$")


class InvalidFailureState(ValueError):
    def __init__(self, message, identity=None):
        super().__init__(message)
        self.identity = identity


def issue_comments(github, repository, number):
    pages = json.loads(github(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/issues/{number}/comments", "-f", "per_page=100",
    ))
    return list({comment["id"]: comment for page in pages for comment in page}.values())


def ensure_labels(github, repository, labels):
    if not labels:
        return
    pages = json.loads(github(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/labels", "-f", "per_page=100",
    ))
    existing = {label["name"].casefold() for page in pages for label in page}
    for label in labels:
        if label.casefold() not in existing:
            try:
                github(
                    "api", "--method", "POST", f"repos/{repository}/labels", "--input", "-",
                    body=json.dumps({
                        "name": label,
                        "color": "b60205" if label == "ci-failure" else "1d76db",
                        "description": (
                            "A CI check failed and needs investigation" if label == "ci-failure"
                            else f"Failure reported by {label}"
                        ),
                    }),
                )
            except GitHubCommandError as error:
                try:
                    response = json.loads(error.stdout)
                except json.JSONDecodeError:
                    raise error from None
                errors = response.get("errors") if isinstance(response, dict) else None
                if not isinstance(errors, list) or not errors or any(
                    not isinstance(item, dict)
                    or item.get("resource") != "Label"
                    or item.get("field") != "name"
                    or item.get("code") != "already_exists"
                    for item in errors
                ):
                    raise
                created = json.loads(github(
                    "api", "--method", "GET",
                    f"repos/{repository}/labels/{quote(label, safe='')}",
                ))
                if (
                    not isinstance(created, dict)
                    or not isinstance(created.get("name"), str)
                    or created["name"].casefold() != label.casefold()
                ):
                    raise ValueError(f"Concurrent creation of label {label!r} could not be verified")
                print(f"Label {label!r} was created concurrently; reusing it.")
            existing.add(label.casefold())


def update_issue_metadata(
    github, repository, issue, labels, issue_type=None, infrastructure=None,
):
    existing = {label["name"].casefold() for label in issue.get("labels", [])}
    labels = list(labels)
    updates = []
    if infrastructure is None and "infrastructure" in labels:
        infrastructure = True
    if infrastructure is not None and infrastructure != ("infrastructure" in existing):
        pages = json.loads(github(
            "api", "--method", "GET", "--paginate", "--slurp",
            f"repos/{repository}/issues/{issue['number']}/events", "-f", "per_page=100",
        ))
        events = [
            event for page in pages for event in page
            if event.get("event") in {"labeled", "unlabeled"}
            and (event.get("label") or {}).get("name") == "infrastructure"
        ]
        latest = max(events, key=lambda event: (event["created_at"], event["id"]), default=None)
        automated = latest is not None and (latest.get("actor") or {}).get("login") == "github-actions[bot]"
        if not infrastructure and automated:
            updates.extend(["--remove-label", "infrastructure"])
        elif infrastructure and latest is not None and not automated:
            labels = [label for label in labels if label != "infrastructure"]
    has_priority = any(label.startswith("priority:") for label in existing)
    for label in labels:
        if label.casefold() not in existing and not (has_priority and label.startswith("priority:")):
            updates.extend(["--add-label", label])
    if updates:
        github("issue", "edit", str(issue["number"]), "--repo", repository, *updates)
    if issue_type and issue.get("type") is None:
        github(
            "api", "--method", "PATCH", f"repos/{repository}/issues/{issue['number']}",
            "--input", "-", body=json.dumps({"type": issue_type}),
        )


def workflow_authored(item):
    return (item.get("user") or {}).get("login") == "github-actions[bot]"


def failure_fingerprint(identity, evidence):
    if not isinstance(identity, str) or not identity or "\n" in identity:
        raise ValueError("Failure reports require a stable identity")
    return hashlib.sha256(json.dumps(
        {"identity": identity, "evidence": evidence},
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


def failure_state(body, identity):
    states = []
    owners = set()
    unidentified_error = None
    for raw in FAILURE_STATE.findall(body or ""):
        try:
            state = json.loads(raw)
        except (ValueError, RecursionError) as error:
            unidentified_error = error
            continue
        owner = state.get("identity") if isinstance(state, dict) else None
        if not isinstance(owner, str) or not owner or "\n" in owner:
            unidentified_error = ValueError("Invalid generated failure-report identity")
            continue
        owners.add(owner)
        if owner != identity:
            continue
        if (
            not isinstance(state, dict)
            or set(state) != {"identity", "fingerprint", "recurrence"}
            or not isinstance(state["identity"], str)
            or not isinstance(state["fingerprint"], str)
            or re.fullmatch(r"[0-9a-f]{64}", state["fingerprint"]) is None
            or type(state["recurrence"]) is not int or state["recurrence"] < 0
        ):
            if owner == identity:
                raise InvalidFailureState("Invalid generated failure-report state", identity)
            unidentified_error = ValueError("Invalid generated failure-report state")
            continue
        if owner == identity:
            states.append(state)
    if owners and identity not in owners:
        return None
    if unidentified_error is not None:
        # A later marker can identify ownership after an issue has been renamed.
        raise InvalidFailureState(
            "Invalid generated failure-report state", identity if states else None,
        ) from unidentified_error
    if len(states) > 1:
        raise InvalidFailureState("Multiple generated states match the failure report", identity)
    return states[0] if states else None


def annotate_failure(body, identity, evidence, *, recurrence=0):
    state = {
        "identity": identity, "fingerprint": failure_fingerprint(identity, evidence),
        "recurrence": recurrence,
    }
    body = body.replace("<!-- ci-failure-state:", "&lt;!-- ci-failure-state:")
    return f"{body}\n\n<!-- ci-failure-state:{json.dumps(state, sort_keys=True)} -->"


def latest_reopening(github, repository, number):
    pages = json.loads(github(
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/issues/{number}/events", "-f", "per_page=100",
    ))
    reopened = [event for page in pages for event in page if event.get("event") == "reopened"]
    if not reopened:
        return 0
    latest = max(reopened, key=lambda event: (event["created_at"], event["id"]))
    if type(latest["id"]) is not int or latest["id"] < 1:
        raise ValueError("Invalid native reopening event identity")
    return latest["id"]


def latest_failure_state(issue, comments, identity):
    reports = []
    for item in [issue, *comments]:
        if workflow_authored(item):
            state = failure_state(item.get("body"), identity)
            if state is not None:
                reports.append((item, state))
    if not reports:
        raise InvalidFailureState("Missing generated failure-report state", identity)
    return max(reports, key=lambda report: (report[0]["created_at"], report[0]["id"]))[1]


def publish_changed_failure(
    github, repository, issue, comments, *, identity, evidence, body,
):
    previous = latest_failure_state(issue, comments, identity)
    current = failure_fingerprint(identity, evidence)
    recurrence = latest_reopening(github, repository, issue["number"])
    if previous["fingerprint"] == current and previous["recurrence"] == recurrence and issue["state"] == "open":
        print(f"Failure evidence unchanged for #{issue['number']}; no comment posted.")
        return False
    github(
        "api", "--method", "POST", f"repos/{repository}/issues/{issue['number']}/comments",
        "--input", "-", body=json.dumps({
            "body": annotate_failure(body, identity, evidence, recurrence=recurrence),
        }),
    )
    return True
