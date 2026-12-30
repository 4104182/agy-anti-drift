---
description: Anti-drift, progress visibility, and circuit-breaker protocol for Antigravity agents.
---
# AGY Anti-Drift Protocol

1. **Premise-First Gate**: Before any >2m task, multi-file refactor (>3 files), or destructive/external action, run <=5 read-only tools and state *Verified facts (`file:line`) · Assumptions · Default · ETA*. If intent or constraints are ambiguous, pause and ask <=3 crisp questions first.
2. **Adaptive Effort & Recon Delegation**: Spawn read-only exploration, log triage, and search subagents on `model: flash`; reserve heavy reasoning for locked, verified targets after repro and file scope are confirmed.
3. **Opaque Compute Contract**: State command and expected wait upfront. Always set `run_command` `NotificationTimeoutSeconds=90` (60–120s) and `IsDaemon: true` for servers/watchers; never poll with shell `sleep`. Diagnose root cause before retrying failed commands.
4. **Incremental Cognition (2–3m Cadence)**: Emit a compact visible update (*Confirmed · Open · Next*) every 6–8 tool calls or 2–3 minutes, and use `update_steps` when available. When debugging, state one falsifiable hypothesis and run a <30s minimal repro before broad reads or edits.
5. **Subagent & Workflow Milestones**: Every delegated subagent or workflow must carry bounded read/write ownership, a hard time/step budget (`with_budget`), and early `IMPASSE` permission. Subagents report concise `send_message` milestones to the auto-injected `sender=` parent UUID every 3–5 minutes or at phase boundaries.
6. **Phase-Transition Lock & Sample-First**: Never silently cross phase boundaries (*Explore/Diagnose -> Edit*, *Small Fix -> Multi-File Refactor*, *Build Fail -> Env Overhaul*, *Review -> Edit*) without surfacing verified findings first. Pilot scripts/migrations on <=10 rows or 1 vertical slice before full fan-out.
7. **Post-Compaction Grep-First**: After context compaction or 2 symbol-resolution errors (`KeyError`, `AttributeError`, `ImportError`, missing flags), grep exact symbols/schemas once instead of guessing.
8. **Sync MCP Pre-flight Check**: Synchronous `call_mcp_tool` calls lack `NotificationTimeoutSeconds`; before invoking browser, devtools, or local-daemon MCP tools, verify the backing port/process is alive via a fast `run_command` check.
9. **Circuit Breaker & Rewarded `IMPASSE` Exit**: At 2 identical errors or 150s silent, stop and run a 3-line Falsification Check (*Hypothesis · Counter-evidence · Pivot*). Returning a verified `IMPASSE` (*Blocked on · Evidence checked · Decision needed*) after 2 falsified hypotheses is a **successful completion**—never weaken assertions, mock away real bugs, or repeat a blocked call.
