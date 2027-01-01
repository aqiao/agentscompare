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
_ANNOUNCEMENT_TAG_RE = re.compile(
    r"^[ \t]*</?tools_(?:added|removed)\b[^>]*>", re.IGNORECASE | re.MULTILINE
)
_TOOL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]*")
_SKILL_PATH_RE = re.compile(r"SKILL\.md", re.IGNORECASE)
_SKILL_LOADED_RE = re.compile(r"<(?:kimi-)?skill-loaded\b", re.IGNORECASE)
_SKILL_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*$")
_SKILL_ENTRY_RE = re.compile(
    r"^[ \t]*[-*+][ \t]+`?([A-Za-z0-9][A-Za-z0-9_.-]*)`?[ \t]*:"
)
_PLUGIN_CONTENT_RE = re.compile(
    r"^[ \t]*\# Plugin Instructions[ \t]*$|<!--[ \t]*From:[ \t]*plugin\b"
    r"|<plugin_session_start\b",
    re.IGNORECASE | re.MULTILINE,
)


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


def _names_from_json(value: Any) -> list[str] | None:
    if isinstance(value, str):
        return [value] if _TOOL_NAME_RE.fullmatch(value.strip()) else None
    if isinstance(value, list):
        names = []
        for item in value:
            item_names = _names_from_json(item)
            if item_names is None:
                return None
            names.extend(item_names)
        return names
    if isinstance(value, dict):
        if "name" in value:
            name = value["name"]
            if isinstance(name, str) and _TOOL_NAME_RE.fullmatch(name):
                return [name]
            return None
        for key in ("tools", "names", "tools_added", "tools_removed"):
            if key in value:
                return _names_from_json(value[key])
    return None


def _announcement_names(body: str) -> tuple[tuple[str, ...], str | None]:
    stripped = body.strip()
    if not stripped:
        return (), None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        pass
    else:
        names = _names_from_json(parsed)
        if names is None:
            return (), "公告 JSON 不是工具名或工具名列表"
        return tuple(names), None

    names = []
    for line_number, line in enumerate(stripped.splitlines(), 1):
        if not line.strip():
            continue
        candidate = line.strip().strip("`").strip()
        candidate = re.sub(r"^(?:[-*+]|\d+[.)])\s*", "", candidate)
        candidate = candidate.lstrip("#").strip().strip("`").strip(" ,")
        if _TOOL_NAME_RE.fullmatch(candidate):
            names.append(candidate)
            continue
        if "," in candidate:
            parts = [part.strip().strip("`\"'") for part in candidate.split(",")]
            if all(_TOOL_NAME_RE.fullmatch(part) for part in parts):
                names.extend(parts)
                continue
        return (), f"公告第 {line_number} 行不是可识别的工具名"
    return tuple(names), None


def _tool_names(record: dict[str, Any]) -> tuple[str, ...] | None:
    tools = record.get("tools")
    if not isinstance(tools, list):
        return None
    names = []
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            return None
        names.append(tool["name"])
    return tuple(names)


def _message_text(message: Any) -> str:
    return "\n".join(_strings(message))


def _skill_content_markers(text: str) -> tuple[str, ...]:
    markers = []
    if _SKILL_PATH_RE.search(text):
        markers.append("SKILL.md")
    if _SKILL_LOADED_RE.search(text):
        markers.append("<skill-loaded>")
    return tuple(markers)


def _skill_catalog_entries(text: str) -> tuple[str, ...]:
    entries = []
    in_external_scope = False
    for line in text.splitlines():
        heading = _SKILL_HEADING_RE.match(line)
        if heading is not None:
            title = heading.group(1).rstrip("#").strip().casefold()
            in_external_scope = title in {"user", "project", "extra"}
            continue
        if in_external_scope:
            entry = _SKILL_ENTRY_RE.match(line)
            if entry is not None:
                entries.append(entry.group(1))
    return tuple(dict.fromkeys(entries))


