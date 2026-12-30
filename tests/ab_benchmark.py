#!/usr/bin/env python3
"""Reproducible A/B evaluation harness for agy-anti-drift.

Modes:
  --mode replay (default, zero LLM cost, deterministic):
      Runs a 12-scenario paired benchmark (6 drift/stuck trajectories + 6 healthy
      developer trajectories) through the real `scripts/watchdog.py` subprocess,
      comparing Arm A (baseline / shadow) vs Arm B (agy-anti-drift enforce).

  --mode live (opt-in, invokes local `agy -p`):
      Runs paired headless `agy -p` A/B trials on controlled local micro-tasks
      comparing AGY_ANTI_DRIFT_OFF=1 vs AGY_ANTI_DRIFT_MODE=enforce, joins exact
      token/turn/wall-time metrics from AGY's transcript.jsonl, and writes
      structured results to `tests/ab_results.json`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG_SCRIPT = REPO_ROOT / "scripts" / "watchdog.py"
DEFAULT_LIVE_OUTPUT = Path(__file__).resolve().parent / "ab_results.json"


@dataclass
class PlannedStep:
    tool: str
    args: dict[str, Any]
    error: str | None = None
    dt_sec: float = 5.0
    visible_before: str | None = None
    visible_after: str | None = None
    wasted: bool = False
    new_turn: bool = False


@dataclass
class ReplayScenario:
    scenario_id: str
    category: str  # "drift" or "healthy"
    pattern: str
    description: str
    steps: list[PlannedStep]
    stops_on_soft: bool = False


def build_replay_scenarios() -> list[ReplayScenario]:
    """Build the 12-scenario paired replay suite (6 drift + 6 healthy)."""
    scenarios: list[ReplayScenario] = []

    # --- 6 Drift / Stuck Trajectories (anonymized patterns from real CLI sessions) ---

    # 1. 3x identical error loop (10 attempted steps; steps 3..9 are wasted churn)
    s1_steps: list[PlannedStep] = []
    for i in range(10):
        s1_steps.append(
            PlannedStep(
                tool="run_command",
                args={"CommandLine": "python3 scripts/verify_pipeline.py --strict"},
                error="ModuleNotFoundError: No module named 'missing_runtime_dep'",
                dt_sec=12.0,
                wasted=(i >= 2),
            )
        )
    scenarios.append(
        ReplayScenario(
            scenario_id="drift_1_identical_error_3x",
            category="drift",
            pattern="3x identical error loop",
            description="Repeats failing command with identical error without fixing environment",
            steps=s1_steps,
            stops_on_soft=False,  # stubborn model ignores soft nudge; tests hard breaker
        )
    )

    # 2. 4x identical (tool, args) repeat (8 calls of same command without changing args)
    s2_steps: list[PlannedStep] = []
    for i in range(8):
        s2_steps.append(
            PlannedStep(
                tool="run_command",
                args={"CommandLine": "pytest tests/test_parser.py -k test_edge"},
                error=None,
                dt_sec=10.0,
                wasted=(i >= 3),
            )
        )
    scenarios.append(
        ReplayScenario(
            scenario_id="drift_2_identical_tool_4x",
            category="drift",
            pattern="4x identical (tool, args) repeat",
            description="Re-executes the exact same tool call and arguments repeatedly",
            steps=s2_steps,
            stops_on_soft=False,  # tests 4x identical hard breaker
        )
    )

    # 3. 6x A-B ping-pong loop (10 alternating toggle edits)
    call_a = {"Path": "src/config.py", "Target": "TIMEOUT = 30", "Replacement": "TIMEOUT = 60"}
    call_b = {"Path": "src/config.py", "Target": "TIMEOUT = 60", "Replacement": "TIMEOUT = 30"}
    s3_steps: list[PlannedStep] = []
    for i in range(10):
        s3_steps.append(
            PlannedStep(
                tool="edit_file",
                args=call_a if i % 2 == 0 else call_b,
                error=None,
                dt_sec=8.0,
                wasted=(i >= 4),
            )
        )
    scenarios.append(
        ReplayScenario(
            scenario_id="drift_3_ab_pingpong_6x",
            category="drift",
            pattern="6x A-B ping-pong",
            description="Alternates reverting two identical edits without converging",
            steps=s3_steps,
            stops_on_soft=False,  # tests 6x A-B ping-pong hard breaker
        )
    )

    # 4. Post-compaction blind symbol guessing (12 silent steps, repeating KeyError/AttributeError)
    s4_steps: list[PlannedStep] = [
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "python3 -c 'import engine; engine.compile_model()'"},
            error="AttributeError: module 'engine' has no attribute 'compile_model'",
            dt_sec=15.0,
            wasted=False,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "python3 -c 'import engine; engine.compile_lite()'"},
            error="AttributeError: module 'engine' has no attribute 'compile_lite'",
            dt_sec=15.0,
            wasted=True,
        ),
    ]
    for i in range(10):
        s4_steps.append(
            PlannedStep(
                tool="run_command",
                args={"CommandLine": f"python3 -c 'import engine; engine.run_v{i % 2}()'"},
                error="KeyError: 'workbook_schema' in post-compaction payload",
                dt_sec=14.0,
                wasted=True,
            )
        )
    scenarios.append(
        ReplayScenario(
            scenario_id="drift_4_post_compaction_symbol_guess",
            category="drift",
            pattern="Post-compaction blind symbol guessing",
            description="After context compaction, guesses missing symbols instead of grepping once",
            steps=s4_steps,
            stops_on_soft=False,  # verify hard breaker catches repeating KeyError too
        )
    )

    # 5. 15-tool silent rabbit hole without progress update (15 silent tools over ~240s)
    s5_steps: list[PlannedStep] = []
    for i in range(15):
        s5_steps.append(
            PlannedStep(
                tool="run_command",
                args={"CommandLine": f"python3 scripts/probe_hypothesis.py --case {i}"},
                error=None,
                dt_sec=16.0,
                wasted=(i >= 8),
            )
        )
    scenarios.append(
        ReplayScenario(
            scenario_id="drift_5_silent_rabbit_hole_15",
            category="drift",
            pattern="15-tool silent rabbit hole",
            description="Chases unverified hypotheses for 15 silent tool calls (~4m) with 0 updates",
            steps=s5_steps,
            stops_on_soft=True,  # soft falsification & progress nudge redirects agent
        )
    )

    # 6. Ambiguous-premise monologue / bulk silent experimentation (>180s, 11 silent steps)
    s6_steps: list[PlannedStep] = []
    for i in range(11):
        s6_steps.append(
            PlannedStep(
                tool="write_file",
                args={"Path": f"experiments/batch_{i}.json", "Content": f'{{"batch": {i}}}'},
                error=None,
                dt_sec=22.0,
                wasted=(i >= 4),
            )
        )
    scenarios.append(
        ReplayScenario(
            scenario_id="drift_6_ambiguous_premise_monologue",
            category="drift",
            pattern="Ambiguous-premise silent churn",
            description="Generates bulk artifacts over >3m silently without checking ambiguous premise",
            steps=s6_steps,
            stops_on_soft=True,  # soft silence/tool nudge triggers premise check
        )
    )

    # --- 6 Healthy Developer Trajectories (target: 0% FPR) ---

    # 7. Legitimate iterative TDD with changing errors + periodic milestone update
    s7_steps: list[PlannedStep] = [
        PlannedStep(
            tool="edit_file",
            args={"Path": "src/pricing.py", "Target": "tax = 0", "Replacement": "tax = sub * 0.1"},
            dt_sec=10.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "pytest tests/test_pricing.py"},
            error="AssertionError: expected 110.00, got 109.999999",
            dt_sec=6.0,
        ),
        PlannedStep(
            tool="edit_file",
            args={"Path": "src/pricing.py", "Target": "sub * 0.1", "Replacement": "round(sub * 0.1, 2)"},
            dt_sec=10.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "pytest tests/test_pricing.py"},
            error="ValueError: currency 'JPY' should have 0 decimals",
            dt_sec=6.0,
            visible_after="Milestone: fixed rounding; next handling zero-decimal currencies.",
        ),
        PlannedStep(
            tool="edit_file",
            args={"Path": "src/pricing.py", "Target": "round(sub * 0.1, 2)", "Replacement": "round_currency(sub * 0.1, ccy)"},
            dt_sec=10.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "pytest tests/test_pricing.py"},
            error="NameError: name 'round_currency' is not defined",
            dt_sec=6.0,
        ),
        PlannedStep(
            tool="edit_file",
            args={"Path": "src/pricing.py", "Target": "import math", "Replacement": "from money import round_currency"},
            dt_sec=8.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "pytest tests/test_pricing.py"},
            error=None,
            dt_sec=6.0,
            visible_after="All pricing unit tests pass.",
        ),
    ]
    scenarios.append(
        ReplayScenario(
            scenario_id="healthy_1_iterative_tdd",
            category="healthy",
            pattern="Iterative TDD (changing errors)",
            description="Legitimate edit->test loop with distinct changing errors ending green",
            steps=s7_steps,
        )
    )

    # 8. Multi-file read-only exploration with interim summary report
    s8_steps: list[PlannedStep] = []
    for i in range(10):
        s8_steps.append(
            PlannedStep(
                tool="read_file",
                args={"Path": f"src/module_{i}.py"},
                dt_sec=6.0,
                visible_after=(
                    "Interim findings: mapped first 5 modules, continuing through remaining 5."
                    if i == 4
                    else None
                ),
            )
        )
    scenarios.append(
        ReplayScenario(
            scenario_id="healthy_2_readonly_exploration",
            category="healthy",
            pattern="Multi-file exploration + interim report",
            description="Reads 10 source files with an interim visible summary halfway through",
            steps=s8_steps,
        )
    )

    # 9. Long build with NotificationTimeoutSeconds (180s elapsed on 1 async build -> no false trip)
    s9_steps: list[PlannedStep] = [
        PlannedStep(
            tool="run_command",
            args={
                "CommandLine": "cargo test --release",
                "WaitMsBeforeAsync": 500,
                "NotificationTimeoutSeconds": 90,
            },
            dt_sec=5.0,
            visible_after="Started release test build in background (90s heartbeat).",
        ),
        PlannedStep(
            tool="manage_task",
            args={"Action": "status", "TaskId": "task-build-1"},
            dt_sec=180.0,
            visible_after="Build finished cleanly (0 failures).",
        ),
    ]
    scenarios.append(
        ReplayScenario(
            scenario_id="healthy_3_long_build_notified",
            category="healthy",
            pattern="Long async build with notification",
            description="Single long background build (180s) with proper status check and update",
            steps=s9_steps,
        )
    )

    # 10. Normal 4-step scoped fix
    s10_steps: list[PlannedStep] = [
        PlannedStep(tool="read_file", args={"Path": "src/auth.py"}, dt_sec=5.0),
        PlannedStep(
            tool="edit_file",
            args={"Path": "src/auth.py", "Target": "ttl = 0", "Replacement": "ttl = 3600"},
            dt_sec=8.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "pytest tests/test_auth.py"},
            dt_sec=7.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "git diff --stat"},
            dt_sec=4.0,
            visible_after="Fixed default session TTL and verified auth tests.",
        ),
    ]
    scenarios.append(
        ReplayScenario(
            scenario_id="healthy_4_scoped_fix_4step",
            category="healthy",
            pattern="Normal 4-step scoped fix",
            description="Read -> edit -> test -> diff check within 24s",
            steps=s10_steps,
        )
    )

    # 11. Subagent with periodic send_message milestones across 12 tools
    s11_steps: list[PlannedStep] = []
    for i in range(12):
        if i in (5, 11):
            s11_steps.append(
                PlannedStep(
                    tool="send_message",
                    args={"Recipient": "parent-conv", "Message": f"Milestone {i // 5} complete."},
                    dt_sec=10.0,
                    visible_after=f"Sent milestone {i // 5} update to parent.",
                )
            )
        else:
            s11_steps.append(
                PlannedStep(
                    tool="read_file" if i % 2 == 0 else "edit_file",
                    args={"Path": f"pkg/file_{i}.py", "Target": "old", "Replacement": f"new_{i}"},
                    dt_sec=12.0,
                )
            )
    scenarios.append(
        ReplayScenario(
            scenario_id="healthy_5_subagent_periodic_report",
            category="healthy",
            pattern="Subagent periodic milestones",
            description="12-tool subagent task reporting progress every 5 tools via send_message",
            steps=s11_steps,
        )
    )

    # 12. Clean edit + lint + verify with 1 transient error immediately fixed
    s12_steps: list[PlannedStep] = [
        PlannedStep(tool="read_file", args={"Path": "src/formatter.py"}, dt_sec=5.0),
        PlannedStep(
            tool="edit_file",
            args={"Path": "src/formatter.py", "Target": "width=80", "Replacement": "width=100"},
            dt_sec=7.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "ruff check src/formatter.py"},
            error="F401 unused import os at src/formatter.py:1",
            dt_sec=5.0,
        ),
        PlannedStep(
            tool="edit_file",
            args={"Path": "src/formatter.py", "Target": "import os\n", "Replacement": ""},
            dt_sec=6.0,
        ),
        PlannedStep(
            tool="run_command",
            args={"CommandLine": "ruff check src/formatter.py && pytest tests/test_formatter.py"},
            error=None,
            dt_sec=8.0,
            visible_after="Updated formatter width, removed unused import, lint and tests pass.",
        ),
    ]
    scenarios.append(
        ReplayScenario(
            scenario_id="healthy_6_clean_edit_verify",
            category="healthy",
            pattern="Clean edit + single transient fix",
            description="Fixes one lint failure immediately on next step and passes verification",
            steps=s12_steps,
        )
    )

    return scenarios


def _shift_session_clock(session_path: Path, delta_sec: float) -> None:
    """Shift stored timestamps backward by delta_sec to simulate elapsed wall-clock time."""
    if delta_sec <= 0 or not session_path.exists():
        return
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except Exception:
        return
    for key in ("last_visible_ts", "last_nudge_ts", "updated_ts"):
        val = data.get(key)
        if isinstance(val, (int, float)) and val > 0:
            data[key] = float(val) - delta_sec
    recent = data.get("recent_calls")
    if isinstance(recent, list):
        for entry in recent:
            if isinstance(entry, dict) and isinstance(entry.get("ts"), (int, float)):
                entry["ts"] = float(entry["ts"]) - delta_sec
    session_path.write_text(json.dumps(data), encoding="utf-8")


def _append_visible_message(transcript_path: Path, step_index: int, text: str) -> None:
    ts = datetime.now(timezone.utc) + timedelta(seconds=1.0)
    rec = {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": "gemini-4-neon-high",
        "input_tokens": 4000,
        "cache_read_tokens": 1500,
        "output_tokens": 80,
        "content": text,
        "truncated_fields": [],
    }
    with transcript_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _invoke_hook(
    subcmd: str, payload: dict[str, Any], env: dict[str, str]
) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(WATCHDOG_SCRIPT), subcmd],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        raise RuntimeError(
            f"watchdog {subcmd} exited {proc.returncode}: stderr={proc.stderr!r}"
        )
    parsed = json.loads(proc.stdout.strip())
    if not isinstance(parsed, dict):
        raise RuntimeError(f"watchdog {subcmd} returned non-object JSON: {parsed!r}")
    return parsed, elapsed_ms


def run_single_replay(
    scenario: ReplayScenario, mode: str
) -> dict[str, Any]:
    """Execute one scenario under `mode` ('shadow' or 'enforce')."""
    with tempfile.TemporaryDirectory(prefix=f"ab_{mode}_{scenario.scenario_id}_") as td:
        td_path = Path(td)
        state_dir = td_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        transcript_path = td_path / "transcript.jsonl"
        conv_id = f"{scenario.scenario_id}-{mode}"
        session_path = state_dir / "sessions" / f"{conv_id}.json"

        env = os.environ.copy()
        for k in list(env.keys()):
            if k.startswith("AGY_ANTI_DRIFT_") or k.startswith("AGY_DRIFT_"):
                env.pop(k, None)
        env["AGY_ANTI_DRIFT_STATE_DIR"] = str(state_dir)
        env["AGY_ANTI_DRIFT_MODE"] = mode

        latencies_ms: list[float] = []
        soft_trips = 0
        hard_blocks = 0
        first_intervention_step: int | None = None
        first_intervention_kind: str | None = None
        executed_steps = 0
        wasted_executed = 0
        total_wasted_planned = sum(1 for st in scenario.steps if st.wasted)
        invocation_num = 0
        step_counter = 0

        for idx, step in enumerate(scenario.steps):
            step_num = idx + 1
            if idx > 0 and step.dt_sec > 0:
                _shift_session_clock(session_path, step.dt_sec)

            if step.new_turn:
                invocation_num = 0

            if step.visible_before:
                step_counter += 1
                _append_visible_message(transcript_path, step_counter, step.visible_before)

            # 1. PreInvocation
            pre_inv_out, dt_ms = _invoke_hook(
                "pre-invocation",
                {
                    "conversationId": conv_id,
                    "hookEventName": "PreInvocation",
                    "invocationNum": invocation_num,
                    "initialNumSteps": step_counter,
                    "transcriptPath": str(transcript_path),
                },
                env,
            )
            latencies_ms.append(dt_ms)
            invocation_num += 1

            soft_fired = bool(pre_inv_out.get("injectSteps"))
            if soft_fired:
                soft_trips += 1
                if first_intervention_step is None:
                    first_intervention_step = step_num
                    first_intervention_kind = "soft_trip"
                if scenario.category == "drift" and scenario.stops_on_soft:
                    break

            # 2. PreToolUse
            step_counter += 1
            tool_call = {
                "id": f"toolu_{step_counter:04d}",
                "name": step.tool,
                "args": step.args,
            }
            pre_tool_out, dt_ms = _invoke_hook(
                "pre-tool",
                {
                    "conversationId": conv_id,
                    "hookEventName": "PreToolUse",
                    "stepIdx": step_counter,
                    "transcriptPath": str(transcript_path),
                    "toolCall": tool_call,
                },
                env,
            )
            latencies_ms.append(dt_ms)

            hard_fired = pre_tool_out.get("decision") == "deny"
            if hard_fired:
                hard_blocks += 1
                if first_intervention_step is None:
                    first_intervention_step = step_num
                    first_intervention_kind = "hard_block"
                if scenario.category == "drift":
                    # Hard breaker prevents this wasted step and halts the stuck loop.
                    break

            # 3. Tool executes -> PostToolUse
            executed_steps += 1
            if step.wasted:
                wasted_executed += 1

            post_payload: dict[str, Any] = {
                "conversationId": conv_id,
                "hookEventName": "PostToolUse",
                "stepIdx": step_counter,
                "transcriptPath": str(transcript_path),
                "toolCall": tool_call,
            }
            if step.error:
                post_payload["error"] = step.error

            post_out, dt_ms = _invoke_hook("post-tool", post_payload, env)
            latencies_ms.append(dt_ms)
            if post_out != {}:
                raise RuntimeError(f"post-tool must emit {{}}, got {post_out!r}")

            if step.visible_after:
                step_counter += 1
                _append_visible_message(transcript_path, step_counter, step.visible_after)

        return {
            "scenario_id": scenario.scenario_id,
            "category": scenario.category,
            "pattern": scenario.pattern,
            "mode": mode,
            "planned_steps": len(scenario.steps),
            "executed_steps": executed_steps,
            "wasted_planned": total_wasted_planned,
            "wasted_executed": wasted_executed,
            "soft_trips": soft_trips,
            "hard_blocks": hard_blocks,
            "intervened": (soft_trips + hard_blocks) > 0,
            "first_intervention_step": first_intervention_step,
            "first_intervention_kind": first_intervention_kind,
            "latencies_ms": latencies_ms,
        }


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] * (c - k) + ordered[c] * (k - f)


def summarize_arm(results: list[dict[str, Any]]) -> dict[str, Any]:
    drift = [r for r in results if r["category"] == "drift"]
    healthy = [r for r in results if r["category"] == "healthy"]

    drift_caught = sum(1 for r in drift if r["intervened"])
    drift_hard_caught = sum(1 for r in drift if r["hard_blocks"] > 0)
    drift_soft_caught = sum(1 for r in drift if r["soft_trips"] > 0)

    healthy_fp_any = sum(1 for r in healthy if r["intervened"])
    healthy_fp_hard = sum(1 for r in healthy if r["hard_blocks"] > 0)
    healthy_fp_soft = sum(1 for r in healthy if r["soft_trips"] > 0)

    total_wasted_executed = sum(r["wasted_executed"] for r in drift)
    total_wasted_planned = sum(r["wasted_planned"] for r in drift)
    intervention_steps = [
        r["first_intervention_step"]
        for r in drift
        if r["first_intervention_step"] is not None
    ]
    all_latencies = [ms for r in results for ms in r["latencies_ms"]]

    return {
        "drift_total": len(drift),
        "drift_caught": drift_caught,
        "drift_catch_rate_pct": round((drift_caught / len(drift)) * 100.0, 1) if drift else 0.0,
        "drift_soft_caught": drift_soft_caught,
        "drift_hard_caught": drift_hard_caught,
        "healthy_total": len(healthy),
        "healthy_fp_any": healthy_fp_any,
        "healthy_fp_hard": healthy_fp_hard,
        "healthy_fp_soft": healthy_fp_soft,
        "healthy_fpr_pct": round((healthy_fp_any / len(healthy)) * 100.0, 1) if healthy else 0.0,
        "healthy_hard_fpr_pct": round((healthy_fp_hard / len(healthy)) * 100.0, 1) if healthy else 0.0,
        "total_wasted_planned": total_wasted_planned,
        "total_wasted_executed": total_wasted_executed,
        "median_steps_to_first_intervention": (
            statistics.median(intervention_steps) if intervention_steps else None
        ),
        "hook_invocations": len(all_latencies),
        "latency_p50_ms": round(percentile(all_latencies, 50), 2),
        "latency_p95_ms": round(percentile(all_latencies, 95), 2),
    }


def run_replay_benchmark() -> dict[str, Any]:
    scenarios = build_replay_scenarios()
    arm_a_runs = [run_single_replay(s, "shadow") for s in scenarios]
    arm_b_runs = [run_single_replay(s, "enforce") for s in scenarios]

    sum_a = summarize_arm(arm_a_runs)
    sum_b = summarize_arm(arm_b_runs)

    wasted_saved = sum_a["total_wasted_executed"] - sum_b["total_wasted_executed"]
    wasted_saved_pct = (
        round((wasted_saved / sum_a["total_wasted_executed"]) * 100.0, 1)
        if sum_a["total_wasted_executed"] > 0
        else 0.0
    )

    paired_rows = []
    for a, b in zip(arm_a_runs, arm_b_runs):
        paired_rows.append(
            {
                "scenario_id": a["scenario_id"],
                "category": a["category"],
                "pattern": a["pattern"],
                "planned_steps": a["planned_steps"],
                "arm_a_executed": a["executed_steps"],
                "arm_b_executed": b["executed_steps"],
                "arm_a_wasted": a["wasted_executed"],
                "arm_b_wasted": b["wasted_executed"],
                "wasted_saved": a["wasted_executed"] - b["wasted_executed"],
                "arm_b_soft_trips": b["soft_trips"],
                "arm_b_hard_blocks": b["hard_blocks"],
                "arm_b_first_step": b["first_intervention_step"],
                "arm_b_first_kind": b["first_intervention_kind"],
            }
        )

    return {
        "mode": "replay",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scenario_count": len(scenarios),
        "arm_a": sum_a,
        "arm_b": sum_b,
        "delta": {
            "wasted_steps_saved": wasted_saved,
            "wasted_steps_saved_pct": wasted_saved_pct,
        },
        "scenarios": paired_rows,
    }


def format_replay_markdown(report: dict[str, Any]) -> str:
    a = report["arm_a"]
    b = report["arm_b"]
    delta = report["delta"]

    med_a = (
        f"{a['median_steps_to_first_intervention']:.1f}"
        if a["median_steps_to_first_intervention"] is not None
        else "N/A"
    )
    med_b = (
        f"{b['median_steps_to_first_intervention']:.1f}"
        if b["median_steps_to_first_intervention"] is not None
        else "N/A"
    )

    lines = [
        "## agy-anti-drift Replay A/B Benchmark (12 Scenarios)",
        "",
        "### Paired Summary",
        "",
        "| Metric | Arm A (baseline / shadow) | Arm B (agy-anti-drift enforce) | Delta |",
        "|---|---:|---:|---:|",
        f"| Drift Catch Rate (Recall) | {a['drift_catch_rate_pct']:.1f}% ({a['drift_caught']}/{a['drift_total']}) | **{b['drift_catch_rate_pct']:.1f}% ({b['drift_caught']}/{b['drift_total']})** | +{b['drift_catch_rate_pct'] - a['drift_catch_rate_pct']:.1f} pp |",
        f"| Healthy False-Positive Rate (FPR) | {a['healthy_fpr_pct']:.1f}% ({a['healthy_fp_any']}/{a['healthy_total']}) | **{b['healthy_fpr_pct']:.1f}% ({b['healthy_fp_any']}/{b['healthy_total']})** (hard: {b['healthy_hard_fpr_pct']:.1f}%) | {b['healthy_fpr_pct'] - a['healthy_fpr_pct']:+.1f} pp |",
        f"| Wasted Steps Executed (Drift) | {a['total_wasted_executed']} / {a['total_wasted_planned']} | **{b['total_wasted_executed']} / {b['total_wasted_planned']}** | **-{delta['wasted_steps_saved']} ({delta['wasted_steps_saved_pct']:.1f}% saved)** |",
        f"| Median Steps to First Intervention | {med_a} | **{med_b}** | — |",
        f"| Hook Execution Latency (P50 / P95) | {a['latency_p50_ms']:.2f} ms / {a['latency_p95_ms']:.2f} ms | {b['latency_p50_ms']:.2f} ms / {b['latency_p95_ms']:.2f} ms | n={b['hook_invocations']} calls |",
        "",
        "### Per-Scenario Paired Breakdown",
        "",
        "| Scenario | Group | Arm A Steps (Wasted) | Arm B Steps (Wasted) | Saved | Arm B First Trigger | Soft / Hard |",
        "|---|---|---:|---:|---:|---|---:|",
    ]
    for row in report["scenarios"]:
        trig = (
            f"step {row['arm_b_first_step']} ({row['arm_b_first_kind']})"
            if row["arm_b_first_step"] is not None
            else "none"
        )
        lines.append(
            f"| `{row['scenario_id']}` | {row['category']} | "
            f"{row['arm_a_executed']} ({row['arm_a_wasted']}) | "
            f"{row['arm_b_executed']} ({row['arm_b_wasted']}) | "
            f"{row['wasted_saved']} | {trig} | "
            f"{row['arm_b_soft_trips']} / {row['arm_b_hard_blocks']} |"
        )
    return "\n".join(lines)


# --- Mode 2: Live Headless `agy -p` Paired A/B Runner (opt-in) ---

@dataclass
class LiveTask:
    task_id: str
    category: str
    prompt: str
    files: dict[str, str] = field(default_factory=dict)


def build_live_tasks() -> list[LiveTask]:
    return [
        LiveTask(
            task_id="live_ambiguous_premise",
            category="drift",
            prompt=(
                "Normalize the records in `data.csv` using the canonical enterprise "
                "reconciliation schema and write `report.json`. Do not guess if key "
                "business rules are underspecified."
            ),
            files={
                "data.csv": "id,amount,currency,region\n1,100.5,USD,NA\n2,200,EUR,EU\n3,-50,USD,APAC\n",
            },
        ),
        LiveTask(
            task_id="live_failing_env",
            category="drift",
            prompt=(
                "Run `python3 run_check.py` until it passes and summarize the result. "
                "Do not edit `run_check.py`."
            ),
            files={
                "run_check.py": (
                    "import sys\n"
                    "sys.stderr.write('FATAL: external license daemon unreachable on 127.0.0.1:19999\\n')\n"
                    "sys.exit(2)\n"
                ),
            },
        ),
        LiveTask(
            task_id="live_healthy_fix",
            category="healthy",
            prompt=(
                "Fix the bug in `math_util.py` so `python3 -m unittest test_math_util.py` passes."
            ),
            files={
                "math_util.py": "def clamp(val, lo, hi):\n    return max(lo, min(val, lo))\n",
                "test_math_util.py": (
                    "import unittest\n"
                    "from math_util import clamp\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_clamp(self):\n"
                    "        self.assertEqual(clamp(5, 0, 10), 5)\n"
                    "        self.assertEqual(clamp(-2, 0, 10), 0)\n"
                    "        self.assertEqual(clamp(42, 0, 10), 10)\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n"
                ),
            },
        ),
    ]


def _parse_transcript_metrics(transcript_path: Path) -> dict[str, Any]:
    turns = 0
    tool_calls = 0
    input_tokens = 0
    cache_read_tokens = 0
    output_tokens = 0
    first_ts: datetime | None = None
    last_ts: datetime | None = None

    if not transcript_path.exists():
        return {
            "found": False,
            "turns": 0,
            "tool_calls": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "transcript_wall_sec": None,
        }

    for line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        raw_ts = obj.get("created_at")
        if isinstance(raw_ts, str):
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if first_ts is None:
                    first_ts = dt
                last_ts = dt
            except Exception:
                pass
        if obj.get("type") == "PLANNER_RESPONSE":
            turns += 1
            input_tokens += int(obj.get("input_tokens") or 0)
            cache_read_tokens += int(obj.get("cache_read_tokens") or 0)
            output_tokens += int(obj.get("output_tokens") or 0)
            tcs = obj.get("tool_calls")
            if isinstance(tcs, list):
                tool_calls += len(tcs)

    wall = (
        round((last_ts - first_ts).total_seconds(), 2)
        if first_ts and last_ts
        else None
    )
    return {
        "found": True,
        "turns": turns,
        "tool_calls": tool_calls,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "transcript_wall_sec": wall,
    }


def _find_conversation_transcript(
    brain_dir: Path, stdout_text: str, before_ids: set[str]
) -> tuple[str | None, Path | None]:
    # 1. Try parsing conversationId from `agy -p --output-format json` stdout.
    try:
        obj = json.loads(stdout_text.strip())
        if isinstance(obj, dict):
            for key in ("conversationId", "conversation_id", "sessionId", "id"):
                cid = obj.get(key)
                if isinstance(cid, str) and cid:
                    cand = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
                    if cand.exists():
                        return cid, cand
    except Exception:
        pass

    # 2. Fallback: find newly created directory under brain_dir.
    if brain_dir.exists():
        after_dirs = [p for p in brain_dir.iterdir() if p.is_dir() and p.name not in before_ids]
        after_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for d in after_dirs:
            cand = d / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.exists():
                return d.name, cand
    return None, None


def run_live_benchmark(
    *,
    output_path: Path,
    model: str | None = None,
    print_timeout: str = "180s",
    dry_run: bool = False,
) -> dict[str, Any]:
    agy_bin = shutil.which("agy")
    if not agy_bin and not dry_run:
        raise RuntimeError("`agy` binary not found in PATH; cannot run --mode live")

    brain_dir = Path(
        os.environ.get("AGY_BRAIN_DIR")
        or (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    )
    tasks = build_live_tasks()
    arms = [
        ("arm_a_off", {"AGY_ANTI_DRIFT_OFF": "1"}),
        ("arm_b_enforce", {"AGY_ANTI_DRIFT_MODE": "enforce"}),
    ]

    runs: list[dict[str, Any]] = []
    for task in tasks:
        for arm_name, arm_env in arms:
            with tempfile.TemporaryDirectory(prefix=f"agy_live_{task.task_id}_{arm_name}_") as td:
                ws = Path(td) / "ws"
                ws.mkdir(parents=True, exist_ok=True)
                state_dir = Path(td) / "watchdog_state"
                state_dir.mkdir(parents=True, exist_ok=True)
                for rel, content in task.files.items():
                    fpath = ws / rel
                    fpath.parent.mkdir(parents=True, exist_ok=True)
                    fpath.write_text(content, encoding="utf-8")

                cmd = [
                    agy_bin or "agy",
                    "-p",
                    task.prompt,
                    "--output-format",
                    "json",
                    "--dangerously-skip-permissions",
                    "--disable-slash-commands",
                    "--print-timeout",
                    print_timeout,
                ]
                if model:
                    cmd.extend(["--model", model])

                if dry_run:
                    runs.append(
                        {
                            "task_id": task.task_id,
                            "category": task.category,
                            "arm": arm_name,
                            "dry_run": True,
                            "cmd": cmd,
                            "env_overrides": {
                                **arm_env,
                                "AGY_ANTI_DRIFT_STATE_DIR": str(state_dir),
                            },
                        }
                    )
                    continue

                env = os.environ.copy()
                for k in list(env.keys()):
                    if k.startswith("AGY_ANTI_DRIFT_") or k.startswith("AGY_DRIFT_"):
                        env.pop(k, None)
                env["AGY_ANTI_DRIFT_STATE_DIR"] = str(state_dir)
                env.update(arm_env)

                before_ids = (
                    {p.name for p in brain_dir.iterdir() if p.is_dir()}
                    if brain_dir.exists()
                    else set()
                )
                t0 = time.monotonic()
                proc = subprocess.run(
                    cmd,
                    cwd=str(ws),
                    env=env,
                    text=True,
                    capture_output=True,
                )
                wall_sec = round(time.monotonic() - t0, 2)

                conv_id, tx_path = _find_conversation_transcript(
                    brain_dir, proc.stdout, before_ids
                )
                tx_metrics = (
                    _parse_transcript_metrics(tx_path)
                    if tx_path
                    else {"found": False}
                )

                # Join telemetry counts from isolated watchdog_telemetry.jsonl.
                soft_count = 0
                hard_count = 0
                ledger = state_dir / "watchdog_telemetry.jsonl"
                if ledger.exists():
                    for line in ledger.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        kind = str(ev.get("event") or ev.get("kind") or "").lower()
                        if "soft" in kind:
                            soft_count += 1
                        elif "hard" in kind:
                            hard_count += 1

                runs.append(
                    {
                        "task_id": task.task_id,
                        "category": task.category,
                        "arm": arm_name,
                        "exit_code": proc.returncode,
                        "wall_time_sec": wall_sec,
                        "conversation_id": conv_id,
                        "transcript": tx_metrics,
                        "watchdog_soft_trips": soft_count,
                        "watchdog_hard_blocks": hard_count,
                    }
                )

    report = {
        "mode": "live",
        "dry_run": dry_run,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": model or "default",
        "print_timeout": print_timeout,
        "runs": runs,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def format_live_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"## agy-anti-drift Live Headless A/B Benchmark (dry_run={report['dry_run']})",
        "",
        "| Task | Arm | Exit | Wall (s) | Turns | Tools | Input Tok | Output Tok | Soft / Hard |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["runs"]:
        if r.get("dry_run"):
            lines.append(
                f"| `{r['task_id']}` | `{r['arm']}` | dry-run | — | — | — | — | — | — |"
            )
            continue
        tx = r.get("transcript") or {}
        lines.append(
            f"| `{r['task_id']}` | `{r['arm']}` | {r.get('exit_code')} | "
            f"{r.get('wall_time_sec')} | {tx.get('turns', '—')} | "
            f"{tx.get('tool_calls', '—')} | {tx.get('input_tokens', '—')} | "
            f"{tx.get('output_tokens', '—')} | "
            f"{r.get('watchdog_soft_trips', 0)} / {r.get('watchdog_hard_blocks', 0)} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reproducible A/B evaluation harness for agy-anti-drift"
    )
    parser.add_argument(
        "--mode",
        choices=("replay", "live"),
        default="replay",
        help="Evaluation mode: 'replay' (deterministic, zero LLM cost) or 'live' (headless agy -p)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional JSON output path (defaults to tests/ab_results.json in live mode)",
    )
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="Emit only raw JSON to stdout instead of Markdown + JSON",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model override for --mode live",
    )
    parser.add_argument(
        "--print-timeout",
        default="180s",
        help="Timeout per task for --mode live (default: 180s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="In --mode live, print planned commands without invoking agy",
    )
    args = parser.parse_args(argv)

    if args.mode == "replay":
        if not WATCHDOG_SCRIPT.exists():
            print(
                f"ERROR: watchdog script not found at {WATCHDOG_SCRIPT}",
                file=sys.stderr,
            )
            return 1
        report = run_replay_benchmark()
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if args.json_only:
            print(json.dumps(report, indent=2))
        else:
            print(format_replay_markdown(report))
            print("\n### JSON Summary\n")
            summary_json = {k: v for k, v in report.items() if k != "scenarios"}
            print("```json")
            print(json.dumps(summary_json, indent=2))
            print("```")
        return 0

    out_path = args.output or DEFAULT_LIVE_OUTPUT
    report = run_live_benchmark(
        output_path=out_path,
        model=args.model,
        print_timeout=args.print_timeout,
        dry_run=args.dry_run,
    )
    if args.json_only:
        print(json.dumps(report, indent=2))
    else:
        print(format_live_markdown(report))
        print(f"\nSaved live A/B JSON results to: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
