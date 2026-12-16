# GitHub Workflows, Authentication, and Security Model

## Ownership Boundary

`spmcast` separates engine execution from organization governance:

| Responsibility | Owned by |
| --- | --- |
| Graph inspection, export, provenance hashing, policy checks, DAG ordering, publication state machine | `spmcast` CLI |
| Reusable job definitions (`workflow_call`) | `spmcast` (optional Stage 3) |
| Workflow triggers (`on: push`, `pull_request`, `workflow_dispatch`), choice dropdowns | Adopter repository |
| GitHub App, installation scope, `RELEASE_PRIVATE_KEY`, `RELEASE_APP_CLIENT_ID`, `RELEASES_ENABLED` | Adopter organization |
| Branch protection rules, `CODEOWNERS`, GitHub Environment approvals | Adopter organization |
| Notifications (Slack), coverage uploads (SonarCloud), external E2E suites | Adopter caller workflows (via job outputs) |

## GitHub App Setup

Create (or reuse) a GitHub App installed on the monorepo and every publication repository:

- **Repository permissions:**
  - `Contents`: Read and write (push branches, create tags and releases)
  - `Pull requests`: Read and write (open, comment on, and close publication and rollback PRs)
  - `Workflows`: **None** (intentionally omitted so the release bot can never modify `.github/workflows/`)
- **Repository variables in the monorepo:**
  - `RELEASES_ENABLED`: `"true"` (acts as a kill switch; leave unset on forks and staging clones)
  - `RELEASE_APP_CLIENT_ID`: GitHub App Client ID (used with `actions/create-github-app-token@v3`, which accepts `client-id` and deprecates `app-id`)
- **Protected Environment (`spm-release`):**
  - Configure required reviewers on `spm-release` and prevent self-review. Review the workflow changes on the exact commit before approving a deployment.
  - Restrict deployments to the protected default branch. Before allowing maintenance branches, add a `release/**` ruleset that restricts branch creation and updates to release maintainers and the designated release App. Require review of workflow changes and block force pushes.
  - Only then allow `release/*-*.*.x` for maintenance deployments. If you cannot enforce these controls, leave maintenance deployments disabled.
  - Store `RELEASE_PRIVATE_KEY` only as an environment secret. The job that uses the key selects the environment. Do not copy the key into repository or organization secrets or forward it from callers.
  - Enable `RELEASES_ENABLED` only after verifying these protections.
- **Self-hosted runner boundaries:**
  - `spmcast ci-plan --trusted-root` validates package and policy runners against the default branch's `ci.allowedRunners`. Because pull requests can modify their own caller workflow file, restrict self-hosted runner groups at the GitHub repository/organization level as well.
- **Caller permissions:**
  - `release-please.yml` must grant `permissions: { contents: read, actions: read }` so the batch-status job can download publication artifacts.
- **Private dependency token isolation:**
  - For private packages, the read-only token (`SPMCAST_READ_TOKEN`) covers the approved upstream repositories. The Git credential helper limits it to their HTTPS URLs.
  - The publish job uses a separate write token for one destination. Build commands receive a filtered environment, but the build and publication still share a runner and an operating system account. Run publication only for reviewed source and trusted dependencies. If you require separate build and write runners, keep publication disabled.
  - Release notes retain external links. The optional lookup of pull request titles and authors only follows links to the configured source repository on its configured host.
  - For private CI `export-check` builds on trusted branch `push` runs (which run outside the protected `spm-release` release environment), configure a separate read-only GitHub App (`Contents: Read` only): store its Client ID in repository variable `PRIVATE_CI_READ_APP_CLIENT_ID` and its private key in repository secret `PRIVATE_READ_PRIVATE_KEY`. Each matrix export job mints a per-package read-only token scoped only to that package's trusted upstream dependency closure. On pull requests or when `PRIVATE_CI_READ_APP_CLIENT_ID` is unset, private CI emits a notice and runs `export-check --no-build` (manifest and export validation without private build credentials).

## Before enabling hosted workflows

Both modes install the CLI with an anonymous HTTPS Git clone. The caller checkout does not authenticate that clone. For the default setup, wait until `rudderlabs/spmcast` is public and the pinned commit is on `main`. Until then, use a local checkout and `spmcast rehearse`. Do not pass a release key to the install step.

For an internal mirror, use runners that already have read access to that mirror. Set `--workflow-repo` and `--workflow-ref` for reusable workflows, or `--cli-spec` for ejected workflows. Check access from every runner, including pull request jobs.

## Choosing Reusable (Stage 3) vs. Ejected (Stage 2) Workflows

### Stage 3: Thin Reusable Callers

```bash
spmcast generate-github --mode reusable \
  --workflow-repo rudderlabs/spmcast
```