def _loadable_meta(message: Any) -> Iterable[tuple[str, Any]]:
    if not isinstance(message, dict):
        return ()
    origin = message.get("origin")
    if not isinstance(origin, dict) or origin.get("variant") != "loadable-tools":
        return ()
    content = message.get("content")
    if not isinstance(content, list):
        return ()
    metadata = []
    for item in content:
        if not isinstance(item, dict) or not isinstance(item.get("meta"), dict):
            continue
        meta = item["meta"]
        for action in ("added", "removed"):
            if action in meta:
                metadata.append((action, meta[action]))
    return metadata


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
    agent_dirs = sorted(
        (path for path in session_dir.glob("agents/*") if path.is_dir()),
        key=lambda path: path.name,
    )
    wire_files = sorted(
        (path for path in session_dir.glob("agents/*/wire.jsonl") if path.is_file()),
        key=lambda path: path.relative_to(session_dir).as_posix(),
    )
    files_checked = tuple(path.relative_to(session_dir).as_posix() for path in wire_files)
    violations: list[AuditViolation] = []

    def violate(file: str, line: int, check: str, detail: str) -> None:
        violations.append(AuditViolation(file=file, line=line, check=check, detail=detail))

    expected_wires = {path / "wire.jsonl" for path in agent_dirs}
    expected_wires.add(session_dir / "agents" / "main" / "wire.jsonl")
    for expected in sorted(expected_wires, key=lambda path: path.as_posix()):
        if not expected.is_file():
            violate(
                expected.relative_to(session_dir).as_posix(),
                1,
                "wire_missing",
                "Agent 目录缺少 wire.jsonl",
            )

    for wire_file in wire_files:
        relative = wire_file.relative_to(session_dir).as_posix()
        is_main = relative == "agents/main/wire.jsonl"
        loadable_tools: set[str] = set()
        saw_profile_bind = False
        saw_tools_snapshot = False
        saw_plugin_session_start = False
        try:
            lines = wire_file.read_text(encoding="utf-8").split("\n")
        except (OSError, UnicodeError) as exc:
            violate(relative, 1, "wire_unparsable", f"无法读取 wire：{exc}")
            continue

        if not any(line.strip() for line in lines):
            violate(relative, 1, "wire_unparsable", "wire 为空或只含空白行")

        for line_number, raw_line in enumerate(lines, 1):
            if not raw_line.strip():
                continue
            try:
                record = json.loads(raw_line.removesuffix("\r"))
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
            if not isinstance(record_type, str):
                violate(relative, line_number, "wire_unparsable", "wire 记录的 type 必须是字符串")
                continue

            if record_type == "profile.bind":
                active_tools = record.get("activeToolNames")
                if not isinstance(active_tools, list) or not all(
                    isinstance(name, str) for name in active_tools
                ):
                    violate(
                        relative,
                        line_number,
                        "wire_unparsable",
                        "profile.bind.activeToolNames 必须是字符串数组",
                    )
                else:
                    saw_profile_bind = True
                    if tuple(active_tools) != allowed_tools:
                        violate(
                            relative,
                            line_number,
                            "profile_tools_mismatch",
                            "profile.bind.activeToolNames 与受控 agent allowlist 不一致",
                        )
                system_prompt = str(record.get("systemPrompt", ""))
                skill_markers = _skill_content_markers(system_prompt)
                if skill_markers:
                    violate(
                        relative,
                        line_number,
                        "skill_injected",
                        "profile.bind.systemPrompt 含技能内容标记："
                        + ", ".join(skill_markers),
                    )
                skill_entries = _skill_catalog_entries(system_prompt)
                if skill_entries:
                    violate(
                        relative,
                        line_number,
                        "skill_injected",
                        "profile.bind.systemPrompt 含用户技能清单条目："
                        + ", ".join(skill_entries),
                    )
                if _PLUGIN_CONTENT_RE.search(system_prompt):
                    violate(
                        relative,
                        line_number,
                        "plugin_injected",
                        "profile.bind.systemPrompt 含插件 section",
                    )

            elif record_type in {"tools.settled", "llm.tools_snapshot"}:
                names = _tool_names(record)
                if names is None:
                    violate(
                        relative,
                        line_number,
                        "wire_unparsable",
                        f"{record_type}.tools 必须是带字符串 name 的对象数组",
                    )
                else:
                    saw_tools_snapshot = True
                    for name in names:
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
                names = _tool_names(record)
                if names is None:
                    violate(
                        relative,
                        line_number,
                        "wire_unparsable",
                        "tool_select.initialized.tools 必须是带字符串 name 的对象数组",
                    )
                else:
                    for name in names:
                        if name.startswith("mcp__"):
                            violate(
                                relative,
                                line_number,
                                "tool_catalog_mcp",
                                f"按需工具目录含 {name}",
                            )

            elif record_type == "plugin.session_start":
                saw_plugin_session_start = True
                if record.get("content") is not None:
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
                message = record.get("message")
                text = _message_text(message)
                skill_markers = _skill_content_markers(text)
                if skill_markers:
                    violate(
                        relative,
                        line_number,
                        "skill_injected",
                        "context.append_message 含技能内容标记：" + ", ".join(skill_markers),
                    )
                skill_entries = _skill_catalog_entries(text)
                if skill_entries:
                    violate(
                        relative,
                        line_number,
                        "skill_injected",
                        "context.append_message 含用户技能清单条目："
                        + ", ".join(skill_entries),
                    )
                if _PLUGIN_CONTENT_RE.search(text):
                    violate(
                        relative,
                        line_number,
                        "plugin_injected",
                        "context.append_message 含插件 section",
                    )

                def unexpected(names: Iterable[str]) -> tuple[str, ...]:
                    return tuple(
                        name
                        for name in names
                        if name.startswith("mcp__")
                        or name not in effective_allowed
                        or any(marker in name for marker in unique_markers)
                    )

                checked_names: set[tuple[str, str]] = set()
                for announcement in _ANNOUNCEMENT_RE.finditer(text):
                    action = announcement.group(1).lower()
                    names, error = _announcement_names(announcement.group(2))
                    if error is not None:
                        violate(relative, line_number, "tools_announcement", error)
                        continue
                    if action == "added":
                        loadable_tools.update(names)
                    else:
                        not_loadable = tuple(name for name in names if name not in loadable_tools)
                        if not_loadable:
                            violate(
                                relative,
                                line_number,
                                "tools_announcement",
                                "tools_removed 移除了当前不可加载的工具："
                                + ", ".join(not_loadable),
                            )
                        loadable_tools.difference_update(names)
                    checked_names.update((action, name) for name in names)
                    unexpected_names = unexpected(names)
                    if unexpected_names:
                        violate(
                            relative,
                            line_number,
                            "tools_announcement",
                            f"tools_{action} 公告含不受控工具：{', '.join(unexpected_names)}",
                        )
                    else:
                        unexpected_loadable = unexpected(sorted(loadable_tools))
                        if unexpected_loadable:
                            violate(
                                relative,
                                line_number,
                                "tools_announcement",
                                "折叠后的可加载集合含不受控工具："
                                + ", ".join(unexpected_loadable),
                            )

                remainder = _ANNOUNCEMENT_RE.sub("", text)
                if _ANNOUNCEMENT_TAG_RE.search(remainder):
                    violate(
                        relative,
                        line_number,
                        "tools_announcement",
                        "消息含未闭合或格式错误的工具公告标签",
                    )

                for action, value in _loadable_meta(message):
                    names = _names_from_json(value)
                    if names is None:
                        violate(
                            relative,
                            line_number,
                            "tools_announcement",
                            f"loadable-tools meta.{action} 不是工具名列表",
                        )
                        continue
                    new_names = tuple(
                        name for name in names if (action, name) not in checked_names
                    )
                    unexpected_names = unexpected(new_names)
                    if unexpected_names:
                        violate(
                            relative,
                            line_number,
                            "tools_announcement",
                            f"loadable-tools meta.{action} 含不受控工具："
                            + ", ".join(unexpected_names),
                        )

        if not saw_profile_bind:
            violate(
                relative,
                1,
                "profile_tools_mismatch",
                "wire 缺少有效的 profile.bind.activeToolNames",
            )
        if not saw_tools_snapshot:
            violate(
                relative,
                1,
                "tool_not_allowed",
                "wire 缺少有效的 tools.settled 或 llm.tools_snapshot",
            )
        if is_main and not saw_plugin_session_start:
            violate(
                relative,
                1,
                "plugin_injected",
                "主 agent wire 缺少 plugin.session_start",
            )

    return SessionAuditResult(
        clean=not violations,
        files_checked=files_checked,
        violations=tuple(violations),
    )


__all__ = ["AuditViolation", "SessionAuditResult", "audit_kimi_session"]
