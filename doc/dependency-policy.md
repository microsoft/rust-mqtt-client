# Dependency support and advisory policy

## Why a library needs more than one dependency graph

An application can deploy a particular dependency graph recorded in a lockfile.
This library instead declares dependency requirements in [Cargo.toml](../Cargo.toml),
and consuming applications resolve versions within those requirements alongside
their other dependencies. Our declared lower bounds are therefore compatibility
promises, not just versions used during development.

The library does not commit its root lockfile. Even a committed library lockfile
would not constrain a consuming application's resolution. A clean scan of the
latest dependencies does not establish that older permitted versions are free of
known issues.

## Dependency coverage

The [PR test matrix](../.github/workflows/standard-build-test.yaml) checks two resolutions on both
the minimum supported Rust version (MSRV) and the current stable compiler:

- **Latest compatible:** the newest versions allowed by our requirements.
- **Minimum direct:** our direct dependencies at the lowest versions their
  requirements permit, using a pinned auxiliary nightly Cargo toolchain for
  `-Z direct-minimal-versions`. Tests still use the selected supported compiler.
  Transitive dependencies resolve normally. This checks our own lower-bound
  promises without requiring every third-party crate to declare accurate minimums
  throughout the entire graph.

The [PR coordinator](../.github/workflows/pr.yaml) selects this matrix when its
source or build inputs change; advisory scans are selected separately.

The [Dependency advisories workflow](../.github/workflows/advisories.yaml) scans
both resolutions with cargo-deny against RustSec. It runs on a schedule because
advisory data can change even when our code does not. It also validates PRs that
change [Cargo.toml](../Cargo.toml), [deny.toml](../deny.toml), or the scan's
workflow, toolchain, reporting script, or Cargo configuration.

These are two useful samples, not exhaustive coverage of every permitted version,
feature, target, or consumer dependency graph. We rely on SemVer compatibility for
intermediate versions and investigate reported incompatibilities. Applications
should also audit their final resolved dependencies.

## Pull-request advisory validation

