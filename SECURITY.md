# Security Reporting

Thank you for helping keep `spmcast` and RudderStack secure.

Please report security issues or vulnerabilities privately to [security@rudderstack.com](mailto:security@rudderstack.com) before posting them in public GitHub issues or public channels. Include clear reproduction steps and the affected version or commit SHA so the team can triage and coordinate a fix.

## Supported Versions

Security fixes target the latest published minor release of `spmcast`.

| Version | Supported |
| :--- | :--- |
| Latest 0.x | Yes |
| Older releases | No |

## Data Handling

`spmcast` runs locally against the Git repositories and SwiftPM manifests you configure. It collects no telemetry, analytics, or personally identifiable information, and makes no network requests except when you explicitly invoke Git, SwiftPM, or GitHub CLI (`gh`) operations against your configured repositories.

## Release Provenance

Published PyPI releases of `spmcast` are built from tagged releases in GitHub Actions using PyPI Trusted Publishing (OIDC, with no stored PyPI token) and include PEP 740 build attestations.
