"""审计 Kimi 会话中的工具、技能、插件和 MCP 污染。"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class AuditViolation:
    file: str
    line: int
    check: str
    detail: str


@dataclass(frozen=True)
class SessionAuditResult:
    clean: bool
    files_checked: tuple[str, ...]
    violations: tuple[AuditViolation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "files_checked": list(self.files_checked),
            "violations": [
                {
                    "file": violation.file,
                    "line": violation.line,
                    "check": violation.check,
                    "detail": violation.detail,
                }
                for violation in self.violations
            ],
        }


_ANNOUNCEMENT_RE = re.compile(
    r"<tools_(added|removed)\b[^>]*>(.*?)</tools_\1>", re.IGNORECASE | re.DOTALL
)
_TOOL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]*")


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def _matching_marker(value: Any, markers: tuple[str, ...]) -> str | None:
    for text in _strings(value):
        for marker in markers:
            if marker in text:
                return marker
    return None


def _names_from_json(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if _TOOL_NAME_RE.fullmatch(value.strip()) else []
    if isinstance(value, list):
        names = []
        for item in value:
            names.extend(_names_from_json(item))
        return names
    if isinstance(value, dict):
        if isinstance(value.get("name"), str):
            return [value["name"]]
        for key in ("tools", "names", "tools_added", "tools_removed"):
            if key in value:
                return _names_from_json(value[key])
    return []


def _announcement_names(body: str) -> tuple[str, ...]:
    stripped = body.strip()
    if not stripped:
        return ()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None
    if parsed is not None:
        return tuple(_names_from_json(parsed))

    names = []
    for line in stripped.splitlines():
        candidate = line.strip().strip("`").strip()
        candidate = re.sub(r"^(?:[-*+]|\d+[.)])\s*", "", candidate)
        candidate = candidate.lstrip("#").strip().strip("`").strip(" ,")
        if _TOOL_NAME_RE.fullmatch(candidate):
            names.append(candidate)
            continue
        if "," in candidate:
            names.extend(
                part.strip().strip("`\"'")
                for part in candidate.split(",")
                if _TOOL_NAME_RE.fullmatch(part.strip().strip("`\"'"))
            )
    return tuple(names)


def _message_text(message: Any) -> str:
    return "\n".join(_strings(message))


def audit_kimi_session(
    session_dir: Path,
    *,
    allowlist: Iterable[str],
    runtime_tools: Iterable[str] = ("select_tools",),
    markers: Iterable[str] = (),
) -> SessionAuditResult:
    allowed_tools = tuple(dict.fromkeys(allowlist))
    allowed = frozenset(allowed_tools)
    runtime = frozenset(runtime_tools)
    effective_allowed = allowed | runtime
    unique_markers = tuple(marker for marker in dict.fromkeys(markers) if marker)
    wire_files = sorted(
        (path for path in session_dir.glob("agents/*/wire.jsonl") if path.is_file()),
        key=lambda path: path.relative_to(session_dir).as_posix(),
    )
    files_checked = tuple(path.relative_to(session_dir).as_posix() for path in wire_files)
    violations: list[AuditViolation] = []

    def violate(file: str, line: int, check: str, detail: str) -> None:
        violations.append(AuditViolation(file=file, line=line, check=check, detail=detail))

    if not wire_files:
        violate(
            "agents/main/wire.jsonl",
            1,
            "wire_missing",
            "会话中没有 agents/*/wire.jsonl",
        )

    for wire_file in wire_files:
        relative = wire_file.relative_to(session_dir).as_posix()
        loadable_tools: set[str] = set()
        try:
            lines = wire_file.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            violate(relative, 1, "wire_unparsable", f"无法读取 wire：{exc}")
            continue

        for line_number, raw_line in enumerate(lines, 1):
            if not raw_line.strip():
                continue
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                violate(
                    relative,
                    line_number,
                    "wire_unparsable",
                    f"第 {line_number} 行不是有效 JSON：{exc.msg}",
                )
                continue
            if not isinstance(record, dict):
                violate(relative, line_number, "wire_unparsable", "wire 记录必须是 JSON 对象")
                continue

            marker = _matching_marker(record, unique_markers)
            if marker is not None:
                violate(relative, line_number, "marker_found", f"发现正向对照标记 {marker}")

            record_type = record.get("type")
            if record_type == "profile.bind":
                active_tools = record.get("activeToolNames")
                if not isinstance(active_tools, list) or tuple(active_tools) != allowed_tools:
                    violate(
                        relative,
                        line_number,
                        "profile_tools_mismatch",
                        "profile.bind.activeToolNames 与受控 agent allowlist 不一致",
                    )
                system_prompt = str(record.get("systemPrompt", ""))
                if any(token in system_prompt for token in ("SKILL.md", "<skill-loaded>")):
                    violate(
                        relative,
                        line_number,
                        "skill_injected",
                        "profile.bind.systemPrompt 含技能内容标记",
                    )

            elif record_type in {"tools.settled", "llm.tools_snapshot"}:
                for tool in record.get("tools", []):
                    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                        continue
                    name = tool["name"]
                    if name.startswith("mcp__"):
                        violate(relative, line_number, "mcp_tool", f"{record_type} 含 {name}")
                    elif name not in effective_allowed:
                        violate(
                            relative,
                            line_number,
                            "tool_not_allowed",
                            f"{record_type} 含 allowlist 外工具 {name}",
                        )

            elif record_type == "tool_select.initialized":
                for tool in record.get("tools", []):
                    if isinstance(tool, dict) and str(tool.get("name", "")).startswith("mcp__"):
                        violate(
                            relative,
                            line_number,
                            "tool_catalog_mcp",
                            f"按需工具目录含 {tool['name']}",
                        )

            elif record_type == "plugin.session_start" and record.get("content") is not None:
                violate(
                    relative,
                    line_number,
                    "plugin_injected",
                    "plugin.session_start.content 非 null",
                )

            elif record_type == "changeNotifier.snapshot" and record.get("agentsMdFiles"):
                violate(
                    relative,
                    line_number,
                    "agents_md_present",
                    "changeNotifier.snapshot.agentsMdFiles 非空",
                )

            elif record_type == "context.append_loop_event":
                event = record.get("event")
                if isinstance(event, dict) and event.get("type") == "tool.call":
                    name = event.get("name")
                    if isinstance(name, str) and name.startswith("mcp__"):
                        violate(relative, line_number, "mcp_tool", f"调用了 MCP 工具 {name}")
                    elif isinstance(name, str) and name not in effective_allowed:
                        violate(
                            relative,
                            line_number,
                            "tool_not_allowed",
                            f"调用了 allowlist 外工具 {name}",
                        )

            if record_type == "context.append_message":
                text = _message_text(record.get("message"))
                if any(token in text for token in ("SKILL.md", "<skill-loaded>")):
                    violate(
                        relative,
                        line_number,
                        "skill_injected",
                        "context.append_message 含技能内容标记",
                    )
                for announcement in _ANNOUNCEMENT_RE.finditer(text):
                    action = announcement.group(1).lower()
                    names = _announcement_names(announcement.group(2))
                    if action == "added":
                        loadable_tools.update(names)
                    else:
                        loadable_tools.difference_update(names)
                    unexpected = tuple(
                        name
                        for name in names
                        if name.startswith("mcp__")
                        or name not in effective_allowed
                        or any(marker in name for marker in unique_markers)
                    )
                    if unexpected:
                        violate(
                            relative,
                            line_number,
                            "tools_announcement",
                            f"tools_{action} 公告含不受控工具：{', '.join(unexpected)}",
                        )

    return SessionAuditResult(
        clean=not violations,
        files_checked=files_checked,
        violations=tuple(violations),
    )


__all__ = ["AuditViolation", "SessionAuditResult", "audit_kimi_session"]
