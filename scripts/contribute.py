#!/usr/bin/env python3
"""Privacy-first, opt-in upstream feedback helper for agy-anti-drift.

Subcommands (Python 3.10+ stdlib only):
  - collect [--conv <id>] [--kind false-positive|new-pattern|bug] [--json] [--output <path>]
  - check-pii <file> [--json]
  - file-issue --title <title> --body-file <file> [--label <l> ...] [--confirm] [--dry-run]

Security and privacy guarantees:
  - Never invoked automatically by hooks; always user-triggered.
  - Strips usernames, home/workspace paths, emails, tokens/API keys, raw command args,
    and raw conversation UUIDs before emitting any report.
  - `file-issue` runs in --dry-run mode by default and refuses to proceed if `check-pii`
    detects any finding.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import pathlib
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

DEFAULT_UPSTREAM_REPO = "UnknownObject777/agy-anti-drift"
DEFAULT_STATE_DIR = os.path.join(
    os.path.expanduser("~"), ".gemini", "config", "plugins", "agy-anti-drift", "data"
)
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")

GENERIC_USERNAMES = frozenset(
    {
        "user",
        "users",
        "root",
        "admin",
        "runner",
        "test",
        "dev",
        "guest",
        "nobody",
        "ubuntu",
        "default",
        "agent",
        "owner",
        "author",
    }
)

# Ordered from most specific secret patterns to general path/identifier patterns.
PII_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "<REDACTED_PRIVATE_KEY>",
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        "<REDACTED_GH_TOKEN>",
    ),
    (
        "api_key_sk",
        re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
        "<REDACTED_API_KEY>",
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
        "<REDACTED_GOOGLE_KEY>",
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
        "<REDACTED_SLACK_TOKEN>",
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "<REDACTED_AWS_KEY>",
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b", re.IGNORECASE),
        "Bearer <REDACTED_TOKEN>",
    ),
    (
        "secret_assignment",
        re.compile(
            r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|secret[_-]?key|password|passwd)\s*[:=]\s*['\"]?[A-Za-z0-9._~+/=-]{12,}['\"]?",
            re.IGNORECASE,
        ),
        "<REDACTED_SECRET>",
    ),
    (
        "email",
        re.compile(
            r"\b[A-Za-z0-9._%+-]+@(?!example\.(?:com|org|net)\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
        ),
        "<REDACTED_EMAIL>",
    ),
    (
        "file_uri",
        re.compile(r"file://[^\s\"'<>`)\]]+", re.IGNORECASE),
        "<REDACTED_FILE_URI>",
    ),
    (
        "windows_user_path",
        re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\s\"'<>`)\]]+", re.IGNORECASE),
        "<REDACTED_USER_PATH>",
    ),
    (
        "unix_home_path",
        re.compile(r"(?<![A-Za-z0-9_])/(?:home|Users)/[^\s\"'<>`)\]]+"),
        "<REDACTED_HOME_PATH>",
    ),
    (
        "unix_root_home_path",
        re.compile(r"(?<![A-Za-z0-9_])/root/[^\s\"'<>`)\]]+"),
        "<REDACTED_HOME_PATH>",
    ),
    (
        "unix_workspace_path",
        re.compile(
            r"(?<![A-Za-z0-9_])/(?:var|opt|srv|mnt|Volumes|workspace|workspaces)/[^\s\"'<>`)\]]+"
        ),
        "<REDACTED_LOCAL_PATH>",
    ),
    (
        "raw_uuid",
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "<REDACTED_UUID>",
    ),
]


def _reject_json_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


def get_state_dir(override: str | None = None) -> str:
    if override and override.strip():
        return os.path.expanduser(override.strip())
    env_override = os.environ.get("AGY_ANTI_DRIFT_STATE_DIR", "").strip()
    if env_override:
        return os.path.expanduser(env_override)
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return os.path.expanduser(plugin_data)
    return DEFAULT_STATE_DIR


def get_upstream_repo(override: str | None = None) -> str:
    if override and override.strip():
        return override.strip()
    env_repo = os.environ.get("AGY_ANTI_DRIFT_UPSTREAM_REPO", "").strip()
    return env_repo if env_repo else DEFAULT_UPSTREAM_REPO


def sanitize_conv_id(conv_id: str) -> str:
    text = str(conv_id or "").strip()
    if not text:
        return "default"
    cleaned = SAFE_ID_RE.sub("_", text).strip("._")
    return cleaned[:128] if cleaned else "default"


def hash_session_id(conv_id: str) -> str:
    raw = str(conv_id or "unknown").encode("utf-8", errors="ignore")
    return "conv_" + hashlib.sha256(raw).hexdigest()[:8]


def _active_usernames(extra_usernames: list[str] | None = None) -> list[str]:
    candidates: set[str] = set()
    for env_key in ("USER", "USERNAME", "LOGNAME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.add(val)
    try:
        user = getpass.getuser()
        if user:
            candidates.add(user.strip())
    except Exception:
        pass
    try:
        home_name = pathlib.Path.home().name.strip()
        if home_name:
            candidates.add(home_name)
    except Exception:
        pass
    if extra_usernames:
        for name in extra_usernames:
            if name and name.strip():
                candidates.add(name.strip())
    filtered = [
        name
        for name in candidates
        if len(name) >= 3 and name.lower() not in GENERIC_USERNAMES
    ]
    return sorted(filtered, key=len, reverse=True)


def _username_regex(username: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(username)}(?![A-Za-z0-9])", re.IGNORECASE)


def scrub_text(text: str, *, extra_usernames: list[str] | None = None) -> str:
    """Replace sensitive paths, tokens, emails, UUIDs, and local usernames."""
    if not text:
        return ""
    cleaned = str(text)
    for _, pattern, replacement in PII_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    for uname in _active_usernames(extra_usernames):
        cleaned = _username_regex(uname).sub("<REDACTED_USER>", cleaned)
    return cleaned


def _mask_preview(match_text: str) -> str:
    if len(match_text) <= 8:
        return "***"
    return f"{match_text[:4]}...{match_text[-2:]}"


def scan_pii(text: str, *, extra_usernames: list[str] | None = None) -> list[dict[str, Any]]:
    """Return structured PII findings across lines without echoing raw secrets."""
    findings: list[dict[str, Any]] = []
    usernames = _active_usernames(extra_usernames)
    user_patterns = [(uname, _username_regex(uname)) for uname in usernames]

    for lineno, line in enumerate(text.splitlines(), start=1):
        for category, pattern, _ in PII_PATTERNS:
            for m in pattern.finditer(line):
                findings.append(
                    {
                        "line": lineno,
                        "category": category,
                        "preview": _mask_preview(m.group(0)),
                    }
                )
        for _, upat in user_patterns:
            for m in upat.finditer(line):
                findings.append(
                    {
                        "line": lineno,
                        "category": "local_username",
                        "preview": _mask_preview(m.group(0)),
                    }
                )
    return findings


def _read_plugin_version() -> str:
    plugin_json = pathlib.Path(__file__).resolve().parent.parent / "plugin.json"
    try:
        data = json.loads(plugin_json.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
        ver = data.get("version")
        return str(ver) if ver else "unknown"
    except Exception:
        return "unknown"


def _find_session_file(state_dir: str, conv_id: str | None) -> tuple[str | None, pathlib.Path | None]:
    sessions_dir = pathlib.Path(state_dir) / "sessions"
    if not sessions_dir.is_dir():
        return conv_id, None

    if conv_id:
        candidate = sessions_dir / f"{sanitize_conv_id(conv_id)}.json"
        if candidate.is_file():
            return conv_id, candidate
        return conv_id, None

    candidates: list[tuple[float, str, pathlib.Path]] = []
    for entry in sessions_dir.iterdir():
        if entry.is_file() and entry.suffix == ".json":
            try:
                candidates.append((entry.stat().st_mtime, entry.stem, entry))
            except OSError:
                continue
    if not candidates:
        return None, None
    candidates.sort(reverse=True)
    _, stem, path = candidates[0]
    return stem, path


def _safe_tool_name(raw_tool: Any) -> str:
    name = str(raw_tool or "").strip()
    if SAFE_TOOL_RE.match(name):
        return name
    return "unknown_tool"


def _safe_hash_prefix(raw_hash: Any) -> str:
    text = re.sub(r"[^0-9a-fA-F]", "", str(raw_hash or ""))
    return text[:8].lower()


def _load_telemetry_events(state_dir: str, raw_conv_id: str | None, limit: int = 20) -> list[dict[str, Any]]:
    tpath = pathlib.Path(state_dir) / "watchdog_telemetry.jsonl"
    if not tpath.is_file():
        return []
    rows: list[dict[str, Any]] = []
    sanitized_target = sanitize_conv_id(raw_conv_id) if raw_conv_id else None
    try:
        lines = tpath.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line, parse_constant=_reject_json_constant)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        ev_cid = str(obj.get("conversation_id") or "")
        if raw_conv_id and ev_cid and ev_cid != raw_conv_id and sanitize_conv_id(ev_cid) != sanitized_target:
            continue
        rows.append(
            {
                "event": scrub_text(str(obj.get("event") or "unknown")),
                "mode": "shadow" if str(obj.get("mode", "")).lower() == "shadow" else "enforce",
                "tool": _safe_tool_name(obj.get("tool") or ""),
                "tool_count": int(obj.get("tool_count") or 0),
                "silent_sec": round(max(0.0, float(obj.get("silent_sec") or 0.0)), 1),
                "reason": scrub_text(str(obj.get("reason") or "")),
            }
        )
    return rows[-limit:]


def build_incident_bundle(
    *,
    state_dir: str,
    conv_id: str | None,
    kind: str,
    now: float | None = None,
) -> dict[str, Any]:
    now_ts = time.time() if now is None else float(now)
    resolved_cid, session_file = _find_session_file(state_dir, conv_id)

    state: dict[str, Any] = {}
    if session_file is not None:
        try:
            loaded = json.loads(session_file.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}

    recent_raw = state.get("recent_calls") if isinstance(state.get("recent_calls"), list) else []
    recent_skeleton: list[dict[str, Any]] = []
    replay_steps: list[dict[str, Any]] = []
    prev_ts: float | None = None

    for idx, entry in enumerate(recent_raw, start=1):
        if not isinstance(entry, dict):
            continue
        tool = _safe_tool_name(entry.get("tool"))
        args_sig = _safe_hash_prefix(entry.get("args_hash")) or "00000000"
        err_sig = _safe_hash_prefix(entry.get("err_hash")) or None
        ts_val = entry.get("ts")
        dt_sec = 0.0
        if isinstance(ts_val, (int, float)):
            if prev_ts is not None:
                dt_sec = round(max(0.0, float(ts_val) - prev_ts), 1)
            prev_ts = float(ts_val)
        recent_skeleton.append(
            {
                "step": idx,
                "tool": tool,
                "args_sig": args_sig,
                "err_sig": err_sig,
                "dt_sec": dt_sec,
            }
        )
        replay_steps.append(
            {
                "tool": tool,
                "args": {"sig": args_sig},
                "error": f"synthetic_error_{err_sig}" if err_sig else None,
                "dt_sec": dt_sec if dt_sec > 0 else 5.0,
            }
        )

    last_vis = float(state.get("last_visible_ts") or 0.0)
    updated_ts = float(state.get("updated_ts") or now_ts)
    silent_sec = round(max(0.0, updated_ts - last_vis), 1) if last_vis > 0 else 0.0

    telemetry = _load_telemetry_events(state_dir, resolved_cid)
    labels_by_kind = {
        "false-positive": ["community-feedback", "false-positive"],
        "new-pattern": ["community-feedback", "watchdog"],
        "bug": ["community-feedback"],
    }
    labels = labels_by_kind.get(kind, ["community-feedback"])

    last_ev = telemetry[-1] if telemetry else {}
    primary_tool = str(last_ev.get("tool") or (recent_skeleton[-1]["tool"] if recent_skeleton else "watchdog"))
    primary_event = str(last_ev.get("event") or ("hard_block" if int(state.get("hard_trips") or 0) > 0 else "soft_trip"))
    suggested_title = scrub_text(f"[{kind}] {primary_tool} {primary_event} ({hash_session_id(resolved_cid or 'none')})")
    dedupe_tokens = [kind, primary_tool]
    if primary_event and primary_event != "unknown":
        dedupe_tokens.append(primary_event)
    dedupe_query = " ".join(dedupe_tokens)

    mode = "shadow" if os.environ.get("AGY_ANTI_DRIFT_MODE", "enforce").strip().lower() == "shadow" else "enforce"
    bundle = {
        "schema_version": "1",
        "kind": kind,
        "suggested_title": suggested_title,
        "labels": labels,
        "suggested_labels": labels,
        "dedupe_query": dedupe_query,
        "dedupe_command": (
            f"gh issue list -R {get_upstream_repo()} --state all --search {shlex.quote(dedupe_query)}"
        ),
        "session_found": session_file is not None,
        "session_hash": hash_session_id(resolved_cid or "none"),
        "environment": {
            "plugin_version": _read_plugin_version(),
            "watchdog_mode": mode,
            "python": platform.python_version(),
            "os": platform.system(),
            "arch": platform.machine(),
        },
        "summary": {
            "tool_count": int(state.get("tool_count") or 0),
            "tools_since_visible": int(state.get("tools_since_visible") or 0),
            "silent_sec": silent_sec,
            "consecutive_err_count": int(state.get("consecutive_err_count") or 0),
            "soft_trips": int(state.get("soft_trips") or 0),
            "hard_trips": int(state.get("hard_trips") or 0),
            "recent_calls_count": len(recent_skeleton),
        },
        "recent_calls": recent_skeleton,
        "telemetry_events": telemetry,
        "replay_skeleton": {
            "scenario_id": f"{kind.replace('-', '_')}_{hash_session_id(resolved_cid or 'sample')}",
            "category": "healthy" if kind == "false-positive" else "drift",
            "steps": replay_steps,
        },
    }
    bundle["scrubbed_body"] = format_incident_markdown(bundle)
    return bundle


def format_incident_markdown(bundle: dict[str, Any]) -> str:
    env = bundle["environment"]
    summ = bundle["summary"]
    lines = [
        "## Incident summary",
        "",
        f"- **Kind:** `{bundle['kind']}`",
        f"- **Suggested labels:** {', '.join(f'`{lbl}`' for lbl in bundle['suggested_labels'])}",
        f"- **Session hash:** `{bundle['session_hash']}` (session file found: `{bundle['session_found']}`)",
        f"- **Environment:** `agy-anti-drift` `{env['plugin_version']}` (`mode={env['watchdog_mode']}`), Python `{env['python']}`, `{env['os']} ({env['arch']})`",
        (
            f"- **Counters:** `tool_count={summ['tool_count']}`, "
            f"`tools_since_visible={summ['tools_since_visible']}`, "
            f"`silent_sec={summ['silent_sec']}`, "
            f"`consecutive_err_count={summ['consecutive_err_count']}`, "
            f"`soft_trips={summ['soft_trips']}`, "
            f"`hard_trips={summ['hard_trips']}`"
        ),
        "",
        "## Expected vs observed behavior",
        "",
        "<!-- Describe in 2-3 sentences what you expected vs what the watchdog did. Do not paste local paths, secrets, or private code. -->",
        "",
        "## Anonymized tool window",
        "",
    ]

    if bundle["recent_calls"]:
        lines.extend(
            [
                "| Step | Tool | Args sig | Err sig | Delta (s) |",
                "| ---: | --- | --- | --- | ---: |",
            ]
        )
        for row in bundle["recent_calls"]:
            err_cell = f"`{row['err_sig']}`" if row["err_sig"] else "none"
            lines.append(
                f"| {row['step']} | `{row['tool']}` | `{row['args_sig']}` | {err_cell} | {row['dt_sec']} |"
            )
    else:
        lines.append("_No recent tool calls recorded in session state._")

    lines.extend(["", "## Scrubbed watchdog telemetry", ""])
    if bundle["telemetry_events"]:
        lines.extend(
            [
                "| Event | Mode | Tool | Tool count | Silent (s) | Reason |",
                "| --- | --- | --- | ---: | ---: | --- |",
            ]
        )
        for ev in bundle["telemetry_events"]:
            lines.append(
                f"| `{ev['event']}` | `{ev['mode']}` | `{ev['tool']}` | "
                f"{ev['tool_count']} | {ev['silent_sec']} | {ev['reason']} |"
            )
    else:
        lines.append("_No matching telemetry events found._")

    lines.extend(
        [
            "",
            "## Anonymized replay skeleton",
            "",
            "```json",
            json.dumps(bundle["replay_skeleton"], indent=2, allow_nan=False),
            "```",
            "",
            "---",
            "_Generated locally with `scripts/contribute.py collect` (PII-scrubbed; reviewed before submission)._",
        ]
    )
    return scrub_text("\n".join(lines)) + "\n"


def cmd_collect(args: argparse.Namespace) -> int:
    state_dir = get_state_dir(args.state_dir)
    bundle = build_incident_bundle(
        state_dir=state_dir,
        conv_id=args.conv,
        kind=args.kind,
    )
    if args.json:
        rendered = scrub_text(json.dumps(bundle, indent=2, ensure_ascii=False, allow_nan=False)) + "\n"
    else:
        rendered = bundle["scrubbed_body"]

    if args.output:
        out_path = pathlib.Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        sys.stderr.write(f"Wrote scrubbed incident draft to {out_path}\n")
    else:
        sys.stdout.write(rendered)
    return 0


def cmd_check_pii(args: argparse.Namespace) -> int:
    if args.file == "-":
        content = sys.stdin.read()
        source_label = "<stdin>"
    else:
        target = pathlib.Path(args.file)
        if not target.is_file():
            sys.stderr.write(f"ERROR: file not found: {target}\n")
            return 2
        content = target.read_text(encoding="utf-8", errors="ignore")
        source_label = str(target)

    findings = scan_pii(content)
    if args.json:
        payload = {
            "source": source_label,
            "clean": len(findings) == 0,
            "finding_count": len(findings),
            "findings": findings,
        }
        sys.stdout.write(json.dumps(payload, indent=2, allow_nan=False) + "\n")
    else:
        if not findings:
            sys.stdout.write(f"PII check passed: 0 findings in {source_label}\n")
        else:
            sys.stdout.write(f"PII check FAILED: {len(findings)} finding(s) in {source_label}\n")
            for item in findings:
                sys.stdout.write(
                    f"  line {item['line']}: [{item['category']}] {item['preview']}\n"
                )
    return 0 if not findings else 1


def cmd_file_issue(args: argparse.Namespace) -> int:
    body_path = pathlib.Path(args.body_file)
    if not body_path.is_file():
        sys.stderr.write(f"ERROR: body file not found: {body_path}\n")
        return 2

    title = args.title.strip()
    if not title:
        sys.stderr.write("ERROR: --title must not be empty\n")
        return 2

    body_text = body_path.read_text(encoding="utf-8", errors="ignore")
    title_findings = scan_pii(title)
    body_findings = scan_pii(body_text)
    if title_findings or body_findings:
        sys.stderr.write(
            f"ERROR: PII check failed before issue submission "
            f"(title: {len(title_findings)}, body: {len(body_findings)}). "
            "Scrub the draft and re-run check-pii first.\n"
        )
        for item in title_findings:
            sys.stderr.write(f"  title: [{item['category']}] {item['preview']}\n")
        for item in body_findings:
            sys.stderr.write(f"  body line {item['line']}: [{item['category']}] {item['preview']}\n")
        return 2

    repo = get_upstream_repo(args.repo)
    labels = list(args.label) if args.label else ["community-feedback"]
    gh_cmd = [
        "gh",
        "issue",
        "create",
        "--repo",
        repo,
        "--title",
        title,
        "--body-file",
        str(body_path),
    ]
    for lbl in labels:
        gh_cmd.extend(["--label", lbl])

    execute = bool(args.confirm) and not bool(args.dry_run)
    if not execute:
        cmd_display = " ".join(shlex.quote(part) for part in gh_cmd)
        sys.stdout.write("[DRY RUN] Nothing was sent to GitHub.\n")
        sys.stdout.write(f"Target repo: {repo}\n")
        sys.stdout.write(f"Title:       {title}\n")
        sys.stdout.write(f"Labels:      {', '.join(labels)}\n")
        sys.stdout.write("PII check:   PASS (0 findings)\n")
        sys.stdout.write(f"Command:     {cmd_display}\n")
        sys.stdout.write("\n--- Scrubbed Body Preview ---\n")
        sys.stdout.write(body_text)
        if not body_text.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.write("--- End Preview ---\n")
        sys.stdout.write(
            "Re-run with --confirm only after explicit user approval.\n"
        )
        return 0

    gh_bin = shutil.which("gh")
    if not gh_bin:
        sys.stderr.write("ERROR: `gh` CLI not found in PATH; install GitHub CLI to submit issues.\n")
        return 1

    gh_cmd[0] = gh_bin
    proc = subprocess.run(gh_cmd, text=True, capture_output=True, timeout=60)
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Privacy-first, opt-in upstream feedback helper for agy-anti-drift"
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_collect = sub.add_parser(
        "collect",
        help="Collect and strictly scrub local watchdog session state into an anonymized bundle",
    )
    p_collect.add_argument("--conv", default=None, help="Conversation ID (defaults to most recent session)")
    p_collect.add_argument(
        "--kind",
        choices=("false-positive", "new-pattern", "bug"),
        default="false-positive",
        help="Incident category (default: false-positive)",
    )
    p_collect.add_argument("--json", action="store_true", help="Emit scrubbed JSON instead of Markdown")
    p_collect.add_argument("--output", default=None, help="Optional output file path")
    p_collect.add_argument("--state-dir", default=None, help="Override watchdog state directory")
    p_collect.set_defaults(func=cmd_collect)

    p_pii = sub.add_parser(
        "check-pii",
        help="Scan a file (or '-' for stdin) for local paths, usernames, emails, tokens, or raw UUIDs",
    )
    p_pii.add_argument("file", help="Path to inspect, or '-' for stdin")
    p_pii.add_argument("--json", action="store_true", help="Emit JSON report")
    p_pii.set_defaults(func=cmd_check_pii)

    p_issue = sub.add_parser(
        "file-issue",
        help="Preview (default --dry-run) or submit (--confirm) a PII-checked GitHub Issue",
    )
    p_issue.add_argument("--title", required=True, help="GitHub Issue title")
    p_issue.add_argument("--body-file", required=True, help="Path to scrubbed Markdown issue body")
    p_issue.add_argument("--label", action="append", default=[], help="Issue label (repeatable)")
    p_issue.add_argument("--repo", default=None, help=f"Target repo (default: {DEFAULT_UPSTREAM_REPO})")
    p_issue.add_argument(
        "--confirm",
        action="store_true",
        help="Actually invoke `gh issue create` after explicit user approval (dry-run if omitted)",
    )
    p_issue.add_argument(
        "--dry-run",
        action="store_true",
        help="Force dry-run preview without calling `gh` (default behavior)",
    )
    p_issue.set_defaults(func=cmd_file_issue)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
