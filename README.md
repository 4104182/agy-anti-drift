# agy-anti-drift

`agy-anti-drift` is a zero-dependency plugin for Antigravity CLI (AGY) that stops two chronic failure modes in long-running coding sessions: 10+ minute silent black boxes caused by quiet subagents and invisible SSE `EOF` retry storms, and deep-reasoning (`XHigh`) drift down wrong premises ("MiP-Overthinking" and sunk-cost patching). It pairs a stateful three-hook watchdog (`PostToolUse` + `PreInvocation` + `PreToolUse`) with a compact rulebook (`rules/AGENTS.md`) and an optional native `statusLine` EOF monitor, all written in Python 3.10+ stdlib with under 1 ms internal logic overhead (~34 ms subprocess P50) and fail-open error handling.

## 中文简介

在 Antigravity CLI (AGY) 里跑长任务时，最折磨人的问题有两个。第一是十几分钟没有反馈的哑巴黑盒，子 Agent 跑完之前从不主动汇报，后台任务和底层的 `streamGenerateContent: EOF` 断流重试在终端里毫无动静，用户分不清系统是在正常计算还是已经卡死。第二是高推理档位（`XHigh`）在前提没对齐时沿着错误假设一路自我说服，连续几十轮静默试错、反复打补丁，烧完上下文才发现方向反了。

`agy-anti-drift` 用纯 Python 3.10+ 标准库解决这两个问题，零外部依赖，核心逻辑耗时不到 1 ms（含 Python 子进程启动约 34 ms），脚本异常自动放行，不拖慢也不阻塞主会话。插件包含三个轻量组件：

- **三段式状态看门狗（`hooks.json` + `scripts/watchdog.py`）。** `PostToolUse` 静默记录调用窗口与错误哈希；`PreInvocation` 在连续报错或静默超阈值时注入 3 行反证自检提醒，并用零模型 Token 的 `user_markdown` 输出进度条；`PreToolUse` 在命中重复报错、重复调用或 A-B 乒乓死循环时硬熔断，但保留正常的 TDD 改代码再跑测试循环，且永不拦截只读检查和求助工具。
- **反漂移规则集（`rules/AGENTS.md`）。** 控制在 25 行以内，明确先验证前提再深挖、按任务分级选模型、给长命令加 `NotificationTimeoutSeconds`、子 Agent 定期用 `send_message` 报里程碑，并把核实后的 `IMPASSE` 当作合法交付结果。
- **原生状态栏断流监控（`scripts/statusline.py`）。** 接入 AGY 原生 `statusLine`，结合看门狗状态与最新 `cli-*.log`，把原本不可见的 `EOF` 重试风暴和 `DEADLINE_EXCEEDED` 直接显示在终端底部。

一行安装：`agy plugin install https://github.com/UnknownObject777/agy-anti-drift`（完整配置与 A/B 回放评测见下文）。

## Empirical motivation

In a 30-day audit of 981 real Antigravity CLI sessions (13,981 single-turn LLM calls, 132 completed non-swarm subagents, and 120 CLI log files covering 2,724 SSE calls), long waits and wasted runs clustered around six measurable signals:

| Failure signal | Observed metric | Operational impact |
| --- | --- | --- |
| Subagent wall-clock silence | **10.6 min** median, P90 **33.3 min**, **53.0%** > 10 min (nested depth >= 2: **14.9 min** median, **71.1%** > 10 min) | Parent sessions sit idle with no partial output while nested workers churn |
| Unsolicited subagent updates | **0 / 133 (0.0%)** sent an interim `send_message` | Without an explicit milestone rule, subagents stay silent until full completion |
| `XHigh` vs `High` latency tail | **4.0x** > 2 min turn rate (**1.36%** vs **0.34%**; P99 **133 s** vs **77 s**) | Unscoped high reasoning effort drives tail stalls and monolithic 23k-76k output-token turns |
| Invisible SSE retry storms | **96.8%** (**268 / 277**) retries were `streamGenerateContent: EOF` | Hooks cannot fire mid-stream; hidden 5-minute stream idle timeouts look identical to normal thinking |
| Inline silent runs (0 visible text) | **29.1%** > 2 min, **10.6%** > 5 min, **3.5%** > 10 min (n = 2,242) | Users issued **55** manual status-check interrupts after 10-34 min of silence and **24** direction-correction interrupts |
| Context length scaling cliff | `<30k` tokens: **0.0%** > 2 min turns; `>=150k` tokens: **2.5x** P50, **3.3x** P90 | Oversized contexts and post-compaction amnesia trigger multi-turn symbol-guessing loops (63-103 silent turns) |

