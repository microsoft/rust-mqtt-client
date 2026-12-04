# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import hashlib
import json
import re


FAILURE_STATE = re.compile(r"(?m)^<!-- ci-failure-state:(\{[^\n]*\}) -->$")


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
    for raw in FAILURE_STATE.findall(body or ""):
        state = json.loads(raw)
        if (
            not isinstance(state, dict) or set(state) != {"identity", "fingerprint"}
            or not isinstance(state["identity"], str)
            or not isinstance(state["fingerprint"], str)
            or re.fullmatch(r"[0-9a-f]{64}", state["fingerprint"]) is None
        ):
            raise ValueError("Invalid generated failure-report state")
        if state["identity"] == identity:
            states.append(state)
    if len(states) > 1:
        raise ValueError("Multiple generated states match the failure report")
    return states[0] if states else None


def annotate_failure(body, identity, evidence):
    state = {"identity": identity, "fingerprint": failure_fingerprint(identity, evidence)}
    body = body.replace("<!-- ci-failure-state:", "&lt;!-- ci-failure-state:")
    return f"{body}\n\n<!-- ci-failure-state:{json.dumps(state, sort_keys=True)} -->"


def publish_changed_failure(
    github, repository, issue, comments, *, identity, evidence, body, previous_evidence=None,
):
    reports = [
        item for item in [issue, *comments]
        if workflow_authored(item) and failure_state(item.get("body"), identity) is not None
    ]
    latest = max(reports, key=lambda item: (item["created_at"], item["id"])) if reports else None
    previous = failure_state(latest["body"], identity)["fingerprint"] if latest else (
        failure_fingerprint(identity, previous_evidence) if previous_evidence is not None else None
    )
    current = failure_fingerprint(identity, evidence)
    if previous == current and issue["state"] == "open":
        print(f"Failure evidence unchanged for #{issue['number']}; no comment posted.")
        return False
    github(
        "api", "--method", "POST", f"repos/{repository}/issues/{issue['number']}/comments",
        "--input", "-", body=json.dumps({"body": annotate_failure(body, identity, evidence)}),
    )
    return True
