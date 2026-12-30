#!/usr/bin/env python3
"""Unit tests for agy-anti-drift watchdog and statusline hooks.

Run via:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG_SCRIPT = REPO_ROOT / "scripts" / "watchdog.py"
STATUSLINE_SCRIPT = REPO_ROOT / "scripts" / "statusline.py"

VALID_PRE_TOOL_KEYS = {"decision", "reason", "permissionOverrides", "overwrite"}
VALID_PRE_TOOL_DECISIONS = {
    "allow",
    "deny",
    "ask",
    "force_ask",
    "auto_approve",
    "deny_unless_prior_grant",
}
VALID_POST_TOOL_KEYS = {"overwriteResult"}
VALID_PRE_INVOCATION_KEYS = {"injectSteps", "terminationBehavior"}
VALID_TERMINATION_BEHAVIORS = {"", "terminate"}
VALID_INJECT_STEP_KEYS = {"systemMessage", "userMessage", "errorMessage"}

ESCAPE_HATCH_TOOLS = [
    "read_file",
    "send_message",
    "ask_question",
    "update_steps",
    "post_message",
    "read_board",
    "swarm_wait",
    "manage_task",
    "manage_subagents",
    "mcp_agy-fast_fast_batch_search",
    "mcp_agy-fast_fast_quick_outline",
    "mcp_agy-fast_fast_read_slices",
]


def assert_strict_protojson(
    testcase: unittest.TestCase, hook_subcmd: str, payload: Any
) -> dict[str, Any]:
    """Validate strict AGY camelCase protojson schema per docs/hooks.md."""
    testcase.assertIsInstance(
        payload, dict, f"{hook_subcmd} stdout must be a JSON object, got {type(payload)}"
    )

    # Disallow snake_case top-level keys or invalid Claude-Code-style keys.
    for key in payload:
        testcase.assertNotIn(
            "_",
            key,
            f"{hook_subcmd} emitted non-camelCase top-level key {key!r}",
        )
        testcase.assertNotEqual(
            key,
            "additionalContext",
            f"{hook_subcmd} emitted invalid AGY key 'additionalContext'",
        )

    if hook_subcmd == "post-tool":
        unknown = set(payload.keys()) - VALID_POST_TOOL_KEYS
        testcase.assertFalse(
            unknown, f"post-tool emitted unknown keys: {sorted(unknown)}"
        )
        # Our watchdog must NEVER overwrite real tool output.
        testcase.assertNotIn(
            "overwriteResult",
            payload,
            "post-tool must NEVER emit overwriteResult",
        )
        testcase.assertEqual(payload, {}, "post-tool must always emit {}")

    elif hook_subcmd == "pre-invocation":
        unknown = set(payload.keys()) - VALID_PRE_INVOCATION_KEYS
        testcase.assertFalse(
            unknown, f"pre-invocation emitted unknown keys: {sorted(unknown)}"
        )
        if "terminationBehavior" in payload:
            testcase.assertIn(
                payload["terminationBehavior"],
                VALID_TERMINATION_BEHAVIORS,
                f"invalid terminationBehavior: {payload['terminationBehavior']!r}",
            )
        if "injectSteps" in payload:
            steps = payload["injectSteps"]
            testcase.assertIsInstance(steps, list, "injectSteps must be a list")
            for idx, step in enumerate(steps):
                testcase.assertIsInstance(step, dict, f"injectSteps[{idx}] must be dict")
                step_keys = set(step.keys())
                testcase.assertTrue(
                    step_keys and step_keys.issubset(VALID_INJECT_STEP_KEYS),
                    f"injectSteps[{idx}] invalid keys: {sorted(step_keys)}",
                )
                if "systemMessage" in step:
                    sm = step["systemMessage"]
                    testcase.assertIsInstance(
                        sm,
                        dict,
                        "systemMessage step must be a nested object, not a plain string",
                    )
                    testcase.assertIn(
                        "systemMessage",
                        sm,
                        "systemMessage object must contain 'systemMessage' string",
                    )
                    testcase.assertIsInstance(sm["systemMessage"], str)
                    if "metadata" in sm:
                        testcase.assertIsInstance(sm["metadata"], dict)
                        if "user_markdown" in sm["metadata"]:
                            testcase.assertIsInstance(
                                sm["metadata"]["user_markdown"], str
                            )
                if "userMessage" in step:
                    testcase.assertIsInstance(step["userMessage"], str)
                if "errorMessage" in step:
                    em = step["errorMessage"]
                    testcase.assertIsInstance(em, dict)
                    testcase.assertIsInstance(em.get("userMessage"), str)

    elif hook_subcmd == "pre-tool":
        unknown = set(payload.keys()) - VALID_PRE_TOOL_KEYS
        testcase.assertFalse(
            unknown, f"pre-tool emitted unknown keys: {sorted(unknown)}"
        )
        if "decision" in payload:
            testcase.assertIn(
                payload["decision"],
                VALID_PRE_TOOL_DECISIONS,
                f"invalid pre-tool decision: {payload['decision']!r}",
            )
        if "reason" in payload:
            testcase.assertIsInstance(payload["reason"], str)
        if "permissionOverrides" in payload:
            testcase.assertIsInstance(payload["permissionOverrides"], list)
        if "overwrite" in payload:
            testcase.assertIsInstance(payload["overwrite"], dict)
    else:
        testcase.fail(f"Unknown hook subcommand for schema check: {hook_subcmd}")

    return payload


class WatchdogTestBase(unittest.TestCase):
    """Shared harness running watchdog.py and statusline.py in isolated temp dirs."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agy_anti_drift_test_")
        self.tmp_path = Path(self.tmp.name)
        self.state_dir = self.tmp_path / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.transcript_path = self.tmp_path / "transcript.jsonl"
        self.conv_id = "conv-test-0001"
        self._step_idx = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        # Strip any ambient anti-drift overrides from host shell.
        for k in list(env.keys()):
            if k.startswith("AGY_ANTI_DRIFT_") or k.startswith("AGY_DRIFT_"):
                env.pop(k, None)
        env["AGY_ANTI_DRIFT_STATE_DIR"] = str(self.state_dir)
        env["AGY_ANTI_DRIFT_MODE"] = "enforce"
        if extra:
            env.update(extra)
        return env

    def run_watchdog(
        self,
        subcmd: str,
        stdin_obj: Any = None,
        *,
        raw_stdin: str | None = None,
        env_extra: dict[str, str] | None = None,
        validate_schema: bool = True,
    ) -> tuple[int, dict[str, Any], str]:
        stdin_text = (
            raw_stdin
            if raw_stdin is not None
            else json.dumps(stdin_obj if stdin_obj is not None else {})
        )
        proc = subprocess.run(
            [sys.executable, str(WATCHDOG_SCRIPT), subcmd],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=self.base_env(env_extra),
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"watchdog {subcmd} must always exit 0, got {proc.returncode}; stderr={proc.stderr!r}",
        )
        stdout = proc.stdout.strip()
        self.assertTrue(
            stdout,
            f"watchdog {subcmd} produced empty stdout; stderr={proc.stderr!r}",
        )
        parsed = json.loads(stdout)
        if validate_schema and subcmd in ("post-tool", "pre-invocation", "pre-tool"):
            assert_strict_protojson(self, subcmd, parsed)
        return proc.returncode, parsed, proc.stderr

    def post_tool(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        *,
        error: str | None = None,
        conv_id: str | None = None,
        transcript_path: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._step_idx += 1
        payload: dict[str, Any] = {
            "conversationId": conv_id or self.conv_id,
            "hookEventName": "PostToolUse",
            "stepIdx": self._step_idx,
            "transcriptPath": (
                str(self.transcript_path) if transcript_path is None else transcript_path
            ),
            "toolCall": {
                "id": f"toolu_{self._step_idx:04d}",
                "name": tool,
                "args": args or {},
            },
        }
        if error:
            payload["error"] = error
        _, out, _ = self.run_watchdog("post-tool", payload, env_extra=env_extra)
        return out

    def pre_invocation(
        self,
        invocation_num: int = 1,
        *,
        conv_id: str | None = None,
        transcript_path: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "conversationId": conv_id or self.conv_id,
            "hookEventName": "PreInvocation",
            "invocationNum": invocation_num,
            "initialNumSteps": self._step_idx,
            "transcriptPath": (
                str(self.transcript_path) if transcript_path is None else transcript_path
            ),
        }
        _, out, _ = self.run_watchdog("pre-invocation", payload, env_extra=env_extra)
        return out

    def pre_tool(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        *,
        conv_id: str | None = None,
        transcript_path: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._step_idx += 1
        payload = {
            "conversationId": conv_id or self.conv_id,
            "hookEventName": "PreToolUse",
            "stepIdx": self._step_idx,
            "transcriptPath": (
                str(self.transcript_path) if transcript_path is None else transcript_path
            ),
            "toolCall": {
                "id": f"toolu_{self._step_idx:04d}",
                "name": tool,
                "args": args or {},
            },
        }
        _, out, _ = self.run_watchdog("pre-tool", payload, env_extra=env_extra)
        return out

    def session_file(self, conv_id: str | None = None) -> Path:
        cid = conv_id or self.conv_id
        return self.state_dir / "sessions" / f"{cid}.json"

    def read_session(self, conv_id: str | None = None) -> dict[str, Any]:
        p = self.session_file(conv_id)
        return json.loads(p.read_text(encoding="utf-8"))

    def write_session(self, data: dict[str, Any], conv_id: str | None = None) -> None:
        p = self.session_file(conv_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def read_telemetry(self) -> list[dict[str, Any]]:
        ledger = self.state_dir / "watchdog_telemetry.jsonl"
        if not ledger.exists():
            return []
        rows = []
        for line in ledger.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows

    def append_visible_transcript(
        self, text: str, *, offset_sec: float = 0.0
    ) -> None:
        ts = datetime.now(timezone.utc) + timedelta(seconds=offset_sec)
        rec = {
            "step_index": self._step_idx + 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "model": "gemini-4-neon-high",
            "input_tokens": 5000,
            "cache_read_tokens": 2000,
            "output_tokens": 120,
            "content": text,
            "truncated_fields": [],
        }
        with self.transcript_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")


class TestProtoJsonAndFailOpen(WatchdogTestBase):
    """Strict AGY camelCase protojson compliance and fail-open resilience."""

    def test_clean_hooks_emit_strict_protojson_and_exit_zero(self) -> None:
        self.assertEqual(self.post_tool("read_file", {"Path": "/tmp/a.py"}), {})
        self.assertEqual(self.pre_invocation(invocation_num=0), {})
        self.assertEqual(self.pre_invocation(invocation_num=1), {})
        out = self.pre_tool("read_file", {"Path": "/tmp/a.py"})
        self.assertNotEqual(out.get("decision"), "deny")

    def test_fail_open_on_empty_and_malformed_stdin(self) -> None:
        for subcmd in ("post-tool", "pre-invocation", "pre-tool"):
            for bad in ("", "   ", "{not valid json", "[]", "null", "123", '"hello"'):
                with self.subTest(subcmd=subcmd, raw=bad):
                    rc, out, _ = self.run_watchdog(subcmd, raw_stdin=bad)
                    self.assertEqual(rc, 0)
                    self.assertEqual(out, {})

    def test_fail_open_on_missing_transcript_and_corrupted_state(self) -> None:
        missing_tx = str(self.tmp_path / "does_not_exist" / "transcript.jsonl")
        self.assertEqual(
            self.post_tool("run_command", {"CommandLine": "ls"}, transcript_path=missing_tx),
            {},
        )
        # Corrupt session JSON on disk.
        self.session_file().write_text("{corrupt json", encoding="utf-8")
        self.assertEqual(
            self.post_tool("run_command", {"CommandLine": "pwd"}, transcript_path=missing_tx),
            {},
        )
        self.assertEqual(
            self.pre_invocation(invocation_num=1, transcript_path=missing_tx), {}
        )
        out = self.pre_tool("run_command", {"CommandLine": "pwd"}, transcript_path=missing_tx)
        self.assertNotEqual(out.get("decision"), "deny")

    def test_fail_open_on_unwritable_state_dir(self) -> None:
        blocker_file = self.tmp_path / "not_a_dir"
        blocker_file.write_text("file-blocking-dir", encoding="utf-8")
        env = {"AGY_ANTI_DRIFT_STATE_DIR": str(blocker_file)}
        for subcmd in ("post-tool", "pre-invocation", "pre-tool"):
            with self.subTest(subcmd=subcmd):
                rc, out, _ = self.run_watchdog(
                    subcmd,
                    {
                        "conversationId": "conv-unwritable",
                        "invocationNum": 2,
                        "toolCall": {"id": "t1", "name": "run_command", "args": {}},
                    },
                    env_extra=env,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(out, {})


class TestTurnZeroAndSoftTrip(WatchdogTestBase):
    """Turn-0 non-collision, soft triggers, debounce window, and visible reset."""

    def test_invocation_num_zero_never_injects_even_when_tripped(self) -> None:
        # Drive past soft tools threshold (8) AND consecutive error threshold (2).
        for i in range(9):
            self.post_tool(
                "run_command",
                {"CommandLine": f"cmd_{i}"},
                error="boom" if i >= 7 else None,
            )
        # invocationNum == 0 MUST NEVER inject (prevents collision with unslop-zh/claude-note/agy-fast).
        out_turn0 = self.pre_invocation(invocation_num=0)
        self.assertEqual(out_turn0, {}, "invocationNum==0 must NEVER inject")

        # invocationNum == 1 on the exact same tripped state MUST inject.
        out_turn1 = self.pre_invocation(invocation_num=1)
        self.assertIn("injectSteps", out_turn1)
        self.assertGreaterEqual(len(out_turn1["injectSteps"]), 1)
        sm = out_turn1["injectSteps"][0]["systemMessage"]
        self.assertIn("agy-anti-drift", sm["systemMessage"].lower())
        self.assertIn("metadata", sm)
        self.assertIn("user_markdown", sm["metadata"])
        self.assertTrue(sm["metadata"]["user_markdown"].strip())

    def test_invocation_num_zero_resets_afk_silence_gap_on_new_user_turn(self) -> None:
        """Start of a new user turn (invocationNum==0) resets AFK silence clock and silent tool counter."""
        # Turn 1 ran tools and finished ~1 hour ago (user then stepped away AFK).
        for i in range(3):
            self.post_tool("read_file", {"Path": f"/tmp/prev_{i}.py"})
        self.append_visible_transcript("Finished previous turn.", offset_sec=-3651.0)
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 3651.0
        state["tools_since_visible"] = 3
        self.write_session(state)

        # Turn 2 begins: PreInvocation(invocationNum=0) must return {} and reset silence state.
        before_reset = time.time()
        self.assertEqual(self.pre_invocation(invocation_num=0), {})
        after = self.read_session()
        self.assertEqual(
            after["tools_since_visible"],
            0,
            f"tools_since_visible must reset to 0 on new user turn, got {after['tools_since_visible']}",
        )
        self.assertGreaterEqual(
            after["last_visible_ts"],
            before_reset - 1.0,
            f"last_visible_ts must reset to ~now on new user turn, got {after['last_visible_ts']}",
        )

        # Subsequent tools in Turn 2 must NOT inherit the 3651s AFK gap as a false silence nudge.
        self.post_tool("read_file", {"Path": "/tmp/new_turn_1.py"})
        self.post_tool("read_file", {"Path": "/tmp/new_turn_2.py"})
        self.assertEqual(
            self.pre_invocation(invocation_num=1),
            {},
            "Human AFK gap between user turns must not trigger a false silent nudge on Turn 2",
        )

    def test_custom_threshold_env_overrides(self) -> None:
        env = {"AGY_DRIFT_SOFT_TOOLS": "3", "AGY_DRIFT_HARD_REPEATS": "3"}
        for i in range(2):
            self.post_tool("run_command", {"CommandLine": "echo same"}, env_extra=env)
        self.assertEqual(self.pre_invocation(invocation_num=1, env_extra=env), {})
        # 3rd identical incoming call hits AGY_DRIFT_HARD_REPEATS=3
        self.assertEqual(
            self.pre_tool("run_command", {"CommandLine": "echo same"}, env_extra=env).get("decision"),
            "deny",
        )
        # 3rd tool hits AGY_DRIFT_SOFT_TOOLS=3
        self.post_tool("run_command", {"CommandLine": "echo other"}, env_extra=env)
        out = self.pre_invocation(invocation_num=2, env_extra=env)
        self.assertIn("injectSteps", out)

    def test_soft_trip_tools_since_visible_threshold(self) -> None:
        for i in range(7):
            self.post_tool("read_file", {"Path": f"/tmp/f{i}.py"})
        self.assertEqual(
            self.pre_invocation(invocation_num=1),
            {},
            "7 tools should not trip default threshold of 8",
        )
        self.post_tool("read_file", {"Path": "/tmp/f7.py"})
        out = self.pre_invocation(invocation_num=2)
        self.assertIn("injectSteps", out, "8 tools must trigger soft trip")
        telemetry = self.read_telemetry()
        self.assertTrue(
            any(ev.get("event") == "soft_trip" or ev.get("kind") == "soft_trip" or "soft" in str(ev).lower() for ev in telemetry),
            f"Expected soft_trip in telemetry, got {telemetry}",
        )

    def test_soft_trip_silent_duration_requires_at_least_two_tools(self) -> None:
        # 1 tool + 200s silence -> must NOT trip (protects single long build / async wait).
        self.post_tool("run_command", {"CommandLine": "cargo build"})
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 200.0
        self.write_session(state)
        self.assertEqual(
            self.pre_invocation(invocation_num=1),
            {},
            "Silent >= 150s with only 1 tool must NOT trip",
        )

        # 2nd tool with >= 150s silence -> MUST soft-trip.
        self.post_tool("run_command", {"CommandLine": "cargo test"})
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 200.0
        self.write_session(state)
        out = self.pre_invocation(invocation_num=2)
        self.assertIn(
            "injectSteps", out, "Silent >= 150s with tools_since_visible >= 2 must trip"
        )

    def test_soft_trip_consecutive_errors_trigger(self) -> None:
        self.post_tool("run_command", {"CommandLine": "make a"}, error="exit status 1: fail")
        self.assertEqual(self.pre_invocation(invocation_num=1), {})
        self.post_tool("run_command", {"CommandLine": "make b"}, error="exit status 1: fail")
        out = self.pre_invocation(invocation_num=2)
        self.assertIn("injectSteps", out, "2 consecutive errors must trigger soft trip")

    def test_soft_trip_debounce_window_and_min_new_tools(self) -> None:
        for i in range(8):
            self.post_tool("read_file", {"Path": f"/tmp/d{i}.py"})
        first = self.pre_invocation(invocation_num=1)
        self.assertIn("injectSteps", first)

        # Immediately after: debounced (neither time nor 3 new tools satisfied).
        self.assertEqual(self.pre_invocation(invocation_num=2), {})

        # Even if >= 120s elapsed, fewer than 3 new tools -> still debounced.
        self.post_tool("read_file", {"Path": "/tmp/d8.py"})
        self.post_tool("read_file", {"Path": "/tmp/d9.py"})
        state = self.read_session()
        state["last_nudge_ts"] = time.time() - 180.0
        self.write_session(state)
        self.assertEqual(
            self.pre_invocation(invocation_num=3),
            {},
            "Fewer than 3 new tools since last nudge must remain debounced",
        )

        # 3rd new tool + time elapsed >= debounce -> fires again!
        self.post_tool("read_file", {"Path": "/tmp/d10.py"})
        state = self.read_session()
        state["last_nudge_ts"] = time.time() - 180.0
        self.write_session(state)
        second = self.pre_invocation(invocation_num=4)
        self.assertIn(
            "injectSteps",
            second,
            "Soft trip should re-fire after debounce window AND >= 3 new tools",
        )

    def test_reset_when_transcript_shows_new_visible_assistant_text(self) -> None:
        # Accumulate 7 silent tools and backdate last_visible_ts to ensure transcript is newer.
        for i in range(7):
            self.post_tool("read_file", {"Path": f"/tmp/r{i}.py"})
        state = self.read_session()
        state["last_visible_ts"] = time.time() - 300.0
        self.write_session(state)

        # Assistant emits visible progress update to transcript.jsonl (timestamp = now + 2s).
        self.append_visible_transcript(
            "Progress update: inspected 7 modules, starting focused edit next.",
            offset_sec=2.0,
        )

        # Next post-tool sees the newer visible assistant message and resets silence/tool counter.
        self.post_tool("read_file", {"Path": "/tmp/r7.py"})
        after = self.read_session()
        self.assertLessEqual(
            after["tools_since_visible"],
            1,
            f"tools_since_visible should reset on visible assistant text, got {after['tools_since_visible']}",
        )
        self.assertEqual(
            self.pre_invocation(invocation_num=2),
            {},
            "Should NOT soft-trip after visible assistant message reset",
        )


class TestHardLoopBreakersAndSafety(WatchdogTestBase):
    """OpenHands hard-trip signatures, TDD false-positive immunity, and escape hatch."""

    def test_hard_trip_three_identical_errors(self) -> None:
        err = "ModuleNotFoundError: No module named 'nonexistent_pkg'"
        self.post_tool("run_command", {"CommandLine": "python3 run.py"}, error=err)
        self.post_tool("run_command", {"CommandLine": "python3 run.py"}, error=err)
        # After 2 identical errors: hard breaker must NOT deny yet.
        before = self.pre_tool("run_command", {"CommandLine": "python3 run.py"})
        self.assertNotEqual(before.get("decision"), "deny")

        # 3rd identical error trips hard breaker.
        self.post_tool("run_command", {"CommandLine": "python3 run.py"}, error=err)
        denied = self.pre_tool("run_command", {"CommandLine": "python3 run.py"})
        self.assertEqual(denied.get("decision"), "deny")
        self.assertIn("agy-anti-drift", denied.get("reason", "").lower())

    def test_hard_trip_four_identical_tool_args_repeats(self) -> None:
        args = {"CommandLine": "pytest tests/test_core.py -k test_parse"}
        # 1st and 2nd executions recorded -> 3rd incoming pre-tool is still allowed (< 4).
        for _ in range(2):
            self.post_tool("run_command", args)
        third_pre = self.pre_tool("run_command", args)
        self.assertNotEqual(third_pre.get("decision"), "deny")

        # 3rd execution recorded -> 4th identical incoming pre-tool trips the 4x hard breaker.
        self.post_tool("run_command", args)
        fourth_denied = self.pre_tool("run_command", args)
        self.assertEqual(fourth_denied.get("decision"), "deny")
        self.assertIn("agy-anti-drift", fourth_denied.get("reason", "").lower())

    def test_hard_trip_six_ab_ping_pong(self) -> None:
        call_a = ("edit_file", {"Path": "/tmp/x.py", "Target": "a = 1", "Replacement": "a = 2"})
        call_b = ("edit_file", {"Path": "/tmp/x.py", "Target": "a = 2", "Replacement": "a = 1"})
        call_c = ("edit_file", {"Path": "/tmp/y.py", "Target": "b = 1", "Replacement": "b = 2"})
        # 4 alternating calls (A, B, A, B) -> 5th incoming call (A) is still allowed (< 6).
        for tool, args in (call_a, call_b, call_a, call_b):
            self.post_tool(tool, args)
        fifth_pre = self.pre_tool(call_a[0], call_a[1])
        self.assertNotEqual(fifth_pre.get("decision"), "deny")

        # 5th call (A) recorded -> breaking pattern with C is allowed, while 6th call (B) is denied.
        self.post_tool(call_a[0], call_a[1])
        break_pattern = self.pre_tool(call_c[0], call_c[1])
        self.assertNotEqual(break_pattern.get("decision"), "deny")

        sixth_denied = self.pre_tool(call_b[0], call_b[1])
        self.assertEqual(sixth_denied.get("decision"), "deny")
        self.assertIn("agy-anti-drift", sixth_denied.get("reason", "").lower())

    def test_hard_trip_error_normalization_ignores_timestamps_hex_and_durations(self) -> None:
        errs = [
            "2026-12-30T07:01:01Z ERROR at 0x7f00deadbeef failed in 12.4ms: ECONNREFUSED",
            "2026-12-30T07:01:09Z ERROR at 0x7f00cafebabe failed in 38.9ms: ECONNREFUSED",
            "2026-12-30T07:01:18Z ERROR at 0x7f0012345678 failed in 104.2ms: ECONNREFUSED",
        ]
        for e in errs:
            self.post_tool("run_command", {"CommandLine": "curl http://127.0.0.1:9999"}, error=e)
        denied = self.pre_tool("run_command", {"CommandLine": "curl http://127.0.0.1:9999"})
        self.assertEqual(denied.get("decision"), "deny")

    def test_false_positive_immunity_green_tdd_refactoring_loop(self) -> None:
        """Repeated edit_file -> passing pytest refactoring cycles MUST NOT hard-deny."""
        for idx in range(5):
            edit_args = {
                "Path": "src/util.py",
                "Target": f"v = {idx}",
                "Replacement": f"v = {idx + 1}",
            }
            self.assertNotEqual(self.pre_tool("edit_file", edit_args).get("decision"), "deny")
            self.post_tool("edit_file", edit_args)
            self.assertNotEqual(
                self.pre_tool("run_command", {"CommandLine": "pytest -q"}).get("decision"),
                "deny",
            )
            self.post_tool("run_command", {"CommandLine": "pytest -q"}, error=None)

    def test_post_hard_trip_allows_pivot_without_lockout(self) -> None:
        """Regression (#27/#28 Fix #2): after 3x identical error deny, pivoting to edit or a new command is allowed."""
        bad_args = {"CommandLine": "python3 broken.py"}
        err = "ModuleNotFoundError: No module named 'missing_dep'"
        for _ in range(3):
            self.post_tool("run_command", bad_args, error=err)

        # Repeating the failing call is denied.
        self.assertEqual(
            self.pre_tool("run_command", bad_args).get("decision"),
            "deny",
        )

        # Pivoting directly to EDIT_TOOLS (without an escape-hatch tool first) MUST NOT be locked out.
        pivot_edit = self.pre_tool(
            "edit_file",
            {"Path": "broken.py", "Target": "import missing_dep", "Replacement": "import json"},
        )
        self.assertNotEqual(
            pivot_edit.get("decision"),
            "deny",
            f"Pivot edit_file wrongly locked out after hard trip: {pivot_edit}",
        )

        # Pivoting to a genuinely different diagnostic command MUST NOT be locked out.
        pivot_cmd = self.pre_tool("run_command", {"CommandLine": "python3 -m pip list"})
        self.assertNotEqual(
            pivot_cmd.get("decision"),
            "deny",
            f"Pivot run_command wrongly locked out after hard trip: {pivot_cmd}",
        )

        # Repeating the original failing call while streak is still unbroken remains denied.
        self.assertEqual(
            self.pre_tool("run_command", bad_args).get("decision"),
            "deny",
        )

    def test_live_tdd_bare_exit_status_1_immune_while_revert_loop_blocked(self) -> None:
        """Regression (#27/#28 Fix #3): distinct edits with bare 'exit status 1' are allowed; revert oscillation is denied."""
        test_args = {"CommandLine": "pytest -q"}
        # Part A: 4 genuine TDD rounds with distinct edits even when AGY only reports bare "exit status 1".
        for idx in range(4):
            edit_args = {
                "Path": "src/service.py",
                "Target": f"step = {idx}",
                "Replacement": f"step = {idx + 1}",
            }
            self.assertNotEqual(
                self.pre_tool("edit_file", edit_args).get("decision"),
                "deny",
                f"Live TDD edit wrongly denied on round {idx}",
            )
            self.post_tool("edit_file", edit_args)
            pre_test = self.pre_tool("run_command", test_args)
            self.assertNotEqual(
                pre_test.get("decision"),
                "deny",
                f"Live TDD pytest with bare 'exit status 1' wrongly denied on round {idx}: {pre_test}",
            )
            self.post_tool("run_command", test_args, error="exit status 1")

        # Part B: revert/oscillation loop (edit A -> test -> edit B -> test -> edit A -> test) IS denied.
        osc_conv = "conv-tdd-oscillation"
        edit_a = {"Path": "src/service.py", "Target": "x = 1", "Replacement": "x = 2"}
        edit_b = {"Path": "src/service.py", "Target": "x = 2", "Replacement": "x = 1"}
        self.post_tool("edit_file", edit_a, conv_id=osc_conv)
        self.post_tool("run_command", test_args, error="exit status 1", conv_id=osc_conv)
        self.post_tool("edit_file", edit_b, conv_id=osc_conv)
        self.post_tool("run_command", test_args, error="exit status 1", conv_id=osc_conv)
        self.post_tool("edit_file", edit_a, conv_id=osc_conv)

        osc_denied = self.pre_tool("run_command", test_args, conv_id=osc_conv)
        self.assertEqual(
            osc_denied.get("decision"),
            "deny",
            f"Revert/oscillation edit<->test loop must still be denied: {osc_denied}",
        )

    def test_false_positive_immunity_legitimate_tdd_loop_changing_errors(self) -> None:
        """edit_file -> run_command(test) repeated with CHANGING error hashes MUST NOT hard-deny."""
        tdd_cycles = [
            (
                {"Path": "src/calc.py", "Target": "return a - b", "Replacement": "return a + b"},
                "AssertionError: expected 10, got 9 at test_add",
            ),
            (
                {"Path": "src/calc.py", "Target": "return a + b", "Replacement": "return a + b + 1"},
                "TypeError: unsupported operand type(s) for +: 'int' and 'NoneType'",
            ),
            (
                {"Path": "src/calc.py", "Target": "b = opts.get('b')", "Replacement": "b = opts.get('b', 0)"},
                "ValueError: negative discount not allowed in test_discount",
            ),
            (
                {"Path": "src/calc.py", "Target": "if d < 0: pass", "Replacement": "if d < 0: raise ValueError"},
                "KeyError: 'currency' missing in test_invoice",
            ),
            (
                {"Path": "src/calc.py", "Target": "out = {}", "Replacement": "out = {'currency': 'USD'}"},
                None,  # tests pass!
            ),
            (
                {"Path": "src/calc.py", "Target": "USD", "Replacement": "EUR"},
                None,  # second green pass after refactor
            ),
        ]
        for idx, (edit_args, test_err) in enumerate(tdd_cycles):
            with self.subTest(cycle=idx):
                pre_edit = self.pre_tool("edit_file", edit_args)
                self.assertNotEqual(
                    pre_edit.get("decision"),
                    "deny",
                    f"Legitimate TDD edit_file wrongly denied on cycle {idx}: {pre_edit}",
                )
                self.post_tool("edit_file", edit_args)

                test_args = {"CommandLine": "pytest -q"}
                pre_test = self.pre_tool("run_command", test_args)
                self.assertNotEqual(
                    pre_test.get("decision"),
                    "deny",
                    f"Legitimate TDD pytest wrongly denied on cycle {idx}: {pre_test}",
                )
                self.post_tool("run_command", test_args, error=test_err)

    def test_escape_hatch_tools_never_denied_even_after_hard_trip(self) -> None:
        # Force hard-trip via 3 identical errors AND 4 identical repeats.
        err = "Fatal: permission denied connecting to daemon"
        bad_args = {"CommandLine": "deploy --prod"}
        for _ in range(4):
            self.post_tool("run_command", bad_args, error=err)

        # Confirm mutating tool IS denied.
        blocked = self.pre_tool("run_command", bad_args)
        self.assertEqual(blocked.get("decision"), "deny")

        # Confirm EVERY read-only / report / recovery escape-hatch tool is NEVER denied.
        for tool in ESCAPE_HATCH_TOOLS:
            with self.subTest(tool=tool):
                out = self.pre_tool(tool, {"Path": "/tmp/any", "Message": "IMPASSE report"})
                self.assertNotEqual(
                    out.get("decision"),
                    "deny",
                    f"Escape-hatch tool {tool!r} was wrongly denied after hard trip: {out}",
                )


class TestModesAndCliHelpers(WatchdogTestBase):
    """AGY_ANTI_DRIFT_MODE=shadow|enforce, AGY_ANTI_DRIFT_OFF=1, status/reset CLI."""

    def test_shadow_mode_records_telemetry_without_injecting_or_denying(self) -> None:
        shadow_env = {"AGY_ANTI_DRIFT_MODE": "shadow"}
        err = "SyntaxError: invalid syntax"
        for _ in range(4):
            self.post_tool(
                "run_command",
                {"CommandLine": "python3 app.py"},
                error=err,
                env_extra=shadow_env,
            )
        # Soft-trip in shadow mode -> {} (no injection).
        out_inv = self.pre_invocation(invocation_num=2, env_extra=shadow_env)
        self.assertEqual(out_inv, {}, "shadow mode must NOT inject on pre-invocation")

        # Hard-trip in shadow mode -> {} (no deny).
        out_tool = self.pre_tool(
            "run_command", {"CommandLine": "python3 app.py"}, env_extra=shadow_env
        )
        self.assertNotEqual(
            out_tool.get("decision"), "deny", "shadow mode must NOT deny on pre-tool"
        )

        # Telemetry MUST record shadow events for A/B comparison.
        events = self.read_telemetry()
        self.assertTrue(
            any(ev.get("mode") == "shadow" for ev in events),
            f"Expected shadow-mode telemetry entries, got: {events}",
        )

    def test_off_flag_is_complete_noop(self) -> None:
        off_env = {"AGY_ANTI_DRIFT_OFF": "1"}
        for _ in range(10):
            self.assertEqual(
                self.post_tool(
                    "run_command",
                    {"CommandLine": "same"},
                    error="same error",
                    env_extra=off_env,
                ),
                {},
            )
        self.assertEqual(self.pre_invocation(invocation_num=3, env_extra=off_env), {})
        self.assertEqual(
            self.pre_tool("run_command", {"CommandLine": "same"}, env_extra=off_env), {}
        )
        self.assertFalse(
            self.session_file().exists(),
            "AGY_ANTI_DRIFT_OFF=1 should not mutate session state",
        )
        self.assertEqual(self.read_telemetry(), [])

    def test_cli_status_and_reset(self) -> None:
        err = "ConnectionRefusedError"
        for _ in range(3):
            self.post_tool("run_command", {"CommandLine": "curl localhost:9"}, error=err)
        self.assertEqual(
            self.pre_tool("run_command", {"CommandLine": "curl localhost:9"}).get("decision"),
            "deny",
        )

        # status subcommand
        proc_status = subprocess.run(
            [sys.executable, str(WATCHDOG_SCRIPT), "status", "--conv", self.conv_id],
            capture_output=True,
            text=True,
            env=self.base_env(),
            timeout=10,
        )
        self.assertEqual(proc_status.returncode, 0, proc_status.stderr)
        self.assertTrue(proc_status.stdout.strip())

        # reset subcommand clears hard-trip state
        proc_reset = subprocess.run(
            [sys.executable, str(WATCHDOG_SCRIPT), "reset", "--conv", self.conv_id],
            capture_output=True,
            text=True,
            env=self.base_env(),
            timeout=10,
        )
        self.assertEqual(proc_reset.returncode, 0, proc_reset.stderr)
        after_reset = self.pre_tool("run_command", {"CommandLine": "curl localhost:9"})
        self.assertNotEqual(after_reset.get("decision"), "deny")


class TestStatusline(WatchdogTestBase):
    """Tests for scripts/statusline.py with synthetic cli-*.log and stdin JSON."""

    def _run_statusline(
        self,
        stdin_text: str,
        fake_home: Path,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.base_env(env_extra)
        env["HOME"] = str(fake_home)
        return subprocess.run(
            [sys.executable, str(STATUSLINE_SCRIPT)],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )

    def test_statusline_warns_on_recent_eof_retry_and_deadline_exceeded(self) -> None:
        fake_home = self.tmp_path / "fake_home"
        log_dir = fake_home / ".gemini" / "antigravity-cli" / "log"
        log_dir.mkdir(parents=True, exist_ok=True)

        now_local = datetime.now()
        glog_ts1 = now_local.strftime("%m%d %H:%M:%S.%f")
        glog_ts2 = (now_local + timedelta(seconds=1)).strftime("%m%d %H:%M:%S.%f")
        log_file = log_dir / f"cli-{now_local.strftime('%Y%m%d_%H%M%S')}.log"
        log_file.write_text(
            "\n".join(
                [
                    f'I{glog_ts1}    3033 machine_generate.go:599] Run: attempt 3 failed (request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF), retrying in 12.22s',
                    f"E{glog_ts2}    3033 machine_generate.go:612] rpc error: code = DeadlineExceeded desc = DEADLINE_EXCEEDED",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Also create an active watchdog session with silence and subagents.
        self.write_session(
            {
                "tool_count": 9,
                "tools_since_visible": 9,
                "last_visible_ts": time.time() - 190.0,
                "last_nudge_ts": 0.0,
                "last_nudge_tool_count": 0,
                "recent_calls": [],
                "consecutive_err_hash": "",
                "consecutive_err_count": 0,
                "soft_trips": 1,
                "hard_trips": 0,
                "updated_ts": time.time(),
            }
        )

        stdin_payload = {
            "conversation_id": self.conv_id,
            "agent_state": "working",
            "model": "gemini-4-neon-high",
            "context_window": {"used_percentage": 42},
            "subagents": [
                {"name": "worker-1", "role": "worker", "status": "running"},
                {"name": "worker-2", "role": "worker", "status": "running"},
            ],
            "terminal_width": 120,
        }
        proc = self._run_statusline(json.dumps(stdin_payload), fake_home)
        self.assertEqual(proc.returncode, 0, f"statusline must exit 0; stderr={proc.stderr!r}")
        out = proc.stdout.strip()
        self.assertTrue(out, "statusline must print a non-empty status line")
        self.assertNotIn("\n", out, "statusline should emit a compact 1-line summary")
        low = out.lower()
        self.assertIn("eof", low, f"Expected EOF warning in statusline output, got: {out!r}")
        self.assertIn("3", out, f"Expected retry attempt #3 in statusline output, got: {out!r}")
        self.assertIn("deadline", low, f"Expected DEADLINE warning in statusline output, got: {out!r}")
        self.assertIn("subagents:2", low, f"Expected subagents:2 in statusline output, got: {out!r}")

    def test_statusline_ignores_stale_logs_and_respects_off_flag(self) -> None:
        fake_home = self.tmp_path / "stale_home"
        log_dir = fake_home / ".gemini" / "antigravity-cli" / "log"
        log_dir.mkdir(parents=True, exist_ok=True)

        old_dt = datetime.now() - timedelta(minutes=20)
        glog_ts = old_dt.strftime("%m%d %H:%M:%S.%f")
        log_file = log_dir / f"cli-{old_dt.strftime('%Y%m%d_%H%M%S')}.log"
        log_file.write_text(
            f'I{glog_ts}    3033 machine_generate.go:599] Run: attempt 4 failed (streamGenerateContent?alt=sse: EOF)\n',
            encoding="utf-8",
        )
        old_epoch = old_dt.timestamp()
        os.utime(log_file, (old_epoch, old_epoch))

        p = self._run_statusline(json.dumps({"conversation_id": "conv-stale"}), fake_home)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("eof", p.stdout.lower(), f"Stale log should not warn: {p.stdout!r}")

        p_off = self._run_statusline(
            json.dumps({"conversation_id": "conv-stale"}),
            fake_home,
            env_extra={"AGY_ANTI_DRIFT_OFF": "1"},
        )
        self.assertEqual(p_off.returncode, 0, p_off.stderr)
        self.assertIn("off", p_off.stdout.lower())

    def test_statusline_warns_on_attempt_1_stream_idle_timeout_and_context_deadline(self) -> None:
        """Regression (#27/#28 Fix #4): attempt-1 stream idle timeout / context deadline exceeded surfaces immediately."""
        now_local = datetime.now()
        glog_ts = now_local.strftime("%m%d %H:%M:%S.%f")

        cases = [
            (
                "combined_idle_and_ctx_deadline",
                f'I{glog_ts}    3033 machine_generate.go:599] Run: attempt 1 failed (stream reading error: stream idle timeout (5m0s): context deadline exceeded), retrying in 4s',
            ),
            (
                "stream_idle_timeout_only",
                f'W{glog_ts}    3033 machine_generate.go:599] Run: attempt 1 failed (stream idle timeout (5m0s))',
            ),
            (
                "context_deadline_exceeded_only",
                f'E{glog_ts}    3033 machine_generate.go:612] rpc failed: context deadline exceeded',
            ),
        ]
        for name, log_line in cases:
            with self.subTest(case=name):
                fake_home = self.tmp_path / f"idle_home_{name}"
                log_dir = fake_home / ".gemini" / "antigravity-cli" / "log"
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = log_dir / f"cli-{now_local.strftime('%Y%m%d_%H%M%S')}.log"
                log_file.write_text(log_line + "\n", encoding="utf-8")

                proc = self._run_statusline(
                    json.dumps({"conversation_id": f"conv-{name}", "agent_state": "working"}),
                    fake_home,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                out = proc.stdout.strip()
                self.assertTrue(out)
                self.assertNotIn("\n", out)
                self.assertIn(
                    "deadline",
                    out.lower(),
                    f"Expected deadline warning for {name}, got: {out!r}",
                )

    def test_statusline_healthy_and_malformed_inputs_always_exit_zero(self) -> None:
        fake_home = self.tmp_path / "empty_home"
        fake_home.mkdir(parents=True, exist_ok=True)

        # Healthy stdin with no cli logs yet
        healthy = json.dumps(
            {
                "conversation_id": "conv-fresh",
                "agent_state": "idle",
                "subagents": [],
            }
        )
        p1 = self._run_statusline(healthy, fake_home)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertTrue(p1.stdout.strip())

        # Malformed stdin -> must still exit 0 (AGY auto-disables after 30 failures)
        for bad in ("", "{broken", "[]"):
            with self.subTest(raw=bad):
                p = self._run_statusline(bad, fake_home)
                self.assertEqual(p.returncode, 0, p.stderr)


class TestABBenchmarkCLI(WatchdogTestBase):
    """Verify ab_benchmark.py structure and live --dry-run CLI contract."""

    def test_live_dry_run_produces_valid_json(self) -> None:
        bench = REPO_ROOT / "tests" / "ab_benchmark.py"
        out_json = self.tmp_path / "ab_dry_run.json"
        proc = subprocess.run(
            [
                sys.executable,
                str(bench),
                "--mode",
                "live",
                "--dry-run",
                "--output",
                str(out_json),
            ],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(data["mode"], "live")
        self.assertTrue(data["dry_run"])
        self.assertEqual(len(data["runs"]), 6)  # 3 micro-tasks x 2 arms


if __name__ == "__main__":
    unittest.main()