PRs changing the root `Cargo.toml`, `Cargo.lock`, `.cargo/` configuration, or
`deny.toml` run the **Dependency advisories** check for both latest compatible
and minimum direct dependencies, including changes to comments,
formatting, additions, and deletions. Changes to the advisory workflow, pinned
Rust/Python toolchains, or reporting script also run the matrix.
The [PR coordinator](development.md#pr-validation-routing) selects these PRs;
there is no TOML parsing or section filtering. Other PRs skip advisory validation
unless they change the coordinator itself, which validates every route.

The matrix scans the exact PR head using the same pinned tool and resolution
commands as scheduled runs. PR runs use `dry_run: true` to validate and
retain artifacts without updating issues or starting normal Copilot assessments.
Manual runs can select the same **Dry run** option (default `false`) and always
scan both resolutions. Dry runs write the report to the Actions summary; findings
and scan failures still fail validation. Only publishing runs start the normal
risk review, and publishing is restricted to the default branch.

**Verify scans and preview report** requires both matrix legs to succeed.
Each scan verifies its report with the existing completeness checks
before uploading artifacts. The final check also reads both reports and rejects
any advisory ignore that cargo-deny reports as unused in **both** resolutions,
listing the advisory IDs to remove from [deny.toml](../deny.toml). An ignore needed
by either resolution remains valid, even if the other graph is already patched.
This is deterministic for the two captured graphs, not exhaustive validation of
every version a consumer could select.
Skipped, cancelled, failed, or incomplete required scans do not pass validation.
Before closing an advisory through a remediation or exception PR, link a passing
run at its latest head; ordinary PR tests or a local latest-only scan are not a
substitute. The scan verifies the proposed policy or dependency change, not the
correctness of the maintainer's applicability judgment.

## Relationship to GitHub security tooling

GitHub supports Cargo and [imports RustSec into its advisory database](https://docs.github.com/en/code-security/concepts/vulnerability-reporting-and-management/github-advisory-database).
Dependabot alerts use GitHub-reviewed advisories and the dependencies identified
for the repository. They do not automatically exercise both the latest compatible
and minimum direct dependency resolutions.

The dedicated scan complements those alerts: Cargo produces the dependency graphs
we intend to check, and cargo-deny reads RustSec directly rather than depending on
an advisory first appearing in GitHub's reviewed database. RustSec also includes
findings such as unsoundness and unmaintained crates, and cargo-deny checks for
yanked versions under our [advisory configuration](../deny.toml).

This is library-specific coverage, not a claim that Cargo-based scanning is
universally stronger than GitHub's security tooling.

## Applicability and remediation

A package/version match requires investigation; it is not by itself proof that
supported use of this library is exploitable. Assess:

- Which resolved versions, features, and targets are affected.
- Whether our direct or transitive API usage can reach the affected behavior.
- What triggering conditions, exposure, and impact exist for supported use.

Dependencies that expose a vulnerability through supported library usage remain
our responsibility. Fix or mitigate applicable findings, including raising a
dependency floor when necessary for safe library operation. Do not raise a floor
merely to make a version-based scan pass when the finding does not apply.

A reviewed non-applicability exception in [deny.toml](../deny.toml) requires a
specific reason explaining why it does not apply. An assessment link is not
required. If evidence is insufficient, keep the finding unresolved rather than
assuming the library is unaffected. Consider compatibility and MSRV effects when
changing dependency requirements. Remove exceptions that are no longer needed
after a dependency is upgraded, removed, or replaced; dependency-update PRs must
pass the unused-ignore check described above.

## Separate advisory triage from test failures

Unhandled findings fail the advisory workflow and open or update tracking issues.
Scanner failures are reported separately as infrastructure problems.
[Standard build](../.github/workflows/standard-build-test.yaml) owns supported compiler/dependency test
failures, [Canary build](../.github/workflows/canary-build-test.yaml) owns prerelease compiler
compatibility, and External links owns scheduled URL availability. A newly
published advisory must not obscure those failures or turn unrelated PR checks
red. Advisory triage is separate from
tests, not optional remediation for applicable vulnerabilities.

## Automated assessments

The [automated Copilot assessment](../.github/workflows/advisory-risk-review.md)
provides evidence and recommendations in an issue comment. It does not decide
exceptions, change dependencies, or replace maintainer review.

Same-repository PRs selected by the coordinator for review-workflow, action-pin
cache, advisory-script, or Python-pin changes use a test review (`dry_run: true`).
Manual runs can select the same option and use `issue_number` to choose a report.
Test reviews generate and verify a new AI assessment from one complete saved scan
report, including a closed or already reviewed finding. They consume AI credits
and save results with the Actions run, but do not update comments or labels or
start another batch. Automatic sample selection logs and skips malformed saved
reports; explicit selections and publishing runs still reject them. Publishing
reviews must use the default branch.

- The initial issue description contains the full advisory report and space for
  maintainer reasoning. Copilot adds a separate analysis comment; the scanner does
  not add a comment duplicating the initial report or rewrite existing descriptions.
- A materially changed finding adds a follow-up scan comment and reapplies the
  `copilot-risk-review` label. The scan's publishing job starts the follow-up review,
  because labels applied with `GITHUB_TOKEN` do not themselves trigger Actions.
- Use the queued report URL: the initial issue description, or the latest follow-up
  when the findings have changed. Inspect library source at that report's scanned
  revision, which may precede the latest run if the relevant inputs are unchanged.
  Consider every distinct advisory snapshot captured by the two resolutions;
  current upstream advisory text may differ from the captured evidence.
- Unchanged library source, resolved findings, and advisory data reuse the existing
  assessment. A new scan date or run link alone does not trigger reassessment.
  When those inputs meaningfully change, the assessment comment is replaced rather
  than adding another assessment. Historical scan-update comments remain intact.
- Each run reviews at most five findings within its existing time and AI-credit
  budgets. If eligible findings remain beyond that batch, successful finalization
  automatically dispatches the next run on the default branch. The deterministic
  finalizer alone receives `actions: write` for this dispatch; Copilot stays
  read-only apart from its assessment comments.
- Automatic continuation requires every selected assessment to be verified and
  cleared from the queue. Failed, missing, unsafe, or changed findings stop the
  chain rather than causing automatic retries. Remaining findings retain their
  queue labels for a later scan or manual workflow run. Runs targeting a specific
  issue remain scoped to that issue.
- Only reports with complete captured evidence are eligible for automated review.
  If evidence exceeds the report size limit, assess the full scan artifacts
  manually rather than accepting an assessment based on truncated evidence.
- Missing generated reports remain pending for a scanner retry or manual review.
  Missing and oversized reports do not prevent other reviewable findings from
  being assessed.
- Clear pending work only after a matching assessment from the trusted workflow
  is published. Missing, stale, or framework-flagged assessments, including threat
  detections and detection-engine errors, do not complete the request.

Report newly discovered, non-public vulnerabilities according to the
[security reporting policy](../SECURITY.md), not in public tracking issues.
