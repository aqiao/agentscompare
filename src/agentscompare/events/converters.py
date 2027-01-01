"""确定性的原始行转换器。

任何转换逻辑变更都必须同步提高对应转换器的 version 字符串，确保派生事件可追踪、可重放。
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Protocol

from agentscompare.errors import AgentsCompareError

DEFAULT_CONVERTER = "generic-jsonl"


@dataclass(frozen=True)
class RawLine:
    """一行不含换行符的原始输出及其接收时间。"""

    line_no: int
    data: bytes
    received_at: str


@dataclass(frozen=True)
class ConvertedEvent:
    """尚未分配 Run 和 sequence 的转换结果。"""

    event_type: str
    payload: dict
    timestamp: str | None


class EventConverter(Protocol):
    """原始行转换器协议；实现必须是纯函数且确定。"""

    name: str
    version: str

    def convert(self, line: RawLine) -> list[ConvertedEvent]: ...


class GenericJsonlConverter:
    """把 JSON object 原始行转换为 agent.raw_event。"""

    name = DEFAULT_CONVERTER
    version = "1"

    def convert(self, line: RawLine) -> list[ConvertedEvent]:
        if not line.data.strip():
            return []
        value = _parse_json_object(self, line)
        if isinstance(value, ConvertedEvent):
            return [value]
        return [ConvertedEvent("agent.raw_event", {"data": value}, None)]


class KimiStreamJsonConverter:
    """把 Kimi stream-json 原始行转换为标准 Agent 事件。"""

    name = "kimi-stream-json"
    version = "1"

    def convert(self, line: RawLine) -> list[ConvertedEvent]:
        if not line.data.strip():
            return []
        value = _parse_json_object(self, line)
        if isinstance(value, ConvertedEvent):
            return [value]

        raw_event = ConvertedEvent("agent.raw_event", {"data": value}, None)
        role = value.get("role")
        if role == "meta":
            event_type = value.get("type")
            if event_type == "system.version":
                version = value.get("version")
                if isinstance(version, str):
                    return [
                        ConvertedEvent(
                            "agent.session_started",
                            {"agent": "kimi", "version": version},
                            None,
                        )
                    ]
            elif event_type == "session.resume_hint":
                session_id = value.get("session_id")
                if isinstance(session_id, str):
                    return [
                        ConvertedEvent(
                            "agent.session_reported", {"session_id": session_id}, None
                        )
                    ]
            return [raw_event]

        if role == "assistant":
            content = value.get("content")
            tool_calls = value.get("tool_calls", [])
            if ("content" in value and not isinstance(content, str)) or not isinstance(
                tool_calls, list
            ):
                return [raw_event]

            events = []
            if content:
                events.append(
                    ConvertedEvent(
                        "agent.message", {"role": "assistant", "content": content}, None
                    )
                )
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    return [raw_event]
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    return [raw_event]
                tool_call_id = tool_call.get("id")
                tool = function.get("name")
                arguments = function.get("arguments")
                if not all(isinstance(item, str) for item in (tool_call_id, tool, arguments)):
                    return [raw_event]
                events.append(
                    ConvertedEvent(
                        "agent.tool_started",
                        {
                            "tool_call_id": tool_call_id,
                            "tool": tool,
                            "arguments": arguments,
                        },
                        None,
                    )
                )
            return events or [raw_event]

        if role == "tool":
            tool_call_id = value.get("tool_call_id")
            content = value.get("content")
            if isinstance(tool_call_id, str) and isinstance(content, str):
                return [
                    ConvertedEvent(
                        "agent.tool_completed",
                        {"tool_call_id": tool_call_id, "content": content},
                        None,
                    )
                ]

        return [raw_event]


def convert_line(converter: EventConverter, line: RawLine) -> list[ConvertedEvent]:
    """调用转换器，把任何转换异常表示为确定的解析失败事件。"""
    try:
        return converter.convert(line)
    except Exception:
        return [_parse_failure(converter, line, "converter_error", "converter raised an exception")]


def get_converter(name: str) -> EventConverter:
    """按名称返回当前代码版本的转换器。"""
    converter_class = {
        DEFAULT_CONVERTER: GenericJsonlConverter,
        KimiStreamJsonConverter.name: KimiStreamJsonConverter,
    }.get(name)
    if converter_class is not None:
        return converter_class()
    raise AgentsCompareError(
        "unknown_converter",
        f"未知事件转换器：{name}",
        {"converter": name},
    )


def _parse_json_object(
    converter: EventConverter, line: RawLine
) -> dict | ConvertedEvent:
    try:
        text = line.data.decode("utf-8")
    except UnicodeDecodeError:
        return _parse_failure(converter, line, "invalid_utf8", "line is not valid UTF-8")
    try:
        value = json.loads(text, parse_constant=_reject_non_json_number)
    except ValueError:
        return _parse_failure(converter, line, "invalid_json", "line is not valid JSON")
    if not isinstance(value, dict):
        return _parse_failure(converter, line, "not_object", "line is not a JSON object")
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except ValueError:
        return _parse_failure(converter, line, "invalid_json", "line is not valid JSON")
    return value


def _parse_failure(
    converter: EventConverter,
    line: RawLine,
    error: str,
    message: str,
) -> ConvertedEvent:
    return ConvertedEvent(
        event_type="event.parse_failed",
        payload={
            "error": error,
            "message": message,
            "raw_line": line.line_no,
            "raw_sha256": hashlib.sha256(line.data).hexdigest(),
            "raw_length": len(line.data),
            "converter": converter.name,
            "converter_version": converter.version,
        },
        timestamp=None,
    )


def _reject_non_json_number(_value: str) -> None:
    raise ValueError("non-standard JSON number")