These local numbers match published 2025-2026 findings on coding-agent failures: missing-premise overthinking ("MiP-Overthinking", Fan et al., arXiv:2504.06514), early decisive errors occurring at median step 7 (arXiv:2607.09510), and the Evidence-Action Gap (ImpasseBench), where agents gather clear evidence of a blocker yet keep patching unless an explicit impasse exit exists. See [docs/scenarios.md](./docs/scenarios.md) for the full 13-archetype scenario matrix and verified AGY hook contracts.

## How it works

AGY's strict `protojson` hook contract forbids context injection in `PostToolUse` and `PreToolUse`, and no lifecycle hook runs while an SSE stream is blocked inside retry attempts. `agy-anti-drift` splits detection, soft nudging, hard loop breaking, and transport visibility across the exact seams AGY actually exposes:

```text
  AGY Tool / Model Loop                           Native Status Bar & Rules
  =====================                           =========================

  [Tool finishes]
         |
         v
  PostToolUse (*) --> watchdog.py post-tool       rules/AGENTS.md (<=25 lines)
         |            - always returns {}         - Premise-First Gate
         |            - updates 20-call window,   - Adaptive effort / flash recon
         |              err streaks, transcript   - NotificationTimeoutSeconds=90
         |              visible-text reset        - Subagent send_message (3-5m)
         v                                        - Post-compaction grep-first
  <state_dir>/sessions/<conv_id>.json             - Rewarded IMPASSE exit
         |                |
         |                +---------------------> statusline.py (statusLine)
         v                                        - reads watchdog session JSON
  PreInvocation ----> watchdog.py pre-invocation  - tails cli-*.log (last 64 KB)
         |            - skips invocationNum == 0  - surfaces EOF retries >= 2,
         |            - soft trip (debounced):      DEADLINE_EXCEEDED, silence
         |              >=2 errs | >=8 tools |
         |              >=150s silent (>=2 tools)
         |            - injects 3-line Falsification & Progress Check
         |              + zero-token metadata.user_markdown heartbeat
         v
  PreToolUse (*) ---> watchdog.py pre-tool
                      - ALWAYS allows read / search / report / IMPASSE tools
                      - exempts TDD loops where error hash changes
                      - hard deny (exit 0 + {"decision":"deny"}) on OpenHands
                        signatures: 3x identical error, 4x identical (tool,args)
                        in last 6 calls, or 6x alternating A-B ping-pong
```

### Graduated escalation without TDD false positives

Hard-halting immediately on any repeated tool call breaks normal test-driven development, a known pain point in aggressive loop detectors. `agy-anti-drift` maps all five OpenHands `StuckDetector` signatures (repeated action-observation, repeated action-error, silent monologue churn, A-B ping-pong, and repeated schema/context errors) across two severity tiers instead:

1. **Passive recording (`PostToolUse`).** Logs normalized `(tool, args_hash, err_hash, ts)` entries into a 20-call sliding window and resets the silent counter whenever `transcriptPath` shows a new visible assistant message. Always returns `{}` so it never overwrites tool output.
2. **Soft falsification nudge (`PreInvocation`).** Skips `invocationNum == 0` so it never collides with turn-start plugins. When silent churn, monologue loops, or a 2x error streak trips the debounced soft threshold, it injects a 3-line falsification check and renders a zero-token `metadata.user_markdown` heartbeat card in the UI.
3. **Hard loop breaker (`PreToolUse`).** Blocks deterministic stuck loops while exempting legitimate TDD cycles (`edit_file -> test -> edit_file -> test`) whenever the error hash changes between runs. Read-only inspection, messaging, and reporting tools (`read_file`, `send_message`, `ask_question`, `update_steps`, `post_message`, `read_board`, `swarm_wait`, `manage_task`, `manage_subagents`, and fast search/outline tools) are permanently exempt so the agent can always inspect state, ask the user, or return `IMPASSE`.

