"""Run 执行监督、进程组停止和候选证据回收。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agentscompare import artifacts, leases, runs
from agentscompare.adapters.process import (
    _read_control_json,
    _write_control_json,
    _write_exit,
    collect_from_control_dir,
)
from agentscompare.adapters.spi import (
    AgentAdapter,
    AgentProcess,
    AgentProfile,
    CancelResult,
    CandidateResult,
    ExecutionPolicy,
    PreparedRun,
    RunSpec,
    Unsupported,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.events import EventRecorder
from agentscompare.sandbox import Sandbox, load_sandbox, prepare_run_sandbox, sandbox_env
from agentscompare.store import connect

_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
_EVENT_IDLE_TIMEOUT = 10.0


@dataclass(frozen=True)
class RunControlOptions:
    timeout_seconds: float | None = None
    grace_seconds: float = 5.0
    heartbeat_interval: float = 2.0
    lease_ttl: float = 30.0
    poll_interval: float = 0.1

    def __post_init__(self) -> None:
        if self.timeout_seconds is not None and self.timeout_seconds < 0:
            raise AgentsCompareError("run_control_options_invalid", "timeout_seconds 不能为负数")
        if self.grace_seconds < 0:
            raise AgentsCompareError("run_control_options_invalid", "grace_seconds 不能为负数")
        if self.heartbeat_interval <= 0 or self.lease_ttl <= 0 or self.poll_interval <= 0:
            raise AgentsCompareError(
                "run_control_options_invalid", "心跳、租约和轮询间隔必须大于零"
            )


@dataclass(frozen=True)
class RunOutcome:
    run_id: str
    status: str
    exit_reason: str
    candidate: CandidateResult
    cancel: CancelResult | None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds")


def _prepared_path(path: Path) -> Path:
    path = Path(path)
    if path.name == "prepared.json":
        return path
    direct = path / "prepared.json"
    if direct.is_file():
        return direct
    return path / "adapter" / "prepared.json"


def _write_prepared(prepared: PreparedRun) -> None:
    _write_control_json(
        prepared.control_dir / "prepared.json",
        {
            "run_spec": asdict(prepared.run_spec),
            "adapter_name": prepared.adapter_name,
            "adapter_version": prepared.adapter_version,
            "sandbox_path": str(prepared.sandbox.path),
            "argv": list(prepared.argv),
            "cwd": str(prepared.cwd),
            "control_dir": str(prepared.control_dir),
            "converter_name": prepared.converter_name,
            "state": dict(prepared.state),
        },
    )


def load_prepared(sandbox_path_or_control_dir: Path) -> PreparedRun:
    """从 prepared.json 恢复执行参数，并重新生成沙箱环境。"""
    path = _prepared_path(Path(sandbox_path_or_control_dir))
    data = _read_control_json(path)
    if data is None:
        raise AgentsCompareError(
            "prepared_run_not_found", f"Run prepared.json 不存在：{path}", {"path": str(path)}
        )
    try:
        sandbox_path = Path(data["sandbox_path"])
        sandbox = load_sandbox(sandbox_path, root=sandbox_path.parent)
        state = data["state"]
        if not isinstance(state, dict):
            raise TypeError("state 必须是 JSON object")
        return PreparedRun(
            run_spec=RunSpec(**data["run_spec"]),
            adapter_name=data["adapter_name"],
            adapter_version=data["adapter_version"],
            sandbox=sandbox,
            argv=tuple(data["argv"]),
            env=sandbox_env(sandbox),
            cwd=Path(data["cwd"]),
            control_dir=Path(data["control_dir"]),
            converter_name=data["converter_name"],
            state=state,
        )
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise AgentsCompareError(
            "prepared_run_invalid",
            f"Run prepared.json 无效：{path}；{exc}",
            {"path": str(path), "error": str(exc)},
        ) from exc


def _prepare_git_metadata(prepared: PreparedRun, directory: Path) -> Path:
    source = prepared.sandbox.repo_dir / ".git"
    if not source.is_dir():
        raise AgentsCompareError(
            "changed_files_failed", "沙箱仓库缺少独立 .git 目录", {"path": str(source)}
        )
    metadata = directory / "git-dir"
    metadata.mkdir(mode=0o700)
    try:
        (metadata / "HEAD").write_text(
            f"{prepared.sandbox.base_commit}\n", encoding="ascii"
        )
        if (source / "packed-refs").is_file():
            (metadata / "packed-refs").write_bytes((source / "packed-refs").read_bytes())
        (metadata / "objects").symlink_to(source / "objects", target_is_directory=True)
        (metadata / "refs").symlink_to(source / "refs", target_is_directory=True)
        (metadata / "config").write_text(
            "[core]\n"
            "\trepositoryformatversion = 0\n"
            "\tfilemode = true\n"
            "\tbare = false\n"
            "\tfsmonitor = false\n"
            "\thooksPath = /dev/null\n"
            "\texcludesFile = /dev/null\n"
            "\tattributesFile = /dev/null\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法建立隔离的 Git 元数据：{exc}",
            {"run_id": prepared.run_spec.run_id, "error": str(exc)},
        ) from exc
    return metadata


def _git_changed_files(prepared: PreparedRun) -> dict[str, Any]:
    env = dict(prepared.env)
    for name in tuple(env):
        if name in _GIT_ENV_VARS or name == "GIT_CONFIG_PARAMETERS" or name.startswith(
            "GIT_CONFIG_"
        ):
            env.pop(name, None)
    env.update(
        {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "0",
            "GIT_ATTR_NOSYSTEM": "1",
        }
    )
    with tempfile.TemporaryDirectory(prefix="agentscompare-status-") as temporary:
        metadata = _prepare_git_metadata(prepared, Path(temporary))
        try:
            agent_head = subprocess.run(
                [
                    "git",
                    f"--git-dir={prepared.sandbox.repo_dir / '.git'}",
                    "rev-parse",
                    "--verify",
                    "HEAD",
                ],
                capture_output=True,
                check=False,
                env=env,
            )
            if agent_head.returncode != 0:
                raise AgentsCompareError(
                    "changed_files_failed",
                    "无法读取沙箱当前提交",
                    {
                        "run_id": prepared.run_spec.run_id,
                        "stderr": agent_head.stderr.decode(errors="replace")[-4000:],
                    },
                )
            read_tree = subprocess.run(
                ["git", f"--git-dir={metadata}", "read-tree", agent_head.stdout.strip()],
                capture_output=True,
                check=False,
                env=env,
            )
            if read_tree.returncode != 0:
                raise AgentsCompareError(
                    "changed_files_failed",
                    "无法为沙箱建立独立的 Git 索引",
                    {
                        "run_id": prepared.run_spec.run_id,
                        "stderr": read_tree.stderr.decode(errors="replace")[-4000:],
                    },
                )
            result = subprocess.run(
                [
                    "git",
                    f"--git-dir={metadata}",
                    f"--work-tree={prepared.sandbox.repo_dir}",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "core.excludesFile=/dev/null",
                    "-c",
                    "core.attributesFile=/dev/null",
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--ignore-submodules=dirty",
                ],
                capture_output=True,
                check=False,
                env=env,
            )
        except FileNotFoundError as exc:
            raise AgentsCompareError("git_not_found", "找不到 git，无法回收变更文件清单") from exc
    if result.returncode != 0:
        raise AgentsCompareError(
            "changed_files_failed",
            "无法生成沙箱变更文件清单",
            {
                "run_id": prepared.run_spec.run_id,
                "stderr": result.stderr.decode(errors="replace")[-4000:],
            },
        )

    entries = result.stdout.split(b"\0")
    files = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        if len(entry) < 4:
            raise AgentsCompareError(
                "changed_files_failed", "git status 返回了无法识别的 porcelain 记录"
            )
        status = os.fsdecode(entry[:2]).strip()
        files.append({"path": os.fsdecode(entry[3:]), "status": status})
        if status.startswith(("R", "C")):
            index += 1
    return {"base_commit": prepared.sandbox.base_commit, "files": files}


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


def _collect_control_artifacts(
    conn: sqlite3.Connection,
    run_id: str,
    control_dir: Path,
    *,
    runtime_dir: Path | None,
) -> None:
    for name, kind in (
        ("stdout.log", "raw_log"),
        ("stderr.log", "raw_log"),
        ("process.json", "result"),
        ("exit.json", "result"),
    ):
        source = control_dir / name
        if source.is_file():
            _store_artifact(conn, run_id, name, source.read_bytes(), kind, runtime_dir)


def collect_run(
    conn: sqlite3.Connection,
    run_id: str,
    adapter: AgentAdapter,
    prepared: PreparedRun,
    *,
    runtime_dir: Path | None = None,
) -> CandidateResult:
    """回收控制日志和工作区清单；重复调用不会重复登记相同产物。"""
    _collect_control_artifacts(conn, run_id, prepared.control_dir, runtime_dir=runtime_dir)
    changed_error: Exception | None = None
    try:
        changed = json.dumps(_git_changed_files(prepared), ensure_ascii=True, indent=2) + "\n"
        _store_artifact(
            conn,
            run_id,
            "changed-files.json",
            changed.encode("utf-8"),
            "result",
            runtime_dir,
        )
    except Exception as exc:
        changed_error = exc
    candidate = adapter.collect(prepared)
    if changed_error is not None:
        raise changed_error
    return candidate


def _collect_with_fallback(
    conn: sqlite3.Connection,
    run_id: str,
    adapter: AgentAdapter,
    prepared: PreparedRun,
    *,
    runtime_dir: Path | None,
) -> tuple[CandidateResult, Exception | None]:
    try:
        return collect_run(conn, run_id, adapter, prepared, runtime_dir=runtime_dir), None
    except Exception as collection_error:
        try:
            candidate = adapter.collect(prepared)
        except Exception:
            candidate = collect_from_control_dir(prepared)
        return candidate, collection_error


class _EventStream:
    def __init__(
        self,
        conn: sqlite3.Connection,
        adapter: AgentAdapter,
        prepared: PreparedRun,
        process: AgentProcess,
        runtime_dir: Path | None,
    ) -> None:
        self._adapter = adapter
        self._prepared = prepared
        self._process = process
        self._runtime_dir = runtime_dir
        self._errors: list[BaseException] = []
        self._condition = threading.Condition()
        self._progress = 0
        database = conn.execute("PRAGMA database_list").fetchone()[2]
        if not database:
            raise AgentsCompareError("run_database_required", "Run 监督需要文件型 SQLite 数据库")
        self._database = Path(database)
        self._thread = threading.Thread(
            target=self._record,
            name=f"run-events-{prepared.run_spec.run_id}",
            daemon=True,
        )
        self._closed = False

    def start(self) -> None:
        self._thread.start()

    def _record(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            conn = connect(self._database)
            with EventRecorder(
                conn,
                self._prepared.run_spec.run_id,
                converter=self._prepared.converter_name,
                runtime_dir=self._runtime_dir,
            ) as recorder:
                for event in self._adapter.stream_events(self._process):
                    recorder.record_raw_line(event.data, received_at=event.received_at)
                    with self._condition:
                        self._progress += 1
                        self._condition.notify_all()
        except BaseException as exc:
            self._errors.append(exc)
        finally:
            with self._condition:
                self._condition.notify_all()
            if conn is not None:
                conn.close()

    def _stop_stdout(self) -> None:
        stop_stdout = getattr(self._process, "stop_stdout", None)
        if stop_stdout is not None:
            stop_stdout()

    def close(
        self,
        *,
        stop: bool = False,
        suppress_errors: bool = False,
        heartbeat: Callable[[], None] | None = None,
        heartbeat_interval: float = 2.0,
        poll_interval: float = 0.1,
    ) -> BaseException | None:
        if self._closed:
            return None
        if stop:
            self._stop_stdout()

        last_progress = self._progress
        last_progress_at = time.monotonic()
        next_heartbeat = time.monotonic()
        error: BaseException | None = None
        while self._thread.is_alive():
            now = time.monotonic()
            if heartbeat is not None and now >= next_heartbeat:
                heartbeat()
                next_heartbeat = time.monotonic() + heartbeat_interval
            with self._condition:
                self._condition.wait(timeout=poll_interval)
                progress = self._progress
            now = time.monotonic()
            if progress != last_progress:
                last_progress = progress
                last_progress_at = now
            elif now - last_progress_at >= _EVENT_IDLE_TIMEOUT:
                error = AgentsCompareError(
                    "run_event_stream_stuck", "Agent 事件读取线程在进程结束后仍未退出"
                )
                self._stop_stdout()
                self._thread.join(timeout=poll_interval)
                break

        self._closed = True
        if self._thread.is_alive() and error is None:
            error = AgentsCompareError(
                "run_event_stream_stuck", "Agent 事件读取线程在进程结束后仍未退出"
            )
        if suppress_errors:
            return None
        if error is not None:
            return error
        if self._errors:
            return self._errors[0]
        return None


def _require_owned_lease(
    conn: sqlite3.Connection, run_id: str, owner_id: str
) -> leases.LeaseRecord:
    lease = leases.get_lease(conn, run_id)
    if lease is None or lease.owner_id != owner_id or lease.released_at is not None:
        raise AgentsCompareError(
            "run_lease_lost",
            f"控制进程已失去 Run 租约：{run_id}",
            {"run_id": run_id, "owner_id": owner_id},
        )
    return lease


class _LeaseHeartbeat:
    def __init__(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        *,
        owner_id: str,
        options: RunControlOptions,
    ) -> None:
        database = conn.execute("PRAGMA database_list").fetchone()[2]
        if not database:
            raise AgentsCompareError("run_database_required", "Run 监督需要文件型 SQLite 数据库")
        self._database = Path(database)
        self._run_id = run_id
        self._owner_id = owner_id
        self._options = options
        self._error: BaseException | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._record,
            name=f"run-heartbeat-{run_id}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def _record(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            conn = connect(self._database)
            while not self._stop.wait(self._options.heartbeat_interval):
                leases.heartbeat(
                    conn,
                    self._run_id,
                    owner_id=self._owner_id,
                    ttl_seconds=self._options.lease_ttl,
                )
        except BaseException as exc:
            with self._lock:
                self._error = exc
        finally:
            if conn is not None:
                conn.close()

    def check(self) -> None:
        with self._lock:
            error = self._error
        if error is not None:
            raise error

    def lease(self, conn: sqlite3.Connection) -> leases.LeaseRecord:
        self.check()
        return _require_owned_lease(conn, self._run_id, self._owner_id)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()


def _record_candidate(conn: sqlite3.Connection, run_id: str, candidate: CandidateResult) -> None:
    if candidate.agent_session_id is not None:
        runs.update_run_runtime(conn, run_id, agent_session_id=candidate.agent_session_id)
    runs.record_agent_outcome(
        conn,
        run_id,
        delivery=candidate.delivery,
        native_status=candidate.native_status,
    )


def _natural_terminal(prepared: PreparedRun, candidate: CandidateResult) -> tuple[str, str]:
    if candidate.exit_code == 0:
        return "succeeded", "agent_exited"
    exit_data = _read_control_json(prepared.control_dir / "exit.json")
    if candidate.exit_code is not None or (exit_data and exit_data.get("signal") is not None):
        return "failed", "agent_exited"
    return "failed", "agent_lost"


def _agent_exited_before(prepared: PreparedRun, requested_at: str) -> bool:
    exit_data = _read_control_json(prepared.control_dir / "exit.json")
    if exit_data is None or exit_data.get("ended_at") is None:
        return False
    return datetime.fromisoformat(exit_data["ended_at"]) < datetime.fromisoformat(requested_at)


def _mark_exit_cancelled(prepared: PreparedRun, reason: str) -> None:
    path = prepared.control_dir / "exit.json"
    exit_data = _read_control_json(path)
    if exit_data is None:
        _write_exit(
            prepared,
            exit_code=None,
            signal_number=None,
            cancelled=True,
            cancel_reason=reason,
        )
        return
    exit_data.update({"cancelled": True, "cancel_reason": reason})
    _write_control_json(path, exit_data)


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def monitor_run(
    conn: sqlite3.Connection,
    run_id: str,
    adapter: AgentAdapter,
    prepared: PreparedRun,
    process_handle: AgentProcess,
    *,
    owner_id: str,
    options: RunControlOptions,
    runtime_dir: Path | None = None,
    _heartbeat: _LeaseHeartbeat | None = None,
) -> RunOutcome:
    """监控本进程启动或恢复后附加的 Agent 进程。"""
    lease = _require_owned_lease(conn, run_id, owner_id)
    deadline = datetime.fromisoformat(lease.deadline_at) if lease.deadline_at else None
    stream = _EventStream(conn, adapter, prepared, process_handle, runtime_dir)
    heartbeat = _heartbeat
    owns_heartbeat = heartbeat is None
    if heartbeat is None:
        heartbeat = _LeaseHeartbeat(conn, run_id, owner_id=owner_id, options=options)
        heartbeat.start()
    stream.start()

    cancel: CancelResult | None = None
    target: str
    exit_reason: str
    try:
        while True:
            lease = heartbeat.lease(conn)
            if process_handle.poll() is not None:
                process_handle.wait()
                requested_at = lease.cancel_requested_at
                if requested_at is not None and not _agent_exited_before(prepared, requested_at):
                    reason = lease.cancel_reason or "cancel_requested"
                    cancel = process_handle.terminate_group(
                        reason, grace_seconds=options.grace_seconds
                    )
                    _mark_exit_cancelled(prepared, reason)
                    target, exit_reason = "cancelled", "cancel_requested"
                else:
                    if _process_group_exists(process_handle.pgid):
                        process_handle.terminate_group(
                            "agent_group_remaining", grace_seconds=options.grace_seconds
                        )
                    target, exit_reason = "", ""
                break
            if lease.cancel_requested_at is not None:
                reason = lease.cancel_reason or "cancel_requested"
                cancel_result = process_handle.terminate_group(
                    reason, grace_seconds=options.grace_seconds
                )
                if cancel_result.already_exited and _agent_exited_before(
                    prepared, lease.cancel_requested_at
                ):
                    target, exit_reason = "", ""
                else:
                    if cancel_result.already_exited:
                        _mark_exit_cancelled(prepared, reason)
                    cancel = cancel_result
                    target, exit_reason = "cancelled", "cancel_requested"
                break
            if deadline is not None and _utc_now() >= deadline:
                cancel_result = process_handle.terminate_group(
                    "timeout", grace_seconds=options.grace_seconds
                )
                if cancel_result.already_exited:
                    target, exit_reason = "", ""
                else:
                    cancel = cancel_result
                    target, exit_reason = "timed_out", "timeout"
                break
            time.sleep(options.poll_interval)

        heartbeat.lease(conn)
        if runs.get_run(conn, run_id).status == "running":
            runs.transition_run(conn, run_id, "collecting")
        event_error = stream.close(
            heartbeat=heartbeat.check,
            heartbeat_interval=options.heartbeat_interval,
            poll_interval=options.poll_interval,
        )
        candidate, collection_error = _collect_with_fallback(
            conn, run_id, adapter, prepared, runtime_dir=runtime_dir
        )
        heartbeat.lease(conn)
        if not target:
            target, exit_reason = _natural_terminal(prepared, candidate)
        _record_candidate(conn, run_id, candidate)
        runs.transition_run(conn, run_id, target, exit_reason=exit_reason)
        if collection_error is not None:
            raise collection_error
        if event_error is not None:
            if isinstance(event_error, AgentsCompareError):
                raise event_error
            raise AgentsCompareError(
                "run_event_recording_failed", f"记录 Agent 事件失败：{event_error}"
            ) from event_error
        return RunOutcome(run_id, target, exit_reason, candidate, cancel)
    except BaseException:
        # 非终态异常保留 Agent 进程组；execute_run 释放租约后由恢复流程接管。
        stream.close(stop=True, suppress_errors=True)
        raise
    finally:
        if owns_heartbeat:
            heartbeat.stop()


def _write_preparation_exit(control_dir: Path, error: BaseException) -> None:
    if _read_control_json(control_dir / "exit.json") is not None:
        return
    _write_control_json(
        control_dir / "exit.json",
        {
            "exit_code": None,
            "signal": None,
            "ended_at": _timestamp(_utc_now()),
            "cancelled": False,
            "cancel_reason": None,
            "start_failed": True,
            "start_error": str(error),
        },
    )


def _fail_preparing(
    conn: sqlite3.Connection,
    run_id: str,
    adapter: AgentAdapter,
    run_spec: RunSpec,
    sandbox: Sandbox | None,
    prepared: PreparedRun | None,
    error: BaseException,
    runtime_dir: Path | None,
    heartbeat: _LeaseHeartbeat,
) -> None:
    heartbeat.lease(conn)
    control_dir = prepared.control_dir if prepared is not None else None
    if control_dir is None and sandbox is not None:
        control_dir = sandbox.path / "adapter"
    try:
        if control_dir is not None:
            control_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            control_dir.chmod(0o700)
            _write_preparation_exit(control_dir, error)
            if not (control_dir / "stderr.log").exists():
                (control_dir / "stderr.log").write_bytes(b"")
            (control_dir / "stderr.log").chmod(0o600)
        if prepared is not None:
            collect_run(conn, run_id, adapter, prepared, runtime_dir=runtime_dir)
        elif control_dir is not None:
            _collect_control_artifacts(conn, run_id, control_dir, runtime_dir=runtime_dir)
    except BaseException as collection_error:
        error.add_note(f"准备失败后的产物回收也发生错误：{collection_error}")
    heartbeat.lease(conn)
    runs.record_agent_outcome(conn, run_id, delivery="not_sent", native_status="failed")
    runs.transition_run(conn, run_id, "failed", exit_reason="start_failed")


def _cancel_preparing(
    conn: sqlite3.Connection,
    run_id: str,
    adapter: AgentAdapter,
    prepared: PreparedRun,
    lease: leases.LeaseRecord,
    heartbeat: _LeaseHeartbeat,
    runtime_dir: Path | None,
) -> RunOutcome:
    requested_at = lease.cancel_requested_at
    assert requested_at is not None
    reason = lease.cancel_reason or "cancel_requested"
    _write_exit(
        prepared,
        exit_code=None,
        signal_number=None,
        cancelled=True,
        cancel_reason=reason,
    )
    candidate, collection_error = _collect_with_fallback(
        conn, run_id, adapter, prepared, runtime_dir=runtime_dir
    )
    candidate = replace(candidate, delivery="not_sent")
    heartbeat.lease(conn)
    _record_candidate(conn, run_id, candidate)
    runs.transition_run(conn, run_id, "cancelled", exit_reason="cancel_requested")
    if collection_error is not None:
        raise collection_error
    cancel = CancelResult(
        reason=reason,
        requested_at=requested_at,
        signal_sent=None,
        already_exited=True,
        exit_code=None,
    )
    return RunOutcome(run_id, "cancelled", "cancel_requested", candidate, cancel)


def execute_run(
    conn: sqlite3.Connection,
    run_id: str,
    adapter: AgentAdapter,
    run_spec: RunSpec,
    *,
    policy: ExecutionPolicy,
    profile: AgentProfile,
    options: RunControlOptions | None = None,
    owner_id: str | None = None,
    runtime_dir: Path | None = None,
    sandbox_root: Path | None = None,
) -> RunOutcome:
    """从 created 状态执行一个 Run，并在返回或异常退出时释放租约。"""
    if runs.get_run(conn, run_id).status != "created":
        raise AgentsCompareError("run_not_created", f"Run {run_id} 不处于 created 状态")
    if options is None:
        options = RunControlOptions(timeout_seconds=run_spec.timeout_seconds)
    elif options.timeout_seconds is None:
        options = RunControlOptions(
            timeout_seconds=run_spec.timeout_seconds,
            grace_seconds=options.grace_seconds,
            heartbeat_interval=options.heartbeat_interval,
            lease_ttl=options.lease_ttl,
            poll_interval=options.poll_interval,
        )
    owner_id = owner_id or leases.new_owner_id()
    leases.acquire_lease(conn, run_id, owner_id=owner_id, ttl_seconds=options.lease_ttl)
    heartbeat = _LeaseHeartbeat(conn, run_id, owner_id=owner_id, options=options)
    heartbeat.start()
    try:
        runs.transition_run(conn, run_id, "preparing")
        sandbox: Sandbox | None = None
        prepared: PreparedRun | None = None
        try:
            sandbox = prepare_run_sandbox(conn, run_id, root=sandbox_root)
            heartbeat.lease(conn)
            prepared_result = adapter.prepare(run_spec, sandbox, policy, profile)
            heartbeat.lease(conn)
            if isinstance(prepared_result, Unsupported):
                raise AgentsCompareError(
                    "adapter_prepare_unsupported",
                    f"Adapter 不支持 Run 所需能力：{prepared_result.capability}",
                    {
                        "capability": prepared_result.capability.value,
                        "reason": prepared_result.reason,
                    },
                )
            prepared = prepared_result
            _write_prepared(prepared)
            heartbeat.lease(conn)
        except BaseException as exc:
            if isinstance(exc, AgentsCompareError) and exc.code == "run_lease_lost":
                raise
            heartbeat.lease(conn)
            _fail_preparing(
                conn,
                run_id,
                adapter,
                run_spec,
                sandbox,
                prepared,
                exc,
                runtime_dir,
                heartbeat,
            )
            raise

        started_wall = _utc_now()
        deadline_at = (
            None
            if options.timeout_seconds is None
            else _timestamp(started_wall + timedelta(seconds=options.timeout_seconds))
        )
        lease = heartbeat.lease(conn)
        process: AgentProcess | None = None
        if lease.cancel_requested_at is not None:
            outcome = _cancel_preparing(
                conn, run_id, adapter, prepared, lease, heartbeat, runtime_dir
            )
        else:
            try:
                process = adapter.start(prepared)
            except Exception as exc:
                heartbeat.lease(conn)
                if _read_control_json(prepared.control_dir / "exit.json") is None:
                    _write_exit(
                        prepared,
                        exit_code=None,
                        signal_number=None,
                        cancelled=False,
                        cancel_reason=None,
                        start_failed=True,
                        start_error=str(exc),
                    )
                candidate, collection_error = _collect_with_fallback(
                    conn, run_id, adapter, prepared, runtime_dir=runtime_dir
                )
                heartbeat.lease(conn)
                _record_candidate(conn, run_id, candidate)
                runs.transition_run(conn, run_id, "failed", exit_reason="start_failed")
                if collection_error is not None:
                    raise collection_error from exc
                outcome = RunOutcome(run_id, "failed", "start_failed", candidate, None)

        if process is not None:
            try:
                heartbeat.lease(conn)
                leases.record_agent_process(
                    conn,
                    run_id,
                    owner_id=owner_id,
                    agent_pid=process.pid,
                    agent_pgid=process.pgid,
                    control_dir=str(prepared.control_dir),
                    deadline_at=deadline_at,
                )
                runs.transition_run(conn, run_id, "running")
            except BaseException:
                process.terminate_group("run_lease_lost", grace_seconds=options.grace_seconds)
                raise
            outcome = monitor_run(
                conn,
                run_id,
                adapter,
                prepared,
                process,
                owner_id=owner_id,
                options=options,
                runtime_dir=runtime_dir,
                _heartbeat=heartbeat,
            )
    except BaseException:
        heartbeat.stop()
        try:
            leases.release_lease(conn, run_id, owner_id=owner_id)
        except AgentsCompareError as exc:
            if exc.code != "run_lease_lost":
                raise
        raise
    else:
        heartbeat.stop()
        leases.release_lease(conn, run_id, owner_id=owner_id)
        return outcome


__all__ = [
    "RunControlOptions",
    "RunOutcome",
    "collect_run",
    "execute_run",
    "load_prepared",
    "monitor_run",
]
