# CI workflows

This guide describes workflow orchestration, triggers, and shared CI components.
The linked workflow definitions are authoritative.

**Legend:** rounded nodes are events or outcomes, double-bordered nodes are
workflows, and ordinary rectangles are shared components or coordination.
Solid arrows are calls or control flow; dashed arrows are conditional calls,
evidence, prerequisites, or dependencies, as labelled.

## 1. PR orchestration

The PR coordinator selects sibling validators from changed inputs.
Internal links always runs.
**Standard Build** is displayed as the **Build** check in the PR coordinator,
and is the same reusable workflow called by the overnight schedule.

Automation self-validation exercises workflows and their supporting helpers.
PR validation is non-publishing, including ordinary Build, Interop, and advisory checks.
Write-capable callees receive `dry_run: true`; selected checks remain required.

**Thick dashed borders identify authenticated AI validators.** Same-repository
PRs execute them directly. Fork PRs skip these calls and need verified results
from a maintainer-approved same-repository run for the approved PR head and base.
That proof satisfies only the selected, skipped AI requirements; the original
fork's other selected validators must still pass independently.
The dedicated approved-fork workflow runs only those AI validators; ordinary
checks remain in the original PR run.
Skipped AI rows in a fork run do not mean optional coverage: the required gate
explains its blocker and the approved-validation status shows authorization,
run progress, failure, or verified success.

```mermaid
---
config:
  layout: dagre
---
flowchart LR
    %% Match the approval path's length so both triggers share an input column.
    PR("Pull request") ---> SELECT["PR coordinator<br/>Select affected validators"]

    subgraph ORDINARY["Ordinary PR validation"]
        LINKS[["Internal links<br/>offline"]]
        STATIC[["Static Checks<br/>pinned checks + fuzz compile"]]
        BUILD[["Standard Build<br/>MSRV / stable; latest / minimum"]]
        INTEROP[["Interop<br/>brokers + coverage"]]
        INFRA[["Infrastructure validation"]]
        ADVISORIES[["Dependency advisories"]]
    end
    subgraph SELF["Automation self-validation"]
        CANARY[["Canary Build<br/>beta / nightly; latest"]]
        RISK[["Dependency advisory<br/>risk review"]]
        RELEASE[["Release preparation"]]
        FORKTEST[["Fork infrastructure<br/>authorization"]]
    end

    SELECT -->|always| LINKS[["Internal links<br/>offline"]]
    SELECT -.->|if selected| STATIC
    SELECT -.->|if selected| BUILD
    SELECT -.->|if selected| INTEROP
    SELECT -.->|if selected| INFRA
    SELECT -.->|if selected| ADVISORIES
    SELECT -.->|if selected| CANARY
    SELECT -.->|same-repo; if selected| RISK
    SELECT -.->|same-repo; if selected| RELEASE
    SELECT -.->|if selected| FORKTEST

    APPROVAL("Maintainer /ok-to-test<br/>exact head") --> AUTHORIZE[["Fork authorization<br/>protected policy"]]
    AUTHORIZE -->|if authorized| APPROVED[["Approved fork<br/>AI validation"]]
    APPROVED -.->|fork-repo; if selected| RISK
    APPROVED -.->|fork-repo; if selected| RELEASE
    APPROVED -.->|verified head/base evidence| GATE

    LINKS --> GATE{"Required PR checks"}
    STATIC --> GATE
    BUILD --> GATE
    INTEROP --> GATE
    INFRA --> GATE
    ADVISORIES --> GATE
    CANARY --> GATE
    RISK --> GATE
    RELEASE --> GATE
    FORKTEST --> GATE
    GATE --> RESULT("Pass or fail")

    classDef authenticated stroke-width:3px,stroke-dasharray:6 3
    class RISK,RELEASE authenticated
```

- Static-only workflow or linter-policy edits need not run the supported build
  matrix. Shared source, build, and package inputs select the appropriate siblings.
- All selected tests, package checks, setup, and artifact steps must pass,
  including beta/nightly self-validation. A dry run suppresses publication;
  it does not make failures informational.
- The gate requires every selected validator to succeed and every unselected
  validator to be skipped, with the verified fork-AI evidence exception above.
- Static Checks owns the fuzz-target compile guard, not a fuzzing run.
  `_self` caller IDs distinguish automation self-validation without changing
  canonical selection/proof identities.

**Infrastructure validation** is currently a catch-all bucket, combining local
broker-fixture tests, CI workflow tests and YAML/Bash linting, automation-helper
tests, and generated-workflow consistency checks. These validations share a
workflow today but are not necessarily related to one another.

