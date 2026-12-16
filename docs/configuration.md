# Configuration Reference (`spmcast.json`)

`spmcast.json` at the repository root is the single configuration entry point for `spmcast`.

## Top-Level Structure

```json
{
  "schemaVersion": 1,
  "repository": {
    "host": "github.com",
    "owner": "acme",
    "name": "acme-swift-monorepo",
    "defaultBranch": "main"
  },
  "publication": {
    "strategy": "reviewed-pr",
    "visibility": "public",
    "bot": {
      "login": "acme-release-bot[bot]",
      "emailPattern": "^[1-9][0-9]*\\+acme-release-bot\\[bot\\]@users\\.noreply\\.github\\.com$"
    },
    "allowlistFile": "release/allowlist.json",
    "textsFile": "release/texts.json",
    "templatesDir": "release/templates",
    "releaseProvider": "release-please",
    "environment": "spm-release",
    "codeownersTeam": "mobile-platform",
    "requirePinnedActions": false,
    "includeCodeowners": true,
    "includeContributing": true,
    "includeReadmeBlock": true
  },
  "ci": {
    "defaultRunner": "macos-15",
    "allowedRunners": ["macos-15", "macos-26", "ubuntu-latest"],
    "defaultXcode": "26.2",
    "testMode": "auto",
    "sharedDirectories": ["Shared"],
    "checkedConsumerPlatforms": ["iOS", "macOS"],
    "coverageDir": ".build/coverage",
    "workflowRepo": "rudderlabs/spmcast"
  },
  "packages": {}
}
```

## Sections

### `repository`

| Field | Required | Default | Description |
| --- | --- | --- | --- |
| `host` | No | `"github.com"` | Git forge host used to build default repository URLs and release links. |
| `owner` | Yes | — | Default organization or user owning the monorepo and publication repositories. |
| `name` | Yes | — | Monorepo repository name. Also checked to prevent leaking monorepo references into exported manifests. |
| `defaultBranch` | No | `"main"` | Primary development and release branch name. Workflow generation accepts letters, digits, underscores, dots, slashes, plus signs and hyphens. Start with a letter, digit or underscore. |

### `publication`

| Field | Default | Description |
| --- | --- | --- |
| `strategy` | `"reviewed-pr"` | `"reviewed-pr"` opens a bot PR in the publication repo and tags after human merge. `"direct-push"` pushes the export commit and tag directly to the base branch. |
| `visibility` | `"public"` | `"public"` verifies publication repos are public and runs anonymous consumer builds. `"private"` expects private repos and runs authenticated consumer builds. |
| `bot.login` | `""` | Required GitHub App bot login for `reviewed-pr` identity verification (e.g. `"my-app[bot]"`). |
| `bot.emailPattern` | Auto-derived | Regex validating `git config user.email` for bot commits. |
| `allowlistFile` | `"release/allowlist.json"` | Optional separate allowlist mapping package keys to destination repositories so `CODEOWNERS` can lock write targets independently. Set to `null` to derive the allowlist from `packages`. |
| `textsFile` | `"release/texts.json"` | Optional JSON overrides for commit messages, PR bodies, and release notes templates. Keep `{sha}` in `discardCommit` so a retry can verify the release being reverted. |
| `templatesDir` | `"release/templates"` | Optional directory overriding `README-block.md`, `CONTRIBUTING.md`, or `CODEOWNERS`. |
| `releaseProvider` | `"release-please"` | `"release-please"` validates `.release-please-manifest.json` and discovers queue intent from component GitHub Releases. `"manual"` discovers queue intent from local `<component>-X.Y.Z` Git tags. |
| `environment` | `"spm-release"` | GitHub Actions environment for release workflows. Use a single-line literal name. Workflow generation also requires literal runner names and configuration paths. |
| `codeownersTeam` | `"maintainers"` | Team name injected into generated publication `.github/CODEOWNERS`. |
| `requirePinnedActions` | `false` | When `true`, `spmcast check` rejects workflow `uses:` references that are not pinned to 40-character commit SHAs. |

### `ci`

