# Development tooling

The client library is Rust. Python is used only for repository automation and
interop-test fixture tooling; library consumers do not need it.

See [CI workflows](ci-workflows.md) for diagrams of PR validation and non-PR
workflow triggers.

## Python

[`.python-version`](../.python-version) pins the tooling to Python 3.12. We pin
the minor version, allowing patch updates without changing the project's Python
baseline. Every CI job that executes repository Python code explicitly runs
SHA-pinned `actions/setup-python` with this file, including the interop fixture
and coverage jobs. Jobs that only build or test Rust do not need Python setup.

For local development, [uv](https://docs.astral.sh/uv/getting-started/installation/)
reads the same pin. From the repository root, run:

```bash
uv python install
uv run --no-project python3 --version
uv run --no-project make check-source
uv run --no-project make test-workflow-components
uv run --no-project make test-fixture-lifecycle
```

`--no-project` is intentional: these scripts use only Python's standard library,
so no Python package project or dependency installation is needed. The selected
interpreter is on `PATH` for the whole command, including child processes such
as Make's script tests and the interop-test proxy:

```bash
uv run --no-project make interop-test BROKER=mosquitto
uv run --no-project make interop-coverage BROKER=mosquitto
```

Alternatively, activate a Python 3.12 environment before running the existing
`python3` and `make` commands. Do not replace Ubuntu's system Python or change
the global `python3` symlink.

`make test-workflow-components` exercises helpers and individual workflow
steps with controlled inputs. `make test-fixture-lifecycle` exercises the
[fixture tooling](../tests/interop/fixtures/test_fixtures.py) without live
brokers. The latter requires Linux and skips other hosts.

For full lint, put actionlint and ShellCheck on `PATH`. For the drift check,
use the `gh aw` compiler specified in the workflow sources, or set `GH_AW` to
the verified binary's path. The drift check regenerates files in place.

```bash
uv run --no-project --with-requirements .github/requirements-lint.txt make lint-workflows-and-scripts
make check-generated-workflow-drift
```

When changing the Python baseline, update the version file and validate both
the CI script tests and the fixture tooling. Agentic workflow sources must also
be recompiled using their documented, pinned gh-aw compiler after workflow
changes; never edit generated lock workflows manually.
Both agentic validators inline their proposed prompts and use full stale checks,
so body-only prompt edits require regeneration just like configuration edits.
Dependabot's GitHub Actions version updates exclude generated agentic workflows.
Update their authored action pins, or the pinned compiler/setup action for
compiler-owned pins, then regenerate both locks and the action-pin cache.

## Infrastructure version updates

[Dependabot](../.github/dependabot.yml) owns action references, Compose images,
and Maven dependencies. [Renovate](../.github/renovate.json5) supplements it for
Helm's executable, k3d, the current AIO chart, and all `cargo-deny` installer
pins. Rust/library dependency floors, the legacy AIO fixture, and generated
agentic workflows are excluded. Updates require review; automerge is disabled.

```bash
renovate-config-validator --strict --no-global .github/renovate.json5
renovate --platform=local --dry-run=lookup
```

The configuration does not deploy a bot. Activation requires an
organization-approved Renovate app or runner with workflow-file write access
and an identity whose PRs run normal validation automatically.
Chart updates change a version tag, not a digest or the deployed image pins.
Agentic compiler/runtime upgrades still require coordinated regeneration and
both AI dry runs; they are not independent version replacements.

## Live fixture failures

Local Make targets and the [interop workflow](../.github/workflows/interop.yaml)
use the same [session coordinator](../tests/interop/fixtures/run_interop.py).
It owns startup, test or coverage execution, diagnostics, and teardown, including
Ctrl-C and termination handling. Python owns session state and process
supervision; shell hooks provide the broker commands.
The fixture lifecycle tests exercise this tooling directly, not extracted workflow
scripts.

`BROKER` selects the fixture; `FEATURES` still adds features to ordinary Interop
tests. `INTEROP_LOG_DIR` selects the phase-log directory and defaults to
`target/interop-logs/$(BROKER)`. Override `INTEROP_START_TIMEOUT` or
`INTEROP_TIMEOUT` when a local run needs a different budget:

```bash
INTEROP_TIMEOUT=900s uv run --no-project make interop-test BROKER=emqx
```

The test budget bounds Cargo execution; the coverage budget spans preparation,
startup, tests, and reports, excluding cleanup time. Diagnostics and teardown
have separate bounded cleanup budgets. CI retains outer deadlines with cleanup
and upload headroom.
`INTEROP_START_TIMEOUT` applies to ordinary tests; coverage startup shares
`INTEROP_TIMEOUT` rather than imposing another, shorter startup limit.
Its step entrypoint uses the command supervisor to relay PID-directed
cancellation through Make immediately, leaving the session time to clean up.
`INTEROP_OWNER_PID` carries that entrypoint's identity through Make so its death
also cancels a session whose direct Make parent is still alive.
Cancellation stops and reaps active work, including optional diagnostics already
in progress, before teardown. Later signals do not interrupt bounded teardown. Failed
tests remain failed; cleanup failure also fails an otherwise successful run.
There are no automatic reruns to turn intermittent failures green.

The shared [readiness probes](../tests/interop/fixtures/lib.sh) bound individual
TCP connects and TLS handshakes as well as the overall polling window.
Startup checks shared prerequisites before provisioning. The standard-library
[command supervisor](../tests/interop/fixtures/run_command.py) uses Linux
child-subreaper and process-descriptor APIs to own and reap complete command
trees, including nested diagnostics and descendants in other process groups.
By default it cleans up after every exit, preserves command failures and
caller signal handlers, and detects caller termination. Command results are
classified against the deadline before descendant cleanup uses its separate
grace period, so cleanup cannot turn an on-time success into a timeout.
Cancellation and caller termination remain authoritative through cleanup.
Interrupted readiness probes abort rather than retrying cancelled work; late
readiness is not accepted.
Exited descendants are reaped while the main command runs, so teardown does
not mistake a stopped process for a live one.
Startup defers cancellation across command launch and PID registration, then
stops and awaits the registered work before error cleanup.
Proxy PID publication uses the same cancellation guard; a publication failure
stops and reaps the new proxy before error cleanup.
Malformed proxy PID files are discarded with a warning and no signal;
unreadable metadata and invalid explicit process identifiers remain errors.
The startup failure handler defers later INT/TERM while finishing bounded cleanup.
Interrupted shell waits are retried until the registered supervisors exit, so
diagnostics cannot race ongoing shutdown.

Each broker supplies `up.sh`, `down.sh`, and `diagnostics.sh` hooks. The shared
[diagnostics entrypoint](../tests/interop/fixtures/diagnostics.sh) captures proxy
evidence and invokes the selected broker's hook with a deadline. Hooks reuse
the shared command collector and gather status and recent logs, not credentials.
Backend-specific commands belong beside their fixture implementation.
Teardown hooks use `exec` for their terminal command.

Startup and test failures collect diagnostics before cleanup. The session owns
startup rollback; standalone [up.sh](../tests/interop/fixtures/up.sh) callers retain
their own rollback. Diagnostic or cleanup errors are reported without replacing
the original failure.
The `fixture-logs-<broker>-<attempt>` and `fixture-logs-coverage-<attempt>`
artifacts retain phase logs and `session.json` outcomes. CI annotates fixture
failures separately from test failures for the existing failure reporter;
the annotation does not repeat lifecycle work. If the session is forcibly
stopped before it emits a result, CI's cleanup mode waits boundedly for the
session lock and rechecks the atomically published outcome before deciding
whether emergency teardown is needed. Phase supervisors retain the same lock
while reaping children after coordinator death. Log upload waits for either
normal completion or recovery to confirm that the session is quiescent.
Failed publication cannot leave a success outcome. The outcome describes the
completed lifecycle; a later Actions job cancellation does not retroactively
change work that already finished.
Logging errors cannot replace a known workload failure; a logging error still
fails a run whose workload otherwise succeeded.
Abnormally terminated phase supervisors have their adopted work stopped and
reaped before diagnostics or teardown; already-running fixture processes are
retained until teardown. Emergency cleanup completes teardown before reporting
any cancellation received while waiting for ownership or during that cleanup.
Runner loss and `SIGKILL` cannot guarantee teardown.
To inspect running fixtures locally, invoke the
diagnostics entrypoint with the broker name before stopping them.

## Workflow dry runs

State-changing workflow validation uses **dry run** terminology: `dry_run` for
workflow inputs, `DRY_RUN` for environment variables, and `--dry-run` for Python
script options. A dry run executes checks and validates proposed actions without
changing durable repository or external-service state. Reports and validation
artifacts are still produced. PR validation must enforce this mode rather than
allow a caller to enable mutations. Workflows without state-changing actions do
not need a dry-run option.

Failure reporters share [comment suppression](../.github/scripts/issue_reporting.py).
They compare stable evidence, not run URLs or timestamps: failed jobs/steps for CI,
URL/status pairs for external links, and scan errors for advisory infrastructure.
Unchanged reports post no comment; changed reports and recurrences after closure
remain visible. Native reopening events preserve recurrence identity across
publication retries. Workflow reporting is disabled during PR and dry-run validation.

Release-preparation dry runs retain the full native push range, including every
version bump in a multi-commit push. Other validation events use the tested
revision's first parent rather than the reported PR target tip.

## PR validation routing

[PR](../.github/workflows/pr.yaml) is the sole PR event coordinator.
Its [selector](../.github/scripts/pr_checks.py) checks the workflow inventory in
Git at the tested revision, including for forks, without executing proposed code.
Each top-level workflow YAML or agentic Markdown file needs an explicit route.
Register new workflows with the checks that cover them; they do not necessarily
need their own PR job. Unknown workflows fail selection.

Selections are additive and include deletions and both sides of renames.
Changing the coordinator, selector or fork routing policy selects every target.
The checks below use the PR diff from the merge base to the head. This keeps
authenticated AI requirements aligned with the fork controller's PR file list.

| PR check | Relevant inputs |
| --- | --- |
| Source static checks | Rust files and Cargo manifests/lockfiles, shared build inputs, formatting/Clippy/deny configuration, Source static checks and Fuzz workflows |
| Build | Rust files and Cargo manifests/lockfiles, shared build/package inputs, Standard build workflow, shared failure-reporting helpers |
| Interop | Library and test files (except fixture test modules), broker configuration and hooks, shared build inputs, Interop workflow, shared failure-reporting helpers |
| Internal links | Every PR, regardless of changed paths |
| Canary build | Its workflow, shared failure reporter, root Cargo files, Cargo configuration, Rust/Python pins, Makefile |
| Dependency advisories | Its workflow/reporter, root Cargo files, Cargo configuration, deny policy, Rust/Python pins |
| Advisory risk review | Its source/lock, action-pin cache, reviewer/reporter, Python pin |
| Release preparation | Its source/lock, action-pin cache, preparation script/reporter, root manifest, Python pin |
| Fork authorization | Its workflow/controller, protocol tests, PR coordinator/selector, shared reporter, Python pin |

PR workflow self-validation jobs use `_self` IDs for Canary, advisory AI
review, release preparation, and fork authorization. Their selector/proof IDs
remain canonical. Build, Interop, and dependency advisory scans are ordinary PR
checks, not self-validation merely because reporting is disabled.

The coordinator also selects four independent checks from the tested merge's
diff against its actual first parent. This accounts for target-side moves and
stacked PRs without adding merge-only paths to fork AI requirements. Each has
its own result and manual entrypoint. Each runs for edits to its own workflow
or the Makefile, as well as the inputs below.

| PR check | Relevant inputs |
| --- | --- |
| [Workflow and script static checks](../.github/workflows/workflow-and-script-lint.yaml) | Handwritten Actions YAML, Azure release YAML, Bash (`.sh`) and Python (`.py`), including tests |
| [Workflow components](../.github/workflows/workflow-component-tests.yaml) | Python in `.github/scripts/`, workflow definitions including agentic sources and locks, root `Cargo.toml` (MSRV matrix), Python pin |
| [Fixture lifecycle](../.github/workflows/fixture-lifecycle-tests.yaml) | Python and Bash under `tests/interop/fixtures/`, including tests and broker hooks, Python pin |
| [Generated workflows](../.github/workflows/generated-workflow-drift-check.yaml) | Agentic sources, generated locks and the action-pin cache |

Lint checks only changed files still present in the tested tree. Changes to
the lint workflow, driver, requirements, Python pin, Makefile or routing policy
select full lint. Manual lint also checks all eligible tracked files.

Live Interop also checks for runtime fixture paths in the tested merge's diff.
Editing only `tests/interop/fixtures/test_*.py` selects Python lint and fixture
lifecycle tests without live brokers, unless a target-side rename moves the
edit into runtime code. Runtime fixture scripts select both suites. An Interop
workflow or broker configuration edit selects live Interop, not fixture
lifecycle tests. Other changed paths may still select both.

[Internal links](../.github/workflows/internal-links.yaml) checks repository
files and Markdown heading anchors offline on every PR, including forks, because
any renamed or deleted file can be a documentation link target, even when no
Markdown changes. The same offline check runs on every main/release-branch push
and manual run. It does not scan URLs inside arbitrary source files or check
external URL availability.

[External links](../.github/workflows/external-links.yaml) checks HTTP(S) URL
availability only on its daily 11:00 UTC schedule. It has no PR, push, reusable,
or manual entrypoint and never joins the required PR gate, even when routing
changes select every validator. Its configuration changes instead select
**Workflow and script static checks** and **Workflow components**,
alongside the ordinary offline Internal links check. Scheduled failures open
or update their own `workflow:external-links` tracking issue, independently of
Standard build and Canary build failures.

[Standard build](../.github/workflows/standard-build-test.yaml) runs daily on MSRV and stable Rust,
each with the latest compatible and minimum direct dependency resolutions.
The PR coordinator calls this same reusable workflow as **Build** (`build`),
with `dry_run: true`,
requiring the complete matrix while disabling issue reporting. There is one
implementation of the supported matrix, executing `make test` directly without
a Python test wrapper. The [Source static checks](../.github/workflows/static-checks.yaml)
workflow separately owns pinned formatting, lint, dependency-policy, and fuzz
compile checks, so the scheduled build's test coverage is a strict subset of
the PR gate. Changing Standard build validates the proposed workflow itself
rather than running a copy inside Source static checks.
Scheduled repetition detects supported
compiler/dependency drift even when no source PR is opened. The README Build
badge tracks only this scheduled workflow. Failures are regressions in promised
configurations: the existing
[workflow failure reporter](../.github/scripts/report_workflow_failure.py)
creates or updates one `workflow:standard`, `priority:high` tracking issue
containing all failed matrix jobs and steps.

[Canary build](../.github/workflows/canary-build-test.yaml) runs `make test` on beta and nightly
Rust with the latest compatible dependencies. It reports early warnings separately:
beta requires investigation before promotion (`priority:medium`), while nightly
has lower urgency (`priority:low`). Its YAML supplies each channel's job
selection, issue identity, title, and priority to the same
[workflow failure reporter](../.github/scripts/report_workflow_failure.py)
used by Standard build. Canary keeps separate `workflow:canary` issues per
channel and check/infrastructure category. A healthy channel produces no issue
when another channel fails.

Both build/test workflows retain compiler `rustc -Vv`, the resolved `Cargo.lock`
when produced, and test/package logs as ordinary Actions artifacts linked from
the run. Each compiler/dependency matrix leg has a distinct artifact name,
including the run attempt. Diagnostics are collected under the runner's
temporary directory, outside the package source tree.
Reporting uses native failed-job/step metadata, not a custom diagnostic
snapshot or artifact-validation protocol.

Both build/test workflows verify the distributable crate with default and
WebSocket features on each compiler's latest compatible dependency leg:
MSRV/stable in Standard build and beta/nightly in Canary build. Packaging uses
the selected Cargo/rustc, so this catches package-only compiler regressions as
well as validating the published file set. Standard build's minimum direct
dependency legs still run the full tests without duplicating package creation.

Both schedules create native Bug issues with `ci-failure` and suppress repeated
unchanged reports using the same issue-publication helpers. They compare stable
failed jobs/steps, not run URLs, compiler versions, or lock hashes.
Only setup, runner, or evidence/reporting failures receive `infrastructure`;
a test failure alone does not establish its cause. No compiler-channel or
upstream-blame labels are applied. Neither schedule repeats Source static
checks or live broker tests.

PR validation executes the supported matrix through Build and, when selected,
the prerelease matrix through Canary build. All selected tests, package checks,
setup, and artifact steps are required, including beta/nightly self-validation.
`dry_run` disables issue publication only; it does not relax failure handling.
Required PR checks enforces Build alongside every other selected workflow.

Shared build inputs include the root Cargo manifest/lockfile, build script,
Rust/Python pins, Cargo configuration, and Makefile. Interop Rust edits still
select Source static checks for formatting/Clippy and the fuzz compile guard, plus Build
for the library matrix; finer-grained selection is deferred.
Library tests include doctests with default and WebSocket features. Package
verification builds the local crate archive without publishing. Root Git
ignore and attributes changes select Source static checks and Build because
they can affect the packaged files.

The final **Required PR checks** result requires selection to succeed, every
selected reusable workflow to succeed, and every unselected workflow to be
skipped. A missing result, failure, cancellation, unexpected skip, or unexpected
execution fails the gate. Dry-run AI workflows also require actual generated
output and successful validation, not just a successful preparation job.

Fork PRs cannot perform authenticated AI dry runs with the fork token. When
their changed inputs require either AI validator, it remains selected and
**Required PR checks fails** while that validator is skipped. Component tests
and the drift check do not substitute for the missing run.
GitHub's normal workflow-approval button does not grant the missing permission.
A maintainer must obtain successful same-repository validation; a separate
commit-scoped authorization flow provides that path below. Fork changes that do
not select authenticated AI validation retain their ordinary checks.

For a blocked fork, the required gate emits an error annotation and job summary
with the required AI validators, head/base, and the maintainer's next action.
The per-PR **Approved fork AI validation** status distinguishes authorization
needed, authorized/awaiting results, failed validation, and verified success.
It links the approved run when available; stale snapshots instead explain
when a fresh PR run and authorization are needed. The original AI jobs stay
skipped by design. This status is a progress display, not authorization evidence:
the gate still independently verifies the native run and actual AI results.
Unchanged progress updates are suppressed rather than generating repeated comments.

### Authorizing a fork snapshot

After reviewing the **entire current revision**, a maintainer with repository
write access can comment on the fork PR:

```text
/ok-to-test <full-40-character-head-SHA>
```

Use the literal current head SHA, not a branch name or abbreviated hash. Only
new, unedited comments count, and the controller checks current repository
permissions rather than trusting author-association or a persistent label.
This authorization trusts that reviewed snapshot for same-repository CI
execution; it does not trust future commits, grant merge approval, or permit
publication.

Branches must rebase onto the current infrastructure; stale workflow/verifier
interfaces are not supported. Changes to the protected policy interface itself,
such as adding or removing validators, require a same-repository maintainer
branch. The approval comment authorizes reviewed execution; it does not upgrade
or replace the default-branch policy.

The [authorization controller](../.github/workflows/fork-validation.yaml) loads
only default-branch policy code. It reads PR/comment/commit metadata, validates
GitHub's exact test merge and its relationship to the approved head and target
base, creates an immutable `ci-approved/pr-...` validation branch, and dispatches
[approved fork AI validation](../.github/workflows/approved-fork-ai-validation.yaml)
on that merge. It never checks out or executes fork code
with the controller's write token. Validation gets separate job tokens and
enforced dry-run inputs; production tag/release jobs must be skipped.

The PR coordinator has only PR and push entrypoints. Same-repository PRs still
automatically self-test the proposed AI workflows when their inputs change.
Fork-head fetching stays in the PR-triggered path. The approved workflow selects
only required AI checks using protected policy, then calls the proposed AI
workflows from the approved merge, not their default-branch versions. It does not
repeat ordinary validation: the original PR gate still requires those checks
to pass independently for the matching snapshot.

The [protocol implementation](../.github/scripts/fork_validation.py) requires a
successful same-repository dispatch from the expected workflow and bot, a
matching approval comment, the same source head/base and test merge, successful
authorization/aggregate jobs, and all actual selected AI generation, detection,
and finalization/preview jobs. A successful check name or artifact supplied by a
fork is not authorization evidence. The original fork's gate reads this proof
with read-only permissions and accepts it only for selected, skipped AI jobs;
it still requires every ordinary selected check to succeed. Its policy code
and selector are loaded from the protected default branch, not from the fork.
The controller publishes a per-PR commit-status pointer to the successful native
run; the gate follows its run ID and independently verifies provenance and jobs.
It never accepts the green status itself as proof or depends on the Actions
run-list search index to discover a newly completed run.

The approved AI workflow explicitly dispatches completion on the protected
default branch using its native run ID. The handler waits for the source run's
final conclusion with bounded retries, then applies all existing provenance and
job checks before publishing proof. This does not depend on `workflow_run`
chaining from a `GITHUB_TOKEN`-dispatched run. Direct completion requests are
rejected outside the default branch.
The CLI also binds the source run ID to the native dispatch input or workflow-run
event and independently checks the repository and default-branch identity.

After successful approved validation, the trusted completion handler re-requests
the failed original required gate. If the original run is still executing, its
ordinary fork-PR `workflow_run` completion reconciles the result, including a gate
that failed concurrently with publication. Approved dispatches use only the
explicit completion path, avoiding duplicate publication. Completion handlers
serialize result updates and retry only
gates started before the authorization was available, so unrelated persistent
failures do not create an automatic retry loop. The native aggregate step also
records its captured base SHA, and automatic retries require it to match the
current base. If the base advances or the PR is retargeted, push an updated or
rebased head to create a fresh PR run, then approve that revision. Another
approval or a native job rerun alone cannot refresh the old event payload.
Failure, cancellation, an incomplete
inventory, a changed head/base/test merge, edited approval, or lost maintainer
access never supplies successful evidence. Post a new command after updates;
an existing approval branch is never moved, and replaying its comment cannot
approve a different base. Approval branches are retained as audit records.

The controller and dispatch interface must first be merged onto the default
branch: comment/completion handlers are not activated by a feature-branch PR.
No PAT, custom app, or fork secrets are required; the controller uses narrowly
scoped `GITHUB_TOKEN` permissions for metadata, branch creation, dispatch, and
gate retries. Organization policies and ref rules must allow those operations.
Keep the default branch and policy workflows protected. When enabling merge
enforcement, require the trusted PR workflow through a ruleset rather than
relying solely on a check name that PR-authored YAML could reproduce. Require
up-to-date validation so base advancement re-evaluates the
gate; an old green check is not a permanent approval of a moving base.
Merge queues are not currently supported: `merge_group` handling must be added
before this workflow can be required in a merge queue.

**Fuzz is an explicit exception.** Its current scheduled implementation is
planned for replacement by OneFuzz. PRs only compile the targets in Source
static checks; no fuzz smoke run or required fuzz execution is introduced.

Scheduled and applicable manual operational triggers remain on their owning
workflows.
Standard build, Interop, and Canary build accept `dry_run` to suppress failure-issue creation
without shortening their Rust test workloads or tolerating failures.
Shared failure-tracking issues are published only by runs on the repository's
exact, case-sensitive default-branch ref. Checks on other branches, including
release branches, still run without updating those issues.
Canary build does not check links;
External links has only a scheduled trigger, while Internal links always runs
offline.
PR events suppress writes even if a caller passes `false`.
Cancellable validation runs separate callers, triggers, targets, and applicable
dry-run modes. Manual and scheduled build/test executions do not cancel one
another. Failure reporters and per-issue AI reviews retain queued work; shared
state writers remain serialized across entrypoints.
On pushes to `main` and `release/**`, the coordinator selects Source static checks,
Build, Interop and the four workflow and fixture checks from the pushed range.
An initial branch push selects all seven. The coordinator and its seven
push validators use `github.run_id` to isolate pushes: a later push checks
only its own range and cannot replace an earlier one. Updates to the same PR
still supersede older runs because they cover the full PR diff. Internal links
runs independently on every push to those branches.
Azure Pipelines crate publication is separate;
its configured YAML path is unchanged.

Reusable workflows use distinct concurrency groups. Agentic artifact downloads
use the framework's artifact prefix so simultaneous risk-review and release
preparation dry runs cannot consume each other's outputs. Custom preview uploads
use that prefix too. Explicit reusable advisory dry runs also support inherited
push and schedule events. Both agentic validators isolate dry-run concurrency
from production, including calls from those events. Deterministic advisory scans
also isolate dry runs on the default branch. Each agentic call must
pass a distinct `artifact_namespace`: pinned gh-aw hashes only invocation inputs
and run attempt, not workflow identity, when choosing that prefix.
The Generated workflow drift check verifies the pinned gh-aw compiler's release
attestation, regenerates both agentic workflows and compares the outputs to `HEAD`.
Both lock workflows and the action-pin cache must exist in the committed tree;
recreating a deleted artifact as an untracked compiler output does not pass.
