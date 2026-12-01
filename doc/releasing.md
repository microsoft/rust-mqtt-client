# Release tags and notes

The [Release metadata workflow](../.github/workflows/release.yaml) automatically
creates a `v<version>` tag and a **draft GitHub release with generated release
notes** when `[package].version` increases in [Cargo.toml](../Cargo.toml) on `main`
or `release/*`. Merge a version-bump PR through the normal review process; no
special label or release button is required.

The tag points to the exact commit that introduced the version, even if the
branch has advanced by the time the workflow runs. Multiple version bumps in a
single push are processed in first-parent order; a normal merge is tagged at
the merge commit, not the unmerged PR head. Dependency-only manifest edits do
nothing. Prerelease versions create prerelease drafts.

The workflow only prepares release metadata. It does **not** merge PRs, run the
[ESRP pipeline](../.azure_pipelines/release.yml), publish to crates.io, or publish
the GitHub release page. Crate publication and review/publication of the draft
release remain manual. Release-pipeline and multi-branch publication changes are
separate work.

## Setup and recovery

- Allow the workflow's repository-scoped `GITHUB_TOKEN` to create tags and GitHub
  releases (`contents: write`). Existing tag rules must permit creation by the
  automation identity; do not allow existing release tags to be moved.
- Branch creation/deletion does not create release metadata or backfill
  historical versions. Create a release branch before merging its version bump.
- Version changes must increase according to SemVer. Invalid versions,
  decreases, and non-fast-forward pushes fail explicitly.
- If the workflow fails, rerun the original Actions run. Its original push
  boundaries are retained, so retrying does not select a newer branch tip.
  An existing matching tag/release is reused; human-edited notes and an already
  published release are never overwritten.
- If tag creation succeeded but draft creation failed, rerunning creates the
  missing draft without changing the tag. A tag pointing to a different commit
  is an error requiring investigation, not something the workflow moves.

The helper's offline tests run with the existing CI script tests:

```bash
python3 -B -m unittest discover -s .github/scripts -p 'test_*.py'
```
