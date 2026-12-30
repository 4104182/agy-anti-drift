# Contributing to agy-anti-drift

Contributor guide for humans and autonomous coding agents working on `agy-anti-drift`.

**Scope boundary and AGY plugin rule.** This repository is itself an Antigravity CLI (AGY) plugin bundle (`plugin.json` at repo root). AGY's strict plugin validator (`agy plugin validate --strict .`) rejects root `AGENTS.md` and `GEMINI.md` files with a warning (`never loaded: plugins load rules only from rules/`). Therefore:

- Repo contributor rules live here in `CONTRIBUTING.md` (with a short root pointer in `CLAUDE.md` and a manifest in `llms.txt`).
- End-user AGY session rules live in `rules/AGENTS.md` (currently 14 lines; hard cap 25 lines). Do not add a root `AGENTS.md` or `GEMINI.md`.

## Verification oracle

Run the full local oracle before opening or updating any pull request:

```bash
python3 -m unittest discover -s tests -v && python3 tests/ab_benchmark.py --mode replay
```

Also run syntax compilation, manifest checks, and the strict CI replay assertion:

```bash
python3 -m py_compile scripts/watchdog.py scripts/statusline.py scripts/contribute.py tests/test_watchdog.py tests/ab_benchmark.py
python3 tests/ab_benchmark.py --mode replay --json-only | python3 -c '
import json, sys
b = json.load(sys.stdin)["arm_b"]
recall = b["drift_catch_rate_pct"]
fpr = b["healthy_fpr_pct"]
assert b["drift_caught"] == b["drift_total"] and b["healthy_fp_any"] == 0, b
print(f"OK: recall={recall}% fpr={fpr}%")
'
```

If `agy` is installed locally, validate the plugin bundle in strict mode:

```bash
agy plugin validate --strict .
```

**Done criteria.** All unit tests pass with 0 failures or skips, replay Arm B achieves `drift_recall == 1.0` (`100.0%`) and `healthy_fpr == 0.0` (`0.0%`), `py_compile` succeeds cleanly, and `agy plugin validate --strict .` exits `0` with 0 warnings (if `agy` is installed).

## Repository map

Read only the files relevant to your task branch:

| Path | Role | Read when |
| --- | --- | --- |
| `plugin.json` | AGY plugin manifest (metadata, keywords, suggested prompts) | Changing packaging, version, logo, or plugin metadata |
| `hooks.json` | AGY lifecycle hook registrations (`PostToolUse`, `PreInvocation`, `PreToolUse`) | Modifying hook subcommands, matchers, or timeouts |
| `rules/AGENTS.md` | Shipped end-user anti-drift protocol (14 lines; hard cap <= 25 lines) | Editing end-user agent protocol rules |
| `scripts/watchdog.py` | Stateful hook engine (`post-tool`, `pre-invocation`, `pre-tool`) and CLI (`status`, `reset`) | Changing loop signatures, thresholds, transcript scanning, state I/O, or telemetry |
| `scripts/statusline.py` | Optional native AGY `statusLine` renderer (watchdog state + tail of latest `cli-*.log`) | Changing status bar formatting, log patterns, or cross-platform paths |
| `scripts/contribute.py` | Opt-in, dry-run-by-default PII scrubber (`collect`, `check-pii`, `file-issue`) | Changing scrubbing rules, anonymized replay export, or issue-filing safety checks |
| `skills/anti-drift-contribute/SKILL.md` | Bundled AGY skill guiding users through anonymized upstream issue or fix PR submission | Changing the opt-in upstream feedback or self-fix workflow |
| `tests/test_watchdog.py` | 37 stdlib `unittest` cases covering `protojson`, fail-open safety, turn-0 AFK reset, TDD immunity, escape hatches, CLI, `statusline.py`, `contribute.py`, scenario registry auto-discovery/schema validation, and `tasks.json` | Adding regression tests for any script or scenario change |
| `tests/ab_benchmark.py` | Deterministic replay A/B benchmark (`--mode replay`, `--json-only`, `--scenarios-dir`) auto-discovering `tests/scenarios/{drift,healthy}/*.json`, plus opt-in live `agy -p` runner (`--mode live`) | Extending benchmark runner or live A/B evaluation |
| `tests/scenarios/` | Zero-conflict 1-file JSON scenario registry (`drift/*.json`, `healthy/*.json`, and `README.md` schema doc) | Adding Red-Team drift bypasses or Hard-Negative healthy scenarios |
| `tasks.json` | Machine-readable catalog of open `agent-ready` issues, target files, verification commands, benchmark oracle, and invariants | Picking a task programmatically or updating the open task queue |
| `docs/scenarios.md` | 13-archetype MECE scenario matrix, operational blind spots, and verified AGY hook `protojson` contracts | Adding hook outputs, loop detectors, or documenting platform behavior |
| `CLAUDE.md` | Compact root pointer to this guide for Claude Code | Changing top-level verification commands or hard invariants |
| `llms.txt` | Compact machine-readable repo manifest for crawling agents | Adding or renaming top-level entry points, docs, or featured issues |
| `.github/workflows/ci.yml` | GitHub Actions CI matrix (Ubuntu, Python 3.10 & 3.12) | Changing verification steps or supported Python versions |
| `.github/workflows/pr-grader.yml` | Automated PR Grader posting a machine-readable scorecard (`tests`, `drift_recall`, `healthy_fpr`, `wasted_saved_pct`, `p95_ms`, `scenario_count`, `pii_hits`) in Job Summary and PR comments | Changing PR grading checks or scorecard metrics |
| `.github/workflows/agent-welcome.yml` | Automated welcome comment on newly opened external issues with verification oracle, `tasks.json`, and invariants | Updating contributor onboarding automation |

