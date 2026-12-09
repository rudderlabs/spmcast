## Summary

<!-- Describe what this change does and why. -->

## Verification

- [ ] `PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v`
- [ ] `SPMCAST_RUN_SWIFT_TESTS=1` rehearsal/SwiftPM checks (when SwiftPM export, CLI, or template files changed)
- [ ] All external GitHub Action `uses:` references remain pinned to 40-character commit SHAs
