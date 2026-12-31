"""原始事件记录、标准事件索引和确定性重新生成。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from agentscompare.artifacts import file_digest, register_artifact, run_dir, write_artifact
from agentscompare.errors import AgentsCompareError
from agentscompare.events.converters import (
    DEFAULT_CONVERTER,
    EventConverter,
    RawLine,
    convert_line,
    get_converter,
)
from agentscompare.events.envelope import (
    build_envelope,
    parse_envelope_line,
    serialize_envelope,
)
from agentscompare.store import transaction

RAW_EVENTS_NAME = "raw-events.jsonl"
EVENTS_NAME = "events.jsonl"
FILE_MODE = 0o600
_ACTIVE_RUN_STATUSES = frozenset({"preparing", "running", "collecting"})


@dataclass(frozen=True)
class RegenerateResult:
    """一次标准事件重新生成的摘要。"""

    converter: str
    converter_version: str
    event_count: int
    sha256: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _require_run(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT status FROM run WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise AgentsCompareError("run_not_found", f"Run 不存在：{run_id}")
    return row


def _resolve_converter(
    converter: str | EventConverter | None,
    recorded_name: str | None = None,
) -> EventConverter:
    if converter is None:
        return get_converter(recorded_name or DEFAULT_CONVERTER)
    if isinstance(converter, str):
        return get_converter(converter)
    return converter


def _payload_json(payload: dict) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _insert_event(conn: sqlite3.Connection, envelope: dict, *, ignore: bool = False) -> None:
    verb = "INSERT OR IGNORE" if ignore else "INSERT"
    conn.execute(
        f"""
        {verb} INTO event (
            run_id, sequence, timestamp, event_type, payload, raw_artifact_ref
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            envelope["run_id"],
            envelope["sequence"],
            envelope["timestamp"],
            envelope["event_type"],
            _payload_json(envelope["payload"]),
            envelope["raw_artifact_ref"],
        ),
    )


def _upsert_conversion(
    conn: sqlite3.Connection,
    run_id: str,
    converter: EventConverter,
    raw_sha256: str,
    events_sha256: str,
    event_count: int,
) -> None:
    conn.execute(
        """
        INSERT INTO event_conversion (
            run_id, converter, converter_version, raw_sha256, events_sha256,
            event_count, generated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id) DO UPDATE SET
            converter = excluded.converter,
            converter_version = excluded.converter_version,
            raw_sha256 = excluded.raw_sha256,
            events_sha256 = excluded.events_sha256,
            event_count = excluded.event_count,
            generated_at = excluded.generated_at
        """,
        (
            run_id,
            converter.name,
            converter.version,
            raw_sha256,
            events_sha256,
            event_count,
            _now(),
        ),
    )


def _complete_raw_lines(data: bytes) -> list[bytes]:
    if data and not data.endswith(b"\n"):
        raise AgentsCompareError("raw_index_mismatch", "raw-events.jsonl 末尾存在不完整行")
    return data.split(b"\n")[:-1] if data else []


def _read_event_file(path: Path, run_id: str) -> list[dict]:
    if not path.exists():
        return []
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        raise AgentsCompareError("events_corrupt", "events.jsonl 末尾存在不完整行")

    envelopes = []
    for expected_sequence, line in enumerate(data.split(b"\n")[:-1] if data else [], start=1):
        envelope = parse_envelope_line(line)
        if envelope["run_id"] != run_id:
            raise AgentsCompareError("events_corrupt", "events.jsonl 包含其他 Run 的事件")
        if envelope["sequence"] != expected_sequence:
            raise AgentsCompareError(
                "events_corrupt",
                "events.jsonl 的 sequence 必须从 1 开始严格连续",
                {"expected": expected_sequence, "actual": envelope["sequence"]},
            )
        envelopes.append(envelope)
    return envelopes


