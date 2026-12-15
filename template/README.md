# Starter Template: Acme Swift Monorepo

This directory is the **Stage 1 Reference Blueprint** for `spmcast`. It demonstrates a compiling three-layer SwiftPM package DAG with shared vendored code, bundled resources, and a multi-target package:

```text
SharedHelpers (vendored, package-access only)
   ├── CoreKit           (Wave 1: single target + .process("Resources"))
   ├── NetworkingKit     (Wave 2: external dependency on CoreKit)
   └── AnalyticsKit      (Wave 3: multi-target AnalyticsCore + AnalyticsKit,
                          external dependencies on CoreKit + NetworkingKit)
```

## Quick Local Verification

From the `spmcast/` directory:

```bash
# 1. Inspect the resolved DAG and release waves
spmcast --root template info

# 2. Validate markers, policies, and generated GitHub files
spmcast --root template check

# 3. Compile and run SwiftPM tests for every package
spmcast --root template test

# 4. Run the full offline rehearsal (bare remotes, branch-protection hooks,
#    reviewed-PR bootstrap, DAG waves, clean consumer builds, drift check,
#    direct-push mode, and maintenance branch creation)
spmcast --root template rehearse
```

## Adopting This Template

The starter uses the [MIT license](LICENSE). Keep its copyright and permission notice when you copy the starter or a substantial part of it. Before publishing your packages, check your monorepo's root `LICENSE`. spmcast copies that file into every package it exports.

1. Copy this directory into your new Git repository.
2. Update `spmcast.json`, `release/allowlist.json`, `release-please-config.json`, and `Package.swift` with your organization, repositories, and packages.
3. Run `spmcast sync` to regenerate dependency markers, shared-source markers, and workflow dropdowns.
4. Choose your CI workflow model:
   - **Stage 3 (thin reusable callers):** `spmcast generate-github --mode reusable --workflow-repo rudderlabs/spmcast`
   - **Stage 2 (self-contained ejected workflows):** `spmcast generate-github --mode ejected`
5. Configure required reviewers on `spm-release`. Use a `release/**` ruleset to restrict branch creation and updates before enabling maintenance releases. Keep the release key in the protected environment only.
