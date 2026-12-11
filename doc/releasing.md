# Release preparation and crate publication

The [Release preparation workflow](../.github/workflows/release-preparation.md) automatically
creates a `v<version>` tag and a **draft GitHub release with generated release
notes** when `[package].version` increases in [Cargo.toml](../Cargo.toml) on `main`
or `release/*`. Merge a version-bump PR through the normal review process; no
special label or release button is required.
The branch restriction is also enforced for reusable calls: callers outside
these production pushes must request `dry_run: true`; publishing-mode calls
fail before any write.

The tag points to the exact commit that introduced the version, even if the
branch has advanced by the time the workflow runs. Multiple version bumps in a
single push are processed in first-parent order; a normal merge is tagged at
the merge commit, not the unmerged PR head. Dependency-only manifest edits do
nothing. Prerelease versions create prerelease drafts. All pushes to these
branches are inspected, including pushes with no net manifest change.

## Release-note format

Copilot drafts short, user-facing bullets from the actual changes since the
most recently published GitHub release, including prereleases but excluding
drafts. There are no branch-specific comparison rules. For the first release,
it reviews the repository history through the version-bump commit.

Notes use only these sections, in this order; empty sections are omitted:

- **Features**: new capabilities for applications.
- **Fixes**: corrected behavior and problems users no longer encounter.
- **Design Changes**: public API, configuration, defaults, compatibility, or
  lifecycle changes that affect how applications use the client.

Each bullet is a single line of at most 200 characters. Repository
infrastructure, CI, tooling, tests, version bumps, internal-only refactors, and
contributor documentation are excluded. Dependency and documentation changes
qualify only when they affect consumers. No commit/PR inventory, author list,
or full changelog is appended. If nothing qualifies, the notes say
"No user-facing changes."

The agent has read-only repository access. A separate safe-output job validates
the requested tags and bullet shape and creates the draft only after the agent
and threat detection succeed. It never edits an existing release: maintainer
edits and publication cannot race with an automated body update.
AI summaries still need maintainer review for accuracy before publication.
When no release notes are queued, AI generation and draft writing are skipped;
preparation and the final status check still run. The write-capable tag job
selects the production queue so existing drafts are visible on retries, even
though dry-run planning remains read-only.
Activation depends only on read-only preflight. The agent waits for the relevant
mode's preparation, then stages its authoritative queue in Git metadata so the
framework's later PR checkout cannot replace it. A skipped production job is
never in activation's dependency ancestry.

## PR self-validation

[PR](development.md#pr-validation-routing) selects a **dry run** when
release preparation or its inputs change. Dry-run planning and preview
validation have read-only repository permissions. The production tag
and draft-release jobs run only for production pushes, never for PRs.
Both the workflow and the Python entry point enforce dry-run mode on PRs.

Dry runs compare GitHub's test merge with its actual first parent, including
the synthesized base used by native PR stacks, and validate a version bump when
one exists. A workflow-only change
instead uses the most recent real version-bump commit in the checked-out
first-parent history as an explicit test sample. Unusable historical candidates,
including missing manifests and conflicting tag targets, are reported and
skipped; invalid versions or tag conflicts in the PR's own range still fail.
Unrelated Git or API failures remain fatal. Existing releases can be
redrafted as previews, but their tags, notes, and visibility are never changed.
Published historical samples use the latest release published before that
sample, never a later publication as their comparison baseline.
If no real sample is available, validation fails rather than silently skipping
the agent. The selected revisions are passed to final validation unchanged.

The agent still generates real notes and threat detection must succeed. The
preview job validates the same note format and tag targets as production and
saves its result in a `release-preparation-preview` artifact with the invocation's
artifact prefix. The final check
requires this preview to succeed and both production write jobs to be skipped.
Authenticated AI validation runs automatically for same-repository PRs.
Fork PRs can use [maintainer-authorized snapshot validation](development.md#authorizing-a-fork-snapshot)
to run the same non-publishing AI checks in the upstream repository.
Every native stack member is validated, not only the top PR. The authored
prompt is embedded into the generated lock so validation uses the proposed
instructions rather than the activation job's base checkout. Prompt edits
therefore require regeneration as well as configuration edits; a full stale
check rejects body-only edits without a matching regenerated lock.

Release preparation responds to reviewed version bumps; it does not change the
crate version itself. It is separate from **crate publication**, performed by
the Azure Pipelines ESRP pipeline.

The workflow only prepares tags and draft notes. It does **not** merge PRs, run the
[ESRP pipeline](../.azure_pipelines/release.yml), publish to crates.io, or publish
the GitHub release page. Crate publication and review/publication of the draft
release remain manual. Release-pipeline and multi-branch publication changes are
separate work.

## Setup and recovery

- Automation owns draft creation. Wait for the workflow to finish, then review,
  edit, and publish its draft. Do not manually create another release for the
  same tag while it runs: GitHub permits duplicate drafts. The workflow rechecks
  for existing releases before creation and verifies the new release's identity
  and uniqueness afterward. Detected duplicates fail explicitly; inspect the
  same-tag drafts and remove unwanted duplicates before retrying. The workflow
  never deletes or edits an existing release automatically.
- Allow the workflow's repository-scoped `GITHUB_TOKEN` to create tags and GitHub
  releases (`contents: write`). Existing tag rules must permit creation by the
  automation identity; do not allow existing release tags to be moved.
- Enable the organization's Copilot CLI billing policy, as for the existing
  advisory risk review workflow. No separate model-provider secret is needed.
- The [agentic workflow source](../.github/workflows/release-preparation.md) is compiled with
  gh-aw v1.2.2 and the same pinned setup action as advisory risk reviews. Use the
  regeneration command at the top of that source after changing its prompt or
  configuration; do not edit the generated lock workflow manually.
- Branch creation/deletion does not create release metadata or backfill
  historical versions. Create a release branch before merging its version bump.
- Version changes must increase according to SemVer. Invalid versions,
  decreases, and non-fast-forward pushes fail explicitly before tag creation.
  The old branch tip must be on the new tip's first-parent chain. Merge or
  squash a version-bump branch into the release branch; do not fast-forward the
  release branch to a feature-branch merge whose second parent is the old tip.
- If the workflow fails, rerun the original Actions run. Its original push
  boundaries are retained, so retrying does not select a newer branch tip.
  An existing matching tag/release is reused; human-edited notes and an already
  published release are never overwritten.
- If tag creation succeeded but draft creation failed, rerunning creates the
  missing draft without changing the tag. A tag pointing to a different commit
  is an error requiring investigation, not something the workflow moves.
- Failed or incomplete AI drafting or threat detection leaves the version tag
  without a new draft and fails the workflow. Rerunning retries missing releases
  only; existing drafts and published releases are always preserved. The final
  status check still runs when the agent, detector, or writer fails or is skipped.

Release tooling uses the shared [Python 3.12 pin](../.python-version), selected
explicitly in the release-tooling jobs. See [Development tooling](development.md) for
local setup. Its offline tests run with the existing CI script tests:

```bash
uv run --no-project python3 -B -m unittest discover -s .github/scripts -p 'test_*.py'
```
