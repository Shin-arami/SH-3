# G-D3B Implementation Candidate — Review Checklist

This document accompanies the local patch candidate. It is not merge evidence.

- Baseline commit: `4240040d9c72fe69451714e2d119b9d96f4732b1`
- Work branch: `feat/p3-2g-g-d3b-stage-hmac-integration`
- Target: `v2.2-development`

## Required operator validation

1. Review every changed source and test file.
2. Run `py -3.12 -m ruff check .`.
3. Run `py -3.12 -m mypy . --explicit-package-bases`.
4. Run focused Stage and migration tests, then `py -3.12 -m pytest -q`.
5. Run `git diff --check` and inspect `git diff --stat` plus the complete diff.
6. Do not commit/push until all checks pass and the patch is reviewed.

The patch does not provision production keys, migrate production data, or close
G-04. The user must retain control of commit and push decisions.
