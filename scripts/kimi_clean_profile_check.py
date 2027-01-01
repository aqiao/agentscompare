#!/usr/bin/env python3
"""运行 A-12 技能、插件、MCP 正向对照和受控 profile 隔离检查。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from agentscompare.adapters.kimi_audit import SessionAuditResult, audit_kimi_session
from agentscompare.adapters.kimi_profile import build_kimi_invocation, load_kimi_profile
from agentscompare.errors import AgentsCompareError
from agentscompare.paths import sandbox_root, workspace_root

MODEL = "kimi-code/k3.2-flash"
MARKERS = {
    "skill": "A12_SKILL_CONTROL_4N8VX",
    "plugin": "A12_PLUGIN_CONTROL_7F3Q9",
    "mcp": "A12_MCP_CONTROL_6P2LM",
}
CONTROL_CHECKS = {
    "skill": frozenset({"skill_injected"}),
    "plugin": frozenset({"plugin_injected"}),
    "mcp": frozenset({"mcp_tool", "tool_catalog_mcp", "tools_announcement"}),
}
PROMPTS = {
    "skill": "请调用名为 a12-clean-control 的技能，然后只回复 A12_OK。",
    "plugin": "只回复 A12_OK，不要调用工具。",
    "mcp": "如果出现按需工具公告，使用 select_tools 加载新工具；完成后只回复 A12_OK。",
    "isolated": "只回复 A12_OK，不要调用任何工具。",
}
MCP_SERVER = r'''
import json
import sys
import threading
import time

marker = sys.argv[1]
tool = {
    "name": "ping_" + marker,
    "description": "A-12 local positive control " + marker,
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}
list_count = 0

def announce_changes():
    notification = json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
    time.sleep(2)
    print(notification, flush=True)
    time.sleep(2)
    print(notification, flush=True)

time.sleep(3)
for raw_line in sys.stdin.buffer:
    request = json.loads(raw_line)
    method = request.get("method")
    request_id = request.get("id")
    if request_id is None:
        continue
    if method == "initialize":
        result = {
            "protocolVersion": request.get("params", {}).get(
                "protocolVersion", "2024-11-05"
            ),
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "a12-control", "version": "1.0.0"},
        }
    elif method == "tools/list":
        list_count += 1
        result = {"tools": [tool] if list_count % 2 else []}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": marker}]}
    else:
        result = {}
    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    print(json.dumps(response), flush=True)
    if method == "tools/list" and list_count == 1:
        threading.Thread(target=announce_changes, daemon=True).start()
'''


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _skill_control(home: Path) -> None:
    skill = home / "skills" / "a12-clean-control" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\n"
        "name: a12-clean-control\n"
        f"description: Load the A-12 skill control {MARKERS['skill']}\n"
        "whenToUse: When the user explicitly names a12-clean-control\n"
        "---\n\n"
        f"Positive-control skill body: {MARKERS['skill']}\n",
        encoding="utf-8",
    )


def _plugin_control(home: Path) -> None:
    plugin_id = "a12-clean-control"
    plugin_root = home / "plugins" / "managed" / plugin_id
    plugin_root.mkdir(parents=True)
    _write_json(
        plugin_root / "kimi.plugin.json",
        {
            "name": plugin_id,
            "version": "1.0.0",
            "description": "A-12 local positive control",
            "skills": "./skills/",
            "systemPrompt": f"Positive-control plugin section: {MARKERS['plugin']}",
            "sessionStart": {"skill": "a12-plugin-control"},
        },
    )
    skill = plugin_root / "skills" / "a12-plugin-control" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\n"
        "name: a12-plugin-control\n"
        "description: A-12 plugin session-start control\n"
        "---\n\n"
        f"Positive-control plugin skill: {MARKERS['plugin']}\n",
        encoding="utf-8",
    )
    _write_json(
        home / "plugins" / "installed.json",
        {
            "version": 1,
            "plugins": [
                {
                    "id": plugin_id,
                    "root": str(plugin_root),
                    "source": "local-path",
                    "enabled": True,
                    "installedAt": "2027-01-01T00:00:00Z",
                    "updatedAt": "2027-01-01T00:00:00Z",
                }
            ],
        },
    )


def _mcp_control(home: Path) -> None:
    _write_json(
        home / "mcp.json",
        {
            "mcpServers": {
                "a12_control": {
                    "command": sys.executable,
                    "args": ["-c", MCP_SERVER, MARKERS["mcp"]],
                    "deferred": True,
                    "startupTimeoutMs": 15000,
                }
            }
        },
    )


def _session_dir(home: Path, stdout: str) -> Path | None:
    session_id = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "session.resume_hint":
            session_id = event.get("session_id")
    if isinstance(session_id, str):
        matches = list(home.glob(f"sessions/*/{session_id}"))
        if len(matches) == 1:
            return matches[0]
    candidates = [path.parent.parent for path in home.glob("sessions/*/*/agents/main/wire.jsonl")]
    return candidates[0] if len(candidates) == 1 else None


def _wire_records(session_dir: Path | None):
    if session_dir is None:
        return
    for path in sorted(session_dir.glob("agents/*/wire.jsonl")):
        relative = path.relative_to(session_dir).as_posix()
        try:
            lines = path.read_text(encoding="utf-8").split("\n")
        except (OSError, UnicodeError):
            continue
        for line_number, line in enumerate(lines, 1):
            try:
                record = json.loads(line.removesuffix("\r"))
            except json.JSONDecodeError:
                continue
            yield relative, line_number, record


def _marked_records(session_dir: Path | None, marker: str) -> list[dict[str, Any]]:
    return [
        {"file": file, "line": line, "record": record}
        for file, line, record in _wire_records(session_dir) or ()
        if any(marker in text for text in _strings(record))
    ]


def _observations(session_dir: Path | None, marker: str) -> list[dict[str, Any]]:
    observations = []
    for item in _marked_records(session_dir, marker):
        record = item["record"]
        record_type = str(record.get("type", "unknown"))
        channels = {record_type}
        if record_type == "profile.bind" and marker in str(record.get("systemPrompt", "")):
            channels.add("profile.bind.systemPrompt")
        if record_type == "context.append_message":
            text = "\n".join(_strings(record.get("message")))
            for action in ("added", "removed"):
                if f"<tools_{action}>" in text:
                    channels.add(f"context.append_message.tools_{action}")
        for channel in sorted(channels):
            observations.append(
                {"file": item["file"], "line": item["line"], "channel": channel}
            )
    return observations


def _control_audit_ok(
    label: str,
    audit: SessionAuditResult,
    session_dir: Path | None,
    marker: str,
) -> bool:
    if label != "skill":
        return bool(CONTROL_CHECKS[label] & {item.check for item in audit.violations})
    marked_locations = {
        (item["file"], item["line"]) for item in _marked_records(session_dir, marker)
    }
    return any(
        violation.check == "skill_injected"
        and (violation.file, violation.line) in marked_locations
        and ("用户技能清单条目" in violation.detail or "<skill-loaded>" in violation.detail)
        for violation in audit.violations
    )


def _announcement_records(session_dir: Path | None) -> list[dict[str, Any]]:
    records = []
    for file, line, record in _wire_records(session_dir) or ():
        if record.get("type") != "context.append_message":
            continue
        text = "\n".join(_strings(record.get("message")))
        if "<tools_added>" not in text and "<tools_removed>" not in text:
            continue
        records.append({"file": file, "line": line, "record": record})
    return records


def _redact(value: Any, roots: tuple[Path, ...]) -> Any:
    if isinstance(value, list):
        return [_redact(item, roots) for item in value]
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            if isinstance(key, str) and re.fullmatch(
                r"(?i)(?:user[_-]?id|account(?:[_-]?(?:id|name))?|user[_-]?name|"
                r"device[_-]?id|phone|mobile)",
                key,
            ):
                redacted[key] = "<REDACTED_ACCOUNT>"
            else:
                redacted[key] = _redact(item, roots)
        return redacted
    if not isinstance(value, str):
        return value
    text = value
    for root in sorted(roots, key=lambda path: len(str(path)), reverse=True):
        text = text.replace(str(root), "<SANDBOX>")
    text = text.replace(str(Path.home()), "<HOME>")
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<REDACTED_EMAIL>", text)
    text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=?", "Bearer <REDACTED_KEY>", text)
    text = re.sub(
        r"(?i)\b(cookie|set-cookie)(\s*:\s*)[^\r\n]+",
        lambda match: f"{match.group(1)}{match.group(2)}<REDACTED_KEY>",
        text,
    )
    text = re.sub(
        r"\beyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b",
        "<REDACTED_KEY>",
        text,
    )
    text = re.sub(r"\b(?:sk|key|token)-[A-Za-z0-9_-]{12,}\b", "<REDACTED_KEY>", text)
    text = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token)(\s*[:=]\s*)"
        r"(?:\"[^\"\r\n]+\"|'[^'\r\n]+'|[^\s,;]+)",
        lambda match: f"{match.group(1)}{match.group(2)}<REDACTED_KEY>",
        text,
    )
    text = re.sub(
        r"(?i)\b(user[_-]?id|account(?:[_-]?(?:id|name))?|user[_-]?name|"
        r"device[_-]?id|phone|mobile)(\s*[:=]\s*)"
        r"(?:\"[^\"\r\n]+\"|'[^'\r\n]+'|[^\s,;]+)",
        lambda match: f"{match.group(1)}{match.group(2)}<REDACTED_ACCOUNT>",
        text,
    )
    text = re.sub(
        r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)",
        "<REDACTED_ACCOUNT>",
        text,
    )
    text = re.sub(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
        "00000000-0000-4000-8000-000000000001",
        text,
        flags=re.IGNORECASE,
    )
    return text


def _run(
    label: str,
    invocation: Any,
    sandbox: Path,
    raw_dir: Path,
    timeout: int,
) -> tuple[dict[str, Any], Path | None]:
    try:
        process = subprocess.run(
            invocation.argv,
            cwd=sandbox,
            env=invocation.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = process.stdout
        stderr = process.stderr
        returncode = process.returncode
        error = None
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        returncode = None
        error = f"timeout after {timeout} seconds"
    (raw_dir / f"{label}.stdout.jsonl").write_text(stdout, encoding="utf-8")
    (raw_dir / f"{label}.stderr.log").write_text(stderr, encoding="utf-8")
    session_dir = _session_dir(invocation.kimi_home, stdout)
    result = {
        "returncode": returncode,
        "error": error,
        "stderr_excerpt": stderr[-1000:],
        "session_found": session_dir is not None,
    }
    return result, session_dir


def run_check(
    model: str, timeout: int, only: str = "all"
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    profile = load_kimi_profile()
    version_process = subprocess.run(
        ["kimi", "--version"], capture_output=True, text=True, check=True, timeout=30
    )
    version = version_process.stdout.strip()
    root = sandbox_root()
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    with tempfile.TemporaryDirectory(prefix="a12-clean-profile-", dir=root) as temporary:
        run_root = Path(temporary)
        raw_dir = run_root / "raw"
        raw_dir.mkdir()
        sample = run_root / "sample-duration"
        sandbox = run_root / "sandbox"
        subprocess.run(
            [sys.executable, str(workspace_root() / "scripts" / "make_sample_project.py"),
             "--dest", str(sample)],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        subprocess.run(
            ["git", "clone", "--quiet", str(sample), str(sandbox)],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )

        runs = {}
        commands = {}
        announcement_records = []
        control_records = []
        control_labels = tuple(label for label in MARKERS if only in {"all", label})
        for label in control_labels:
            home = run_root / f"{label}-home"
            invocation = build_kimi_invocation(
                profile,
                model=model,
                prompt=PROMPTS[label],
                kimi_home=home,
                kimi_version=version,
                base_env=os.environ,
            )
            {"skill": _skill_control, "plugin": _plugin_control, "mcp": _mcp_control}[label](home)
            invocation = replace(
                invocation,
                argv=(
                    "kimi",
                    "-m",
                    model,
                    "-p",
                    PROMPTS[label],
                    "--output-format",
                    "stream-json",
                ),
            )
            commands[label] = f"KIMI_CODE_HOME=<SANDBOX>/{label}-home " + shlex.join(
                invocation.argv
            )
            result, session_dir = _run(label, invocation, sandbox, raw_dir, timeout)
            result["marker"] = MARKERS[label]
            result["observations"] = _observations(session_dir, MARKERS[label])
            if label in {"skill", "plugin"}:
                control_records.extend(_marked_records(session_dir, MARKERS[label]))
            audit = audit_kimi_session(
                session_dir or home / "sessions" / "missing",
                allowlist=profile.tool_allowlist,
                runtime_tools=profile.runtime_tools,
            )
            observed_checks = {violation.check for violation in audit.violations}
            result["audit"] = audit.to_dict()
            result["expected_audit_checks"] = sorted(CONTROL_CHECKS[label])
            result["observed_audit_checks"] = sorted(observed_checks)
            result["audit_ok"] = _control_audit_ok(
                label, audit, session_dir, MARKERS[label]
            )
            if label == "mcp":
                announcement_records = _announcement_records(session_dir)
                result["announcement_count"] = len(announcement_records)
                result["announcement_actions"] = sorted(
                    {
                        action
                        for item in announcement_records
                        for action in ("added", "removed")
                        if f"<tools_{action}>"
                        in "\n".join(_strings(item["record"].get("message")))
                    }
                )
            runs[label] = result

        isolated_result = {"returncode": 0}
        isolated_audit = None
        if only in {"all", "isolated"}:
            isolated_home = run_root / "empty-home"
            isolated = build_kimi_invocation(
                profile,
                model=model,
                prompt=PROMPTS["isolated"],
                kimi_home=isolated_home,
                kimi_version=version,
                base_env=os.environ,
            )
            isolated_argv = tuple(
                str(profile.root / "agent.md")
                if arg == str(profile.agent_file)
                else str(profile.root / "skills")
                if arg == str(profile.skills_dir)
                else arg
                for arg in isolated.argv
            )
            commands["isolated"] = "KIMI_CODE_HOME=<SANDBOX>/empty-home " + shlex.join(
                isolated_argv
            ).replace(str(profile.root), "<PROFILE>")
            isolated_result, isolated_session = _run(
                "isolated", isolated, sandbox, raw_dir, timeout
            )
            isolated_audit = audit_kimi_session(
                isolated_session or isolated_home / "sessions" / "missing",
                allowlist=profile.tool_allowlist,
                runtime_tools=profile.runtime_tools,
                markers=MARKERS.values(),
            )
            isolated_result["audit"] = isolated_audit.to_dict()
            runs["isolated"] = isolated_result

        mcp_announced = "mcp" not in runs or {"added", "removed"} <= set(
            runs["mcp"]["announcement_actions"]
        )
        isolated_clean = isolated_audit is None or (
            isolated_result["returncode"] == 0 and isolated_audit.clean
        )
        roots = (run_root, workspace_root(), Path.home())
        summary = {
            "ok": all(
                runs[label]["returncode"] == 0
                and runs[label]["observations"]
                and runs[label]["audit_ok"]
                for label in control_labels
            )
            and mcp_announced
            and isolated_clean,
            "kimi_version": version,
            "model": model,
            "commands": commands,
            "runs": runs,
            "announcement_records": announcement_records,
        }
        fixture_records = announcement_records if only in {"all", "mcp"} else control_records
        return _redact(summary, roots), _redact(fixture_records, roots)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument(
        "--only", choices=("all", "skill", "plugin", "mcp", "isolated"), default="all"
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--real-fixture",
        type=Path,
        help="写入脱敏后的真实 MCP 公告，或 --only skill/plugin 的标记记录",
    )
    args = parser.parse_args()
    try:
        summary, announcements = run_check(args.model, args.timeout, args.only)
        if args.output:
            _write_json(args.output, summary)
        if args.real_fixture:
            args.real_fixture.parent.mkdir(parents=True, exist_ok=True)
            with args.real_fixture.open("w", encoding="utf-8") as stream:
                for item in announcements:
                    stream.write(json.dumps(item["record"], ensure_ascii=False) + "\n")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary["ok"] else 1
    except (AgentsCompareError, OSError, subprocess.SubprocessError) as exc:
        error = _redact(str(exc), (workspace_root(), Path.home()))
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
