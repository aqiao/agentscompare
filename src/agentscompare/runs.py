from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from agentscompare import artifacts, paths, run_state, store, tasks
from agentscompare.errors import AgentsCompareError

_LIFECYCLE_STAGES = frozenset(
    {"planning", "implementation", "review_fix", "evaluation", "integration", "runtime"}
)
_ISOLATION_LEVELS = frozenset({"L0", "L1", "L2", "L3"})
_DELIVERY_VALUES = frozenset({"not_sent", "confirmed", "unknown"})
_NATIVE_STATUS_VALUES = frozenset({"completed", "failed", "interrupted", "unknown"})
AGENT_SELECTED_MODEL_VALUES = frozenset({"auto", "default", "automatic"})
_LOCK_FILENAMES = frozenset(
    {
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "Cargo.lock",
        "go.sum",
        "Gemfile.lock",
    }
)
_SNAPSHOT_FIELDS = frozenset(
    {
        "id",
        "task_id",
        "task_version",
        "task_spec_hash",
        "project_id",
        "base_commit",
        "dependency_lock_hashes",
        "agent_type",
        "agent_version",
        "adapter_version",
        "requested_model",
        "mode",
        "prompt_template_hash",
        "policy_hash",
        "effective_config_hash",
        "price_book_version",
        "lifecycle_stage",
        "isolation_level",
        "comparison_group_id",
        "run_order",
        "parent_run_id",
        "config_sha256",
        "created_at",
    }
)
_RUNTIME_FIELDS = frozenset(
    {
        "exit_reason",
        "delivery",
        "native_status",
        "resolved_model",
        "agent_session_id",
        "sandbox_path",
        "branch_name",
    }
)
_GIT_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


@dataclass(frozen=True)
class RunConfig:
    agent_type: str
    requested_model: str | None
    mode: str | None
    agent_version: str | None = None
    adapter_version: str | None = None
    prompt_template_hash: str | None = None
    policy_hash: str | None = None
    effective_config_hash: str | None = None
    price_book_version: str | None = None
    lifecycle_stage: str = "implementation"
    isolation_level: str = "L1"
    comparison_group_id: str | None = None
    run_order: int | None = None


@dataclass(frozen=True)
class RunRecord:
    id: str
    task_id: str
    task_version: int
    project_id: str
    base_commit: str
    agent_type: str
    agent_version: str | None
    adapter_version: str | None
    requested_model: str | None
    resolved_model: str | None
    mode: str | None
    prompt_template_hash: str | None
    policy_hash: str | None
    effective_config_hash: str | None
    agent_session_id: str | None
    lifecycle_stage: str
    comparison_group_id: str | None
    run_order: int | None
    isolation_level: str
    sandbox_path: str | None
    branch_name: str | None
    parent_run_id: str | None
    status: str
    exit_reason: str | None
    delivery: str | None
    native_status: str | None
    started_at: str | None
    ended_at: str | None
    created_at: str
    task_spec_hash: str | None
    dependency_lock_hashes: dict[str, str] | None
    price_book_version: str | None
    config_sha256: str | None


_RUN_COLUMNS = tuple(field.name for field in dataclass_fields(RunRecord))


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _run_from_row(row: sqlite3.Row) -> RunRecord:
    values = {name: row[name] for name in _RUN_COLUMNS}
    stored_hashes = row["dependency_lock_hashes"]
    values["dependency_lock_hashes"] = None if stored_hashes is None else json.loads(stored_hashes)
    return RunRecord(**values)


def get_run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    row = conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise AgentsCompareError("run_not_found", f"Run 不存在：{run_id}")
    return _run_from_row(row)


def _validate_config(conn: sqlite3.Connection, config: RunConfig) -> None:
    if config.comparison_group_id is not None:
        requested_model = config.requested_model
        normalized_model = (
            requested_model.strip().lower() if isinstance(requested_model, str) else ""
        )
        model_suffix = normalized_model.rsplit("/", 1)[-1].strip()
        if not normalized_model or model_suffix in AGENT_SELECTED_MODEL_VALUES:
            raise AgentsCompareError(
                "run_model_not_pinned",
                "横向比较必须固定模型，requested_model 不能为空白或由 Agent 自选",
                {
                    "requested_model": requested_model,
                    "comparison_group_id": config.comparison_group_id,
                },
            )
    if config.lifecycle_stage not in _LIFECYCLE_STAGES:
        raise AgentsCompareError(
            "run_invalid_config", f"非法 Run 生命周期阶段：{config.lifecycle_stage}"
        )
    if config.isolation_level not in _ISOLATION_LEVELS:
        raise AgentsCompareError(
            "run_invalid_config", f"非法 Run 隔离等级：{config.isolation_level}"
        )
    if config.price_book_version is not None:
        price_book = conn.execute(
            "SELECT 1 FROM price_book WHERE version = ?", (config.price_book_version,)
        ).fetchone()
        if price_book is None:
            raise AgentsCompareError(
                "run_invalid_config", f"价目表版本不存在：{config.price_book_version}"
            )


