# CLAUDE.md

Read [`CONTRIBUTING.md`](./CONTRIBUTING.md) before editing this repository. It holds the full repo map, hard architectural invariants, and PR checklist for both AI coding agents and human contributors.

Why there is no root `AGENTS.md`: this repo is a live Antigravity CLI (AGY) plugin bundle (`plugin.json` at root). `agy plugin validate --strict .` warns on root `AGENTS.md` / `GEMINI.md` files; end-user plugin rules live strictly in `rules/AGENTS.md` (`<= 25` lines).

## Local verification oracle

```bash
python3 -m unittest discover -s tests -v && python3 tests/ab_benchmark.py --mode replay
```

Non-negotiable invariants: Python 3.10+ stdlib only, exit `0` fail-open hooks, strict AGY camelCase `protojson` (`post-tool` always `{}`), escape-hatch tools never denied, TDD distinct-edit immunity preserved, replay Arm B `drift_recall == 1.0` and `healthy_fpr == 0.0`, zero PII, and no root `AGENTS.md` / `GEMINI.md`.