The generated callers pin every workflow to a full commit SHA. Published wheels use the release commit. Source installs use the baseline in `src/spmcast/assets/workflow-sha.txt`. To upgrade, review the target commit and supply its 40-character SHA with `--workflow-ref`. Branches and tags are rejected. Regenerate existing callers to remove the old `spmcast_version` input and release key forwarding.

On GitHub.com the reusable jobs install the CLI from the repository and commit that define the job (`job.workflow_repository` and `job.workflow_sha`). The source must be readable by the runner. If those job fields are unavailable, use ejected workflows.

### Stage 2: Ejected Self-Contained Workflows

```bash
spmcast generate-github --mode ejected
```

To override the CLI source, pass `--cli-spec "git+https://github.com/OWNER/spmcast.git@$REVIEWED_SHA"` with a full commit SHA.

Generates standalone workflows inside `.github/workflows/` that invoke only the pinned `spmcast` CLI, with zero external workflow dependencies. Set repository variable `SPMCAST_RUN_LINT="true"` to enable the optional `lint` job in ejected `ci.yml` (equivalent to `run_lint: true` in `reusable-ci.yml`).

## Attaching Custom Organization Hooks

Because `reusable-publish.yml` exports structured outputs (`status`, `package`, `version`, `tag`, `sourceCommit`, `publicationCommit`, `pullRequest`, `takeover`), adopters attach team hooks in their caller workflow without modifying the framework:

```yaml
jobs:
  publish:
    uses: rudderlabs/spmcast/.github/workflows/reusable-publish.yml@b7132faa4e97f61c73adb2ca50c768083e47057f
    with:
      package: ${{ inputs.package }}
      version: ${{ inputs.version }}
      source_sha: ${{ inputs.source_sha }}

  notify-slack:
    needs: publish
    if: needs.publish.outputs.status == 'published'
    runs-on: ubuntu-latest
    steps:
      - env:
          PACKAGE: ${{ needs.publish.outputs.package }}
          VERSION: ${{ needs.publish.outputs.version }}
        run: echo "Released $PACKAGE $VERSION"
```

## Publication Strategies

### `reviewed-pr` (Recommended for protected public repositories)

1. Release Please (or a manual dispatch) runs `spmcast publish`.
2. The bot exports the package, compiles every declared platform, pushes branch `publication/<key>/<version>`, and opens a PR in the destination repository (`status=awaiting_review`).
3. A human reviews the exported diff and `.publication.json`, then merges the PR.
4. Maintainer runs **Tag & Release Packages** (`spmcast queue` -> `spmcast publish`). The tool exports the approved source commit in a clean Git worktree, compares the merged files and recorded hashes against that export, creates the immutable plain SemVer tag (`1.0.0`), creates the GitHub Release, and runs `spmcast verify-consumer`.

### Completion checks

Publishing and completion use the same toolchain policy. The release commit can request a runner from the current allowlist. The trusted default branch supplies the fallback runner, Xcode version and installation path. Each run pins its own trusted policy commit. If the Xcode setting changes, verification of an older release uses the new setting. If the export changes, verification reports the release as incomplete.

The completion workflow saves the release list as a queue plan artifact. The job matrix carries only the runner, a representative package for Xcode selection, and the group index. Each group checks its source tags again before verifying exports. The collector checks the results against the same plan and restores dependency order before publishing pending items.

SwiftPM evaluates the manifest with only the toolchain, path, home, temporary directory, and locale settings. Keep the manifest independent of machine-specific values. If a release depends on a specific Xcode version, pin it in the trusted configuration and check older exports before changing it. A changed source tag marks the item incomplete. If a group result is missing, the workflow stops before publication.

### `direct-push` (Faster for internal or single-maintainer repositories)

When branch protection allows the release bot to push directly to the default branch, set `"strategy": "direct-push"` in `spmcast.json`. `spmcast publish` exports, validates, commits, pushes `main`, pushes the immutable tag, creates the GitHub Release, and runs `verify-consumer` in one step.

## Security Invariants

- **Trusted tooling checkout:** Publication workflows check out `main` (trusted config/allowlist) separately from `source_sha` (released code).
- **Allowlist gate:** Publication refuses any destination repository not listed in the trusted checkout's allowlist.
- **No tag rewrites or force pushes.** Tags are created once and verified via `git ls-remote`. For a published version, release a correction. For an untagged version, use `spmcast abandon`.
- **Retrying a rollback.** If the push succeeds but PR creation fails, rerun `spmcast abandon`. The retry checks the commit message and release SHA on `discard/<key>/<version>`. It accepts only `Signed-off-by` and `Scanned-by` trailers after the complete message. It repeats the revert on the original parent in a temporary worktree. If the parent is still on the release branch and the files match, the retry reuses the pushed commit. Otherwise it stops and leaves the branch intact.
- **Drift rejection:** Merged PRs and existing tags must match a fresh export from the source commit. Changing both files and their recorded hashes fails verification. Queue checks need Swift and the source history for each published tag.
