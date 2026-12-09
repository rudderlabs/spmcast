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
  - Restrict deployment branches to `main` (and `release/*-*.*.x` if using maintenance lines).
  - Store `RELEASE_PRIVATE_KEY` as an Environment secret.
- **Self-hosted runner boundaries:**
  - `spmcast ci-plan --trusted-root` validates package and policy runners against the default branch's `ci.allowedRunners`. Because pull requests can modify their own caller workflow file, restrict self-hosted runner groups at the GitHub repository/organization level as well.
- **Caller permissions:**
  - `release-please.yml` must grant `permissions: { contents: read, actions: read }` so the batch-status job can download publication artifacts.
- **Private dependency token isolation:**
  - When `publication.visibility` is `"private"`, release workflows mint a **read-only** token (`SPMCAST_READ_TOKEN`, `permission-contents: read`) scoped strictly to allowlisted upstream internal dependencies for `swift build`, `xcodebuild`, `verify-consumer`, `queue`, and `abandon`, and a separate **single-destination write** token (`GH_TOKEN`) used only for branch/PR/tag/release writes. Build subprocesses never receive the write `GH_TOKEN`, and the Git credential helper scopes `SPMCAST_READ_TOKEN` to approved HTTPS hosts and repository paths only.
  - For private CI `export-check` builds on trusted branch `push` runs (which run outside the protected `spm-release` release environment), configure a separate read-only GitHub App (`Contents: Read` only): store its Client ID in repository variable `PRIVATE_CI_READ_APP_CLIENT_ID` and its private key in repository secret `PRIVATE_READ_PRIVATE_KEY`. Each matrix export job mints a per-package read-only token scoped only to that package's trusted upstream dependency closure. On pull requests or when `PRIVATE_CI_READ_APP_CLIENT_ID` is unset, private CI emits a notice and runs `export-check --no-build` (manifest and export validation without private build credentials).

## Choosing Reusable (Stage 3) vs. Ejected (Stage 2) Workflows

### Stage 3: Thin Reusable Callers

```bash
spmcast generate-github --mode reusable \
  --workflow-repo <org>/spmcast \
  --workflow-ref <40-char-sha-or-tag>
```

Generates ~30-line caller workflows in `.github/workflows/`. Pin `--workflow-ref` to a 40-character commit SHA if your organization enforces pinned Actions (`publication.requirePinnedActions: true`).

### Stage 2: Ejected Self-Contained Workflows

```bash
spmcast generate-github --mode ejected --cli-spec "spmcast==0.1.0"
```

Generates standalone workflows inside `.github/workflows/` that invoke only the pinned `spmcast` CLI, with zero external workflow dependencies. Set repository variable `SPMCAST_RUN_LINT="true"` to enable the optional `lint` job in ejected `ci.yml` (equivalent to `run_lint: true` in `reusable-ci.yml`).

## Attaching Custom Organization Hooks

Because `reusable-publish.yml` exports structured outputs (`status`, `package`, `version`, `tag`, `sourceCommit`, `publicationCommit`, `pullRequest`, `takeover`), adopters attach team hooks in their caller workflow without modifying the framework:

```yaml
jobs:
  publish:
    uses: my-org/spmcast/.github/workflows/reusable-publish.yml@v0.1.0
    with:
      package: ${{ inputs.package }}
      version: ${{ inputs.version }}
      source_sha: ${{ inputs.source_sha }}
    secrets:
      RELEASE_PRIVATE_KEY: ${{ secrets.RELEASE_PRIVATE_KEY }}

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
4. Maintainer runs **Tag & Release Packages** (`spmcast queue` -> `spmcast publish`). The tool verifies the merged commit against its stored `.publication.json` (never re-exporting), creates the immutable plain SemVer tag (`1.0.0`), creates the GitHub Release, and runs `spmcast verify-consumer`.

### `direct-push` (Faster for internal or single-maintainer repositories)

When branch protection allows the release bot to push directly to the default branch, set `"strategy": "direct-push"` in `spmcast.json`. `spmcast publish` exports, validates, commits, pushes `main`, pushes the immutable tag, creates the GitHub Release, and runs `verify-consumer` in one step.

## Security Invariants

- **Trusted tooling checkout:** Publication workflows check out `main` (trusted config/allowlist) separately from `source_sha` (released code).
- **Allowlist gate:** Publication refuses any destination repository not listed in the trusted checkout's allowlist.
- **No tag rewrites or force pushes:** Tags are created once and verified via `git ls-remote`. Bad releases roll forward; untagged releases use `spmcast abandon`.
- **Drift rejection:** Any manual edit on a publication repository fails `.publication.json` hash verification before tagging.
