"""控制进程重启后的 Run 租约接管、监控恢复和补回收。"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentscompare import leases, run_control, run_state, runs
from agentscompare.adapters import get_adapter
from agentscompare.adapters.process import AttachedAgentProcess
from agentscompare.adapters.spi import AgentAdapter, CandidateResult, PreparedRun
from agentscompare.errors import AgentsCompareError
from agentscompare.run_control import RunControlOptions
from agentscompare.runs import RunRecord
from agentscompare.store import connect


@dataclass(frozen=True)
class RecoveryDecision:
    run_id: str
    previous_status: str
    action: str
    reason: str


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _load_prepared(run: RunRecord, lease: leases.LeaseRecord) -> PreparedRun | None:
    source = lease.control_dir or run.sandbox_path
    if source is None:
        return None
    try:
        prepared = run_control.load_prepared(Path(source))
    except (AgentsCompareError, OSError):
        return None
    if prepared.run_spec.run_id != run.id or prepared.adapter_name != run.agent_type:
        return None
    if lease.control_dir is not None and prepared.control_dir != Path(lease.control_dir):
        return None
    return prepared


def _record_candidate(
    conn: sqlite3.Connection, run_id: str, candidate: CandidateResult
) -> None:
    if candidate.agent_session_id is not None:
        runs.update_run_runtime(conn, run_id, agent_session_id=candidate.agent_session_id)
    runs.record_agent_outcome(
        conn,
        run_id,
        delivery=candidate.delivery,
        native_status=candidate.native_status,
    )


def _heartbeat(
    conn: sqlite3.Connection, run_id: str, owner_id: str, options: RunControlOptions
) -> None:
    leases.heartbeat(conn, run_id, owner_id=owner_id, ttl_seconds=options.lease_ttl)


def _release(conn: sqlite3.Connection, run_id: str, owner_id: str) -> None:
    leases.release_lease(conn, run_id, owner_id=owner_id)


def _mark_control_lost(
    conn: sqlite3.Connection,
    run: RunRecord,
    *,
    owner_id: str,
    options: RunControlOptions,
) -> RecoveryDecision:
    try:
        _heartbeat(conn, run.id, owner_id, options)
        runs.record_agent_outcome(conn, run.id, delivery="not_sent", native_status="failed")
        runs.transition_run(conn, run.id, "failed", exit_reason="control_lost")
        return RecoveryDecision(run.id, run.status, "marked_failed", "control_lost")
    finally:
        _release(conn, run.id, owner_id)


def _terminal_from_exit(prepared: PreparedRun) -> tuple[str, str]:
    exit_data = _read_json(prepared.control_dir / "exit.json")
    if exit_data is None:
        return "failed", "agent_lost"
    if exit_data.get("start_failed"):
        return "failed", "start_failed"
    if exit_data.get("cancelled"):
        if exit_data.get("cancel_reason") == "timeout":
            return "timed_out", "timeout"
        return "cancelled", "cancel_requested"
    if exit_data.get("signal") is not None or exit_data.get("exit_code") is not None:
        if exit_data.get("exit_code") == 0:
            return "succeeded", "agent_exited"
        return "failed", "agent_exited"
    return "failed", "agent_lost"


def _collect_and_finish(
    conn: sqlite3.Connection,
    run: RunRecord,
    adapter: AgentAdapter,
    prepared: PreparedRun,
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None,
    action: str,
    forced_terminal: tuple[str, str] | None = None,
) -> RecoveryDecision:
    try:
        _heartbeat(conn, run.id, owner_id, options)
        candidate, collection_error = run_control._collect_with_fallback(
            conn, run.id, adapter, prepared, runtime_dir=runtime_dir
        )
        target, exit_reason = forced_terminal or _terminal_from_exit(prepared)
        _heartbeat(conn, run.id, owner_id, options)
        _record_candidate(conn, run.id, candidate)
        runs.transition_run(conn, run.id, target, exit_reason=exit_reason)
        if collection_error is not None:
            raise collection_error
        return RecoveryDecision(run.id, run.status, action, exit_reason)
    finally:
        _release(conn, run.id, owner_id)


def _mark_agent_lost_without_prepared(
    conn: sqlite3.Connection,
    run: RunRecord,
    *,
    owner_id: str,
    options: RunControlOptions,
    action: str,
) -> RecoveryDecision:
    try:
        _heartbeat(conn, run.id, owner_id, options)
        runs.record_agent_outcome(conn, run.id, delivery="unknown", native_status="unknown")
        runs.transition_run(conn, run.id, "failed", exit_reason="agent_lost")
        return RecoveryDecision(run.id, run.status, action, "agent_lost")
    finally:
        _release(conn, run.id, owner_id)


def _recover_collecting(
    conn: sqlite3.Connection,
    run: RunRecord,
    lease: leases.LeaseRecord,
    adapter_factory: Callable[[str], AgentAdapter],
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None,
) -> RecoveryDecision:
    prepared = _load_prepared(run, lease)
    if prepared is None:
        return _mark_agent_lost_without_prepared(
            conn, run, owner_id=owner_id, options=options, action="collected"
        )
    adapter = adapter_factory(run.agent_type)
    return _collect_and_finish(
        conn,
        run,
        adapter,
        prepared,
        owner_id=owner_id,
        options=options,
        runtime_dir=runtime_dir,
        action="collected",
    )


def _recover_lost_agent(
    conn: sqlite3.Connection,
    run: RunRecord,
    lease: leases.LeaseRecord,
    adapter_factory: Callable[[str], AgentAdapter],
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None,
) -> RecoveryDecision:
    if run.status == "running":
        _heartbeat(conn, run.id, owner_id, options)
        runs.transition_run(conn, run.id, "collecting")
    elif run.status == "preparing":
        _heartbeat(conn, run.id, owner_id, options)
        runs.transition_run(conn, run.id, "running")
        runs.transition_run(conn, run.id, "collecting")
    prepared = _load_prepared(run, lease)
    if prepared is None:
        return _mark_agent_lost_without_prepared(
            conn, run, owner_id=owner_id, options=options, action="marked_failed"
        )
    adapter = adapter_factory(run.agent_type)
    return _collect_and_finish(
        conn,
        run,
        adapter,
        prepared,
        owner_id=owner_id,
        options=options,
        runtime_dir=runtime_dir,
        action="marked_failed",
        forced_terminal=("failed", "agent_lost"),
    )


def _process_identity(process_data: dict[str, Any] | None) -> tuple[int, int, str] | None:
    if process_data is None:
        return None
    pid = process_data.get("pid")
    pgid = process_data.get("pgid")
    started_at = process_data.get("started_at")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(pgid, int)
        or isinstance(pgid, bool)
        or pgid <= 0
        or not isinstance(started_at, str)
        or not started_at
    ):
        return None
    return pid, pgid, started_at


def _valid_process_metadata(
    lease: leases.LeaseRecord, process_data: dict[str, Any] | None
) -> bool:
    identity = _process_identity(process_data)
    return (
        identity is not None
        and identity[0] == lease.agent_pid
        and identity[1] == lease.agent_pgid
    )


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_start_mismatch(process_data: dict[str, Any]) -> bool:
    identity = _process_identity(process_data)
    if identity is None:
        return True
    pid, _pgid, started_at = identity
    if not _process_exists(pid):
        return False
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    if result.returncode != 0:
        return _process_exists(pid)
    try:
        actual = datetime.strptime(
            " ".join(result.stdout.split()), "%a %b %d %H:%M:%S %Y"
        ).astimezone(UTC)
        expected = datetime.fromisoformat(started_at)
        if expected.tzinfo is None:
            expected = expected.replace(tzinfo=UTC)
        else:
            expected = expected.astimezone(UTC)
    except ValueError:
        return True
    startup_ms = process_data.get("startup_ms", 0)
    if not isinstance(startup_ms, int) or isinstance(startup_ms, bool) or startup_ms < 0:
        startup_ms = 0
    elapsed = (actual - expected).total_seconds()
    return abs(elapsed) > max(5.0, startup_ms / 1000 + 5.0)


def _stdout_offset(conn: sqlite3.Connection, run_id: str) -> int:
    row = conn.execute(
        """
        SELECT byte_offset, byte_length FROM raw_event_line
        WHERE run_id = ? ORDER BY line_no DESC LIMIT 1
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return 0
    return int(row["byte_offset"]) + int(row["byte_length"]) + 1


