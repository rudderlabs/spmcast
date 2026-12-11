# spmcast

Develop multiple Swift Package Manager (SwiftPM) packages in one monorepo and publish each package to its own independently versioned Git repository without breaking downstream consumers.

## Why `spmcast` Exists

SwiftPM treats one Git repository as one package with one semantic version line. Teams maintaining an SDK and several companion packages face a choice:

- **One public package, many products:** Forces every product onto one shared version line and one shared platform floor.
- **Many separate repositories:** Fragments CI, reviews, cross-package testing, dependency upgrades, and release procedures.

`spmcast` separates **development** from **distribution**:

```text
Source Monorepo (one Package.swift, one CI, atomic cross-package PRs)
        │
        ▼  spmcast export + build + provenance (.publication.json)
        │
        ├──▶ core-kit repo         (plain tags: 1.0.0, 1.1.0, ...)
        ├──▶ networking-kit repo   (plain tags: 1.0.0, 1.0.1, ...)
        └──▶ analytics-kit repo    (plain tags: 1.0.0, 2.0.0, ...)
                │
                ▼  spmcast verify-consumer
          Customer apps (unchanged SwiftPM URLs, product names, and tags)
```

## Key Capabilities

- **Zero runtime dependencies:** Pure Python 3.10+ standard library CLI. Planning, DAG wave ordering, queue inspection, and anchor validation run on cheap Linux (`ubuntu-latest`) runners while Swift/Xcode builds run on macOS.
- **Arbitrary package DAGs:** Supports multi-level internal package dependencies (`CoreKit -> NetworkingKit -> AnalyticsKit`) with topological wave ordering and dependency-readiness gates (`awaiting_dependency`).
- **Multi-target and multi-product packages:** Supports both concise single-target packages (`"target": "CoreKit"`) and multi-target/multi-product packages with `.process`/`.copy` resources and `swiftSettings`.
- **Safe shared-code vendoring:** Automatically enforces Swift `package`/`internal` access on shared targets (blocking accidental `public`/`open` API leaks) and tracks changes via reviewed `shared-source.json` markers.
- **Provenance and drift protection:** Every exported repository contains `.publication.json` with SHA-256 hashes of every file, source commit SHA, target closure, and policies. Manual drift fails before tagging.
- **Flexible publication models:** Supports both `reviewed-pr` (bot PR + human review + tag/release completion) and `direct-push`, for both `public` and `private` distribution repositories.
- **Safe adoption of existing repositories:** Import existing SwiftPM repos (snapshot or full Git history via `git-filter-repo`), anchor their current version, and prove byte-identical `Sources/` plus semantically equal `Package.swift` before takeover.
- **Offline end-to-end rehearsal:** Run `spmcast rehearse` locally with real Git repos, real branch-protection hooks, real `swift package`/`swift build`, and a modeled GitHub layer before touching remote repositories.

---

## Requirements

- **Python 3.10+** (standard library only)
- **Git 2.30+**
- **Swift 5.9+** (and **Xcode** on macOS for Apple platform builds or iOS Simulator tests)
- Optional: **GitHub CLI (`gh`)** for remote GitHub publication, queue discovery, and abandon commands
- Optional: **`git-filter-repo`** for history-preserving imports (`spmcast import --mode history`)
- Optional: **`swiftlint`** for `spmcast lint`

---

## Installation

### From a local checkout (development / pre-release)

```bash
# Editable install with pip
pip install -e ./spmcast

# Or with uv (isolated tool install)
uv tool install --editable ./spmcast

# Or run without installing
PYTHONPATH=./spmcast/src python3 -m spmcast --help
```

### Once published to PyPI

```bash
# Ephemeral execution with uvx
uvx spmcast --help

# Persistent CLI install with pipx or pip
pipx install spmcast
# or
pip install spmcast
```

---

## Quick Start (5 Minutes, Completely Offline)

Try the included three-package reference monorepo in [template/](template/README.md) without touching GitHub:

```bash
# 1. Inspect the resolved package DAG and release waves
spmcast --root template info

# 2. Validate policies, markers, and generated GitHub files
spmcast --root template check

# 3. Run SwiftPM unit tests for every package in the template
spmcast --root template test

# 4. Run the full 7-step offline rehearsal lab
#    (bare remotes, protected-branch hooks, dependency gate, reviewed-PR flow,
#     clean consumer builds, direct-push mode, drift check, maintenance branch)
spmcast --root template rehearse
```

---

## Setting Up Your Own Monorepo

### Step 1: Initialize Configuration

In your monorepo root:

```bash
spmcast init \
  --owner my-org \
  --repo my-swift-monorepo \
  --strategy reviewed-pr \
  --visibility public \
  --bot-login "my-release-bot[bot]"
```

This creates:

- `spmcast.json` — primary configuration entry point.
- `release/allowlist.json` — reviewed destination repository allowlist (keep separate so `CODEOWNERS` can require elevated approval for write destinations).
- `release-please-config.json` and `.release-please-manifest.json` — baseline Release Please files.

### Step 2: Declare Packages in `spmcast.json`

Add your packages under `packages` and list their target repositories in `release/allowlist.json`:

