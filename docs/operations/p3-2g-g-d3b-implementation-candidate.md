# G-D3B Implementation Candidate — Review Checklist

This is a historical pre-merge checklist retained for traceability. G-D3B was merged through PR #9; final implementation and verification evidence is recorded in `p3-2g-g-d3b-stage-persistence-integration.md`.

- Baseline commit: `4240040d9c72fe69451714e2d119b9d96f4732b1`
- Work branch: `feat/p3-2g-g-d3b-stage-hmac-integration`
- Target: `v2.2-development`
- Final feature commit: `cbf2dfe5ea2bc20c9500ba1739e2550fc56b6b41`
- PR: https://github.com/Shin-arami/SH-3/pull/9
- Merge commit: `f0f5e1912a9ce3916122aff830cf9f69d87e2d1d`

## Historical pre-merge validation checklist

1. Review every changed source and test file.
2. Run `py -3.12 -m ruff check .`.
3. Run `py -3.12 -m mypy . --explicit-package-bases`.
4. Run focused Stage and migration tests, then `py -3.12 -m pytest -q`.
5. Run `git diff --check` and inspect `git diff --stat` plus the complete diff.
6. Do not commit/push until all checks pass and the patch is reviewed.

The merged implementation does not provision production keys, migrate production data, or close
G-04. The original checklist is preserved as historical review evidence.