def _needs_attention(
    conn: sqlite3.Connection,
    run: RunRecord,
    *,
    owner_id: str,
    reason: str,
) -> RecoveryDecision:
    _release(conn, run.id, owner_id)
    return RecoveryDecision(run.id, run.status, "needs_attention", reason)


def _recover_untracked_preparation(
    conn: sqlite3.Connection,
    run: RunRecord,
    lease: leases.LeaseRecord,
    adapter_factory: Callable[[str], AgentAdapter],
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None,
) -> RecoveryDecision:
    prepared = _load_prepared(run, lease)
    if prepared is None:
        return _mark_control_lost(conn, run, owner_id=owner_id, options=options)
    process_path = prepared.control_dir / "process.json"
    process_data = _read_json(process_path)
    identity = _process_identity(process_data)
    if identity is None:
        if process_path.exists():
            return _needs_attention(
                conn, run, owner_id=owner_id, reason="process_metadata_mismatch"
            )
        return _mark_control_lost(conn, run, owner_id=owner_id, options=options)
    _pid, pgid, _started_at = identity
    if not _process_group_exists(pgid):
        adapter = adapter_factory(run.agent_type)
        return _collect_and_finish(
            conn,
            run,
            adapter,
            prepared,
            owner_id=owner_id,
            options=options,
            runtime_dir=runtime_dir,
            action="marked_failed",
            forced_terminal=("failed", "control_lost"),
        )
    reason = (
        "process_start_mismatch"
        if _process_start_mismatch(process_data)
        else "agent_process_untracked"
    )
    return _needs_attention(conn, run, owner_id=owner_id, reason=reason)