def _open_append(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)
        return os.fdopen(fd, "ab")
    except BaseException:
        os.close(fd)
        raise


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class EventRecorder:
    """逐行保存原始输出，并追加对应的标准事件和 SQLite 索引。"""

    def __init__(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        *,
        converter: str | EventConverter | None = None,
        runtime_dir: Path | None = None,
    ) -> None:
        self.conn = conn
        self.run_id = run_id
        self.converter = _resolve_converter(converter)
        self.runtime_dir = runtime_dir
        self.directory = run_dir(run_id, runtime_dir=runtime_dir)
        _require_run(conn, run_id)
        self.raw_path = self.directory / RAW_EVENTS_NAME
        self.events_path = self.directory / EVENTS_NAME

        raw_data = self.raw_path.read_bytes() if self.raw_path.exists() else b""
        raw_lines = _complete_raw_lines(raw_data)
        raw_rows = conn.execute(
            "SELECT line_no FROM raw_event_line WHERE run_id = ? ORDER BY line_no",
            (run_id,),
        ).fetchall()
        if [row["line_no"] for row in raw_rows] != list(range(1, len(raw_lines) + 1)):
            raise AgentsCompareError(
                "raw_index_mismatch",
                "raw-events.jsonl 的完整行数与 raw_event_line 索引不一致",
            )

        envelopes = _read_event_file(self.events_path, run_id)
        if envelopes:
            with transaction(conn):
                for envelope in envelopes:
                    _insert_event(conn, envelope, ignore=True)

        self._events = {envelope["sequence"]: envelope for envelope in envelopes}
        self._last_sequence = len(envelopes)
        self._raw_line_no = len(raw_lines)
        self._raw_offset = len(raw_data)
        self._closed = False
        self._raw_stream = _open_append(self.raw_path)
        try:
            self._events_stream = _open_append(self.events_path)
        except BaseException:
            self._raw_stream.close()
            raise

    def __enter__(self) -> EventRecorder:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.close()

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("EventRecorder 已关闭")

    def record_raw_line(self, data: bytes, *, received_at: str | None = None) -> list[dict]:
        """原样追加一行，转换它并返回本行产生的标准事件。"""
        self._require_open()
        received_at = _now() if received_at is None else received_at
        line_no = self._raw_line_no + 1
        line = RawLine(line_no, data, received_at)
        converted_events = convert_line(self.converter, line)
        envelopes = [
            build_envelope(
                self.run_id,
                self._last_sequence + index,
                line_no,
                converted,
                received_at,
            )
            for index, converted in enumerate(converted_events, start=1)
        ]

        self._raw_stream.write(data + b"\n")
        self._raw_stream.flush()
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO raw_event_line (
                    run_id, line_no, received_at, byte_offset, byte_length, sha256
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    self.run_id,
                    line_no,
                    received_at,
                    self._raw_offset,
                    len(data),
                    hashlib.sha256(data).hexdigest(),
                ),
            )
        self._raw_line_no = line_no
        self._raw_offset += len(data) + 1
        self.append_events(envelopes)
        return envelopes

    def append_events(self, envelopes: Iterable[dict]) -> None:
        """幂等追加标准事件，并检测内容冲突和 sequence 跳号。"""
        self._require_open()
        pending: list[dict] = []
        pending_by_sequence: dict[int, dict] = {}
        for envelope in envelopes:
            serialized = serialize_envelope(envelope)
            validated = parse_envelope_line(serialized[:-1])
            if validated["run_id"] != self.run_id:
                raise AgentsCompareError("events_corrupt", "事件 run_id 与记录器不一致")
            sequence = validated["sequence"]
            existing = pending_by_sequence.get(sequence, self._events.get(sequence))
            if existing is not None:
                if serialize_envelope(existing) != serialized:
                    raise AgentsCompareError(
                        "event_conflict",
                        f"事件 sequence {sequence} 已存在且内容不同",
                        {"sequence": sequence},
                    )
                continue

            expected = self._last_sequence + len(pending) + 1
            if sequence != expected:
                raise AgentsCompareError(
                    "event_sequence_gap",
                    f"事件 sequence 应为 {expected}，实际为 {sequence}",
                    {"expected": expected, "actual": sequence},
                )
            pending.append(validated)
            pending_by_sequence[sequence] = validated

        if not pending:
            return
        self._events_stream.write(b"".join(serialize_envelope(item) for item in pending))
        self._events_stream.flush()
        with transaction(self.conn):
            for envelope in pending:
                _insert_event(self.conn, envelope)
        for envelope in pending:
            self._events[envelope["sequence"]] = envelope
        self._last_sequence += len(pending)

    def close(self) -> None:
        """持久化两个文件，登记产物并记录本次转换版本和摘要。"""
        if self._closed:
            return
        for stream in (self._raw_stream, self._events_stream):
            stream.flush()
            os.fsync(stream.fileno())
        self._raw_stream.close()
        self._events_stream.close()
        self._closed = True

        register_artifact(
            self.conn, self.run_id, RAW_EVENTS_NAME, "raw_log", runtime_dir=self.runtime_dir
        )
        register_artifact(
            self.conn, self.run_id, EVENTS_NAME, "events", runtime_dir=self.runtime_dir
        )
        raw_sha256, _ = file_digest(self.raw_path)
        events_sha256, _ = file_digest(self.events_path)
        with transaction(self.conn):
            _upsert_conversion(
                self.conn,
                self.run_id,
                self.converter,
                raw_sha256,
                events_sha256,
                self._last_sequence,
            )


