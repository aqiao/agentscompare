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
        try:
            text = line.data.decode("utf-8")
        except UnicodeDecodeError:
            return [_parse_failure(self, line, "invalid_utf8", "line is not valid UTF-8")]
        try:
            value = json.loads(text, parse_constant=_reject_non_json_number)
        except ValueError:
            return [_parse_failure(self, line, "invalid_json", "line is not valid JSON")]
        if not isinstance(value, dict):
            return [_parse_failure(self, line, "not_object", "line is not a JSON object")]
        try:
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except ValueError:
            return [_parse_failure(self, line, "invalid_json", "line is not valid JSON")]
        return [ConvertedEvent("agent.raw_event", {"data": value}, None)]


def convert_line(converter: EventConverter, line: RawLine) -> list[ConvertedEvent]:
    """调用转换器，把任何转换异常表示为确定的解析失败事件。"""
    try:
        return converter.convert(line)
    except Exception:
        return [_parse_failure(converter, line, "converter_error", "converter raised an exception")]


def get_converter(name: str) -> EventConverter:
    """按名称返回当前代码版本的转换器。"""
    if name == DEFAULT_CONVERTER:
        return GenericJsonlConverter()
    raise AgentsCompareError(
        "unknown_converter",
        f"未知事件转换器：{name}",
        {"converter": name},
    )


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
