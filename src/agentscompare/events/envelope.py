"""标准事件 envelope 的构建、规范序列化与严格解析。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from agentscompare.errors import AgentsCompareError

if TYPE_CHECKING:
    from agentscompare.events.converters import ConvertedEvent

_ENVELOPE_KEYS = frozenset(
    {"run_id", "sequence", "timestamp", "event_type", "payload", "raw_artifact_ref"}
)


def build_envelope(
    run_id: str,
    sequence: int,
    raw_line_no: int,
    converted: ConvertedEvent,
    received_at: str,
) -> dict:
    """从转换结果构建由原始行派生的标准事件。"""
    return {
        "run_id": run_id,
        "sequence": sequence,
        "timestamp": converted.timestamp
        if converted.timestamp is not None
        else received_at,
        "event_type": converted.event_type,
        "payload": converted.payload,
        "raw_artifact_ref": f"runs/{run_id}/raw-events.jsonl#L{raw_line_no}",
    }


def serialize_envelope(envelope: dict) -> bytes:
    """按冻结的 JSON 规范序列化 envelope，并追加一个换行符。"""
    text = json.dumps(
        envelope,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8")


def parse_envelope_line(data: bytes) -> dict:
    """解析并校验一条标准事件，损坏时抛出稳定的 events_corrupt 错误。"""
    try:
        text = data.decode("utf-8")
        envelope = json.loads(text, parse_constant=_reject_non_json_number)
    except (UnicodeDecodeError, ValueError) as exc:
        raise AgentsCompareError("events_corrupt", "事件行不是合法的 UTF-8 JSON") from exc

    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS:
        raise _corrupt("事件 envelope 的键集合不符合约定")
    if not isinstance(envelope["run_id"], str):
        raise _corrupt("事件 envelope 的 run_id 必须是字符串")
    if (
        not isinstance(envelope["sequence"], int)
        or isinstance(envelope["sequence"], bool)
        or envelope["sequence"] < 1
    ):
        raise _corrupt("事件 envelope 的 sequence 必须是正整数")
    if not isinstance(envelope["timestamp"], str):
        raise _corrupt("事件 envelope 的 timestamp 必须是字符串")
    if not isinstance(envelope["event_type"], str):
        raise _corrupt("事件 envelope 的 event_type 必须是字符串")
    if not isinstance(envelope["payload"], dict):
        raise _corrupt("事件 envelope 的 payload 必须是 JSON object")
    if envelope["raw_artifact_ref"] is not None and not isinstance(
        envelope["raw_artifact_ref"], str
    ):
        raise _corrupt("事件 envelope 的 raw_artifact_ref 必须是字符串或 null")
    return envelope


def _corrupt(message: str) -> AgentsCompareError:
    return AgentsCompareError("events_corrupt", message)


def _reject_non_json_number(_value: str) -> None:
    raise ValueError("non-standard JSON number")