```json
{
  "packages": {
    "core": {
      "path": "Packages/CoreKit",
      "repository": "my-core-kit",
      "component": "core-kit",
      "toolsVersion": "5.9",
      "platforms": ["iOS 15", "macOS 13"],
      "target": "CoreKit",
      "policies": {
        "SharedHelpers": { "mode": "vendor" }
      }
    },
    "networking": {
      "path": "Packages/NetworkingKit",
      "repository": "my-networking-kit",
      "component": "networking-kit",
      "toolsVersion": "5.9",
      "platforms": ["iOS 15", "macOS 13"],
      "target": "NetworkingKit",
      "policies": {
        "CoreKit": {
          "mode": "external",
          "package": "core",
          "minimumVersion": "1.0.0"
        },
        "SharedHelpers": { "mode": "vendor" }
      }
    }
  }
}
```

See [docs/configuration.md](docs/configuration.md) for the complete schema (multi-target packages, custom `requirement` ranges, private repos, direct-push mode, per-package runners/Xcode, and custom templates).

### Step 3: Sync Markers and Rehearse Locally

```bash
spmcast sync
spmcast check
spmcast rehearse
```

### Step 4: Wire GitHub Actions (Choose Your Distribution Stage)

`spmcast` supports three progressive adoption levels:

| Stage | How to set up | Best for |
| --- | --- | --- |
| **Stage 1: Reference Blueprint** | Copy [template/](template/README.md) and customize `spmcast.json`. | Exploring the architecture or testing locally before adopting CI automation. |
| **Stage 2: Packaged CLI + Ejected Workflows (Recommended)** | Run `spmcast generate-github --mode ejected` to commit self-contained workflows that call only the pinned `spmcast` CLI. | End-to-end migration of scattered SwiftPM repositories with full local ownership of every workflow line, zero cross-repo workflow trust coupling, and strict internal security review. |
| **Stage 3: Packaged CLI + Reusable Workflows (Opt-in)** | Run `spmcast generate-github --mode reusable --workflow-repo rudderlabs/spmcast --workflow-ref v0.1.0` to generate 30-line caller workflows invoking [`.github/workflows/reusable-*.yml`](.github/workflows/reusable-publish.yml). | Teams that want minimal workflow boilerplate and one-line upgrades once version tags are published. |

See [docs/workflows-and-security.md](docs/workflows-and-security.md) for GitHub App permissions, protected environments, secret wiring, and attaching Slack/SonarCloud/E2E hooks.

---

## CLI Command Reference

| Command | Purpose |
| --- | --- |
| `spmcast init` | Create `spmcast.json`, `release/allowlist.json`, and Release Please baseline files. |
| `spmcast info` | Display resolved workspace metadata, topological package order, and release waves. |
| `spmcast sync` | Sync vendor metadata from `Package.swift`, update `dependency-requirements.json` and `shared-source.json`, and refresh GitHub dropdowns/issue forms. |
| `spmcast check` | Verify shared-code access boundaries, dependency/shared markers, config consistency, action SHA pinning (when enabled), and GitHub file freshness. |
| `spmcast affected --base <ref>` | List packages directly changed since `<ref>`. |
| `spmcast ci-plan (--base \| --before \| --all)` | Emit JSON CI matrices (`test`, `export`, `policy`, `runners`) and populate `$GITHUB_OUTPUT`. |
| `spmcast release-plan` | Convert `$RELEASE_PLEASE_OUTPUTS` into a topologically ordered release plan and parallel DAG waves. |
| `spmcast test [--package <key>]` | Run package tests (`swift test` or isolated per-package `xcodebuild` iOS Simulator schemes). |
| `spmcast lint` | Run SwiftLint on changed or all Swift files. |
| `spmcast export <pkg> <ver> <dest>` | Export one standalone SwiftPM package with `.publication.json` provenance. |
| `spmcast export-check --package <pkg>` | Export to a temporary directory, validate `Package.swift` via `dump-package`, and compile. |
| `spmcast verify-takeover <pkg> <baseline> <staged>` | Prove byte-identical `Sources/` and semantic `Package.swift` equality before taking over an existing repository. |
| `spmcast verify-consumer <pkg> <ver>` | Generate and build a throwaway consumer package pinned to exact `<ver>`. |
| `spmcast publish <pkg> <ver>` | Publish a release via `reviewed-pr` or `direct-push` (`--mode normal\|takeover\|bootstrap`). |
| `spmcast queue` | Scan durable source releases and output pending publications in topological DAG order. |
| `spmcast batch-status` | Aggregate per-package CI publication artifacts into a single batch verdict. |
| `spmcast abandon (public \| rollback) <pkg> <ver>` | Safely discard an untagged release so the version number can be reused. |
| `spmcast anchor <pkg> <ver> <sha>` | Validate a baseline anchor tag `<component>-<ver>` on the default branch. |
| `spmcast maintenance create <pkg> <ver>` | Create a `release/<key>-X.Y.x` maintenance branch for patching an older minor line. |
| `spmcast import <repo> <tag> --key <k> --dest <dir>` | Import an existing standalone SwiftPM repository (snapshot or history mode) into the monorepo. |
| `spmcast generate-github --mode reusable\|ejected` | Generate GitHub Actions workflows and issue templates from `spmcast.json`. |
| `spmcast rehearse` | Run the full offline end-to-end rehearsal lab on the workspace. |

---

## Documentation

- [Configuration Schema Reference](docs/configuration.md)
- [Workflows, GitHub App Setup, and Security Model](docs/workflows-and-security.md)
- [Migrating Existing SwiftPM Repositories](docs/migration-guide.md)
- [Starter Template Walkthrough](template/README.md)

## Running the Test Suite

```bash
# Python unit and integration tests
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# Include live SwiftPM compilation and full offline rehearsal tests (requires Swift 5.9+)
SPMCAST_RUN_SWIFT_TESTS=1 PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## License

MIT — see [LICENSE](LICENSE).
