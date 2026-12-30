## Summary

- What changed and why (1-3 bullets).
- Closes #<issue_number>

## Verification results

Paste exact local output from the verification oracle:

- `python3 -m unittest discover -s tests -v`: `<N>/<N> OK`
- `python3 tests/ab_benchmark.py --mode replay`: drift recall `<X>%`, healthy FPR `<Y>%`, wasted steps saved `<Z>%`
- `agy plugin validate --strict .` (if `agy` is installed): `<passed / not installed>`

## Anti-slop checklist

See [`CONTRIBUTING.md`](https://github.com/UnknownObject777/agy-anti-drift/blob/main/CONTRIBUTING.md) for hard architectural invariants:

- [ ] Python 3.10+ stdlib only (no external dependencies added).
- [ ] `rules/AGENTS.md` remains `<= 25` lines; no root `AGENTS.md` or `GEMINI.md` added.
- [ ] Strict AGY camelCase `protojson` and exit `0` fail-open preserved across all hook paths.
- [ ] Escape-hatch tools and TDD distinct-edit immunity preserved.
- [ ] Regression tests added for all new or changed behavior.
- [ ] Diff checked for zero PII, local paths, usernames, or real session IDs.

## Contributor note (optional)

If authored by or with an autonomous coding agent, note the agent/model and any edge cases explicitly verified.