def _project_for_task(conn: sqlite3.Connection, task: tasks.TaskRecord) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT p.*
        FROM requirement AS r
        LEFT JOIN project AS p ON p.id = r.project_id
        WHERE r.id = ? AND r.version = ?
        """,
        (task.requirement_id, task.requirement_version),
    ).fetchone()
    if row is None or row["id"] is None:
        raise AgentsCompareError(
            "run_project_not_found", f"Task {task.id} 关联的被评测项目不存在"
        )
    return row


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    for name in _GIT_ENV_VARS:
        env.pop(name, None)
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=False, env=env
        )
    except FileNotFoundError as exc:
        raise AgentsCompareError(
            "git_not_found", f"找不到 git 可执行文件，无法检查项目仓库：{repo}"
        ) from exc


def _resolve_base_commit(repo: Path, reference: str) -> str:
    result = _git(repo, "rev-parse", "--verify", f"{reference}^{{commit}}")
    resolved = result.stdout.decode("ascii", errors="replace").strip()
    if result.returncode != 0 or re.fullmatch(r"[0-9a-fA-F]{40}", resolved) is None:
        reason = result.stderr.decode(errors="replace").strip()
        raise AgentsCompareError(
            "run_base_commit_not_found",
            f"Task 基线提交在项目仓库中不存在：{reference}；仓库：{repo}；原因：{reason}",
            {"base_commit": reference, "repo_path": str(repo)},
        )
    return resolved.lower()


def _dependency_lock_hashes(repo: Path, base_commit: str) -> dict[str, str]:
    listing = _git(repo, "ls-tree", "-r", "-z", "--name-only", base_commit)
    if listing.returncode != 0:
        raise AgentsCompareError(
            "run_base_commit_not_found", f"无法读取基线提交的文件树：{base_commit}"
        )

    candidates = []
    for raw_path in listing.stdout.split(b"\0"):
        if not raw_path:
            continue
        path = os.fsdecode(raw_path)
        parts = PurePosixPath(path).parts
        name = parts[-1]
        if ".git" in parts:
            continue
        if name in _LOCK_FILENAMES or (name.startswith("requirements") and name.endswith(".txt")):
            candidates.append(path)

    hashes = {}
    for path in sorted(candidates):
        content = _git(repo, "show", f"{base_commit}:{path}")
        if content.returncode != 0:
            raise AgentsCompareError(
                "run_base_commit_not_found", f"无法读取基线提交中的锁文件：{base_commit}:{path}"
            )
        hashes[path] = hashlib.sha256(content.stdout).hexdigest()
    return hashes


def _config_bytes(record: RunRecord) -> bytes:
    config = {
        "schema_version": 1,
        "run_id": record.id,
        "parent_run_id": record.parent_run_id,
        "created_at": record.created_at,
        "task": {
            "id": record.task_id,
            "version": record.task_version,
            "spec_hash": record.task_spec_hash,
        },
        "project": {"id": record.project_id, "base_commit": record.base_commit},
        "dependency_lock_hashes": record.dependency_lock_hashes,
        "agent": {
            "type": record.agent_type,
            "version": record.agent_version,
            "adapter_version": record.adapter_version,
        },
        "model": {"requested": record.requested_model},
        "mode": record.mode,
        "prompt_template_hash": record.prompt_template_hash,
        "policy_hash": record.policy_hash,
        "effective_config_hash": record.effective_config_hash,
        "price_book_version": record.price_book_version,
        "lifecycle_stage": record.lifecycle_stage,
        "isolation_level": record.isolation_level,
        "comparison_group_id": record.comparison_group_id,
        "run_order": record.run_order,
    }
    text = json.dumps(config, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    return text.encode("utf-8")


def _insert_run(conn: sqlite3.Connection, record: RunRecord) -> None:
    values = []
    for name in _RUN_COLUMNS:
        value = getattr(record, name)
        if name == "dependency_lock_hashes" and value is not None:
            value = json.dumps(value, sort_keys=True, ensure_ascii=False)
        values.append(value)
    columns = ", ".join(_RUN_COLUMNS)
    placeholders = ", ".join("?" for _ in _RUN_COLUMNS)
    conn.execute(f"INSERT INTO run ({columns}) VALUES ({placeholders})", values)


def _discard_failed_create(
    conn: sqlite3.Connection, run_id: str, runtime_dir: Path | None
) -> None:
    with store.transaction(conn):
        conn.execute("DELETE FROM artifact WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM run WHERE id = ?", (run_id,))
    runtime = paths.runtime_root() if runtime_dir is None else Path(runtime_dir)
    shutil.rmtree(runtime / artifacts.RUNS_DIRNAME / run_id, ignore_errors=True)


def _persist_new_run(
    conn: sqlite3.Connection, record: RunRecord, runtime_dir: Path | None
) -> RunRecord:
    data = _config_bytes(record)
    record = replace(record, config_sha256=hashlib.sha256(data).hexdigest())
    with store.transaction(conn):
        _insert_run(conn, record)
    try:
        artifacts.write_artifact(
            conn, record.id, "config.json", data, "config", runtime_dir=runtime_dir
        )
    except BaseException:
        _discard_failed_create(conn, record.id, runtime_dir)
        raise
    return get_run(conn, record.id)


def create_run(
    conn: sqlite3.Connection,
    task_id: str,
    config: RunConfig,
    *,
    task_version: int | None = None,
    runtime_dir: Path | None = None,
) -> RunRecord:
    task = tasks.ensure_runnable(conn, task_id, task_version)
    _validate_config(conn, config)
    project = _project_for_task(conn, task)
    repo = paths.workspace_root() / project["repo_path"]
    base_commit = _resolve_base_commit(repo, task.base_commit)
    lock_hashes = _dependency_lock_hashes(repo, base_commit)
    record = RunRecord(
        id="run_" + uuid.uuid4().hex,
        task_id=task.id,
        task_version=task.version,
        project_id=project["id"],
        base_commit=base_commit,
        agent_type=config.agent_type,
        agent_version=config.agent_version,
        adapter_version=config.adapter_version,
        requested_model=config.requested_model,
        resolved_model=None,
        mode=config.mode,
        prompt_template_hash=config.prompt_template_hash,
        policy_hash=config.policy_hash,
        effective_config_hash=config.effective_config_hash,
        agent_session_id=None,
        lifecycle_stage=config.lifecycle_stage,
        comparison_group_id=config.comparison_group_id,
        run_order=config.run_order,
        isolation_level=config.isolation_level,
        sandbox_path=None,
        branch_name=None,
        parent_run_id=None,
        status="created",
        exit_reason=None,
        delivery=None,
        native_status=None,
        started_at=None,
        ended_at=None,
        created_at=_now(),
        task_spec_hash=tasks.task_spec_hash(task),
        dependency_lock_hashes=lock_hashes,
        price_book_version=config.price_book_version,
        config_sha256=None,
    )
    return _persist_new_run(conn, record, runtime_dir)


def transition_run(
    conn: sqlite3.Connection,
    run_id: str,
    target: str,
    *,
    exit_reason: str | None = None,
) -> RunRecord:
    with store.transaction(conn):
        record = get_run(conn, run_id)
        run_state.validate_transition(record.status, target)
        if exit_reason is not None and not run_state.is_terminal(target):
            raise AgentsCompareError(
                "run_invalid_transition",
                "只有 Run 进入终态时才能设置 exit_reason",
                {"from": record.status, "to": target},
            )

        assignments = ["status = ?"]
        values: list[str | None] = [target]
        if target == "running":
            assignments.append("started_at = ?")
            values.append(_now())
        if run_state.is_terminal(target):
            assignments.append("ended_at = ?")
            values.append(_now())
            if exit_reason is not None:
                assignments.append("exit_reason = ?")
                values.append(exit_reason)
        values.extend([run_id, record.status])
        cursor = conn.execute(
            f"UPDATE run SET {', '.join(assignments)} WHERE id = ? AND status = ?", values
        )
        if cursor.rowcount != 1:
            raise AgentsCompareError(
                "run_invalid_transition",
                f"Run 状态不能从 {record.status} 变为 {target}",
                {"from": record.status, "to": target},
            )
        return get_run(conn, run_id)


def _validate_outcome(delivery: str | None, native_status: str | None) -> None:
    if delivery is not None and delivery not in _DELIVERY_VALUES:
        raise AgentsCompareError("run_invalid_outcome", f"非法 delivery 取值：{delivery}")
    if native_status is not None and native_status not in _NATIVE_STATUS_VALUES:
        raise AgentsCompareError("run_invalid_outcome", f"非法 native_status 取值：{native_status}")


def record_agent_outcome(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    delivery: str | None = None,
    native_status: str | None = None,
) -> RunRecord:
    _validate_outcome(delivery, native_status)
    with store.transaction(conn):
        record = get_run(conn, run_id)
        if run_state.is_terminal(record.status):
            raise AgentsCompareError(
                "run_already_finished", f"Run {run_id} 已进入终态 {record.status}，不能写入结果"
            )
        assignments = []
        values = []
        if delivery is not None:
            assignments.append("delivery = ?")
            values.append(delivery)
        if native_status is not None:
            assignments.append("native_status = ?")
            values.append(native_status)
        if assignments:
            values.append(run_id)
            conn.execute(f"UPDATE run SET {', '.join(assignments)} WHERE id = ?", values)
        return get_run(conn, run_id)


def update_run_runtime(
    conn: sqlite3.Connection, run_id: str, **fields: str | None
) -> RunRecord:
    for name in fields:
        if name in _SNAPSHOT_FIELDS:
            raise AgentsCompareError("run_config_immutable", f"Run 快照字段不可修改：{name}")
        if name not in _RUNTIME_FIELDS:
            raise AgentsCompareError("run_invalid_config", f"不允许通过运行时接口修改字段：{name}")
    _validate_outcome(fields.get("delivery"), fields.get("native_status"))
    with store.transaction(conn):
        record = get_run(conn, run_id)
        if run_state.is_terminal(record.status) and {"delivery", "native_status"} & fields.keys():
            raise AgentsCompareError(
                "run_already_finished", f"Run {run_id} 已进入终态 {record.status}，不能写入结果"
            )
        if fields:
            assignments = [f"{name} = ?" for name in fields]
            conn.execute(
                f"UPDATE run SET {', '.join(assignments)} WHERE id = ?",
                [*fields.values(), run_id],
            )
        return get_run(conn, run_id)


def retry_run(
    conn: sqlite3.Connection, run_id: str, *, runtime_dir: Path | None = None
) -> RunRecord:
    original = get_run(conn, run_id)
    if original.status not in run_state.RETRYABLE_STATUSES:
        raise AgentsCompareError(
            "run_not_retryable", f"Run {run_id} 的状态为 {original.status}，不能重试"
        )
    task = tasks.ensure_runnable(conn, original.task_id, original.task_version)
    original_config = RunConfig(
        agent_type=original.agent_type,
        requested_model=original.requested_model,
        mode=original.mode,
        agent_version=original.agent_version,
        adapter_version=original.adapter_version,
        prompt_template_hash=original.prompt_template_hash,
        policy_hash=original.policy_hash,
        effective_config_hash=original.effective_config_hash,
        price_book_version=original.price_book_version,
        lifecycle_stage=original.lifecycle_stage,
        isolation_level=original.isolation_level,
        comparison_group_id=original.comparison_group_id,
        run_order=original.run_order,
    )
    _validate_config(conn, original_config)
    project = _project_for_task(conn, task)
    repo = paths.workspace_root() / project["repo_path"]
    _resolve_base_commit(repo, original.base_commit)
    record = replace(
        original,
        id="run_" + uuid.uuid4().hex,
        resolved_model=None,
        agent_session_id=None,
        sandbox_path=None,
        branch_name=None,
        parent_run_id=original.id,
        status="created",
        exit_reason=None,
        delivery=None,
        native_status=None,
        started_at=None,
        ended_at=None,
        created_at=_now(),
        config_sha256=None,
    )
    return _persist_new_run(conn, record, runtime_dir)


def verify_run_config(
    conn: sqlite3.Connection, run_id: str, *, runtime_dir: Path | None = None
) -> None:
    record = get_run(conn, run_id)
    runtime = paths.runtime_root() if runtime_dir is None else Path(runtime_dir)
    config_path = runtime / artifacts.RUNS_DIRNAME / run_id / "config.json"
    artifact = conn.execute(
        "SELECT * FROM artifact WHERE run_id = ? AND kind = 'config' AND path = ?",
        (run_id, f"{artifacts.RUNS_DIRNAME}/{run_id}/config.json"),
    ).fetchone()
    if artifact is None:
        raise AgentsCompareError("run_config_immutable", f"Run 配置产物记录不存在：{run_id}")
    try:
        digest = hashlib.sha256(config_path.read_bytes()).hexdigest()
    except OSError as exc:
        raise AgentsCompareError(
            "run_config_immutable", f"无法读取 Run 配置快照：{config_path}"
        ) from exc
    if digest != record.config_sha256 or digest != artifact["sha256"]:
        raise AgentsCompareError(
            "run_config_immutable",
            f"Run 配置快照校验失败：{run_id}",
            {
                "actual_sha256": digest,
                "run_sha256": record.config_sha256,
                "artifact_sha256": artifact["sha256"],
            },
        )