Sources: [PR coordinator](../.github/workflows/pr.yaml),
[routing and gate policy](../.github/scripts/pr_checks.py),
[Static Checks](../.github/workflows/static-checks.yaml),
[Standard Build](../.github/workflows/standard-build-test.yaml),
[Canary Build](../.github/workflows/canary-build-test.yaml),
[Interop](../.github/workflows/interop.yaml),
[Infrastructure](../.github/workflows/infrastructure.yaml),
[Internal links](../.github/workflows/internal-links.yaml),
[advisories](../.github/workflows/advisories.yaml),
[risk review](../.github/workflows/advisory-risk-review.md),
[release preparation](../.github/workflows/release-preparation.md),
[approved fork AI validation](../.github/workflows/approved-fork-ai-validation.yaml),
[fork authorization](../.github/workflows/fork-validation.yaml).

## 2. Non-PR triggers and execution

Independent schedules, pushes, workflow-owned manual actions, and issue events
start these workflows. The PR coordinator's push mode selects post-merge
Static Checks, Standard Build, and Interop validation.

```mermaid
---
config:
  layout: dagre
---
flowchart LR
    %% Longer trigger links keep entrypoints in the same column.
    SCHEDULE("Independent daily schedules") --> STANDARD[["Standard Build<br/>MSRV / stable; latest / minimum"]]
    SCHEDULE --> CANARY[["Canary Build<br/>beta / nightly; latest"]]
    SCHEDULE --> INTEROP[["Interop"]]
    SCHEDULE --> EXTERNAL[["External links"]]
    SCHEDULE --> FUZZ[["Fuzz"]]
    SCHEDULE --> ADVISORIES[["Dependency advisories<br/>scan + save findings<br/>mark review pending"]]

    QUEUE("Maintainer adds / re-adds<br/>copilot-risk-review<br/>to an existing advisory issue") --->|label event; no new scan| RISK
    ADVISORIES -->|automatic dispatch| RISK[["Dependency advisory<br/>risk review<br/>reads saved scan report"]]
    RISK -->|assessment completed or reused| REVIEWED("Review complete<br/>copilot-risk-review cleared")

    PUSH("Push to main<br/>or release branch") --> COORD[["PR coordinator<br/>main / release push mode<br/>Static / Build / Interop if selected"]]
    PUSH -->|path-filtered| INFRA[["Infrastructure validation"]]
    PUSH --> INTERNAL[["Internal links"]]

    PUSH --> PREP[["Release preparation"]]
    PREP -->|if version increases| METADATA["Version tag + draft release"]
    AZUREMANUAL("Manual Azure run") ----> AZURE[["Azure publication<br/>package and verify"]]
    METADATA -.->|tag prerequisite; no dispatch| AZURE
    AZURE -->|guards pass; publish enabled| CRATES("crates.io via ESRP")
```

The advisory review paths are:

- **Automatic after scanning:** Dependency advisories saves findings, marks
  issues with `copilot-risk-review`, and dispatches the review workflow.
- **Maintainer request:** adding or re-adding `copilot-risk-review` to an
  eligible existing advisory issue starts review without running a new scan.

Both paths use the saved scan report. The reviewer publishes a new assessment
or reuses a matching completed assessment, then clears the pending-review label.
The scanner dispatches explicitly because its `GITHUB_TOKEN` label changes
[do not trigger issue-label workflows](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow#triggering-a-workflow-from-a-workflow).

- Individual manual entrypoints: Static Checks, Standard Build, Canary Build,
  Interop, Infrastructure, Internal links, dependency advisories, advisory risk
  review, and Fuzz.
- Standard Build, Canary Build, Interop, advisories, and risk review support
  manual dry runs. For both build workflows, a dry run runs the full selected
  workload and disables issue publication only.
- External URL availability is schedule-only. Manual and main/release-push Internal
  links checks are offline.
- Operational Standard Build failures share one high-priority tracking issue.
  Canary reports beta at medium and nightly at low priority, with separate
  check/infrastructure identities. The README Build badge tracks scheduled
  Standard Build.
- Release preparation creates tags and draft notes; crate publication remains
  a separate manual Azure action, defaulting to packaging-only dry-run mode.
  Fuzz runs as an independent scheduled/manual workflow.

Sources: [Standard Build](../.github/workflows/standard-build-test.yaml),
[Canary Build](../.github/workflows/canary-build-test.yaml),
[PR coordinator](../.github/workflows/pr.yaml),
[GitHub workflows](../.github/workflows),
[Azure publication](../.azure_pipelines/release.yml),
[dependency policy](dependency-policy.md), and [release process](releasing.md).

## Shared tooling

- [Makefile](../Makefile): local and CI check/test entrypoints.
- [Workflow failure reporting](../.github/scripts/report_workflow_failure.py) and
  [shared issue state](../.github/scripts/issue_reporting.py): common publication
  and recurrence handling.
- [Broker fixtures](../tests/interop/fixtures): provisioning, diagnostics, and
  fixture regression tests.
- [Development tooling](development.md): detailed validation coverage and
  contributor commands.
