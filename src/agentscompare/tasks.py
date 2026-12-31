from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentscompare import paths, specs, store
from agentscompare.errors import AgentsCompareError
from agentscompare.task_state import validate_transition


@dataclass(frozen=True)
class RequirementCreateResult:
    id: str
    version: int
    spec_hash: str
    changed: bool


@dataclass(frozen=True)
class TaskCreateResult:
    id: str
    version: int
    status: str
    spec_hash: str
    changed: bool


@dataclass(frozen=True)
class CreateResult:
    requirement: RequirementCreateResult
    tasks: list[TaskCreateResult]


@dataclass(frozen=True)
class TaskRecord:
    id: str
    version: int
    requirement_id: str
    requirement_version: int
    title: str
    goal: str
    non_goals: list[str]
    base_commit: str
    depends_on: list[str]
    acceptance_spec: list[str]
    verification_spec: dict[str, Any]
    interface_contract: Any
    task_class: str
    size_class: str
    comparison_grade: bool
    budget_spec: dict[str, Any]
    status: str
    created_at: str


def _task_from_row(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        id=row["id"],
        version=row["version"],
        requirement_id=row["requirement_id"],
        requirement_version=row["requirement_version"],
        title=row["title"],
        goal=row["goal"],
        non_goals=json.loads(row["non_goals"]),
        base_commit=row["base_commit"],
        depends_on=json.loads(row["depends_on"]),
        acceptance_spec=json.loads(row["acceptance_spec"]),
        verification_spec=json.loads(row["verification_spec"]),
        interface_contract=(
            None if row["interface_contract"] is None else json.loads(row["interface_contract"])
        ),
        task_class=row["task_class"],
        size_class=row["size_class"],
        comparison_grade=bool(row["comparison_grade"]),
        budget_spec=json.loads(row["budget_spec"]),
        status=row["status"],
        created_at=row["created_at"],
    )


def _latest_task_row(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM task WHERE id = ? ORDER BY version DESC LIMIT 1", (task_id,)
    ).fetchone()


def get_task(conn: sqlite3.Connection, task_id: str, version: int | None = None) -> TaskRecord:
    if version is None:
        row = _latest_task_row(conn, task_id)
    else:
        row = conn.execute(
            "SELECT * FROM task WHERE id = ? AND version = ?", (task_id, version)
        ).fetchone()
    if row is not None:
        return _task_from_row(row)
    if version is not None and _latest_task_row(conn, task_id) is not None:
        raise AgentsCompareError(
            "task_version_not_found", f"Task {task_id} 的版本 {version} 不存在"
        )
    raise AgentsCompareError("task_not_found", f"Task 不存在：{task_id}")


def list_task_versions(conn: sqlite3.Connection, task_id: str) -> list[int]:
    rows = conn.execute(
        "SELECT version FROM task WHERE id = ? ORDER BY version", (task_id,)
    ).fetchall()
    if not rows:
        raise AgentsCompareError("task_not_found", f"Task 不存在：{task_id}")
    return [row["version"] for row in rows]


def task_spec_hash(record: TaskRecord) -> str:
    return specs.task_hash(
        {
            "id": record.id,
            "title": record.title,
            "goal": record.goal,
            "non_goals": record.non_goals,
            "depends_on": record.depends_on,
            "base_commit": record.base_commit,
            "acceptance": record.acceptance_spec,
            "verification": record.verification_spec,
            "budget": record.budget_spec,
            "task_class": record.task_class,
            "size_class": record.size_class,
            "comparison_grade": record.comparison_grade,
            "interface_contract": record.interface_contract,
        }
    )


def _stored_spec_path(spec_path: Path) -> str:
    resolved = spec_path.resolve()
    workspace = paths.workspace_root()
    try:
        return str(resolved.relative_to(workspace))
    except ValueError:
        return str(resolved)


def _ensure_latest(conn: sqlite3.Connection, record: TaskRecord) -> None:
    latest = _latest_task_row(conn, record.id)
    if latest is not None and latest["version"] != record.version:
        raise AgentsCompareError(
            "task_version_superseded",
            f"Task {record.id} 的版本 {record.version} 已被版本 {latest['version']} 取代",
        )


def _insert_requirement(
    conn: sqlite3.Connection,
    spec: specs.ValidatedSpec,
    version: int,
    created_at: str,
) -> None:
    requirement = spec.requirement
    conn.execute(
        """
        INSERT INTO requirement (
            id, version, project_id, title, spec_path, spec_hash,
            acceptance_spec, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
        """,
        (
            requirement["id"],
            version,
            requirement["project_id"],
            requirement["title"],
            _stored_spec_path(spec.path),
            spec.requirement_hash,
            json.dumps(requirement["acceptance"]),
            created_at,
        ),
    )