The plugin intentionally does not hook `Stop`, avoiding conflicts with user-installed `Stop` hooks.

### Configuration and CLI helpers

Override thresholds and runtime modes with environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `AGY_ANTI_DRIFT_MODE` | `enforce` | `enforce` injects soft nudges and blocks hard loops; `shadow` logs state and telemetry but returns `{}` |
| `AGY_ANTI_DRIFT_OFF` | unset | Set to `1` for an immediate `{}` kill switch |
| `AGY_ANTI_DRIFT_STATE_DIR` | `$PLUGIN_DATA` or `~/.gemini/config/plugins/agy-anti-drift/data` | Directory for `sessions/<conv_id>.json` and `watchdog_telemetry.jsonl` |
| `AGY_ANTI_DRIFT_LOG_DIR` | `~/.gemini/antigravity-cli/log` | Log directory tailed by `statusline.py` for `cli-*.log` EOF/deadline checks |
| `AGY_DRIFT_SOFT_TOOLS` | `8` | Silent tool calls before a soft `PreInvocation` nudge |
| `AGY_DRIFT_SOFT_SILENT_SEC` | `150` | Silent wall-clock seconds (with >= 2 tools) before a soft nudge |
| `AGY_DRIFT_DEBOUNCE_SEC` | `120` | Minimum interval between soft nudges (also requires >= 3 new tools) |
| `AGY_DRIFT_HARD_ERRS` | `3` | Identical consecutive errors before `PreToolUse` hard deny |
| `AGY_DRIFT_HARD_REPEATS` | `4` | Identical `(tool, args_hash)` calls in last 6 calls before hard deny |
| `AGY_DRIFT_HARD_PINGPONG` | `6` | Alternating A-B calls before hard deny |

Inspect or clear session state manually with the built-in CLI subcommands:

```bash
python3 scripts/watchdog.py status [--conv <conversation_id>]
python3 scripts/watchdog.py reset [--conv <conversation_id>]
```

## Quick start

### 1. Install the plugin

```bash
agy plugin install https://github.com/UnknownObject777/agy-anti-drift
```

If you are developing from a local clone, validate the plugin bundle before linking it:

```bash
agy plugin validate --strict /path/to/agy-anti-drift
```

### 2. Optional native `statusLine` EOF monitor

Add the following block to `~/.gemini/antigravity-cli/settings.json` to stack the live EOF retry and silence indicator directly beneath AGY's default status bar:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 \"$HOME/.gemini/config/plugins/agy-anti-drift/scripts/statusline.py\"",
    "stack_with_default": true
  }
}
```

Example terminal output during normal execution vs an active retry storm:

```text
anti-drift: ok (3 tools)
anti-drift: ⚠ EOF retry #3 | silent 3m10s | subagents:2
```

AGY invokes `statusLine` whenever agent state changes (300 ms rate limit, 5 s timeout, auto-disabled after 30 consecutive non-zero exits). `statusline.py` wraps all I/O in exception guards and exits `0` on every path. Note that during a completely frozen mid-stream idle hang where `agent_state` never transitions, the bar refreshes on the next state transition rather than on a fixed wall-clock timer.

### 3. Recommended `settings.json` tweaks

Rules alone cannot change model effort mid-turn, and `/effort` is disabled under Orchestrator mode. Pairing the plugin with four native settings in `~/.gemini/antigravity-cli/settings.json` closes those platform gaps:

```json
{
  "notifications": true,
  "queuedMessages": "send-immediately",
  "usageIndicators": ["context", "quota", "reset"],
  "orchestrator": {
    "planner": "Gemini Neon (High)",
    "executor": "Gemini Helium (Medium)"
  }
}
```

- `notifications: true` turns on terminal bell and OS desktop notifications when the agent finishes a turn or waits on approval/questions (off by default).
- `queuedMessages: "send-immediately"` delivers mid-turn steering notes right after the active tool step finishes instead of holding them until the end of the turn. In the CLI, you can also press `Alt+M` to flip queue vs immediate delivery for a single message.
- `usageIndicators` shows live context fill so you notice when a session crosses the 150k token latency cliff.
- Setting `orchestrator.executor` to `Medium` or `High` instead of `XHigh` (adjust model names to match your AGY plan) removes the 4.0x > 2 min tail latency on routine tool execution while keeping deep reasoning available for locked, hard tasks.

## A/B testing and telemetry

Every soft trip, hard block, and visible-text reset appends a structured JSON line to `<state_dir>/watchdog_telemetry.jsonl` (`ts`, `conversation_id`, `mode`, `reason`, `tool`, `tool_count`, `silent_sec`). Because `AGY_ANTI_DRIFT_MODE=shadow` executes the exact same state machine and telemetry logging while returning `{}`, you can measure false positives and intervention timing on live workflows before turning enforcement on, or disable the watchdog completely with `AGY_ANTI_DRIFT_OFF=1`.

### Running the test suite and paired benchmark

```bash
# Unit tests: strict protojson output, fail-open safety, TDD immunity, escape hatches, statusline parsing
python3 -m unittest discover -s tests -v

