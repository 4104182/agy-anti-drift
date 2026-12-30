---
name: Agent-ready task
about: Propose an atomic, self-contained task with a deterministic verification oracle (for AI or human contributors)
title: ""
labels: ["agent-ready"]
assignees: ""
---

## Problem

Describe the concrete failure mode, missing capability, or improvement in 2-4 sentences.

## Scope & target files

- Files to edit or create:
  - `scripts/...`
  - `tests/...`
- Out of scope:
  - (List files or behaviors this task must not change.)

## Constraints

See [`CONTRIBUTING.md`](https://github.com/UnknownObject777/agy-anti-drift/blob/main/CONTRIBUTING.md) for the full contributor contract:

- Python 3.10+ stdlib only (zero external runtime or test dependencies).
- Fail-open exit `0` on all hook and `statusLine` paths.
- Strict AGY camelCase `protojson` output (`post-tool` always returns `{}`).
- Hold `100.0%` drift recall and `0.0%` healthy FPR on `tests/ab_benchmark.py --mode replay`.
- Keep `rules/AGENTS.md` at 25 lines or fewer; do not add a root `AGENTS.md` or `GEMINI.md` (`agy plugin validate --strict .` must pass).
- Zero PII, local paths, usernames, or real session IDs in code, tests, or fixtures.

## Acceptance criteria

- [ ] Concrete, testable requirement 1
- [ ] Concrete, testable requirement 2
- [ ] Regression tests added in `tests/test_watchdog.py` (and `tests/ab_benchmark.py` if applicable)

## Verification command

```bash
python3 -m unittest discover -s tests -v && python3 tests/ab_benchmark.py --mode replay
```
