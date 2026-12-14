# CI workflows

This guide describes workflow orchestration, triggers, and shared CI components.
The linked workflow definitions are authoritative.

**Legend:** rounded nodes are inputs or outcomes, double-bordered nodes are
workflows, and ordinary rectangles are shared components or coordination.
Solid arrows are calls or control flow; dashed arrows are conditional calls,
evidence, prerequisites, or dependencies, as labelled.

### Naming checks

Use sentence case and read each check as **workflow / subject / operation
(variant)**. For example, `PR / Workflow components / Test` calls the
standalone **Workflow component tests** workflow. The caller names the subject,
the job names the operation, and parentheses distinguish matrix entries such as
`Build / Test (Rust stable, minimum direct deps)`. Give each step a specific
action, such as `Check out validation policy` or `Run helper and contract tests`.

Use the same subjects in the selector summary and approved fork runs. Keep
job IDs independent of display names. The fork verifier matches exact job
names, including skipped release writers. Failure reporters need unique job
names within the run and must match the jobs and steps they report.

## 1. PR orchestration

The PR coordinator selects checks from changed inputs. Internal links always
runs. **Build** calls the same **Standard build** workflow as the daily schedule.
Build and Dependency advisories both cover the latest compatible and minimum
direct [dependency resolutions](dependency-policy.md#dependency-coverage).

Workflow self-validation means running the proposed workflow itself in GitHub
Actions. A dry run disables publishing. Neither needs a suffix in the PR check
list: **all pull request checks are non-publishing**. Write-capable workflows
receive `dry_run: true` and must still pass. Manual runs that offer a choice
label it **Dry run**.

The overview shows each workflow selected by the PR coordinator, including
individual workflow self-tests. The second view expands execution and
authorization only for authenticated AI self-tests; authorization arrows stay
out of the overview.

```mermaid
---
config:
  layout: dagre
  flowchart:
    wrappingWidth: 240
    nodeSpacing: 30
    rankSpacing: 40
---
flowchart LR
    PR("Pull request") --> SELECT["PR coordinator<br/>Select required checks"]

    subgraph ORDINARY["Ordinary PR validation"]
        LINKS[["Internal links<br/>Check files and anchors"]]
        STATIC[["Source static checks<br/>Lint source and dependencies<br/>Compile fuzz targets"]]
        BUILD[["Build<br/>Test (MSRV / stable)"]]
        INTEROP[["Interop<br/>Test against brokers<br/>Measure coverage"]]
        LINT[["Workflow and script static checks<br/>Lint"]]
        COMPONENTS[["Workflow components / Test"]]
        FIXTURES[["Fixture lifecycle / Test"]]
        DRIFT[["Generated workflows<br/>Check for drift"]]
        ADVISORIES[["Dependency advisories<br/>Scan and preview report"]]
    end
    subgraph SELF["Workflow self-validation"]
        CANARY[["Canary build<br/>Test (beta / nightly)"]]
        RISK[["Advisory risk review"]]
        RELEASE[["Release preparation"]]
        FORKTEST[["Fork authorization<br/>Inspect PR snapshot"]]
    end

    SELECT -->|always| LINKS
    SELECT -.->|if selected| STATIC
    SELECT -.->|if selected| BUILD
    SELECT -.->|if selected| INTEROP
    SELECT -.->|if selected| LINT
    SELECT -.->|if selected| COMPONENTS
    SELECT -.->|if selected| FIXTURES
    SELECT -.->|if selected| DRIFT
    SELECT -.->|if selected| ADVISORIES
    SELECT -.->|if selected| CANARY
    SELECT -.->|if selected| RISK
    SELECT -.->|if selected| RELEASE
    SELECT -.->|if selected| FORKTEST

    LINKS --> GATE{"Required PR checks"}
    STATIC --> GATE
    BUILD --> GATE
    INTEROP --> GATE
    LINT --> GATE
    COMPONENTS --> GATE
    FIXTURES --> GATE
    DRIFT --> GATE
    ADVISORIES --> GATE
    CANARY --> GATE
    RISK --> GATE
    RELEASE --> GATE
    FORKTEST --> GATE
    GATE --> RESULT("Pass or fail")

    subgraph KEY["Legend"]
        AUTH_KEY[["Authenticated AI<br/>workflow self-test"]]
    end

    %% Layout only: keep the legend beside the top validator.
    AUTH_KEY ~~~~ LINKS

    classDef authenticated stroke-width:3px,stroke-dasharray:6 3
    class RISK,RELEASE,AUTH_KEY authenticated
```

### AI execution and fork authorization

Both entrypoints run the same selected AI workflows and proposed prompts.
Same-repository PRs call them automatically. Fork PRs skip those original calls
and need a maintainer-approved run at the exact approved PR merge.

```mermaid
---
config:
  layout: dagre
  flowchart:
    wrappingWidth: 240
    nodeSpacing: 30
    rankSpacing: 40
---
flowchart TB
    SAME("Same-repo<br/>PR head") ---->|automatic| AI
    FORK("Forked repo<br/>PR head") -->|if authorized by maintainer| AUTHORIZE[["Fork authorization<br/>Dispatch approved run"]]
    AUTHORIZE --> APPROVED[["Approved fork<br/>AI validation"]]
    APPROVED --> AI

    AI["Selected AI workflow dry runs<ul><li>Advisory risk review</li><li>Release preparation</li></ul>"]
    AI -->|same-repo results| GATE{"Required PR checks"}
    AI -->|approved-fork results| VERIFY[["Fork authorization<br/>Verify results and retry gate"]]
    VERIFY -->|verified head/base/run evidence| GATE

    classDef authenticated stroke-width:3px,stroke-dasharray:6 3
    class AI authenticated
```

The AI group is an inventory of independent selected workflows, not a chain of
jobs. The authorization and proof paths attach to the group, not its members.
Approval alone never satisfies the gate: only successful, verified AI results
for the approved head and base can satisfy the selected, skipped AI requirements.
All other selected validators must still pass in the original PR run.
Skipped AI rows do not mean optional coverage: the required gate explains its
blocker, and the approved-validation status shows authorization, run progress,
failure, or verified success.

- Static-only workflow or linter-policy edits need not run the supported build
  matrix. Shared source, build, and package inputs select the appropriate siblings.
- All selected tests, package checks, setup, and artifact steps must pass,
  including beta/nightly self-validation. A dry run suppresses publication;
  it does not make failures informational.
- The gate requires every selected validator to succeed and every unselected
  validator to be skipped, with the verified fork-AI evidence exception above.
- The Source static checks workflow compiles the fuzz targets without running the fuzzer.
  `_self` caller IDs distinguish workflow self-validation without changing
  canonical selection/proof identities.

Each workflow needs a [validation route](development.md#pr-validation-routing),
not necessarily a dedicated self-test. The **Workflow and script static checks**
workflow checks GitHub workflows, Bash scripts, Python files and Azure release YAML
in separate steps. A lint finding fails the job without hiding findings from
other selected steps.

**Workflow component tests** exercise helpers and individual steps with
controlled inputs. For example, they can simulate a conflicting release tag.
The **Generated workflow drift check** downloads and verifies the compiler
before a separate step regenerates the workflows and compares them to Git.
Neither replaces **Release preparation**, which must generate and validate
real preview notes without publishing them on a PR.

**Fixture lifecycle tests** exercise startup, cancellation, diagnostics and
teardown without live brokers. **Interop** tests the client against real brokers.

Sources: [PR coordinator](../.github/workflows/pr.yaml),
[routing and gate policy](../.github/scripts/pr_checks.py),
[Source static checks](../.github/workflows/static-checks.yaml),
[Standard build](../.github/workflows/standard-build-test.yaml),
[Canary build](../.github/workflows/canary-build-test.yaml),
[Interop](../.github/workflows/interop.yaml),
[Workflow and script static checks](../.github/workflows/workflow-and-script-lint.yaml),
[Workflow component tests](../.github/workflows/workflow-component-tests.yaml),
[Fixture lifecycle tests](../.github/workflows/fixture-lifecycle-tests.yaml),
[Generated workflow drift check](../.github/workflows/generated-workflow-drift-check.yaml),
[Internal links](../.github/workflows/internal-links.yaml),
[Dependency advisories](../.github/workflows/advisories.yaml),
[Dependency advisory risk review](../.github/workflows/advisory-risk-review.md),
[Release preparation](../.github/workflows/release-preparation.md),
[Approved fork AI validation](../.github/workflows/approved-fork-ai-validation.yaml),
[Fork authorization](../.github/workflows/fork-validation.yaml).

## 2. Non-PR triggers and execution

Independent schedules, pushes, workflow-owned manual actions, and issue events
start these workflows. The PR coordinator checks each pushed range independently
so a later push cannot cancel validation of earlier changes. Internal links
runs separately on every main or release branch push.

```mermaid
---
config:
  layout: dagre
---
flowchart LR
    %% Longer trigger links keep entrypoints in the same column.
    SCHEDULE("Independent daily schedules") --> STANDARD[["Standard build<br/>MSRV / stable"]]
    SCHEDULE --> CANARY[["Canary build<br/>beta / nightly"]]
    SCHEDULE --> INTEROP[["Interop"]]
    SCHEDULE --> EXTERNAL[["External links"]]
    SCHEDULE --> FUZZ[["Fuzz"]]
    SCHEDULE --> ADVISORIES[["Dependency advisories<br/>scan + save findings<br/>mark review pending"]]

    QUEUE("Maintainer adds / re-adds<br/>copilot-risk-review<br/>to an existing advisory issue") --->|label event; no new scan| RISK
    ADVISORIES -->|automatic dispatch| RISK[["Dependency advisory<br/>risk review<br/>reads saved scan report"]]
    RISK -->|assessment completed or reused| REVIEWED("Review complete<br/>copilot-risk-review cleared")

    PUSH("Push to main<br/>or release branch") --> COORD[["PR coordinator<br/>push mode"]]
    COORD -.->|if selected| STATIC[["Source static checks"]]
    COORD -.->|if selected| STANDARD
    COORD -.->|if selected| INTEROP
    COORD -.->|if selected| LINT[["Workflow and script static checks"]]
    COORD -.->|if selected| COMPONENTS[["Workflow component tests"]]
    COORD -.->|if selected| FIXTURES[["Fixture lifecycle tests"]]
    COORD -.->|if selected| DRIFT[["Generated workflow drift check"]]
    PUSH --> INTERNAL[["Internal links"]]

    PUSH --> PREP[["Release preparation"]]
    PREP -->|if version increases| METADATA["Version tag + draft release"]
    AZUREMANUAL("Manual Azure run") ----> AZURE[["Package<br/>Build and verify crate"]]
    METADATA -.->|tag prerequisite; no dispatch| AZURE
    AZURE -->|guards pass; publish enabled| CRATES("Release<br/>Publish to crates.io via ESRP")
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

- Individual manual entrypoints: Source static checks, Standard build, Canary build,
  Interop, Workflow and script static checks, Workflow component tests, Fixture
  lifecycle tests, Generated workflow drift check, Internal links, Dependency
  advisories, Dependency advisory risk review, and Fuzz.
- Standard build, Canary build, Interop, Dependency advisories, and Dependency
  advisory risk review support manual dry runs. Both build workflows still
  run their full matrix but do not publish issues.
- External URL availability is schedule-only. Manual and main/release-push Internal
  links checks are offline.
- Operational Standard build failures share one high-priority tracking issue.
  Canary reports beta at medium and nightly at low priority, with separate
  check/infrastructure identities. The README Build badge tracks scheduled
  Standard build.
- Release preparation creates tags and draft notes; crate publication remains
  a separate manual Azure action, defaulting to packaging-only dry-run mode.
  Fuzz runs as an independent scheduled/manual workflow.

Sources: [Standard build](../.github/workflows/standard-build-test.yaml),
[Canary build](../.github/workflows/canary-build-test.yaml),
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
  fixture lifecycle tests.
- [Development tooling](development.md): detailed validation coverage and
  contributor commands.