# Mode 1: Deterministic 12-scenario paired replay benchmark (zero LLM cost; 6 drift + 6 healthy trajectories)
python3 tests/ab_benchmark.py --mode replay

# Mode 2: Optional opt-in live headless A/B benchmark via `agy -p` (writes tests/ab_results.json)
python3 tests/ab_benchmark.py --mode live
```

### Benchmark results

Verified with `python3 tests/ab_benchmark.py --mode replay` across 12 paired trajectories (6 anonymized drift/stuck patterns vs 6 healthy development loops, 226 total hook subprocess calls). The unit suite (`python3 -m unittest discover -s tests -v`) passes 28/28 tests and `agy plugin validate --strict` passes with 0 errors and 0 warnings.

| Metric | Arm A (`shadow` / baseline) | Arm B (`enforce`) | Delta |
| --- | ---: | ---: | ---: |
| Drift catch rate (recall, 6 stuck cases) | 0.0% (0/6) | **100.0% (6/6)** | +100.0 pp |
| Healthy false-positive rate (FPR, 6 healthy cases) | 0.0% (0/6) | **0.0% (0/6)** | 0.0 pp |
| Wasted steps executed (drift cases) | 44 / 44 | **9 / 44** | **-35 (79.5% saved)** |
| Median steps to first intervention | N/A | **5.5** | - |
| Hook subprocess latency (P50 / P95, n = 226) | 32.2 ms / 48.5 ms | **33.9 ms / 43.5 ms** | +1.7 ms P50 |

## Further documentation

- [docs/scenarios.md](./docs/scenarios.md): Full 13-archetype MECE scenario matrix (A1-A3, B1-B4, C1-C4, D1-D2), three verified operational blind spots, and the verified AGY hook I/O contract table.

## Credits and license

`agy-anti-drift` adapts proven patterns from open-source coding-agent systems:

- [OpenHands `StuckDetector`](https://github.com/All-Hands-AI/OpenHands) (MIT): 5-signature sliding-window loop detection, adapted here into graduated soft/hard escalation.
- [garrytan/gstack](https://github.com/garrytan/gstack) (MIT): phase-lock discipline and the rule to diagnose root cause before rerunning failed commands unchanged.
- [obra/superpowers](https://github.com/obra/superpowers) (MIT): explicit phase-boundary handoffs and verification before completion.
- [open-gsd/gsd-core](https://github.com/open-gsd/gsd-core) (MIT): compact external handoff state (`STATE.md`) to counter post-compaction amnesia.
- [Gemini CLI `LoopDetectionService`](https://github.com/google-gemini/gemini-cli) (Apache-2.0): normalized `(tool, args_hash)` signature hashing and the cautionary lesson against ungraduated hard halts during TDD.

Licensed under the [MIT License](./LICENSE).