| Field | Default | Description |
| --- | --- | --- |
| `defaultRunner` | `"macos-15"` | Default GitHub Actions runner for package test and export jobs. |
| `allowedRunners` | `["macos-15", "macos-26", "ubuntu-latest"]` | Permitted runner image names validated by `spmcast check`. |
| `defaultXcode` | `null` | Optional Xcode version (e.g. `"26.2"`) mapped to `/Applications/Xcode_<ver>.app/Contents/Developer`. Omit to use the runner's active Xcode. |
| `testMode` | `"auto"` | `"auto"` runs `swift test` on Linux or macOS-compatible packages and isolated `xcodebuild` iOS Simulator schemes for iOS-only packages. Can be forced to `"swift-test"` or `"xcodebuild-ios"`. |
| `sharedDirectories` | `["Shared"]` | Folders scanned by `spmcast check` for disallowed `public`/`open` access modifiers and counted as policy inputs in `ci-plan`. |
| `checkedConsumerPlatforms` | `["iOS", "macOS"]` | Platforms built during `spmcast verify-consumer`. Empty or Linux falls back to `swift build`. |
| `workflowRepo` / `workflowRef` | `""` / bundled commit SHA | Repository and reviewed 40-character commit SHA used by `spmcast generate-github --mode reusable`. |

### `packages.<key>`

| Field | Required | Description |
| --- | --- | --- |
| `path` | Yes | Monorepo-relative directory of the package (e.g. `"Packages/CoreKit"`). |
| `repository` | Yes | Destination repository name (e.g. `"acme-core-kit"` or `"other-org/repo"`). Must match `allowlist.json` when present. |
| `url` | No | Optional Git clone URL override for local/custom reads; remote publication enforces the canonical URL derived from `repository.host` and the reviewed allowlist. |
| `component` | No | Component tag prefix (`<component>-X.Y.Z`). Defaults to `<key>`. |
| `title` | No | Display heading in release notes and PR descriptions. Defaults to first product name. |
| `toolsVersion` | No | Swift tools version for exported `Package.swift` (default `"5.9"`). |
| `platforms` | No | Array of explicit platforms such as `["iOS 15", "macOS 13", "tvOS 15"]`. Omit for platform-agnostic Swift packages. |
| `target` | Shorthand | Single target name (implies one `.library` product with one target). |
| `products` + `targets` | Multi-target | Explicit product list (`[{"name": "Lib", "targets": ["Lib"], "libraryType": "dynamic"}]`) and owned target list (`["InternalCore", "Lib"]`). |
| `policies` | No | Map of every non-owned target in the SwiftPM target closure to `{ "mode": "vendor" \| "external" \| "reject" }`. |
| `policies.<Target>` (`external`) | — | Requires `"package": "<internal-key>"` and either `"minimumVersion": "1.0.0"` (maps to `upToNextMajor`) or explicit `"requirement": {"kind": "exact"\|"upToNextMajor"\|"upToNextMinor"\|"range", "lower": "...", "upper": "..."}`. Optional `"product"` overrides the imported product name. |
| `resources` | No | List of target-relative resource folders/files (`["Resources"]`) for single-target packages, or `{ "<Target>": ["Resources"] }` for multi-target packages. |
| `versionCheck` | No | Optional object configuring `versionFile`, `swiftVersionFile`, `swiftVersionPattern`, and `checkReleasePleaseManifest`. Set to `false` to disable version file checks. |
| `runner`, `xcode`, `testMode` | No | Per-package CI overrides. |
| `vendors`, `vendorProducts` | Auto-synced | Managed by `spmcast sync` from canonical Git dependencies in root `Package.swift`. |

## Separate Allowlist File (`release/allowlist.json`)

```json
{
  "schemaVersion": 1,
  "owner": "acme",
  "repositories": {
    "core": "acme-core-kit",
    "networking": "acme-networking-kit",
    "reserved-future-pkg": "acme-future-kit"
  }
}
```

Keys present in `allowlist.json` but not yet in `spmcast.json` are treated as **reserved** destinations (approved in advance before importing a package).