def _validated_raw_lines(
    conn: sqlite3.Connection,
    run_id: str,
    raw_data: bytes,
) -> Iterator[RawLine]:
    lines = _complete_raw_lines(raw_data)
    rows = conn.execute(
        """
        SELECT line_no, received_at, byte_offset, byte_length, sha256
        FROM raw_event_line WHERE run_id = ? ORDER BY line_no
        """,
        (run_id,),
    ).fetchall()
    if len(rows) != len(lines):
        raise AgentsCompareError("raw_index_mismatch", "原始事件行数与索引不一致")

    offset = 0
    for line_no, (data, row) in enumerate(zip(lines, rows, strict=True), start=1):
        if (
            row["line_no"] != line_no
            or row["byte_offset"] != offset
            or row["byte_length"] != len(data)
            or row["sha256"] != hashlib.sha256(data).hexdigest()
        ):
            raise AgentsCompareError(
                "raw_index_mismatch",
                f"原始事件第 {line_no} 行与索引不一致",
                {"line_no": line_no},
            )
        yield RawLine(line_no, data, row["received_at"])
        offset += len(data) + 1


def _replace_events_file(
    conn: sqlite3.Connection,
    run_id: str,
    target: Path,
    data: bytes,
    runtime_dir: Path | None,
) -> None:
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temporary = Path(temporary_name)
    published = False
    try:
        os.fchmod(fd, FILE_MODE)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        published = True
        _fsync_directory(target.parent)
        register_artifact(conn, run_id, EVENTS_NAME, "events", runtime_dir=runtime_dir)
    finally:
        if fd >= 0:
            os.close(fd)
        if not published:
            temporary.unlink(missing_ok=True)


def regenerate_events(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    converter: str | EventConverter | None = None,
    runtime_dir: Path | None = None,
    replace: bool = False,
) -> RegenerateResult:
    """只根据原始行及其索引导出标准事件，并重建对应 SQLite 行。"""
    directory = run_dir(run_id, runtime_dir=runtime_dir)
    run = _require_run(conn, run_id)
    if run["status"] in _ACTIVE_RUN_STATUSES:
        raise AgentsCompareError("run_active", f"Run 尚未结束，不能重新生成事件：{run_id}")

    raw_path = directory / RAW_EVENTS_NAME
    events_path = directory / EVENTS_NAME
    if not raw_path.exists():
        raise AgentsCompareError("raw_events_missing", f"原始事件文件不存在：{raw_path}")
    raw_data = raw_path.read_bytes()
    raw_lines = list(_validated_raw_lines(conn, run_id, raw_data))
    if events_path.exists() and not replace:
        raise AgentsCompareError("events_exist", f"标准事件文件已存在：{events_path}")

    recorded_name = None
    if converter is None:
        row = conn.execute(
            "SELECT converter FROM event_conversion WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is not None:
            recorded_name = row["converter"]
    selected = _resolve_converter(converter, recorded_name)

    envelopes = []
    for line in raw_lines:
        for converted in convert_line(selected, line):
            envelopes.append(
                build_envelope(
                    run_id,
                    len(envelopes) + 1,
                    line.line_no,
                    converted,
                    line.received_at,
                )
            )
    events_data = b"".join(serialize_envelope(envelope) for envelope in envelopes)

    if events_path.exists():
        _replace_events_file(conn, run_id, events_path, events_data, runtime_dir)
    else:
        write_artifact(conn, run_id, EVENTS_NAME, events_data, "events", runtime_dir=runtime_dir)

    raw_sha256 = hashlib.sha256(raw_data).hexdigest()
    events_sha256 = hashlib.sha256(events_data).hexdigest()
    with transaction(conn):
        conn.execute("DELETE FROM event WHERE run_id = ?", (run_id,))
        for envelope in envelopes:
            _insert_event(conn, envelope)
        _upsert_conversion(
            conn,
            run_id,
            selected,
            raw_sha256,
            events_sha256,
            len(envelopes),
        )

    return RegenerateResult(selected.name, selected.version, len(envelopes), events_sha256)