def _insert_task(
    conn: sqlite3.Connection,
    task: dict[str, Any],
    requirement_id: str,
    requirement_version: int,
    version: int,
    created_at: str,
) -> None:
    interface_contract = task["interface_contract"]
    conn.execute(
        """
        INSERT INTO task (
            id, version, requirement_id, requirement_version, title, goal, non_goals,
            base_commit, depends_on, acceptance_spec, verification_spec, interface_contract,
            task_class, size_class, comparison_grade, budget_spec, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?)
        """,
        (
            task["id"],
            version,
            requirement_id,
            requirement_version,
            task["title"],
            task["goal"],
            json.dumps(task["non_goals"]),
            task["base_commit"],
            json.dumps(task["depends_on"]),
            json.dumps(task["acceptance"]),
            json.dumps(task["verification"]),
            None if interface_contract is None else json.dumps(interface_contract),
            task["task_class"],
            task["size_class"],
            int(task["comparison_grade"]),
            json.dumps(task["budget"]),
            created_at,
        ),
    )


def create_requirement(conn: sqlite3.Connection, spec_path: Path) -> CreateResult:
    spec = specs.check_spec(spec_path)
    requirement = spec.requirement
    requirement_id = requirement["id"]
    created_at = datetime.now(UTC).isoformat(timespec="seconds")

    with store.transaction(conn):
        project = conn.execute(
            "SELECT id FROM project WHERE id = ?", (requirement["project_id"],)
        ).fetchone()
        if project is None:
            raise AgentsCompareError(
                "project_not_found", f"Requirement 引用的项目未登记：{requirement['project_id']}"
            )

        for task in spec.tasks:
            owner = conn.execute(
                "SELECT requirement_id FROM task WHERE id = ? LIMIT 1", (task["id"],)
            ).fetchone()
            if owner is not None and owner["requirement_id"] != requirement_id:
                raise AgentsCompareError(
                    "task_id_conflict",
                    f"Task {task['id']} 已属于 Requirement {owner['requirement_id']}，"
                    f"不能导入到 {requirement_id}",
                )

        latest_requirement = conn.execute(
            "SELECT * FROM requirement WHERE id = ? ORDER BY version DESC LIMIT 1",
            (requirement_id,),
        ).fetchone()
        requirement_changed = (
            latest_requirement is None
            or latest_requirement["spec_hash"] != spec.requirement_hash
        )
        if latest_requirement is None:
            requirement_version = 1
        else:
            requirement_version = latest_requirement["version"] + int(requirement_changed)
        if requirement_changed:
            _insert_requirement(conn, spec, requirement_version, created_at)

        task_results = []
        for task in spec.tasks:
            latest_row = _latest_task_row(conn, task["id"])
            spec_hash = spec.task_hashes[task["id"]]
            changed = latest_row is None or task_spec_hash(_task_from_row(latest_row)) != spec_hash
            if latest_row is None:
                task_version = 1
            else:
                task_version = latest_row["version"] + int(changed)
            if changed:
                _insert_task(
                    conn, task, requirement_id, requirement_version, task_version, created_at
                )
                status = "draft"
            else:
                status = latest_row["status"]
            task_results.append(
                TaskCreateResult(task["id"], task_version, status, spec_hash, changed)
            )

    return CreateResult(
        RequirementCreateResult(
            requirement_id, requirement_version, spec.requirement_hash, requirement_changed
        ),
        task_results,
    )


def approve_task(
    conn: sqlite3.Connection, task_id: str, version: int | None = None
) -> TaskRecord:
    with store.transaction(conn):
        record = get_task(conn, task_id, version)
        _ensure_latest(conn, record)
        validate_transition(record.status, "ready", trigger="approve")
        cursor = conn.execute(
            "UPDATE task SET status = 'ready' "
            "WHERE id = ? AND version = ? AND status = 'draft'",
            (task_id, record.version),
        )
        if cursor.rowcount != 1:
            raise AgentsCompareError(
                "task_invalid_transition", f"Task {task_id} 在批准期间被并发修改"
            )
        return get_task(conn, task_id, record.version)


def transition_task(
    conn: sqlite3.Connection, task_id: str, version: int, target: str
) -> TaskRecord:
    with store.transaction(conn):
        record = get_task(conn, task_id, version)
        _ensure_latest(conn, record)
        validate_transition(record.status, target, trigger="system")
        cursor = conn.execute(
            "UPDATE task SET status = ? WHERE id = ? AND version = ? AND status = ?",
            (target, task_id, version, record.status),
        )
        if cursor.rowcount != 1:
            raise AgentsCompareError(
                "task_invalid_transition", f"Task {task_id} 在状态流转期间被并发修改"
            )
        return get_task(conn, task_id, version)


def ensure_runnable(
    conn: sqlite3.Connection, task_id: str, version: int | None = None
) -> TaskRecord:
    """检查 Task 是否可调度；A-06 创建 Run 前必须调用此函数。"""
    record = get_task(conn, task_id, version)
    _ensure_latest(conn, record)
    if record.status != "ready":
        raise AgentsCompareError(
            "task_not_ready",
            f"Task {record.id} 版本 {record.version} 的状态为 {record.status}，不能创建 Run",
        )

    incomplete = []
    for dependency_id in record.depends_on:
        dependency = get_task(conn, dependency_id)
        if dependency.status != "done":
            incomplete.append(
                {
                    "id": dependency.id,
                    "version": dependency.version,
                    "status": dependency.status,
                }
            )
    if incomplete:
        raise AgentsCompareError(
            "task_dependencies_incomplete",
            f"Task {record.id} 的依赖尚未完成",
            {"incomplete": incomplete},
        )
    return record