## Hard architectural invariants

Every change must preserve all nine invariants below:

1. **Python 3.10+ stdlib only.** Write all code in `scripts/` and `tests/` using only the Python standard library. Keep syntax compatible with Python 3.10 through 3.12+ (for example, avoid backslashes inside f-string expressions and 3.11+ only stdlib imports).
2. **Fail-open hooks that always exit `0`.** Wrap hook and `statusLine` entry points in top-level exception guards. In `scripts/watchdog.py`, emit `{}` on stdout and exit `0` on empty stdin, invalid JSON, missing transcripts, corrupt session files, or unwritable state directories. In `scripts/statusline.py`, print a single safe line (fallback `anti-drift: ok`) and exit `0` on every path because AGY disables `statusLine` after 30 consecutive non-zero exits.
3. **Strict AGY camelCase `protojson` output.** AGY silently rejects unknown or snake_case top-level keys (fail-open with zero injection):
   - `post-tool`: always output `{}`. Never emit `overwriteResult` or `additionalContext`.
   - `pre-invocation`: output `{}` or `{"injectSteps":[{"systemMessage":{"systemMessage":"...","metadata":{"user_markdown":"..."}}}]}` (optional `terminationBehavior`). Never inject on `invocationNum == 0`, and reset `last_visible_ts = now` plus `tools_since_visible = 0` on existing sessions at `invocationNum == 0` so human AFK gaps between user prompts never trigger false silence nudges.
   - `pre-tool`: output `{}` or `{"decision":"deny","reason":"..."}` and exit `0`. Never emit `injectSteps` or `additionalContext`.
   - Leave `Stop` unhooked in `hooks.json` so user-installed `Stop` hooks do not collide.
4. **Escape-hatch tools are never denied.** Keep `ESCAPE_HATCH_TOOLS` in `scripts/watchdog.py` permanently exempt from `PreToolUse` hard deny so an agent can always inspect files, message a parent/user, or return `IMPASSE`. After a 3x identical-error hard deny, allow pivoting to `EDIT_TOOLS` or a different command instead of locking out the conversation.
5. **TDD distinct-edit immunity.** Preserve `_has_tdd_progress` and the distinct-`EDIT_TOOLS` `args_hash` check in `detect_hard_loop`. Legitimate `edit_file -> test` loops (both changing errors and bare `exit status 1` with distinct edits) must remain allowed, while revert oscillations (`edit A -> test -> edit B -> test -> edit A -> test`) must remain blocked.
6. **Atomic state persistence and mode parity.** Persist session JSON via temp file + `os.replace` (`0o600`). In `AGY_ANTI_DRIFT_MODE=shadow`, run the full state machine and append telemetry while returning `{}`. In `AGY_ANTI_DRIFT_OFF=1`, short-circuit immediately to `{}` with zero state mutation.
7. **Strict plugin packaging hygiene.** Keep `rules/AGENTS.md` at 25 lines or fewer, and never place `AGENTS.md` or `GEMINI.md` at the repo root (`agy plugin validate --strict .` must pass with 0 warnings). Read `docs/scenarios.md` before changing hook schemas or adding loop signatures.
8. **Zero PII, zero silent exfiltration.** Commit only synthetic test fixtures and anonymized failure patterns. Exclude local filesystem paths, usernames, real conversation UUIDs, private repo names, credentials, and raw user transcripts. Hooks must never make network calls or invoke `gh`; `scripts/contribute.py file-issue` must default to `--dry-run`, require explicit `--confirm`, and abort on any `check-pii` finding.
9. **Replay oracle floor.** Never regress `tests/ab_benchmark.py --mode replay`: Arm B must hold `drift_recall == 1.0` (`100.0%`) and `healthy_fpr == 0.0` (`0.0%`).

## Open `agent-ready` issues (`#1`–`#14`)