def _resume_agent(
    conn: sqlite3.Connection,
    run: RunRecord,
    lease: leases.LeaseRecord,
    adapter_factory: Callable[[str], AgentAdapter],
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None,
    monitor: bool,
) -> RecoveryDecision:
    if lease.agent_pgid is None or lease.agent_pid is None or lease.control_dir is None:
        return _needs_attention(conn, run, owner_id=owner_id, reason="agent_metadata_missing")
    if lease.agent_pgid <= 0 or lease.agent_pid <= 0:
        return _needs_attention(conn, run, owner_id=owner_id, reason="agent_metadata_invalid")

    group_exists = _process_group_exists(lease.agent_pgid)
    if not group_exists:
        return _recover_lost_agent(
            conn,
            run,
            lease,
            adapter_factory,
            owner_id=owner_id,
            options=options,
            runtime_dir=runtime_dir,
        )

    control_dir = Path(lease.control_dir)
    process_data = _read_json(control_dir / "process.json")
    if not _valid_process_metadata(lease, process_data):
        return _needs_attention(
            conn, run, owner_id=owner_id, reason="process_metadata_mismatch"
        )
    if _process_start_mismatch(process_data):
        return _needs_attention(conn, run, owner_id=owner_id, reason="process_start_mismatch")
    prepared = _load_prepared(run, lease)
    if prepared is None:
        return _needs_attention(conn, run, owner_id=owner_id, reason="prepared_run_invalid")
    assert process_data is not None

    if run.status == "preparing":
        _heartbeat(conn, run.id, owner_id, options)
        runs.transition_run(conn, run.id, "running")
    if not monitor:
        return RecoveryDecision(run.id, run.status, "resumed", "agent_process_alive")

    adapter = adapter_factory(run.agent_type)
    process = AttachedAgentProcess(
        prepared,
        lease.agent_pid,
        lease.agent_pgid,
        process_data["started_at"],
        stdout_offset=_stdout_offset(conn, run.id),
    )
    try:
        run_control.monitor_run(
            conn,
            run.id,
            adapter,
            prepared,
            process,
            owner_id=owner_id,
            options=options,
            runtime_dir=runtime_dir,
        )
    finally:
        _release(conn, run.id, owner_id)
    return RecoveryDecision(run.id, run.status, "resumed", "agent_process_alive")


def _recover_run(
    conn: sqlite3.Connection,
    run: RunRecord,
    adapter_factory: Callable[[str], AgentAdapter],
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None,
    monitor: bool,
) -> RecoveryDecision | None:
    lease = leases.get_lease(conn, run.id)
    if lease is not None and lease.released_at is None:
        stale = leases.is_lease_stale(lease)
        if lease.owner_id != owner_id and not stale:
            return RecoveryDecision(run.id, run.status, "skipped_live_owner", "lease_held")
        if lease.owner_host != socket.gethostname() and (lease.owner_id == owner_id or stale):
            return RecoveryDecision(
                run.id, run.status, "needs_attention", "agent_owner_remote"
            )

    if lease is None or lease.owner_id != owner_id or lease.released_at is not None:
        try:
            lease = leases.acquire_lease(
                conn, run.id, owner_id=owner_id, ttl_seconds=options.lease_ttl
            )
        except AgentsCompareError as exc:
            if exc.code == "run_lease_held":
                return RecoveryDecision(
                    run.id, run.status, "skipped_live_owner", "lease_acquired_by_other"
                )
            raise

    try:
        run = runs.get_run(conn, run.id)
        if run.status in run_state.TERMINAL_STATUSES:
            _release(conn, run.id, owner_id)
            return None
        if run.status in {"created", "preparing"} and lease.agent_pgid is None:
            return _recover_untracked_preparation(
                conn,
                run,
                lease,
                adapter_factory,
                owner_id=owner_id,
                options=options,
                runtime_dir=runtime_dir,
            )
        if run.status == "collecting":
            return _recover_collecting(
                conn,
                run,
                lease,
                adapter_factory,
                owner_id=owner_id,
                options=options,
                runtime_dir=runtime_dir,
            )
        return _resume_agent(
            conn,
            run,
            lease,
            adapter_factory,
            owner_id=owner_id,
            options=options,
            runtime_dir=runtime_dir,
            monitor=monitor,
        )
    except BaseException:
        current = leases.get_lease(conn, run.id)
        if (
            current is not None
            and current.owner_id == owner_id
            and current.released_at is None
        ):
            _release(conn, run.id, owner_id)
        raise


