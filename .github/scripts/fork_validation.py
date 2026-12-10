#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
import json
import os
from pathlib import Path
import re
import sys
import time

from pr_checks import CHECKS, select_checks
from github_api import gh


WORKFLOW = "pr.yaml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW}"
APPROVED_WORKFLOW = "approved-fork-ai-validation.yaml"
APPROVED_WORKFLOW_PATH = f".github/workflows/{APPROVED_WORKFLOW}"
RESULT_CONTEXT = "Approved fork AI validation"
GATE_BASE_STEP = "Require every selected workflow at base "
APPROVAL = re.compile(r"/ok-to-test ([0-9a-f]{40})")
BRANCH = re.compile(
    r"ci-approved/pr-([1-9][0-9]*)/([0-9a-f]{40})/([0-9a-f]{40})/([1-9][0-9]*)"
)
AI_JOBS = {
    "advisory_review": [
        f"Advisory risk review dry run / {job}"
        for job in ("prepare", "agent", "detection", "safe_outputs", "finalize", "verify")
    ],
    "release_preparation": [
        f"Release preparation dry run / {job}"
        for job in ("prepare", "agent", "detection", "preview", "verify")
    ],
}


class AuthorizationError(ValueError):
    pass


class StaleAuthorizationError(AuthorizationError):
    pass


@dataclass(frozen=True)
class ValidationBlocker:
    state: str
    description: str
    details: str
    action: str
    target_url: str


def api(repository, endpoint, method="GET", payload=None):
    arguments = ["api", "--method", method, f"repos/{repository}/{endpoint}"]
    if payload is not None:
        arguments += ["--input", "-"]
    output = gh(*arguments, body=json.dumps(payload) if payload is not None else None)
    if not output.strip() and method in {"POST", "DELETE"}:
        return None
    return json.loads(output)


def items(repository, endpoint, key=None, **query):
    arguments = [
        "api", "--method", "GET", "--paginate", "--slurp",
        f"repos/{repository}/{endpoint}", "-f", "per_page=100",
    ]
    for name, value in query.items():
        arguments += ["-f", f"{name}={value}"]
    pages = json.loads(gh(*arguments))
    return [item for page in pages for item in (page[key] if key else page)]


