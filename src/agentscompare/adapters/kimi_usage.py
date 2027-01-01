"""从 Kimi 会话 wire 文件采集原生 token 用量。"""

from __future__ import annotations

import json
from pathlib import Path

from agentscompare.adapters.spi import PreparedRun, UsageRecord, UsageRecords
from agentscompare.errors import AgentsCompareError

KIMI_USAGE_PARSER_VERSION = "kimi-wire-usage/2.11.1/1"
SUPPORTED_KIMI_VERSIONS = frozenset({"2.11.1"})

_TOKEN_FIELDS = (
    ("inputOther", "input"),
    ("output", "output"),
    ("inputCacheRead", "cache_read"),
    ("inputCacheCreation", "cache_creation"),
)


def _usage_error(reason: str, message: str, path: Path | str | None) -> AgentsCompareError:
    return AgentsCompareError(
        "usage_unavailable",
        message,
        {
            "reason": reason,
            "channel": "session_file",
            "unit": "token",
            "parser_version": KIMI_USAGE_PARSER_VERSION,
            "path": None if path is None else str(path),
        },
    )


def _session_dir(prepared: PreparedRun, session_id: str | None) -> Path:
    stdout_path = prepared.control_dir / "stdout.log"
    if not session_id:
        raise _usage_error(
            "session_id_missing",
            "Kimi stdout 中没有 session.resume_hint.session_id",
            stdout_path,
        )
    sessions_root = Path(prepared.state["kimi_home"]) / "sessions"
    matches = [
        path / session_id for path in sessions_root.glob("*") if (path / session_id).is_dir()
    ]
    if not matches:
        raise _usage_error(
            "session_dir_not_found",
            f"找不到 Kimi 会话目录：{session_id}",
            sessions_root / "*" / session_id,
        )
    if len(matches) > 1:
        raise _usage_error(
            "session_dir_ambiguous",
            f"Kimi 会话 ID 匹配到多个目录：{session_id}",
            sessions_root / "*" / session_id,
        )
    return matches[0]


def _wire_files(session_dir: Path) -> tuple[tuple[str, Path], ...]:
    main = session_dir / "agents" / "main" / "wire.jsonl"
    files = []
    if main.is_file():
        files.append(("main", main))
    files.extend(
        (path.parent.name, path)
        for path in sorted(
            session_dir.glob("agents/*/wire.jsonl"),
            key=lambda path: path.parent.name,
        )
        if path.parent.name != "main" and path.is_file()
    )
    return tuple(
        (f"kimi-session/agents/{agent_dir}/wire.jsonl", path.resolve())
        for agent_dir, path in files
    )


def collect_kimi_usage(prepared: PreparedRun, *, session_id: str | None) -> UsageRecords:
    if prepared.state.get("kimi_version") not in SUPPORTED_KIMI_VERSIONS:
        raise _usage_error(
            "unsupported_kimi_version",
            f"不支持从 Kimi {prepared.state.get('kimi_version')} 会话采集用量",
            None,
        )
    session_dir = _session_dir(prepared, session_id)
    source_files = _wire_files(session_dir)
    if not source_files:
        raise _usage_error(
            "wire_missing",
            "Kimi 会话目录中没有 agents/*/wire.jsonl",
            session_dir / "agents" / "main" / "wire.jsonl",
        )

    records = []
    for relative_name, wire_path in source_files:
        try:
            lines = wire_path.read_bytes().split(b"\n")
        except OSError as exc:
            raise _usage_error(
                "wire_unparseable", f"无法读取 Kimi wire 文件：{exc}", wire_path
            ) from exc
        for line_number, raw_line in enumerate(lines, 1):
            if not raw_line.strip():
                continue
            try:
                value = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _usage_error(
                    "wire_unparseable",
                    f"Kimi wire 第 {line_number} 行不是有效 JSON：{exc}",
                    wire_path,
                ) from exc
            if not isinstance(value, dict):
                raise _usage_error(
                    "wire_unparseable",
                    f"Kimi wire 第 {line_number} 行不是 JSON object",
                    wire_path,
                )
            if value.get("type") != "usage.record":
                continue
            usage = value.get("usage")
            if not isinstance(usage, dict):
                raise _usage_error(
                    "wire_unparseable",
                    f"Kimi wire 第 {line_number} 行的 usage 不是 object",
                    wire_path,
                )
            for raw_field, kind in _TOKEN_FIELDS:
                if raw_field not in usage:
                    continue
                quantity = usage[raw_field]
                if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
                    raise _usage_error(
                        "wire_unparseable",
                        f"Kimi wire 第 {line_number} 行的 usage.{raw_field} 不是非负整数",
                        wire_path,
                    )
                records.append(
                    UsageRecord(
                        channel="session_file",
                        unit="token",
                        kind=kind,
                        quantity=quantity,
                        model=value.get("model"),
                        source_ref=(
                            f"runs/{prepared.run_spec.run_id}/{relative_name}#L{line_number}"
                        ),
                        parser_version=KIMI_USAGE_PARSER_VERSION,
                    )
                )

    if not records:
        raise _usage_error(
            "no_usage_records",
            "Kimi wire 文件中没有可采集的 usage.record",
            session_dir,
        )
    return UsageRecords(tuple(records))


def find_kimi_usage_source_files(
    prepared: PreparedRun, *, session_id: str | None
) -> tuple[tuple[str, Path], ...]:
    try:
        session_dir = _session_dir(prepared, session_id)
    except AgentsCompareError as exc:
        if exc.details and exc.details.get("reason") in {
            "session_id_missing",
            "session_dir_not_found",
            "session_dir_ambiguous",
        }:
            return ()
        raise
    return _wire_files(session_dir)


__all__ = [
    "KIMI_USAGE_PARSER_VERSION",
    "SUPPORTED_KIMI_VERSIONS",
    "collect_kimi_usage",
    "find_kimi_usage_source_files",
]