def _error_code(error: Exception) -> str:
    if isinstance(error, AgentsCompareError):
        return error.code
    return type(error).__name__


def _recovery_error_decision(
    conn: sqlite3.Connection, run: RunRecord, error: Exception
) -> RecoveryDecision:
    try:
        current = runs.get_run(conn, run.id)
    except Exception:
        current = run
    if current.status in run_state.TERMINAL_STATUSES:
        if run.status == "collecting":
            action = "collected"
        elif current.exit_reason in {"agent_lost", "control_lost"}:
            action = "marked_failed"
        else:
            action = "resumed"
        reason = f"{current.exit_reason or 'terminal'};recovery_error={_error_code(error)}"
        return RecoveryDecision(run.id, run.status, action, reason)
    return RecoveryDecision(run.id, run.status, "needs_attention", _error_code(error))


def _monitor_recovered_run(
    database: Path,
    run: RunRecord,
    adapter_factory: Callable[[str], AgentAdapter],
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None,
) -> RecoveryDecision | None:
    worker_conn = connect(database)
    try:
        return _recover_run(
            worker_conn,
            run,
            adapter_factory,
            owner_id=owner_id,
            options=options,
            runtime_dir=runtime_dir,
            monitor=True,
        )
    except Exception as exc:
        return _recovery_error_decision(worker_conn, run, exc)
    finally:
        worker_conn.close()


def recover_runs(
    conn: sqlite3.Connection,
    *,
    owner_id: str,
    adapter_factory: Callable[[str], AgentAdapter] | None = None,
    options: RunControlOptions | None = None,
    runtime_dir: Path | None = None,
    monitor: bool = True,
) -> list[RecoveryDecision]:
    """恢复所有未终态 Run；任何分支都不会重新启动 Agent。"""
    factory = get_adapter if adapter_factory is None else adapter_factory
    control_options = RunControlOptions() if options is None else options
    active_runs = conn.execute(
        "SELECT id FROM run WHERE status NOT IN (?, ?, ?, ?) ORDER BY created_at, id",
        tuple(sorted(run_state.TERMINAL_STATUSES)),
    ).fetchall()
    decisions: list[RecoveryDecision | None] = []
    database = conn.execute("PRAGMA database_list").fetchone()[2] if monitor else None
    executor = (
        ThreadPoolExecutor(max_workers=len(active_runs))
        if monitor and database and active_runs
        else None
    )
    futures = {}
    try:
        for row in active_runs:
            run = runs.get_run(conn, row["id"])
            try:
                decision = _recover_run(
                    conn,
                    run,
                    factory,
                    owner_id=owner_id,
                    options=control_options,
                    runtime_dir=runtime_dir,
                    monitor=False,
                )
            except Exception as exc:
                decision = _recovery_error_decision(conn, run, exc)
            decisions.append(decision)
            if not monitor or decision is None or decision.action != "resumed":
                continue
            index = len(decisions) - 1
            if executor is None:
                _release(conn, run.id, owner_id)
                decisions[index] = RecoveryDecision(
                    run.id, run.status, "needs_attention", "run_database_required"
                )
                continue
            futures[index] = executor.submit(
                _monitor_recovered_run,
                Path(database),
                run,
                factory,
                owner_id=owner_id,
                options=control_options,
                runtime_dir=runtime_dir,
            )
    finally:
        if executor is not None:
            executor.shutdown(wait=True)
    for index, future in futures.items():
        decisions[index] = future.result()
    return [decision for decision in decisions if decision is not None]


__all__ = ["RecoveryDecision", "recover_runs"]
