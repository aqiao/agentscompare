"""子进程型 Agent 共用的进程句柄和控制目录回收。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

from agentscompare.adapters.spi import CancelResult, CandidateResult, PreparedRun
from agentscompare.errors import AgentsCompareError


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _write_control_json(path: Path, data: Mapping[str, Any]) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary_path, path)
        path.chmod(0o600)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def _read_control_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise AgentsCompareError(
            "adapter_control_file_invalid",
            f"Adapter 控制文件不是有效的 JSON：{path}",
            {"path": str(path)},
        ) from exc
    if not isinstance(data, dict):
        raise AgentsCompareError(
            "adapter_control_file_invalid",
            f"Adapter 控制文件必须是 JSON object：{path}",
            {"path": str(path)},
        )
    return data


def _write_exit(
    prepared: PreparedRun,
    *,
    exit_code: int | None,
    signal_number: int | None,
    cancelled: bool,
    cancel_reason: str | None,
    start_failed: bool = False,
    start_error: str | None = None,
) -> None:
    _write_control_json(
        prepared.control_dir / "exit.json",
        {
            "exit_code": exit_code,
            "signal": signal_number,
            "ended_at": _utc_now(),
            "cancelled": cancelled,
            "cancel_reason": cancel_reason,
            "start_failed": start_failed,
            "start_error": start_error,
        },
    )


def _exit_parts(returncode: int) -> tuple[int | None, int | None]:
    if returncode < 0:
        return None, -returncode
    return returncode, None


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _iter_stdout_file(
    path: Path,
    pgid: int,
    stop: threading.Event,
    initial_offset: int = 0,
    leader_poll: Callable[[], int | None] | None = None,
) -> Iterator[bytes]:
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return
    with stream:
        stream.seek(initial_offset)
        pending = bytearray()
        while not stop.is_set():
            if leader_poll is not None:
                leader_poll()
            group_exists = _process_group_exists(pgid)
            chunk = stream.read(64 * 1024)
            if chunk:
                start = 0
                while True:
                    end = chunk.find(b"\n", start)
                    if end < 0:
                        break
                    pending.extend(chunk[start:end])
                    yield bytes(pending)
                    pending.clear()
                    start = end + 1
                pending.extend(chunk[start:])
                continue
            if group_exists:
                stop.wait(0.05)
                continue
            break
        if pending and not stop.is_set():
            yield bytes(pending)


class _ProcessGroupProcess:
    prepared: PreparedRun
    pid: int
    pgid: int
    started_at: str
    _exit_written: bool
    _cancelled: bool
    _cancel_reason: str | None
    _stdout_stop: threading.Event

    def poll(self) -> int | None:
        raise NotImplementedError

    def wait(self, timeout: float | None = None) -> int | None:
        raise NotImplementedError

    def _record_exit(self) -> None:
        raise NotImplementedError

    def _cancel_exit_code(self, returncode: int | None) -> int | None:
        return returncode

    def stop_stdout(self) -> None:
        self._stdout_stop.set()

    def terminate_group(self, reason: str, grace_seconds: float = 5.0) -> CancelResult:
        requested_at = _utc_now()
        already_exited = self.poll() is not None
        if already_exited:
            self._record_exit()
        else:
            self._cancelled = True
            self._cancel_reason = reason

        signal_sent = None
        if _process_group_exists(self.pgid):
            signal_sent = "SIGTERM"
            try:
                os.killpg(self.pgid, signal.SIGTERM)
            except ProcessLookupError:
                signal_sent = None

        deadline = time.monotonic() + grace_seconds
        while _process_group_exists(self.pgid) and time.monotonic() < deadline:
            self.poll()
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))

        if _process_group_exists(self.pgid):
            try:
                os.killpg(self.pgid, signal.SIGKILL)
                signal_sent = "SIGKILL"
            except ProcessLookupError:
                pass

        returncode = self.wait()
        self._record_exit()
        return CancelResult(
            reason=reason,
            requested_at=requested_at,
            signal_sent=signal_sent,
            already_exited=already_exited,
            exit_code=self._cancel_exit_code(returncode),
        )


class SubprocessAgentProcess(_ProcessGroupProcess):
    """在独立进程组中运行并记录完整控制文件的 Agent 进程。"""

    def __init__(
        self,
        prepared: PreparedRun,
        process: subprocess.Popen[bytes],
        *,
        started_at: str,
        startup_ms: int,
        pgid: int,
    ) -> None:
        self.prepared = prepared
        self._process = process
        self.started_at = started_at
        self._startup_ms = startup_ms
        self.pid = process.pid
        self.pgid = pgid
        self._exit_written = False
        self._cancelled = False
        self._cancel_reason: str | None = None
        self._stdout_stop = threading.Event()

    @classmethod
    def spawn(cls, prepared: PreparedRun) -> Self:
        started_at = _utc_now()
        started_monotonic = time.monotonic()
        try:
            with ExitStack() as streams:
                stdout_descriptor = os.open(
                    prepared.control_dir / "stdout.log",
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_TRUNC,
                    0o600,
                )
                stdout = streams.enter_context(os.fdopen(stdout_descriptor, "wb"))
                stderr_descriptor = os.open(
                    prepared.control_dir / "stderr.log",
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_TRUNC,
                    0o600,
                )
                stderr = streams.enter_context(os.fdopen(stderr_descriptor, "wb"))
                os.fchmod(stdout.fileno(), 0o600)
                os.fchmod(stderr.fileno(), 0o600)
                process = subprocess.Popen(
                    prepared.argv,
                    cwd=prepared.cwd,
                    env=dict(prepared.env),
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=True,
                )
        except OSError as exc:
            _write_exit(
                prepared,
                exit_code=None,
                signal_number=None,
                cancelled=False,
                cancel_reason=None,
                start_failed=True,
                start_error=str(exc),
            )
            raise AgentsCompareError(
                "adapter_start_failed",
                f"无法启动 Agent 进程：{exc}",
                {"argv": list(prepared.argv), "error": str(exc)},
            ) from exc

        startup_ms = int((time.monotonic() - started_monotonic) * 1000)
        pgid = process.pid
        instance = cls(
            prepared,
            process,
            started_at=started_at,
            startup_ms=startup_ms,
            pgid=pgid,
        )
        try:
            _write_control_json(
                prepared.control_dir / "process.json",
                {
                    "pid": process.pid,
                    "pgid": pgid,
                    "argv": list(prepared.argv),
                    "started_at": started_at,
                    "startup_ms": startup_ms,
                },
            )
        except BaseException:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
        return instance

    def poll(self) -> int | None:
        return self._process.poll()

    def _record_exit(self) -> None:
        if self._exit_written or self._process.returncode is None:
            return
        exit_code, signal_number = _exit_parts(self._process.returncode)
        _write_exit(
            self.prepared,
            exit_code=exit_code,
            signal_number=signal_number,
            cancelled=self._cancelled,
            cancel_reason=self._cancel_reason,
        )
        self._exit_written = True

    def wait(self, timeout: float | None = None) -> int | None:
        try:
            returncode = self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        self._record_exit()
        return returncode

    def iter_stdout_lines(self) -> Iterator[bytes]:
        yield from _iter_stdout_file(
            self.prepared.control_dir / "stdout.log",
            self.pgid,
            self._stdout_stop,
            leader_poll=self.poll,
        )


class AttachedAgentProcess(_ProcessGroupProcess):
    """附加到既有进程组；无法取得组长真实退出码。"""

    def __init__(
        self,
        prepared: PreparedRun,
        pid: int,
        pgid: int,
        started_at: str,
        *,
        stdout_offset: int = 0,
    ) -> None:
        self.prepared = prepared
        self.pid = pid
        self.pgid = pgid
        self.started_at = started_at
        self._stdout_offset = stdout_offset
        self._exit_written = False
        self._cancelled = False
        self._cancel_reason: str | None = None
        self._stdout_stop = threading.Event()

    def poll(self) -> int | None:
        if _process_group_exists(self.pgid):
            return None
        self._record_exit()
        return 0

    def _record_exit(self) -> None:
        if self._exit_written or _process_group_exists(self.pgid):
            return
        if (self.prepared.control_dir / "exit.json").exists():
            self._exit_written = True
            return
        _write_exit(
            self.prepared,
            exit_code=None,
            signal_number=None,
            cancelled=self._cancelled,
            cancel_reason=self._cancel_reason,
        )
        self._exit_written = True

    def wait(self, timeout: float | None = None) -> int | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while _process_group_exists(self.pgid):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            time.sleep(0.02)
        self._record_exit()
        return 0

    def _cancel_exit_code(self, returncode: int | None) -> int | None:
        return None

    def iter_stdout_lines(self) -> Iterator[bytes]:
        yield from _iter_stdout_file(
            self.prepared.control_dir / "stdout.log",
            self.pgid,
            self._stdout_stop,
            self._stdout_offset,
        )


def _wall_clock_ms(started_at: str | None, ended_at: str | None) -> int | None:
    if started_at is None or ended_at is None:
        return None
    started = datetime.fromisoformat(started_at)
    ended = datetime.fromisoformat(ended_at)
    return int((ended - started) / timedelta(milliseconds=1))


def _native_error(control_dir: Path, exit_data: Mapping[str, Any] | None) -> str | None:
    if exit_data is not None and exit_data.get("start_failed"):
        start_error = exit_data.get("start_error")
        if start_error is not None:
            return str(start_error)
    try:
        with (control_dir / "stderr.log").open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 16000))
            error = stream.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return None
    return error[-4000:] or None


def collect_from_control_dir(
    prepared: PreparedRun, session_id: str | None = None
) -> CandidateResult:
    """仅根据控制目录和沙箱构造候选结果，不判断任务质量。"""

    process_data = _read_control_json(prepared.control_dir / "process.json")
    exit_data = _read_control_json(prepared.control_dir / "exit.json")
    start_failed = bool(exit_data and exit_data.get("start_failed"))
    if start_failed:
        delivery = "not_sent"
    elif process_data is not None:
        delivery = "confirmed"
    else:
        delivery = "unknown"

    if exit_data is None:
        native_status = "unknown"
    elif start_failed:
        native_status = "failed"
    elif exit_data.get("cancelled") or exit_data.get("signal") is not None:
        native_status = "interrupted"
    elif exit_data.get("exit_code") == 0:
        native_status = "completed"
    elif exit_data.get("exit_code") is not None:
        native_status = "failed"
    else:
        native_status = "unknown"

    started_at = process_data.get("started_at") if process_data is not None else None
    ended_at = exit_data.get("ended_at") if exit_data is not None else None
    return CandidateResult(
        run_id=prepared.run_spec.run_id,
        delivery=delivery,
        native_status=native_status,
        agent_session_id=session_id,
        exit_code=exit_data.get("exit_code") if exit_data is not None else None,
        native_error=_native_error(prepared.control_dir, exit_data),
        workspace_dir=prepared.sandbox.repo_dir,
        patch_ref=None,
        started_at=started_at,
        ended_at=ended_at,
        wall_clock_ms=_wall_clock_ms(started_at, ended_at),
        startup_ms=process_data.get("startup_ms") if process_data is not None else None,
    )


__all__ = ["AttachedAgentProcess", "SubprocessAgentProcess", "collect_from_control_dir"]
