# Releasing the spmcast Python CLI

[Release spmcast CLI](.github/workflows/release-please.yml) manages the Python
package at the repository root. Swift packages in consumer repositories use
[the reusable workflow](.github/workflows/reusable-release-please.yml) and their
own release manifests.

## Enable releases once

Keep the repository variable `SPMCAST_RELEASES_ENABLED` unset until the project
is ready to publish. The gate applies to pushes and manual runs.

1. Reuse the organization's release GitHub App. Confirm its installation
   includes this repository and `RELEASE_APP_CLIENT_ID` identifies that App.
   The workflow requests a token for this repository with write access to
   **Contents** and **Pull requests**.
2. Allow the App to create `v*` tags. Keep update and deletion restrictions in
   a separate ruleset so the App cannot move or delete an existing tag.
3. Create a GitHub environment named `release` restricted to the `main`
   branch. Obtain approval for the App's key to be used in that environment
   before provisioning `SPMCAST_RELEASE_APP_PRIVATE_KEY` there. Keep the key
   out of repository and organization secrets accessible to this repository.
   The token's repository scope does not limit the App key itself.
4. Check the separate `pypi` environment's tag restrictions and required
   reviewers. Confirm the PyPI trusted publisher points to
   `rudderlabs/spmcast`, workflow `publish-pypi.yml`, environment `pypi`.
5. Set the **repository** variable `SPMCAST_RELEASES_ENABLED` to `true`.
   Run **Release spmcast CLI** on `main` or wait for the next push.

## Review and publish

1. Use Conventional Commit titles for squash merges to `main`. Release Please
   groups releasable changes into one pull request. The initial manifest value
   `0.0.0` means there is no previous release. The Python strategy proposes
   `0.1.0` first. Later, a `fix:` increments the patch version and a `feat:`
   increments the minor version.
2. Check the changelog and manifest. Confirm that `pyproject.toml` and
   `src/spmcast/__init__.py` match the proposed version. Both files already
   contain `0.1.0` for the first release.
3. Merge the release PR after review and CI. Keep its generated title, body
   and pending label intact. Release Please tags the merge commit and publishes
   the GitHub release. The App token lets this event start
   [Publish to PyPI](.github/workflows/publish-pypi.yml).
4. Review the build and smoke tests before approving the `pypi` deployment.
   Verify the published version on [PyPI](https://pypi.org/project/spmcast/).

If publication fails after GitHub creates the release, fix the cause and rerun
the failed publishing job for the same tag. Never move a published tag.