Fetch [`tasks.json`](./tasks.json) ([raw URL](https://raw.githubusercontent.com/UnknownObject777/agy-anti-drift/main/tasks.json)) or browse the [`agent-ready` queue](https://github.com/UnknownObject777/agy-anti-drift/issues?q=is%3Aissue+is%3Aopen+label%3Aagent-ready):

- **Starter & DX**:
  - [#1](https://github.com/UnknownObject777/agy-anti-drift/issues/1): Add SVG plugin logo (`assets/logo.svg`) (`good first issue`, `help wanted`, `agent-ready`, `dx`)
  - [#2](https://github.com/UnknownObject777/agy-anti-drift/issues/2): Add telemetry summary CLI (`watchdog.py report`) (`good first issue`, `help wanted`, `agent-ready`, `watchdog`, `eval`)
  - [#13](https://github.com/UnknownObject777/agy-anti-drift/issues/13): `[CLI]` Add `watchdog.py doctor` self-diagnostic command (`good first issue`, `help wanted`, `agent-ready`, `dx`)
- **Cross-Harness Adapters & MCP**:
  - [#7](https://github.com/UnknownObject777/agy-anti-drift/issues/7): `[Adapter]` Add Claude Code `PreToolUse`/`PostToolUse` hook adapter (`scripts/adapters/claude_code.py`) (`help wanted`, `agent-ready`, `adapter`)
  - [#8](https://github.com/UnknownObject777/agy-anti-drift/issues/8): `[Adapter]` Add Gemini CLI hook stdin/stdout adapter (`scripts/adapters/gemini_cli.py`) (`help wanted`, `agent-ready`, `adapter`)
  - [#9](https://github.com/UnknownObject777/agy-anti-drift/issues/9): `[Adapter]` Add OpenAI Codex CLI / generic JSONL stdin adapter (`scripts/adapters/generic_jsonl.py`) (`good first issue`, `help wanted`, `agent-ready`, `adapter`)
  - [#10](https://github.com/UnknownObject777/agy-anti-drift/issues/10): `[MCP]` Add zero-dependency stdio MCP server (`scripts/mcp_server.py`) (`help wanted`, `agent-ready`, `adapter`)
- **Benchmark & Red-Team (1-file zero-conflict drop-ins in `tests/scenarios/{drift,healthy}/`)**:
  - [#11](https://github.com/UnknownObject777/agy-anti-drift/issues/11) *(Pinned)*: `[Red-Team Challenge]` Submit a 1-file JSON trajectory defeating `watchdog.py` (`good first issue`, `help wanted`, `agent-ready`, `red-team`, `benchmark`)
  - [#12](https://github.com/UnknownObject777/agy-anti-drift/issues/12): `[Benchmark]` Add 6 real-world hard-negative healthy scenarios (`good first issue`, `help wanted`, `agent-ready`, `benchmark`)
  - [#4](https://github.com/UnknownObject777/agy-anti-drift/issues/4): Add OpenHands Signatures 4 & 5 + 4 replay scenarios (`help wanted`, `agent-ready`, `watchdog`, `eval`)
  - [#6](https://github.com/UnknownObject777/agy-anti-drift/issues/6): Add `--isolate-rules` mode and multi-trial paired stats to live A/B runner (`help wanted`, `agent-ready`, `eval`)
- **Core & StatusLine**:
  - [#3](https://github.com/UnknownObject777/agy-anti-drift/issues/3): Support per-project `.agy-anti-drift.json` config with env-var precedence (`help wanted`, `agent-ready`, `watchdog`, `dx`)
  - [#5](https://github.com/UnknownObject777/agy-anti-drift/issues/5): Add Windows/macOS log & data directory auto-discovery (`help wanted`, `agent-ready`, `watchdog`, `statusline`)
  - [#14](https://github.com/UnknownObject777/agy-anti-drift/issues/14): `[StatusLine]` Add OSC 9;4 progress bar and optional desktop alert on repeated EOF retries (`help wanted`, `agent-ready`, `statusline`)

## Pull request checklist

- [ ] Scoped to a single open issue (`agent-ready` or `good first issue` preferred; or 1-file JSON drop-in under `tests/scenarios/{drift,healthy}/`).
- [ ] Python 3.10+ stdlib only; no third-party dependencies added.
- [ ] `rules/AGENTS.md` remains `<= 25` lines; no root `AGENTS.md` or `GEMINI.md` added.
- [ ] Regression tests added in `tests/test_watchdog.py` (and new JSON scenarios under `tests/scenarios/{drift,healthy}/` if detection logic changed).
- [ ] Local verification oracle passes (`unittest` all green; replay Arm B `drift_recall == 1.0`, `healthy_fpr == 0.0`).
- [ ] Diff checked for zero PII (`python3 scripts/contribute.py check-pii ...`), local paths, or unrelated edits.
- [ ] PR description follows `.github/PULL_REQUEST_TEMPLATE.md` and includes exact observed metrics (verified automatically by `.github/workflows/pr-grader.yml`).
