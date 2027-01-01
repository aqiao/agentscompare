"""Run 级用量采集、会话证据归档和标价成本记录。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from agentscompare import artifacts, paths, pricebook, run_control, runs, store
from agentscompare.adapters.spi import (
    AgentAdapter,
    PreparedRun,
    Unsupported,
    UsageRecords,
    get_adapter,
)
from agentscompare.errors import AgentsCompareError

_FINISHED_STATUSES = frozenset(
    {"collecting", "succeeded", "failed", "timed_out", "cancelled"}
)


@dataclass(frozen=True)
class UsageCollectResult:
    run_id: str
    usage_source: str
    unavailable_reason: str | None
    price_book_version: str | None
    usage: tuple[dict[str, Any], ...]
    cost_records: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "usage_source": self.usage_source,
            "unavailable_reason": self.unavailable_reason,
            "price_book_version": self.price_book_version,
            "usage": list(self.usage),
            "cost_records": list(self.cost_records),
        }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _store_artifact(
    conn: sqlite3.Connection,
    run_id: str,
    name: str,
    data: bytes,
    kind: str,
    runtime_dir: Path | None,
) -> artifacts.ArtifactRecord:
    relative = f"runs/{run_id}/{name}"
    target = artifacts.run_dir(run_id, runtime_dir=runtime_dir) / name
    if target.exists():
        sha256, size = artifacts.file_digest(target)
        row = conn.execute(
            """
            SELECT * FROM artifact
            WHERE run_id = ? AND path = ? AND sha256 = ? AND size_bytes = ?
            """,
            (run_id, relative, sha256, size),
        ).fetchone()
        if row is not None:
            return artifacts.ArtifactRecord(**dict(row))
        previous = conn.execute(
            "SELECT 1 FROM artifact WHERE run_id = ? AND path = ?", (run_id, relative)
        ).fetchone()
        if previous is not None:
            raise AgentsCompareError(
                "artifact_conflict", f"产物内容在回收后发生变化：{target}", {"path": relative}
            )
        return artifacts.register_artifact(conn, run_id, name, kind, runtime_dir=runtime_dir)
    return artifacts.write_artifact(conn, run_id, name, data, kind, runtime_dir=runtime_dir)


def _archive_usage_sources(
    conn: sqlite3.Connection,
    run_id: str,
    adapter: AgentAdapter,
    prepared: PreparedRun,
    runtime_dir: Path | None,
) -> None:
    source_files = getattr(adapter, "usage_source_files", None)
    if not callable(source_files):
        return
    for name, source in source_files(prepared):
        _store_artifact(conn, run_id, name, source.read_bytes(), "raw_log", runtime_dir)


def _resolve_adapter_and_prepared(
    run: runs.RunRecord,
    adapter: AgentAdapter | None,
    prepared: PreparedRun | None,
) -> tuple[AgentAdapter, PreparedRun]:
    if adapter is None:
        if run.agent_type != "kimi":
            raise AgentsCompareError(
                "usage_adapter_unavailable",
                f"无法为 Agent 类型 {run.agent_type} 自动构造用量 Adapter",
                {"run_id": run.id, "agent_type": run.agent_type},
            )
        adapter = get_adapter("kimi", kimi_version=run.agent_version)
    if prepared is None:
        if not run.sandbox_path:
            raise AgentsCompareError(
                "usage_adapter_unavailable",
                f"Run {run.id} 没有可用于恢复 PreparedRun 的沙箱路径",
                {"run_id": run.id, "agent_type": run.agent_type},
            )
        prepared = run_control.load_prepared(Path(run.sandbox_path))
    return adapter, prepared


def _explicit_price_book(
    conn: sqlite3.Connection, run: runs.RunRecord, path: Path
) -> pricebook.PriceBook:
    book = pricebook.load_price_book(path)
    if run.price_book_version is not None and run.price_book_version != book.version:
        raise AgentsCompareError(
            "price_book_mismatch",
            f"价目表版本 {book.version} 与 Run 冻结的版本 {run.price_book_version} 不一致",
            {
                "run_id": run.id,
                "run_price_book_version": run.price_book_version,
                "price_book_version": book.version,
            },
        )
    pricebook.register_price_book(conn, book)
    return book


def _registered_price_book_path(items_ref: str) -> tuple[Path, str]:
    reference, separator, expected_sha256 = items_ref.rpartition("#sha256=")
    if not separator or not reference or not expected_sha256:
        raise ValueError("items_ref 缺少路径或 SHA-256")
    path = Path(reference)
    if not path.is_absolute():
        path = paths.workspace_root() / path
    return path, expected_sha256


def _frozen_price_book(
    conn: sqlite3.Connection, run: runs.RunRecord
) -> tuple[pricebook.PriceBook | None, str | None]:
    row = conn.execute(
        "SELECT items_ref FROM price_book WHERE version = ?", (run.price_book_version,)
    ).fetchone()
    if row is None:
        return None, "price_book_not_found"
    try:
        path, expected_sha256 = _registered_price_book_path(row["items_ref"])
    except (TypeError, ValueError):
        return None, "price_book_items_ref_invalid"
    try:
        book = pricebook.load_price_book(path)
    except AgentsCompareError as exc:
        if exc.code in {"price_book_not_found", "price_book_invalid"}:
            return None, exc.code
        raise
    if book.sha256 != expected_sha256:
        return None, "price_book_hash_mismatch"
    if book.version != run.price_book_version:
        return None, "price_book_version_mismatch"
    return book, None


def _select_price_book(
    conn: sqlite3.Connection, run: runs.RunRecord, path: Path | None
) -> tuple[pricebook.PriceBook | None, str | None]:
    if path is not None:
        return _explicit_price_book(conn, run, path), None
    if run.price_book_version is not None:
        return _frozen_price_book(conn, run)
    return None, None


def _usage_json(
    records: UsageRecords | None, unavailable: dict[str, Any] | None
) -> bytes:
    if records is not None:
        values = [record.to_dict() for record in records.records]
    else:
        values = [unavailable]
    lines = [
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for value in values
    ]
    return "".join(f"{line}\n" for line in lines).encode("utf-8")


def _database_quantity(quantity: Decimal) -> int | float:
    if quantity == quantity.to_integral_value():
        return int(quantity)
    return float(quantity)


def _cost_record(
    run: runs.RunRecord,
    book: pricebook.PriceBook | None,
    resource: str,
    charge_type: str,
    quantity: Decimal | None,
    unit: str | None,
    amount: Decimal | None,
) -> dict[str, Any]:
    return {
        "id": "cost_" + uuid.uuid4().hex,
        "lifecycle_stage": run.lifecycle_stage,
        "charge_type": charge_type,
        "provider": run.agent_type,
        "resource": resource,
        "consumed_quantity": None if quantity is None else _database_quantity(quantity),
        "consumed_unit": unit,
        "billed_cost": None,
        "effective_cost": None,
        "list_cost": None if amount is None else pricebook.format_amount(amount),
        "currency": None if book is None else book.currency,
        "price_book_version": None if book is None else book.version,
    }


def _cost_records(
    run: runs.RunRecord,
    records: UsageRecords | None,
    book: pricebook.PriceBook | None,
    unavailable: dict[str, Any] | None,
) -> tuple[dict[str, Any], ...]:
    if records is None:
        resource = run.resolved_model or run.requested_model or "unknown"
        item = None if book is None else pricebook.find_price_item(book, run.agent_type, resource)
        return (
            _cost_record(
                run,
                book,
                resource,
                "usage" if item is None else item.charge_type,
                None,
                None if unavailable is None else unavailable.get("unit"),
                None,
            ),
        )

    groups: dict[tuple[str | None, str], tuple[Decimal, str]] = {}
    for record in records.records:
        key = (record.model, record.kind)
        quantity = Decimal(str(record.quantity))
        if key in groups:
            previous_quantity, unit = groups[key]
            groups[key] = (previous_quantity + quantity, unit)
        else:
            groups[key] = (quantity, record.unit)

    result = []
    for (model, token_type), (quantity, unit) in groups.items():
        resource = model or run.resolved_model or run.requested_model or "unknown"
        item = None if book is None else pricebook.find_price_item(book, run.agent_type, resource)
        amount = (
            None
            if item is None
            else pricebook.list_cost(item, token_type, quantity)
        )
        result.append(
            _cost_record(
                run,
                book,
                resource,
                "usage" if item is None else item.charge_type,
                quantity,
                unit,
                amount,
            )
        )
    return tuple(result)


def _insert_usage(
    conn: sqlite3.Connection,
    run_id: str,
    records: UsageRecords | None,
    unavailable: dict[str, Any] | None,
    recorded_at: str,
) -> tuple[dict[str, Any], ...]:
    output = []
    if records is not None:
        values = []
        for sequence, record in enumerate(records.records, 1):
            values.append(
                (
                    "usage_" + uuid.uuid4().hex,
                    run_id,
                    sequence,
                    record.channel,
                    "reported",
                    record.unit,
                    record.quantity,
                    record.kind,
                    record.model,
                    record.source_ref,
                    record.parser_version,
                    recorded_at,
                )
            )
            output.append(
                {
                    "sequence": sequence,
                    "channel": record.channel,
                    "source": "reported",
                    "unit": record.unit,
                    "quantity": record.quantity,
                    "token_type": record.kind,
                    "model": record.model,
                    "raw_ref": record.source_ref,
                    "parser_version": record.parser_version,
                }
            )
    else:
        assert unavailable is not None
        values = [
            (
                "usage_" + uuid.uuid4().hex,
                run_id,
                1,
                unavailable["channel"],
                "unavailable",
                unavailable["unit"],
                None,
                None,
                None,
                unavailable["raw_ref"],
                unavailable["parser_version"],
                recorded_at,
            )
        ]
        output.append(
            {
                "sequence": 1,
                "channel": unavailable["channel"],
                "source": "unavailable",
                "unit": unavailable["unit"],
                "quantity": None,
                "token_type": None,
                "model": None,
                "raw_ref": unavailable["raw_ref"],
                "parser_version": unavailable["parser_version"],
            }
        )
    conn.executemany(
        """
        INSERT INTO usage (
            id, run_id, sequence, channel, source, unit, quantity, token_type,
            model, raw_ref, parser_version, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    return tuple(output)


def _insert_cost_records(
    conn: sqlite3.Connection,
    run: runs.RunRecord,
    records: tuple[dict[str, Any], ...],
    created_at: str,
) -> None:
    conn.executemany(
        """
        INSERT INTO cost_record (
            id, run_id, cost_object_type, cost_object_id, lifecycle_stage,
            charge_type, provider, resource, consumed_quantity, consumed_unit,
            billed_cost, effective_cost, list_cost, currency, price_book_version,
            billing_period, created_at
        ) VALUES (?, ?, 'run', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record["id"],
                run.id,
                run.id,
                record["lifecycle_stage"],
                record["charge_type"],
                record["provider"],
                record["resource"],
                record["consumed_quantity"],
                record["consumed_unit"],
                record["billed_cost"],
                record["effective_cost"],
                record["list_cost"],
                record["currency"],
                record["price_book_version"],
                run.created_at[:7],
                created_at,
            )
            for record in records
        ],
    )


def collect_run_usage(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    adapter: AgentAdapter | None = None,
    prepared: PreparedRun | None = None,
    price_book_path: Path | None = None,
    runtime_dir: Path | None = None,
) -> UsageCollectResult:
    run = runs.get_run(conn, run_id)
    if run.status not in _FINISHED_STATUSES:
        raise AgentsCompareError(
            "run_not_finished",
            f"Run {run_id} 的状态为 {run.status}，结束后才能采集用量",
            {"run_id": run_id, "status": run.status},
        )
    book, price_book_reason = _select_price_book(conn, run, price_book_path)
    adapter, prepared = _resolve_adapter_and_prepared(run, adapter, prepared)
    _archive_usage_sources(conn, run_id, adapter, prepared, runtime_dir)

    records: UsageRecords | None
    unavailable: dict[str, Any] | None = None
    unavailable_reason: str | None = None
    unsupported = False
    try:
        collected = adapter.collect_usage(prepared)
    except AgentsCompareError as exc:
        if exc.code != "usage_unavailable":
            raise
        details = exc.details or {}
        unavailable_reason = str(details.get("reason") or exc.message)
        unavailable = {
            "channel": details.get("channel"),
            "source": "unavailable",
            "unit": details.get("unit"),
            "quantity": None,
            "token_type": None,
            "model": None,
            "raw_ref": details.get("path"),
            "parser_version": details.get("parser_version"),
            "reason": unavailable_reason,
        }
        records = None
    else:
        if isinstance(collected, Unsupported):
            unsupported = True
            unavailable_reason = collected.reason
            unavailable = {
                "channel": None,
                "source": "unavailable",
                "unit": None,
                "quantity": None,
                "token_type": None,
                "model": None,
                "raw_ref": None,
                "parser_version": None,
                "reason": unavailable_reason,
            }
            records = None
        else:
            records = collected

    _store_artifact(
        conn,
        run_id,
        "usage.jsonl",
        _usage_json(records, unavailable),
        "usage",
        runtime_dir,
    )
    timestamp = _now()
    with store.transaction(conn):
        conn.execute("DELETE FROM usage WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM cost_record WHERE run_id = ?", (run_id,))
        if unsupported:
            usage_rows = ()
        else:
            usage_rows = _insert_usage(conn, run_id, records, unavailable, timestamp)
        costs = _cost_records(run, records, book, unavailable)
        _insert_cost_records(conn, run, costs, timestamp)

    return UsageCollectResult(
        run_id=run_id,
        usage_source="reported" if records is not None else "unavailable",
        unavailable_reason=unavailable_reason or price_book_reason,
        price_book_version=None if book is None else book.version,
        usage=usage_rows,
        cost_records=costs,
    )


__all__ = ["UsageCollectResult", "collect_run_usage"]