def full_sha(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("Approval requires a full, lowercase 40-character commit SHA")
    return value


def maintainer(repository, login):
    permission = api(repository, f"collaborators/{login}/permission")["permission"]
    if permission not in {"write", "maintain", "admin"}:
        raise AuthorizationError("Only a maintainer with repository write access can authorize validation")


def pull_snapshot(repository, number, head, base=None, dry_run=False):
    full_sha(head)
    for attempt in range(5):
        pull = api(repository, f"pulls/{number}")
        if pull["state"] != "open" or pull["base"]["repo"]["full_name"] != repository:
            raise AuthorizationError("Authorization requires an open PR targeting this repository")
        if pull["head"]["repo"] is None:
            raise AuthorizationError("The PR's source repository no longer exists")
        if not dry_run and pull["head"]["repo"]["id"] == pull["base"]["repo"]["id"]:
            raise AuthorizationError("Same-repository PRs already have authenticated validation")
        if pull["head"]["sha"] != head:
            raise StaleAuthorizationError("Approval is stale: the PR head changed; approve the new head again")
        if base is not None and pull["base"]["sha"] != base:
            raise StaleAuthorizationError(
                "Approval is stale: the PR base changed. Push an updated/rebased head to create a "
                "fresh PR run, then approve it. Re-running an old job retains its original base."
            )
        if pull["mergeable"] is False:
            raise AuthorizationError("Resolve the PR's merge conflicts before authorizing validation")
        if pull["mergeable"] is True and pull["merge_commit_sha"] is not None:
            break
        if attempt == 4:
            raise AuthorizationError("GitHub is still computing the test merge; retry validation shortly")
        print("GitHub is still computing the test merge; retrying the metadata lookup.")
        time.sleep(2)
    full_sha(pull["base"]["sha"])
    merge = full_sha(pull["merge_commit_sha"])
    commit = api(repository, f"git/commits/{merge}")
    parents = [parent["sha"] for parent in commit["parents"]]
    if len(parents) != 2 or parents[1] != head:
        raise AuthorizationError("GitHub's test merge is not ready for the current PR head and base")
    if parents[0] != pull["base"]["sha"]:
        comparison = api(repository, f"compare/{pull['base']['sha']}...{parents[0]}")
        if (
            comparison["status"] not in {"ahead", "identical"}
            or comparison["merge_base_commit"]["sha"] != pull["base"]["sha"]
        ):
            raise AuthorizationError("GitHub's synthesized merge base does not contain the approved target base")
    return pull


def required_ai(repository, pull):
    files = items(repository, f"pulls/{pull['number']}/files")
    if len(files) != pull["changed_files"]:
        raise ValueError("The changed-file inventory is incomplete; authorization cannot proceed")
    paths = []
    for entry in files:
        paths.append(entry["filename"])
        if "previous_filename" in entry:
            paths.append(entry["previous_filename"])
    selected = select_checks(paths)
    return [check for check in AI_JOBS if selected[check]]


def approval_comment(repository, number, comment_id, head):
    comment = api(repository, f"issues/comments/{comment_id}")
    expected_issue = f"https://api.github.com/repos/{repository}/issues/{number}"
    if comment["issue_url"] != expected_issue:
        raise AuthorizationError("Approval comment belongs to another PR")
    match = APPROVAL.fullmatch(comment["body"].strip())
    if match is None or match[1] != head:
        raise AuthorizationError("Approval must be an unedited /ok-to-test command for this exact head")
    if comment["created_at"] != comment["updated_at"]:
        raise AuthorizationError("Edited approval comments are not accepted; post a new command")
    maintainer(repository, comment["user"]["login"])
    return comment


def validation_branch(number, head, base, comment_id):
    return f"ci-approved/pr-{number}/{head}/{base}/{comment_id}"


def authorize(repository, event, dry_run=False):
    if event["repository"]["full_name"] != repository or "pull_request" not in event["issue"]:
        raise ValueError("Approval commands are accepted only on this repository's PRs")
    if event["action"] != "created":
        raise ValueError("Only newly created approval comments are accepted")
    match = APPROVAL.fullmatch(event["comment"]["body"].strip())
    if match is None:
        raise ValueError("Use /ok-to-test followed by the full current PR head SHA")
    number, head = event["issue"]["number"], match[1]
    comment_id = event["comment"]["id"]
    comment = approval_comment(repository, number, comment_id, head)
    if comment["user"]["id"] != event["sender"]["id"]:
        raise ValueError("The event sender did not author the approval comment")
    pull = pull_snapshot(repository, number, head, dry_run=dry_run)
    if not required_ai(repository, pull):
        raise ValueError("This PR does not require authenticated AI validation")
    base, merge = pull["base"]["sha"], pull["merge_commit_sha"]
    branch = validation_branch(number, head, base, comment_id)
    if dry_run:
        print(f"Dry run: would validate PR #{number} at head {head}, base {base}, merge {merge}.")
        print(f"Would create {branch} and dispatch {APPROVED_WORKFLOW}; no state was changed.")
        return
    prior = api(repository, f"git/matching-refs/heads/ci-approved/pr-{number}/{head}/")
    if any(
        ref["ref"].endswith(f"/{comment_id}") and ref["ref"] != f"refs/heads/{branch}"
        for ref in prior
    ):
        raise ValueError("This comment already approved another base; post a new approval command")
    refs = [ref for ref in prior if ref["ref"] == f"refs/heads/{branch}"]
    if refs:
        if len(refs) != 1 or refs[0]["object"]["sha"] != merge:
            raise ValueError("The approval branch already exists at another commit; it will not be moved")
    else:
        api(repository, "git/refs", "POST", {"ref": f"refs/heads/{branch}", "sha": merge})
    # Ref creation never executes PR code; the independently dispatched run has its own token.
    dispatched = api(repository, f"actions/workflows/{APPROVED_WORKFLOW}/dispatches", "POST", {
        "ref": branch,
        "return_run_details": True,
        "inputs": {
            "fork_pr": str(number), "approved_head": head, "approved_base": base,
            "approval_comment": str(comment_id),
        },
    })
    if not isinstance(dispatched, dict) or type(dispatched.get("workflow_run_id")) is not int \
            or dispatched["workflow_run_id"] < 1:
        raise ValueError("GitHub did not return the dispatched validation run ID")
    run_url = f"https://github.com/{repository}/actions/runs/{dispatched['workflow_run_id']}"
    publish_result_status(
        repository, pull, "pending", "Authorized; awaiting AI self-test results", run_url,
    )
    api(repository, f"issues/{number}/comments", "POST", {
        "body": (
            f"Maintainer-authorized dry-run validation queued for `{head}` against `{base}`.\n"
            f"[Follow the AI self-tests]({run_url}).\n\n"
            "Approval permits validation, not merging or publishing. New commits or a new "
            "base require fresh approval. The required check remains blocked until validation passes."
        ),
    })
    print(f"Dispatched approved validation for PR #{number} at immutable merge {merge}.")


def validate_dispatch(repository, event, sha, ref):
    values = event["inputs"]
    number, comment_id = int(values["fork_pr"]), int(values["approval_comment"])
    if number < 1 or comment_id < 1:
        raise ValueError("PR and approval comment numbers must be positive")
    head, base = full_sha(values["approved_head"]), full_sha(values["approved_base"])
    expected = f"refs/heads/{validation_branch(number, head, base, comment_id)}"
    if ref != expected:
        raise ValueError("The dispatch ref does not identify this approved PR snapshot")
    approval_comment(repository, number, comment_id, head)
    pull = pull_snapshot(repository, number, head, base)
    if sha != pull["merge_commit_sha"]:
        raise ValueError("The dispatch is not running GitHub's approved immutable test merge")
    print(f"Verified maintainer approval for PR #{number}, head {head}, base {base}.")
    return pull


def verify_run(repository, run, require_success=True):
    match = BRANCH.fullmatch(run["head_branch"])
    if match is None or run["event"] != "workflow_dispatch":
        raise AuthorizationError("Run is not an approved fork-validation dispatch")
    number, head, base, comment_id = int(match[1]), match[2], match[3], int(match[4])
    pull = pull_snapshot(repository, number, head, base)
    repository_id = pull["base"]["repo"]["id"]
    if (
        run["repository"]["id"] != repository_id
        or run["head_repository"]["id"] != repository_id
        or run["path"] != APPROVED_WORKFLOW_PATH
        or run["workflow_id"] != api(repository, f"actions/workflows/{APPROVED_WORKFLOW}")["id"]
        or run["actor"]["login"] != "github-actions[bot]"
        or run["head_sha"] != pull["merge_commit_sha"]
    ):
        raise AuthorizationError("Validation run provenance does not match the authorized repository and snapshot")
    comment = approval_comment(repository, number, comment_id, head)
    if run["created_at"] < comment["created_at"]:
        raise AuthorizationError("Validation ran before the maintainer authorized this snapshot")
    required = required_ai(repository, pull)
    if not required:
        raise AuthorizationError("Validation run does not cover an authenticated workflow requirement")
    if require_success:
        if run["status"] != "completed" or run["conclusion"] != "success":
            raise AuthorizationError("Maintainer authorization is not enough: validation must finish successfully")
        jobs = items(repository, f"actions/runs/{run['id']}/jobs", key="jobs")
        names = [
            "Validate maintainer authorization", "Approved AI validation",
            *(name for check in required for name in AI_JOBS[check]),
        ]
        for name in names:
            matching = [job for job in jobs if job["name"] == name]
            if len(matching) != 1 or matching[0]["conclusion"] != "success":
                raise AuthorizationError(f"Approved validation did not successfully execute {name}")
        if "release_preparation" in required:
            for name in ("tags", "write_release_notes"):
                matching = [
                    job for job in jobs if job["name"] == f"Release preparation dry run / {name}"
                ]
                if len(matching) != 1 or matching[0]["conclusion"] != "skipped":
                    raise AuthorizationError("Approved validation unexpectedly executed a production release job")
    return pull, required


def result_statuses(repository, number, head):
    return [
        result for result in items(repository, f"commits/{head}/statuses")
        if result["context"] == f"{RESULT_CONTEXT} #{number}"
        and result["creator"] is not None
        and result["creator"]["login"] == "github-actions[bot]"
    ]


def referenced_run(repository, result):
    match = (
        re.fullmatch(
            rf"https://github\.com/{re.escape(repository)}/actions/runs/([1-9][0-9]*)",
            result["target_url"],
        ) if isinstance(result["target_url"], str) else None
    )
    if match is None:
        raise AuthorizationError("The authorization result does not identify a native validation run")
    return api(repository, f"actions/runs/{match[1]}")


def verify_snapshot_run(repository, run, number, head, base, require_success=True):
    verified, checks = verify_run(repository, run, require_success=require_success)
    if (
        verified["number"] != number or verified["head"]["sha"] != head
        or verified["base"]["sha"] != base
    ):
        raise AuthorizationError("The authorized result belongs to another PR snapshot")
    return checks


def authorization_result(repository, number, head, base):
    pull_snapshot(repository, number, head, base)
    for result in result_statuses(repository, number, head):
        if result["state"] != "success":
            continue
        run = referenced_run(repository, result)
        checks = verify_snapshot_run(repository, run, number, head, base)
        print(f"Verified successful authorized AI validation in run {run['id']}.")
        return {
            "run_id": run["id"], "checks": checks,
            "published_at": datetime.fromisoformat(result["created_at"]),
            "status": result,
        }
    print(f"No successful authorization result is available yet for PR #{number}.")
    return None


def publish_result_status(repository, pull, state, description, target_url):
    number, head, base = pull["number"], pull["head"]["sha"], pull["base"]["sha"]
    if state != "success":
        try:
            verified = authorization_result(repository, number, head, base)
        except AuthorizationError as error:
            print(f"Previous AI authorization cannot be reused: {error}", file=sys.stderr)
        else:
            if verified is not None:
                return verified["status"], False
    previous = next(iter(result_statuses(repository, number, head)), None)
    if previous is not None and all(
        previous.get(key) == value
        for key, value in (("state", state), ("description", description), ("target_url", target_url))
    ):
        return previous, False
    published = api(repository, f"statuses/{head}", "POST", {
        "state": state, "context": f"{RESULT_CONTEXT} #{number}",
        "target_url": target_url, "description": description,
    })
    return published, True


def authorization_blocker(repository, pull, default_url=None):
    number, head, base = pull["number"], pull["head"]["sha"], pull["base"]["sha"]
    missing = ValidationBlocker(
        "pending", "AI self-tests need maintainer /ok-to-test",
        (
            "Required AI validation has no successful maintainer-authorized run for this head and base. "
            f"A maintainer must post /ok-to-test {head} on PR #{number}."
        ),
        f"A maintainer can authorize this revision by posting:\n\n```text\n/ok-to-test {head}\n```",
        default_url or f"https://github.com/{repository}/pull/{number}",
    )
    latest = next(iter(result_statuses(repository, number, head)), None)
    if latest is None:
        return missing
    run = referenced_run(repository, latest)
    if run["event"] == "pull_request" and latest["state"] == "pending":
        if (
            run["path"] != WORKFLOW_PATH or run["head_sha"] != head
            or run["repository"]["id"] != pull["base"]["repo"]["id"]
        ):
            raise AuthorizationError("The pending approval status belongs to another PR run")
        return missing
    target_url = f"https://github.com/{repository}/actions/runs/{run['id']}"
    try:
        verify_snapshot_run(repository, run, number, head, base, require_success=False)
        if run["status"] == "completed":
            if run["conclusion"] != "success":
                return ValidationBlocker(
                    "failure", "Approved AI self-tests failed",
                    f"AI validation must finish successfully; this run concluded {run['conclusion']}.",
                    "Inspect the failed run. Retry it if appropriate, or push a fix and authorize the new snapshot.",
                    target_url,
                )
            verify_snapshot_run(repository, run, number, head, base)
            return ValidationBlocker(
                "pending", "AI self-tests finished; verifying results",
                "The approved run succeeded but its protected completion has not published verified evidence yet.",
                "Wait for protected result verification and the automatic required-gate retry.",
                target_url,
            )
    except StaleAuthorizationError as error:
        return ValidationBlocker(
            "pending", "AI approval is stale for this PR snapshot", str(error),
            f"Authorize the current revision with a new comment:\n\n```text\n/ok-to-test {head}\n```",
            target_url,
        )
    except AuthorizationError as error:
        return ValidationBlocker(
            "failure", "AI self-test results could not be verified", str(error),
            "Inspect the linked run and protected controller. A status label alone cannot satisfy the gate.",
            target_url,
        )
    return ValidationBlocker(
        "pending", "Authorized; awaiting AI self-test results",
        "This snapshot is authorized, but its AI validation has not finished successfully.",
        "Follow the approved run. No additional approval is needed unless the PR head or base changes.",
        target_url,
    )


def write_gate_summary(text):
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            summary.write(text + "\n")


def report_gate_blocker(blocker, head, base, checks):
    title = blocker.description.replace("%", "%25").replace(":", "%3A").replace(",", "%2C")
    message = blocker.details.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error title={title}::{message}")
    labels = ", ".join(CHECKS[check] for check in checks) or "See the selected PR validators"
    write_gate_summary(
        f"## {blocker.description}\n\n"
        f"**Required AI tests:** {labels}\n\n"
        f"**PR head:** `{head}`  \n**PR base:** `{base}`\n\n"
        f"<pre>{escape(blocker.details)}</pre>\n\n{blocker.action}\n\n"
        f"[Inspect validation]({blocker.target_url}).\n\n"
        "AI jobs in the original fork run are skipped by design, not optional. "
        "A separate same-repository run must pass; approval alone cannot make this gate pass.\n"
    )


def evidence(repository, number, head, base):
    full_sha(head)
    full_sha(base)
    checks = []
    try:
        try:
            result = authorization_result(repository, number, head, base)
        except AuthorizationError as error:
            print(f"AI authorization has not been accepted: {error}", file=sys.stderr)
            result = None
        if result is not None:
            labels = ", ".join(CHECKS[check] for check in result["checks"])
            write_gate_summary(
                f"## AI self-tests validated\n\n{labels} passed for head `{head}` and base `{base}`.\n\n"
                f"[Approved validation run](https://github.com/{repository}/actions/runs/{result['run_id']}). "
                "The skipped AI jobs in this fork run are satisfied only by this verified evidence; "
                "every ordinary selected validator must still pass.\n"
            )
            return {key: result[key] for key in ("run_id", "checks")}
        pull = pull_snapshot(repository, number, head, base)
        checks = required_ai(repository, pull)
        blocker = authorization_blocker(repository, pull)
    except StaleAuthorizationError as error:
        blocker = ValidationBlocker(
            "pending", "AI approval is stale for this PR snapshot", str(error),
            "Push an updated/rebased head to create a fresh PR run, then authorize its current full head SHA.",
            f"https://github.com/{repository}/pull/{number}",
        )
    except AuthorizationError as error:
        blocker = ValidationBlocker(
            "failure", "AI self-test results could not be verified", str(error),
            "Inspect the protected controller and validation results before retrying.",
            f"https://github.com/{repository}/pull/{number}",
        )
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        blocker = ValidationBlocker(
            "failure", "Cannot check AI self-test authorization", str(error),
            "Resolve the metadata/API or tooling error; another approval is not a substitute.",
            f"https://github.com/{repository}/pull/{number}",
        )
        report_gate_blocker(blocker, head, base, checks)
        raise
    report_gate_blocker(blocker, head, base, checks)
    raise AuthorizationError(blocker.details)


def gate_has_base(job, base):
    return [
        step["name"].removeprefix(GATE_BASE_STEP)
        for step in job.get("steps", [])
        if step["name"].startswith(GATE_BASE_STEP)
    ] == [base]


def retry_gate(repository, source, job, pull, published_at, dry_run):
    if (
        source["head_repository"]["id"] != pull["head"]["repo"]["id"]
        or source["head_sha"] != pull["head"]["sha"]
        or source["head_branch"] != pull["head"]["ref"]
        or source["path"] != WORKFLOW_PATH or source["event"] != "pull_request"
        or source["workflow_id"] != api(repository, f"actions/workflows/{WORKFLOW}")["id"]
        or (
            source["pull_requests"]
            and not any(request["number"] == pull["number"] for request in source["pull_requests"])
        )
    ):
        print(f"Ignoring unrelated original run {source['id']}.")
        return False
    if source["status"] != "completed":
        print("Original PR validation is still running; its completion will reconcile authorization.")
        return False
    if source["conclusion"] != "failure":
        print(f"Original run {source['id']} no longer needs a failed-gate retry.")
        return False
    if (
        job["run_id"] != source["id"] or job["name"] != "Required PR checks"
        or job["conclusion"] != "failure"
    ):
        raise ValueError("The original required job does not match the failed PR check")
    if not gate_has_base(job, pull["base"]["sha"]):
        print(
            f"Not retrying original run {source['id']}: its captured base is not verifiably "
            "current. Push an updated/rebased head to create a fresh PR run, then approve it. "
            "Re-running an old job retains its original base."
        )
        return False
    if datetime.fromisoformat(job["started_at"]) > published_at:
        print("The failed gate already ran after authorization; inspect its failure instead of retrying.")
        return False
    if not dry_run:
        api(repository, f"actions/jobs/{job['id']}/rerun", "POST")
    return True


def reconcile_original(repository, source, dry_run):
    if (
        source["path"] != WORKFLOW_PATH or source["repository"]["full_name"] != repository
        or source["workflow_id"] != api(repository, f"actions/workflows/{WORKFLOW}")["id"]
    ):
        raise ValueError("Original-run completion does not come from this repository's PR coordinator")
    if (
        source["head_repository"] is None
        or source["head_repository"]["id"] == source["repository"]["id"]
        or source["status"] != "completed" or source["conclusion"] != "failure"
    ):
        print("Original completion does not need fork-authorization reconciliation.")
        return
    requests = source["pull_requests"] or items(repository, f"commits/{source['head_sha']}/pulls")
    if not requests:
        raise ValueError("Cannot identify the original fork PR for authorization reconciliation")
    for number in sorted({request["number"] for request in requests}):
        pull = api(repository, f"pulls/{number}")
        if (
            pull["state"] != "open" or pull["head"]["repo"] is None
            or pull["head"]["sha"] != source["head_sha"]
            or pull["head"]["repo"]["id"] != source["head_repository"]["id"]
            or pull["base"]["repo"]["id"] != source["repository"]["id"]
        ):
            print(f"Ignoring superseded original run {source['id']} for PR #{number}.")
            continue
        if not required_ai(repository, pull):
            print(f"PR #{number} does not require authenticated AI validation.")
            continue
        try:
            result = authorization_result(repository, number, source["head_sha"], pull["base"]["sha"])
        except AuthorizationError as error:
            print(f"AI authorization has not been accepted: {error}", file=sys.stderr)
            result = None
        jobs = items(repository, f"actions/runs/{source['id']}/jobs", key="jobs")
        gates = [
            job for job in jobs if job["name"] == "Required PR checks" and job["conclusion"] == "failure"
        ]
        if len(gates) > 1:
            raise ValueError("Original run has ambiguous failed required gates")
        if not gates:
            print(f"Original run {source['id']} has no failed required gate to retry.")
            continue
        if result is None:
            target_url = f"https://github.com/{repository}/actions/runs/{source['id']}"
            if not gate_has_base(gates[0], pull["base"]["sha"]):
                blocker = ValidationBlocker(
                    "pending", "PR snapshot changed; fresh AI authorization required",
                    "The failed PR run does not have a verifiably current base.",
                    "Push an updated/rebased head to create a fresh PR run, then authorize that revision.",
                    target_url,
                )
            else:
                blocker = authorization_blocker(repository, pull, target_url)
            if not dry_run:
                publish_result_status(
                    repository, pull, blocker.state, blocker.description, blocker.target_url,
                )
            print(f"PR #{number} remains blocked: {blocker.description}.")
            continue
        if retry_gate(repository, source, gates[0], pull, result["published_at"], dry_run):
            print(f"Reconciled completed original run {source['id']} with its verified authorization.")


def complete(repository, run_id, dry_run=False):
    run = api(repository, f"actions/runs/{run_id}")
    if run["event"] == "pull_request":
        reconcile_original(repository, run, dry_run)
        return
    for attempt in range(30):
        pull, _ = verify_run(repository, run, require_success=False)
        if run["status"] == "completed":
            break
        if attempt == 29:
            raise ValueError(
                "Approved validation is still running; retry the protected completion workflow"
            )
        print("Approved validation is still finishing; waiting for its final conclusion.")
        time.sleep(2)
        run = api(repository, f"actions/runs/{run_id}")
    number = pull["number"]
    target_url = f"https://github.com/{repository}/actions/runs/{run_id}"
    if run["conclusion"] != "success":
        if not dry_run:
            _, changed = publish_result_status(
                repository, pull, "failure", "Approved AI self-tests failed", target_url,
            )
            if changed:
                api(repository, f"issues/{number}/comments", "POST", {
                    "body": (
                        f"Approved validation failed for `{pull['head']['sha']}`. "
                        f"[Inspect the run]({target_url}). "
                        "The required check remains blocked; approval does not bypass failures."
                    ),
                })
        raise AuthorizationError("The approved validation run did not succeed")
    try:
        verify_run(repository, run)
    except AuthorizationError:
        if not dry_run:
            publish_result_status(
                repository, pull, "failure", "AI self-test results could not be verified", target_url,
            )
        raise
    published_at = datetime.now(timezone.utc)
    changed = False
    if not dry_run:
        result, changed = publish_result_status(
            repository, pull, "success", "AI self-tests validated for this head/base", target_url,
        )
        published_at = datetime.fromisoformat(result["created_at"])
    retried = 0
    for check in items(
        repository, f"commits/{pull['head']['sha']}/check-runs", key="check_runs",
        check_name="Required PR checks", filter="latest",
    ):
        if check["app"]["slug"] != "github-actions" or check["conclusion"] != "failure":
            continue
        match = re.fullmatch(
            rf"https://github\.com/{re.escape(repository)}/actions/runs/"
            r"([1-9][0-9]*)/job/([1-9][0-9]*)", check["details_url"],
        )
        if match is None:
            raise ValueError("The original required check does not identify a native Actions job")
        source_id, job_id = int(match[1]), int(match[2])
        source = api(repository, f"actions/runs/{source_id}")
        job = api(repository, f"actions/jobs/{job_id}")
        if retry_gate(repository, source, job, pull, published_at, dry_run):
            retried += 1
    if dry_run:
        print(f"Dry run: would re-request {retried} failed gate(s) and report success; no state changed.")
        return
    if changed:
        api(repository, f"issues/{number}/comments", "POST", {
            "body": (
                f"Approved dry-run validation passed for `{pull['head']['sha']}` "
                f"against `{pull['base']['sha']}`. "
                f"[Validation run]({target_url}).\n\n"
                f"Re-requested {retried} failed required check(s). New commits or a changed base "
                "invalidate this approval. If the base changed, push an updated/rebased head to "
                "create a fresh PR run before approving it; re-running an old job retains its "
                "original base."
            ),
        })
    print(f"Approved validation succeeded; re-requested {retried} failed required gate(s).")


def main():
    parser = argparse.ArgumentParser(description="Authorize and verify immutable fork-validation runs.")
    parser.add_argument("operation", choices=["authorize", "dispatch", "evidence", "complete", "inspect"])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--event", type=Path)
    parser.add_argument("--number", type=int)
    parser.add_argument("--head")
    parser.add_argument("--base")
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", choices=["true", "false"], default="true")
    args = parser.parse_args()
    try:
        if args.operation in {"authorize", "dispatch"} and args.event is None:
            raise ValueError("--event is required for approval and dispatch validation")
        if args.operation in {"evidence", "inspect"} and (
            args.number is None or args.number < 1 or args.head is None
        ):
            raise ValueError("--number and --head must identify the PR snapshot")
        if args.operation == "evidence" and (args.base is None or args.output is None):
            raise ValueError("--base and --output are required for evidence")
        if args.operation == "dispatch" and args.output is None:
            raise ValueError("--output is required for dispatch validation")
        if args.operation == "authorize":
            event = json.loads(args.event.read_text())
            dry_run = (
                args.dry_run == "true" or os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
            )
            if not dry_run and (
                os.environ.get("GITHUB_EVENT_NAME") != "issue_comment"
                or os.environ.get("GITHUB_REF") != f"refs/heads/{event['repository']['default_branch']}"
            ):
                raise ValueError("Approval writes require the trusted default-branch comment handler")
            authorize(
                args.repository, event, dry_run=dry_run,
            )
        elif args.operation == "dispatch":
            pull = validate_dispatch(
                args.repository, json.loads(args.event.read_text()),
                os.environ["GITHUB_SHA"], os.environ["GITHUB_REF"],
            )
            checks = required_ai(args.repository, pull)
            if not checks:
                raise ValueError("This PR does not require authenticated AI validation")
            with args.output.open("a") as output:
                for check in AI_JOBS:
                    output.write(f"{check}={str(check in checks).lower()}\n")
        elif args.operation == "inspect":
            pull = pull_snapshot(args.repository, args.number, args.head, dry_run=True)
            print(f"Dry-run authorization inspection: PR #{pull['number']}, "
                  f"merge {pull['merge_commit_sha']}, AI requirements {required_ai(args.repository, pull)}.")
        elif args.operation == "evidence":
            result = evidence(args.repository, args.number, args.head, args.base)
            args.output.write_text(json.dumps(result))
        else:
            event_name = os.environ.get("GITHUB_EVENT_NAME")
            if event_name not in {"workflow_run", "workflow_dispatch"} or args.run_id is None:
                raise ValueError("Completion is permitted only from a trusted completion handler")
            event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
            run_matches = (
                event["inputs"]["completion_run_id"] == str(args.run_id)
                if event_name == "workflow_dispatch"
                else event["workflow_run"]["id"] == args.run_id
            )
            if (
                event["repository"]["full_name"] != args.repository
                or os.environ.get("GITHUB_REF") != f"refs/heads/{event['repository']['default_branch']}"
                or not run_matches
            ):
                raise ValueError("Completion must match the trusted default-branch completion event")
            complete(args.repository, args.run_id, dry_run=args.dry_run == "true")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        print(f"Fork validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
