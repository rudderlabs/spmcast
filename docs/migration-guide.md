# Migrating Existing SwiftPM Repositories into a `spmcast` Monorepo

This guide covers adopting `spmcast` on packages that customers already install from existing standalone Git repositories without changing URLs, product names, or version tags.

## Migration Sequence (Per Package)

Migrate packages in topological order (lowest-level core packages first, or smallest leaf packages first if core packages are already published at a stable baseline).

### 1. Reserve the Destination in the Allowlist

Add the package key and existing repository name to `release/allowlist.json` and merge via PR:

```json
{
  "schemaVersion": 1,
  "owner": "acme",
  "repositories": {
    "core": "acme-core-kit"
  }
}
```

### 2. Import the Repository at Its Latest Public Tag

Ensure your root `Package.swift` contains the three insertion anchor comments (`// @spmcast-products`, `// @spmcast-dependencies`, `// @spmcast-targets`), then run:

```bash
# Snapshot import (no external tools required)
spmcast import acme-core-kit 2.0.0 --key core --dest Packages/CoreKit --mode snapshot

# Or full Git history import (requires `git-filter-repo`)
spmcast import acme-core-kit 2.0.0 --key core --dest Packages/CoreKit --mode history
```

If `main` in the old repository has non-code commits after tag `2.0.0` (such as README or LICENSE edits), pass `--ref main`. `spmcast import` verifies that `2.0.0` is an ancestor of `main`, no files under `Sources/` changed, and `Package.swift` semantics are identical.

The command stages all changes without committing:

- Removes nested `Package.swift`, `.github/`, `LICENSE`, and `.xcodeproj` files from the imported folder.
- Appends products, vendor dependencies, and targets to the root `Package.swift`.
- Adds the package entry to `spmcast.json`.
- Runs `spmcast sync` to generate `dependency-requirements.json` and `shared-source.json`.

Review `git status`, run `spmcast check` and `spmcast test --package core`, commit, and merge.

### 3. Anchor the Baseline Version

Run the **Set Current Release Version** workflow to create the plain monorepo tag `core-2.0.0` (matching the imported package's `component`, which defaults to `--key core`) with **no** GitHub Release. (Running `spmcast anchor core 2.0.0 <merge-sha>` locally validates the commit and prints the tag name `core-2.0.0`; the workflow—or a manual `git tag` push—creates the actual Git tag.) Then add the package to `release-please-config.json` and `.release-please-manifest.json` at `"2.0.0"`.

### 4. Take Over the Existing Public Repository

1. If the existing public repository contains `.github/workflows/`, remove them by PR first (the release bot intentionally has no `Workflows` permission).
2. Run **Publish Package** (or `spmcast publish core 2.0.0 --mode takeover`).
3. Before opening the takeover PR, `spmcast` automatically proves:
   - `Sources/` is **byte-identical** to the existing `2.0.0` tag (allowing an added `Version.swift`).
   - `Package.swift` is **semantically equal** via `swift package dump-package` (products, non-test targets, platforms, and dependency requirements).
4. Review and merge the takeover PR. No new tag is created; `2.0.0` stays untouched and the repository now carries `.publication.json`.

### 5. Ship the First Patch Release

Merge a `fix(core): ...` commit to `main`, merge the Release Please PR (`2.0.1`), review and merge the publication PR, and run **Tag & Release Packages** to tag `2.0.1` and verify a clean consumer install.
