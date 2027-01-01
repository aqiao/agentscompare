"""Run 编排服务：启动、收尾、取消、观察、回收和追溯。"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from agentscompare import (
    artifacts,
    leases,
    metering,
    paths,
    pricebook,
    run_control,
    run_state,
    runs,
    sandbox,
    store,
    tasks,
)
from agentscompare.adapters import (
    AgentAdapter,
    AgentProfile,
    ExecutionPolicy,
    KimiAdapter,
    RunSpec,
    build_kimi_run_config,
    detect_kimi_version,
)
from agentscompare.adapters.fake import SCENARIOS, FakeAdapter, FakeScenario
from agentscompare.errors import AgentsCompareError

_PROMPT_TEMPLATE = Path(__file__).parent / "prompts" / "implement_task.md"


@dataclass(frozen=True)
class StartOptions:
    agent: Literal["fake", "kimi"]
    model: str | None = None
    fake_scenario: str | dict | None = None
    timeout_seconds: float | None = None
    price_book: Path | None = None
    kimi_profile_root: Path | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _launch_path(run_id: str) -> Path:
    return paths.runtime_root() / artifacts.RUNS_DIRNAME / run_id / "launch.json"


def _finalize_path(run_id: str) -> Path:
    return paths.runtime_root() / artifacts.RUNS_DIRNAME / run_id / "finalize.json"


def _load_launch(run_id: str) -> dict[str, Any]:
    path = _launch_path(run_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("schema_version") != 1:
            raise ValueError("schema_version 必须为 1")
        if value.get("agent") not in {"fake", "kimi"}:
            raise ValueError("agent 必须为 fake 或 kimi")
        required = {
            "model",
            "fake_scenario",
            "timeout_seconds",
            "price_book_path",
            "kimi_profile_root",
        }
        if not required <= value.keys():
            raise ValueError(f"缺少启动参数：{sorted(required - value.keys())}")
        if value["model"] is not None and not isinstance(value["model"], str):
            raise ValueError("model 必须是字符串或 null")
        if value["fake_scenario"] is not None and not isinstance(
            value["fake_scenario"], dict
        ):
            raise ValueError("fake_scenario 必须是对象或 null")
        timeout = value["timeout_seconds"]
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, int | float)
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError("timeout_seconds 必须是非负有限数字或 null")
        for name in ("price_book_path", "kimi_profile_root"):
            if value[name] is not None and not isinstance(value[name], str):
                raise ValueError(f"{name} 必须是字符串或 null")
        return value
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise AgentsCompareError(
            "run_launch_missing",
            f"Run 启动参数 launch.json 缺失或无效：{path}",
            {"run_id": run_id, "path": str(path), "error": str(exc)},
        ) from exc


def _load_finalize(run_id: str) -> dict[str, Any] | None:
    path = _finalize_path(run_id)
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise AgentsCompareError(
            "run_finalize_invalid", f"Run 收尾记录无效：{path}", {"error": str(exc)}
        ) from exc
    if not isinstance(value, dict):
        raise AgentsCompareError("run_finalize_invalid", f"Run 收尾记录必须是对象：{path}")
    return value


def _prompt_template() -> bytes:
    try:
        return _PROMPT_TEMPLATE.read_bytes()
    except OSError as exc:
        raise AgentsCompareError(
            "prompt_template_missing", f"Task 提示模板不可读：{_PROMPT_TEMPLATE}"
        ) from exc


def _render_prompt(task: tasks.TaskRecord) -> str:
    template = _prompt_template().decode("utf-8")

    def formatted(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, indent=2)

    values = {
        "task_id": task.id,
        "task_version": task.version,
        "title": task.title,
        "goal": task.goal,
        "non_goals": formatted(task.non_goals),
        "base_commit": task.base_commit,
        "depends_on": formatted(task.depends_on),
        "acceptance_spec": formatted(task.acceptance_spec),
        "verification_spec": formatted(task.verification_spec),
        "interface_contract": formatted(task.interface_contract),
        "task_class": task.task_class,
        "size_class": task.size_class,
        "budget_spec": formatted(task.budget_spec),
    }
    return template.format_map(values)


def _fake_scenario(value: str | dict | None) -> FakeScenario:
    try:
        if value is None:
            return FakeAdapter("success").scenario
        if isinstance(value, dict):
            return FakeScenario.from_dict(value)
        if not isinstance(value, str):
            raise AgentsCompareError("fake_scenario_invalid", "Fake 场景必须是名称、路径或对象")
        if value in SCENARIOS:
            return FakeAdapter(value).scenario
        path = Path(value).expanduser()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            raise AgentsCompareError(
                "fake_scenario_invalid", f"无法读取 Fake 场景：{path}", {"path": str(path)}
            ) from exc
        if not isinstance(data, dict):
            raise AgentsCompareError("fake_scenario_invalid", "Fake 场景文件必须包含 JSON object")
        return FakeScenario.from_dict(data)
    except AgentsCompareError as exc:
        if exc.code == "run_fake_scenario_invalid":
            raise
        raise AgentsCompareError(
            "run_fake_scenario_invalid",
            exc.message,
            exc.details,
        ) from exc


def _validate_timeout(timeout_seconds: float | None) -> None:
    if timeout_seconds is None:
        return
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int | float)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds < 0
    ):
        raise AgentsCompareError(
            "run_control_options_invalid", "timeout_seconds 必须是非负有限数字"
        )


def prepare_start(
    conn: sqlite3.Connection,
    task_id: str,
    opts: StartOptions,
    *,
    task_version: int | None = None,
) -> runs.RunRecord:
    if opts.agent not in {"fake", "kimi"}:
        raise AgentsCompareError(
            "run_agent_invalid", f"未知 Agent：{opts.agent}", {"agent": opts.agent}
        )
    _validate_timeout(opts.timeout_seconds)
    scenario = _fake_scenario(opts.fake_scenario) if opts.agent == "fake" else None
    book = None
    if opts.price_book is not None:
        book = pricebook.load_price_book(opts.price_book)
        pricebook.register_price_book(conn, book)

    prompt_template_hash = hashlib.sha256(_prompt_template()).hexdigest()
    if opts.agent == "kimi":
        if opts.model is None or not opts.model.strip():
            raise AgentsCompareError("run_agent_invalid", "Kimi Run 必须通过 --model 固定模型")
        profile_root = opts.kimi_profile_root or (
            paths.workspace_root() / "control" / "agent-profiles" / "kimi"
        )
        adapter = KimiAdapter(
            kimi_version=detect_kimi_version(),
            default_model=opts.model,
            profile_root=profile_root,
        )
        config = build_kimi_run_config(
            adapter,
            model=opts.model,
            price_book_version=None if book is None else book.version,
        )
        config = replace(config, prompt_template_hash=prompt_template_hash)
    else:
        profile_root = opts.kimi_profile_root
        config = runs.RunConfig(
            agent_type="fake",
            requested_model=opts.model,
            mode=None,
            agent_version="fake",
            adapter_version=FakeAdapter.version,
            prompt_template_hash=prompt_template_hash,
            price_book_version=None if book is None else book.version,
        )

    run = runs.create_run(conn, task_id, config, task_version=task_version)
    launch = {
        "schema_version": 1,
        "agent": opts.agent,
        "model": opts.model,
        "fake_scenario": None if scenario is None else scenario.to_dict(),
        "timeout_seconds": opts.timeout_seconds,
        "price_book_path": None if book is None else str(book.path),
        "kimi_profile_root": None if profile_root is None else str(profile_root),
    }
    artifacts.write_artifact(conn, run.id, "launch.json", _json_bytes(launch), "config")
    return run


def adapter_for_run(conn: sqlite3.Connection, run: runs.RunRecord) -> AgentAdapter:
    launch = _load_launch(run.id)
    if launch["agent"] != run.agent_type:
        raise AgentsCompareError(
            "run_launch_missing",
            f"Run {run.id} 的 launch.json 与数据库 Agent 类型不一致",
            {"run_id": run.id, "agent": run.agent_type, "launch_agent": launch["agent"]},
        )
    if run.agent_type == "fake":
        value = launch.get("fake_scenario")
        try:
            scenario = FakeScenario.from_dict(SCENARIOS["success"] if value is None else value)
        except AgentsCompareError as exc:
            raise AgentsCompareError(
                "run_launch_missing",
                f"Run {run.id} 的 launch.json 包含无效 Fake 场景",
                {"run_id": run.id, "error": exc.message},
            ) from exc
        return FakeAdapter(scenario)
    if run.agent_type == "kimi":
        profile = launch.get("kimi_profile_root")
        profile_root = (
            Path(profile)
            if profile is not None
            else paths.workspace_root() / "control" / "agent-profiles" / "kimi"
        )
        return KimiAdapter(
            kimi_version=run.agent_version,
            default_model=run.requested_model,
            profile_root=profile_root,
        )
    raise AgentsCompareError(
        "run_agent_invalid", f"未知 Agent：{run.agent_type}", {"agent": run.agent_type}
    )


def _start_result(conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    run = runs.get_run(conn, run_id)
    finalized = _load_finalize(run_id)
    usage_source = _stored_usage_result(conn, run)["usage_source"]
    return {
        "run_id": run.id,
        "task_id": run.task_id,
        "task_version": run.task_version,
        "status": run.status,
        "exit_reason": run.exit_reason,
        "delivery": run.delivery,
        "native_status": run.native_status,
        "branch_name": run.branch_name,
        "sandbox_path": run.sandbox_path,
        "sandbox_removed": False if finalized is None else finalized["sandbox_removed"],
        "usage_source": usage_source,
        "trace": run_trace(conn, run_id),
    }


def execute_and_finalize(conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    run = runs.get_run(conn, run_id)
    launch = _load_launch(run_id)
    task = tasks.get_task(conn, run.task_id, run.task_version)
    adapter = adapter_for_run(conn, run)
    profile_root = launch.get("kimi_profile_root")
    if run.agent_type == "kimi":
        profile = AgentProfile(
            name="kimi",
            path=(
                Path(profile_root)
                if profile_root is not None
                else paths.workspace_root() / "control" / "agent-profiles" / "kimi"
            ),
            effective_config_hash=run.effective_config_hash,
        )
    else:
        profile = AgentProfile(name="fake")
    spec = RunSpec(
        run_id=run.id,
        task_id=run.task_id,
        task_version=run.task_version,
        prompt=_render_prompt(task),
        requested_model=run.requested_model,
        mode=run.mode,
        timeout_seconds=launch.get("timeout_seconds"),
    )
    try:
        run_control.execute_run(
            conn,
            run_id,
            adapter,
            spec,
            policy=ExecutionPolicy(),
            profile=profile,
            options=run_control.RunControlOptions(timeout_seconds=spec.timeout_seconds),
        )
    except BaseException as exc:
        try:
            if run_state.is_terminal(runs.get_run(conn, run_id).status):
                finalize_run(conn, run_id)
        except BaseException as finalize_error:
            exc.add_note(f"Run 收尾也发生错误：{finalize_error}")
        raise
    finalize_run(conn, run_id)
    return _start_result(conn, run_id)


def _store_existing_artifact(
    conn: sqlite3.Connection,
    run_id: str,
    name: str,
    source: Path,
    kind: str,
) -> artifacts.ArtifactRecord:
    data = source.read_bytes()
    target = artifacts.run_dir(run_id) / name
    relative = f"runs/{run_id}/{name}"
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
        if conn.execute(
            "SELECT 1 FROM artifact WHERE run_id = ? AND path = ?", (run_id, relative)
        ).fetchone():
            raise AgentsCompareError("artifact_conflict", f"产物内容已变化：{target}")
        return artifacts.register_artifact(conn, run_id, name, kind)
    return artifacts.write_artifact(conn, run_id, name, data, kind)


def finalize_run(conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    existing = _load_finalize(run_id)
    if existing is not None:
        return existing
    run = runs.get_run(conn, run_id)
    if not run_state.is_terminal(run.status):
        raise AgentsCompareError(
            "run_not_finished",
            f"Run {run_id} 的状态为 {run.status}，结束后才能收尾",
            {"run_id": run_id, "status": run.status},
        )

    usage_collected = False
    usage_error = None
    prepared = None
    if run.sandbox_path is not None:
        try:
            prepared = run_control.load_prepared(Path(run.sandbox_path))
        except Exception as exc:
            usage_error = f"{type(exc).__name__}: {exc}"
    if prepared is not None:
        try:
            metering.collect_run_usage(
                conn,
                run_id,
                adapter=adapter_for_run(conn, run),
                prepared=prepared,
            )
            usage_collected = True
        except Exception as exc:
            usage_error = f"{type(exc).__name__}: {exc}"

    if prepared is not None:
        _store_existing_artifact(
            conn,
            run_id,
            "prepared.json",
            prepared.control_dir / "prepared.json",
            "result",
        )

    sandbox_removed = False
    sandbox_removed_at = None
    if run.status == "cancelled" and run.sandbox_path is not None:
        sandbox_path = Path(run.sandbox_path)
        if sandbox_path.exists():
            sandbox.remove_sandbox(sandbox_path)
        sandbox_removed = not sandbox_path.exists()
        if sandbox_removed:
            sandbox_removed_at = _now()

    result = {
        "schema_version": 1,
        "run_id": run_id,
        "status": run.status,
        "usage_collected": usage_collected,
        "usage_error": usage_error,
        "sandbox_removed": sandbox_removed,
        "sandbox_removed_at": sandbox_removed_at,
        "finalized_at": _now(),
    }
    try:
        artifacts.write_artifact(conn, run_id, "finalize.json", _json_bytes(result), "result")
    except AgentsCompareError as exc:
        if exc.code != "artifact_exists":
            raise
        existing = _load_finalize(run_id)
        if existing is None:
            raise
        return existing
    return result


def _cancel_result(
    conn: sqlite3.Connection,
    run_id: str,
    reason: str,
    cancel_requested_at: str,
) -> dict[str, Any]:
    run = runs.get_run(conn, run_id)
    finalized = _load_finalize(run_id)
    return {
        "run_id": run_id,
        "status": run.status,
        "reason": reason,
        "cancel_requested_at": cancel_requested_at,
        "waited": False,
        "finalized": finalized is not None,
        "sandbox_removed": False if finalized is None else finalized["sandbox_removed"],
    }


def _raise_run_control_lost(run_id: str, lease: leases.LeaseRecord) -> None:
    raise AgentsCompareError(
        "run_control_lost",
        f"Run 控制进程已退出，无法取消：{run_id}",
        {"run_id": run_id, "owner_id": lease.owner_id},
    )


def request_run_cancel(
    conn: sqlite3.Connection, run_id: str, reason: str = "user_cancel"
) -> dict[str, Any]:
    run = runs.get_run(conn, run_id)
    if run_state.is_terminal(run.status):
        raise AgentsCompareError(
            "run_not_active",
            f"Run 已进入终态，不能请求取消：{run_id}",
            {"run_id": run_id, "status": run.status},
        )
    lease = leases.get_lease(conn, run_id)
    if lease is not None and lease.released_at is not None:
        _raise_run_control_lost(run_id, lease)
    if run.status == "created" and lease is None:
        requested_at = _now()
        with store.transaction(conn):
            cursor = conn.execute(
                """
                UPDATE run
                SET status = 'cancelled', exit_reason = 'cancel_requested', ended_at = ?
                WHERE id = ? AND status = 'created'
                  AND NOT EXISTS (SELECT 1 FROM run_lease WHERE run_id = ?)
                """,
                (requested_at, run_id, run_id),
            )
            directly_cancelled = cursor.rowcount == 1
        if directly_cancelled:
            finalize_run(conn, run_id)
            return _cancel_result(conn, run_id, reason, requested_at)

    lease = leases.request_cancel(conn, run_id, reason)
    if lease.released_at is not None or leases.is_lease_stale(lease):
        _raise_run_control_lost(run_id, lease)
    assert lease.cancel_requested_at is not None
    return _cancel_result(conn, run_id, reason, lease.cancel_requested_at)


def watch_snapshot(conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    run = runs.get_run(conn, run_id)
    event_row = conn.execute(
        "SELECT COUNT(*) AS count, MAX(sequence) AS last_sequence FROM event WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    lease = leases.get_lease(conn, run_id)
    return {
        "run_id": run_id,
        "status": run.status,
        "exit_reason": run.exit_reason,
        "terminal": run_state.is_terminal(run.status),
        "finalized": _finalize_path(run_id).is_file(),
        "event_count": event_row["count"],
        "last_event_sequence": event_row["last_sequence"] or 0,
        "cancel_requested_at": None if lease is None else lease.cancel_requested_at,
        "owner_alive": None if lease is None else not leases.is_lease_stale(lease),
    }


def wait_finalized(
    conn_factory: Callable[[], sqlite3.Connection],
    run_id: str,
    timeout: float = 600,
    poll: float = 0.1,
) -> dict[str, Any]:
    if timeout < 0 or poll <= 0:
        raise AgentsCompareError("run_watch_options_invalid", "timeout 不能为负数，poll 必须大于零")
    deadline = time.monotonic() + timeout
    conn = conn_factory()
    try:
        while True:
            snapshot = watch_snapshot(conn, run_id)
            if snapshot["finalized"]:
                return snapshot
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                code = (
                    "run_cancel_timeout"
                    if snapshot["cancel_requested_at"] is not None
                    else "run_watch_timeout"
                )
                raise AgentsCompareError(
                    code,
                    f"等待 Run {run_id} 收尾超时",
                    {"run_id": run_id, "timeout": timeout},
                )
            time.sleep(min(poll, remaining))
    finally:
        conn.close()


def _usage_rows(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    return [
        {
            "sequence": row["sequence"],
            "channel": row["channel"],
            "source": row["source"],
            "unit": row["unit"],
            "quantity": row["quantity"],
            "token_type": row["token_type"],
            "model": row["model"],
            "raw_ref": row["raw_ref"],
            "parser_version": row["parser_version"],
        }
        for row in conn.execute(
            "SELECT * FROM usage WHERE run_id = ? ORDER BY sequence", (run_id,)
        )
    ]


def _cost_rows(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    names = (
        "id",
        "lifecycle_stage",
        "charge_type",
        "provider",
        "resource",
        "consumed_quantity",
        "consumed_unit",
        "billed_cost",
        "effective_cost",
        "list_cost",
        "currency",
        "price_book_version",
    )
    return [
        {name: row[name] for name in names}
        for row in conn.execute(
            "SELECT * FROM cost_record WHERE run_id = ? ORDER BY rowid", (run_id,)
        )
    ]


def _stored_usage_result(conn: sqlite3.Connection, run: runs.RunRecord) -> dict[str, Any]:
    usage = _usage_rows(conn, run.id)
    costs = _cost_rows(conn, run.id)
    sources = {row["source"] for row in usage}
    usage_path = paths.runtime_root() / artifacts.RUNS_DIRNAME / run.id / "usage.jsonl"
    try:
        usage_data = usage_path.read_bytes()
    except OSError:
        usage_data = None
    usage_source = (
        "reported" if "reported" in sources or usage_data == b"" else "unavailable"
    )
    unavailable_reason = None
    if usage_source == "unavailable" and usage_data:
        try:
            value = json.loads(usage_data.decode("utf-8").splitlines()[0])
            unavailable_reason = value.get("reason")
        except (UnicodeError, IndexError, ValueError, AttributeError, json.JSONDecodeError):
            pass
    price_book_version = next(
        (row["price_book_version"] for row in costs if row["price_book_version"] is not None),
        None,
    )
    return metering.UsageCollectResult(
        run_id=run.id,
        usage_source=usage_source,
        unavailable_reason=unavailable_reason,
        price_book_version=price_book_version,
        usage=tuple(usage),
        cost_records=tuple(costs),
    ).to_dict()


def collect(
    conn: sqlite3.Connection, run_id: str, *, price_book: Path | None = None
) -> dict[str, Any]:
    run = runs.get_run(conn, run_id)
    if not run_state.is_terminal(run.status):
        raise AgentsCompareError(
            "run_not_finished",
            f"Run {run_id} 的状态为 {run.status}，结束后才能回收",
            {"run_id": run_id, "status": run.status},
        )
    sandbox_exists = run.sandbox_path is not None and Path(run.sandbox_path).exists()
    recollected = False
    candidate_result = None
    if sandbox_exists:
        try:
            prepared = run_control.load_prepared(Path(run.sandbox_path))
        except AgentsCompareError as exc:
            if exc.code != "prepared_run_not_found":
                raise
        else:
            adapter = adapter_for_run(conn, run)
            candidate_result = run_control.collect_run(conn, run_id, adapter, prepared)
            usage = metering.collect_run_usage(
                conn,
                run_id,
                adapter=adapter,
                prepared=prepared,
                price_book_path=price_book,
            ).to_dict()
            recollected = True
            run = runs.get_run(conn, run_id)
    if not recollected:
        usage = _stored_usage_result(conn, run)

    patch_ref = None
    if candidate_result is not None:
        patch_ref = candidate_result.patch_ref
    elif conn.execute(
        "SELECT 1 FROM artifact WHERE run_id = ? AND path = ?",
        (run_id, f"runs/{run_id}/patch.diff"),
    ).fetchone():
        patch_ref = f"runs/{run_id}/patch.diff"
    return {
        "run_id": run_id,
        "status": run.status,
        "recollected": recollected,
        "candidate": {
            "patch_ref": patch_ref,
            "branch_name": run.branch_name,
            "delivery": run.delivery,
            "native_status": run.native_status,
            "agent_session_id": run.agent_session_id,
        },
        "usage": usage,
        "trace": run_trace(conn, run_id),
    }


def run_trace(conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    run = runs.get_run(conn, run_id)
    finalized = _load_finalize(run_id)
    sandbox_removed = (
        finalized["sandbox_removed"]
        if finalized is not None
        else bool(run.sandbox_path and not Path(run.sandbox_path).exists())
    )
    artifact_rows = conn.execute(
        """
        SELECT kind, path, sha256, size_bytes FROM artifact
        WHERE run_id = ? ORDER BY path
        """,
        (run_id,),
    ).fetchall()
    event_count = conn.execute(
        "SELECT COUNT(*) FROM event WHERE run_id = ?", (run_id,)
    ).fetchone()[0]
    usage = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM usage WHERE run_id = ? ORDER BY sequence", (run_id,)
        )
    ]
    costs = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM cost_record WHERE run_id = ? ORDER BY rowid", (run_id,)
        )
    ]
    return {
        "run": {
            "id": run.id,
            "status": run.status,
            "exit_reason": run.exit_reason,
            "delivery": run.delivery,
            "native_status": run.native_status,
            "agent_type": run.agent_type,
            "agent_version": run.agent_version,
            "adapter_version": run.adapter_version,
            "requested_model": run.requested_model,
            "resolved_model": run.resolved_model,
            "agent_session_id": run.agent_session_id,
            "parent_run_id": run.parent_run_id,
            "created_at": run.created_at,
            "started_at": run.started_at,
            "ended_at": run.ended_at,
        },
        "task": {
            "id": run.task_id,
            "version": run.task_version,
            "spec_hash": run.task_spec_hash,
        },
        "project": {"id": run.project_id, "base_commit": run.base_commit},
        "config": {
            "path": f"runs/{run_id}/config.json",
            "sha256": run.config_sha256,
            "effective_config_hash": run.effective_config_hash,
            "prompt_template_hash": run.prompt_template_hash,
            "price_book_version": run.price_book_version,
        },
        "sandbox": {
            "path": run.sandbox_path,
            "removed": sandbox_removed,
            "branch_name": run.branch_name,
        },
        "artifacts": [dict(row) for row in artifact_rows],
        "events": {
            "raw_path": f"runs/{run_id}/raw-events.jsonl",
            "events_path": f"runs/{run_id}/events.jsonl",
            "count": event_count,
        },
        "usage": usage,
        "cost_records": costs,
    }


__all__ = [
    "StartOptions",
    "adapter_for_run",
    "collect",
    "execute_and_finalize",
    "finalize_run",
    "prepare_start",
    "request_run_cancel",
    "run_trace",
    "wait_finalized",
    "watch_snapshot",
]
