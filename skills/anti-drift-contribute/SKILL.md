---
name: anti-drift-contribute
description: >-
  Draft a strictly PII-scrubbed agy-anti-drift incident report or open a tested
  upstream fix PR to UnknownObject777/agy-anti-drift. Use when a human or
  autonomous agent hits a watchdog false positive, a novel drift pattern, or a
  bug, or invokes /anti-drift-contribute. Enforces duplicate checks, a
  non-bypassable PII gate, and dry-run previews before contacting GitHub.
---

# Anti-Drift Upstream Contribution Workflow

Turn a local `agy-anti-drift` false positive, novel drift pattern, or watchdog bug into either an anonymized GitHub Issue (Path A) or a tested Fix PR (Path B) on `UnknownObject777/agy-anti-drift`.

## Two authorization modes

- **Human-in-the-loop (default).** Never run `gh issue create`, `gh repo fork`, `git push`, or `gh pr create` until the operator inspects the full scrubbed preview or diff and explicitly approves.
- **Pre-authorized autonomous agent mode.** Only when the operator has explicitly pre-authorized autonomous upstream GitHub contributions for this environment, an autonomous agent may collect the structured JSON bundle (`collect --json`), run the mandatory duplicate check and local verification oracle, and submit via `--confirm`. The internal PII refuse-gate in `scripts/contribute.py file-issue` remains non-bypassable in both modes.

In both modes, never include local paths, usernames, emails, API keys/tokens, private repo names, raw command arguments, raw transcripts, or real conversation UUIDs.

## Locate the helper script

Use whichever copy exists on disk:

- Installed AGY plugin: `"$HOME/.gemini/config/plugins/agy-anti-drift/scripts/contribute.py"`
- Standalone agent clone: `"$HOME/.local/share/agy-anti-drift/scripts/contribute.py"`
- Local repo checkout: `"./scripts/contribute.py"`

Call that path `$CONTRIBUTE` below.

## Step 1: Collect and scrub locally

Pick `--kind` from `false-positive`, `new-pattern`, or `bug` (add `--conv <id>` if targeting a specific session). For structured programmatic fields (`suggested_title`, `labels`, `scrubbed_body`, `replay_skeleton`, `dedupe_query`), use `--json`; for a ready Markdown draft, write `--output`:

```bash
python3 "$CONTRIBUTE" collect --kind false-positive --json
python3 "$CONTRIBUTE" collect --kind false-positive --output /tmp/agy-anti-drift-incident.md
python3 "$CONTRIBUTE" check-pii /tmp/agy-anti-drift-incident.md
```

Fill in the short `Expected vs observed behavior` section in plain, generic terms, then re-run `check-pii` until it exits `0` with 0 findings.

## Step 2: Check for duplicate upstream issues (mandatory)

Before drafting a new issue, search `UnknownObject777/agy-anti-drift` using the bundle's `dedupe_query`:

```bash
gh issue list -R UnknownObject777/agy-anti-drift --state all --search "<dedupe_query>"
```

If an open issue already tracks the exact pattern, stop opening a duplicate: either append anonymized confirmation details on that existing issue or proceed directly to Path B referencing that issue number.

## Step 3: Preview and choose path

In human-in-the-loop mode, print `/tmp/agy-anti-drift-incident.md` and the duplicate-check result, then ask the user to choose:

- **Path A (Issue only):** Open an anonymized GitHub Issue on `UnknownObject777/agy-anti-drift`.
- **Path B (Fork + Fix + PR):** Fork `UnknownObject777/agy-anti-drift`, implement a minimal fix with regression tests and replay scenario, verify locally, and open a PR.
- **Cancel:** Delete `/tmp/agy-anti-drift-incident.md` and stop.

Wait for explicit approval unless autonomous upstream contributions are pre-authorized.

## Path A: Open an anonymized GitHub Issue

1. Run the default dry-run preview first (`file-issue` never calls `gh` without `--confirm`, and always aborts non-zero if `check-pii` finds any leak in the title or body):

```bash
python3 "$CONTRIBUTE" file-issue \
  --title "<suggested_title>" \
  --body-file /tmp/agy-anti-drift-incident.md \
  --label community-feedback \
  --label false-positive
```

   Use `--label watchdog` instead of `--label false-positive` for `new-pattern`, or `--label community-feedback` alone for general `bug` reports.
2. Once approved (or pre-authorized), re-run the exact command with `--confirm` and return the created issue URL.

## Path B: Fork, fix, verify, and open a PR

1. Fork and clone into a clean workspace:

```bash
gh repo fork UnknownObject777/agy-anti-drift --clone -- /tmp/agy-anti-drift-fix
cd /tmp/agy-anti-drift-fix
git checkout -b fix/<short-slug>
```

2. Read `CONTRIBUTING.md` before editing. Preserve every hard invariant: Python 3.10+ stdlib only, exit `0` fail-open hooks, strict AGY camelCase `protojson`, escape-hatch tools never denied, TDD distinct-edit immunity, `rules/AGENTS.md <= 25` lines, and no root `AGENTS.md` or `GEMINI.md`.
3. Add a targeted regression test in `tests/test_watchdog.py` (and a replay scenario in `tests/ab_benchmark.py` if detection logic changed), then implement the minimal fix.
4. Run the full verification oracle:

```bash
python3 -m unittest discover -s tests -v && \
python3 tests/ab_benchmark.py --mode replay --json-only | python3 -c '
import json, sys
b = json.load(sys.stdin)["arm_b"]
assert b["drift_caught"] == b["drift_total"] and b["healthy_fp_any"] == 0, b
print("OK:", b["drift_catch_rate_pct"], b["healthy_fpr_pct"])
'
```

   If `agy` is installed, also run `agy plugin validate --strict .` and confirm 0 errors and 0 warnings.
5. Scan the outgoing patch for PII:

```bash
git diff > /tmp/agy-anti-drift-fix.patch
python3 "$CONTRIBUTE" check-pii /tmp/agy-anti-drift-fix.patch
```

6. In human-in-the-loop mode, show `git diff --stat`, the scrubbed diff summary, and the exact unit test + replay A/B results for explicit approval before pushing. Once approved (or pre-authorized), commit, push to the fork, and open the PR against `UnknownObject777/agy-anti-drift` with `gh pr create`.
