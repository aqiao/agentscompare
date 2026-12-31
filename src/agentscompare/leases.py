from __future__ import annotations

import os
import socket
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from agentscompare import run_state
from agentscompare.errors import AgentsCompareError
from agentscompare.store import transaction


@dataclass(frozen=True)
class LeaseRecord:
    run_id: str
    owner_id: str
    owner_pid: int
    owner_host: str
    acquired_at: str
    heartbeat_at: str
    expires_at: str
    agent_pid: int | None
    agent_pgid: int | None
    control_dir: str | None
    deadline_at: str | None
    cancel_requested_at: str | None
    cancel_reason: str | None
    released_at: str | None


def new_owner_id() -> str:
    return uuid.uuid4().hex


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds")


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _record(row: sqlite3.Row) -> LeaseRecord:
    return LeaseRecord(**dict(row))


def get_lease(conn: sqlite3.Connection, run_id: str) -> LeaseRecord | None:
    row = conn.execute("SELECT * FROM run_lease WHERE run_id = ?", (run_id,)).fetchone()
    return None if row is None else _record(row)


def _require_lease(conn: sqlite3.Connection, run_id: str) -> LeaseRecord:
    lease = get_lease(conn, run_id)
    if lease is None:
        raise AgentsCompareError("run_lease_lost", f"Run 租约不存在：{run_id}", {"run_id": run_id})
    return lease


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def is_lease_stale(lease: LeaseRecord, *, now: datetime | None = None) -> bool:
    moment = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if _parse_timestamp(lease.expires_at) < moment:
        return True
    return lease.owner_host == socket.gethostname() and not _process_exists(lease.owner_pid)


def acquire_lease(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    owner_id: str,
    ttl_seconds: float = 30.0,
) -> LeaseRecord:
    now = datetime.now(UTC)
    now_text = _timestamp(now)
    expires_at = _timestamp(now + timedelta(seconds=ttl_seconds))
    owner_pid = os.getpid()
    owner_host = socket.gethostname()

    with transaction(conn):
        current = get_lease(conn, run_id)
        if current is None:
            if conn.execute("SELECT 1 FROM run WHERE id = ?", (run_id,)).fetchone() is None:
                raise AgentsCompareError("run_not_found", f"Run 不存在：{run_id}")
            conn.execute(
                """
                INSERT INTO run_lease (
                    run_id, owner_id, owner_pid, owner_host,
                    acquired_at, heartbeat_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, owner_id, owner_pid, owner_host, now_text, now_text, expires_at),
            )
        else:
            stale = is_lease_stale(current, now=now)
            cursor = conn.execute(
                """
                UPDATE run_lease
                SET owner_id = ?, owner_pid = ?, owner_host = ?,
                    acquired_at = ?, heartbeat_at = ?, expires_at = ?, released_at = NULL
                WHERE run_id = ?
                  AND (
                      owner_id = ? OR released_at IS NOT NULL OR expires_at < ?
                      OR (owner_host = ? AND owner_pid = ? AND ? = 1)
                  )
                """,
                (
                    owner_id,
                    owner_pid,
                    owner_host,
                    now_text,
                    now_text,
                    expires_at,
                    run_id,
                    owner_id,
                    now_text,
                    current.owner_host,
                    current.owner_pid,
                    int(stale),
                ),
            )
            if cursor.rowcount != 1:
                raise AgentsCompareError(
                    "run_lease_held",
                    f"Run 租约仍由其他控制进程持有：{run_id}",
                    {"owner_id": current.owner_id, "expires_at": current.expires_at},
                )
        return _require_lease(conn, run_id)


def heartbeat(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    owner_id: str,
    ttl_seconds: float = 30.0,
) -> LeaseRecord:
    now = datetime.now(UTC)
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE run_lease
            SET heartbeat_at = ?, expires_at = ?
            WHERE run_id = ? AND owner_id = ? AND released_at IS NULL
            """,
            (
                _timestamp(now),
                _timestamp(now + timedelta(seconds=ttl_seconds)),
                run_id,
                owner_id,
            ),
        )
        if cursor.rowcount != 1:
            current = get_lease(conn, run_id)
            raise AgentsCompareError(
                "run_lease_lost",
                f"控制进程已失去 Run 租约：{run_id}",
                {
                    "run_id": run_id,
                    "owner_id": owner_id,
                    "current_owner_id": None if current is None else current.owner_id,
                },
            )
        return _require_lease(conn, run_id)


def record_agent_process(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    owner_id: str,
    agent_pid: int,
    agent_pgid: int,
    control_dir: str,
    deadline_at: str,
) -> LeaseRecord:
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE run_lease
            SET agent_pid = ?, agent_pgid = ?, control_dir = ?, deadline_at = ?
            WHERE run_id = ? AND owner_id = ? AND released_at IS NULL
            """,
            (agent_pid, agent_pgid, control_dir, deadline_at, run_id, owner_id),
        )
        if cursor.rowcount != 1:
            raise AgentsCompareError(
                "run_lease_lost",
                f"控制进程已失去 Run 租约，不能登记 Agent 进程：{run_id}",
                {"run_id": run_id, "owner_id": owner_id},
            )
        return _require_lease(conn, run_id)


def request_cancel(conn: sqlite3.Connection, run_id: str, reason: str) -> LeaseRecord:
    with transaction(conn):
        run = conn.execute("SELECT status FROM run WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise AgentsCompareError("run_not_found", f"Run 不存在：{run_id}")
        if run_state.is_terminal(run["status"]):
            raise AgentsCompareError(
                "run_not_active",
                f"Run 已进入终态，不能请求取消：{run_id}",
                {"run_id": run_id, "status": run["status"]},
            )
        cursor = conn.execute(
            """
            UPDATE run_lease
            SET cancel_requested_at = ?, cancel_reason = ?
            WHERE run_id = ?
            """,
            (_utc_now(), reason, run_id),
        )
        if cursor.rowcount != 1:
            raise AgentsCompareError(
                "run_lease_not_found", f"Run 没有可写入取消请求的租约：{run_id}", {"run_id": run_id}
            )
        return _require_lease(conn, run_id)


def release_lease(conn: sqlite3.Connection, run_id: str, *, owner_id: str) -> None:
    with transaction(conn):
        current = get_lease(conn, run_id)
        if current is None:
            return
        if current.owner_id != owner_id:
            raise AgentsCompareError(
                "run_lease_lost",
                f"控制进程不持有 Run 租约，不能释放：{run_id}",
                {"run_id": run_id, "owner_id": owner_id, "current_owner_id": current.owner_id},
            )
        if current.released_at is None:
            conn.execute(
                """
                UPDATE run_lease SET released_at = ?
                WHERE run_id = ? AND owner_id = ? AND released_at IS NULL
                """,
                (_utc_now(), run_id, owner_id),
            )
