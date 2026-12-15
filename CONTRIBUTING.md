# Contributing to `spmcast`

Thank you for your interest in contributing to `spmcast`.

See [Releasing the Python CLI](RELEASING.md) for the release process.

## Development Setup

`spmcast` uses only the Python 3.10+ standard library at runtime (`pyyaml` is an optional dev dependency used by the workflow test suite).

```bash
pip install -e ".[dev]"
```

## Running Tests

```bash
# Python unit, policy, planner, and workflow contract tests
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# Full suite including live SwiftPM exports, builds, and the 7-step offline rehearsal (Swift 5.9+)
SPMCAST_RUN_SWIFT_TESTS=1 PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## Pull Request Guidelines

- Keep `src/spmcast/` free of third-party runtime dependencies.
- Pin every external GitHub Action reference in `.github/workflows/` and `src/spmcast/github_gen.py` to a full 40-character commit SHA.
- Add regression tests for bug fixes and security-boundary changes.
- Use a Conventional Commit PR title, such as `fix: preserve package versions`. Keep that title as the squash commit subject so Release Please can read it.
- Verify that `spmcast --root template check` and the test suite pass before opening a pull request.
