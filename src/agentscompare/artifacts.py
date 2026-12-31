"""Run 文件产物的原子写入、摘要计算和登记。"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agentscompare import paths
from agentscompare.errors import AgentsCompareError
from agentscompare.store import transaction

RUNS_DIRNAME = "runs"
FILE_MODE = 0o600
DIR_MODE = 0o700
ARTIFACT_KINDS = frozenset(
    {
        "request",
        "config",
        "raw_log",
        "events",
        "usage",
        "patch",
        "candidate_commit",
        "path_audit",
        "result",
        "test_report",
        "review",
        "prompt",
    }
)

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DIGEST_CHUNK_SIZE = 64 * 1024


@dataclass(frozen=True)
class ArtifactRecord:
    """与 artifact 表一一对应的产物登记记录。"""

    id: str
    run_id: str
    kind: str
    path: str
    sha256: str
    size_bytes: int
    created_at: str


def _validate_run_id(run_id: str) -> None:
    if not _RUN_ID.fullmatch(run_id) or ".." in run_id:
        raise AgentsCompareError("invalid_run_id", f"非法 Run ID：{run_id!r}")


def _validate_kind(kind: str) -> None:
    if kind not in ARTIFACT_KINDS:
        raise AgentsCompareError("invalid_artifact_kind", f"非法产物类型：{kind!r}")


def _validate_name(name: str) -> Path:
    path = Path(name)
    if (
        not name
        or "\0" in name
        or name.endswith("/")
        or path.is_absolute()
        or any(segment.startswith(".") for segment in name.split("/"))
    ):
        raise AgentsCompareError("invalid_artifact_name", f"非法产物路径：{name!r}")
    return path


def _ensure_directory(path: Path) -> None:
    if path.is_symlink():
        raise AgentsCompareError("invalid_artifact_name", f"产物目录不能是符号链接：{path}")
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    os.chmod(path, DIR_MODE)


def run_dir(run_id: str, *, runtime_dir: Path | None = None) -> Path:
    """返回 Run 的产物目录，必要时创建并显式设置目录权限。"""
    _validate_run_id(run_id)
    runtime = paths.runtime_root() if runtime_dir is None else Path(runtime_dir)
    runs = runtime / RUNS_DIRNAME
    directory = runs / run_id
    _ensure_directory(runs)
    _ensure_directory(directory)
    return directory


def _require_run(conn: sqlite3.Connection, run_id: str) -> None:
    if conn.execute("SELECT 1 FROM run WHERE id = ?", (run_id,)).fetchone() is None:
        raise AgentsCompareError("run_not_found", f"Run 不存在：{run_id}")


def _resolve_target(directory: Path, relative: Path) -> Path:
    target = directory / relative
    current = directory
    for segment in relative.parts:
        current = current / segment
        if current.is_symlink():
            raise AgentsCompareError(
                "invalid_artifact_name", f"产物路径不能经过符号链接：{current}"
            )

    resolved_directory = directory.resolve()
    resolved_target = target.resolve(strict=False)
    if resolved_directory not in resolved_target.parents:
        raise AgentsCompareError("invalid_artifact_name", f"产物路径越出 Run 目录：{target}")
    return target


def _create_parent_directories(directory: Path, relative: Path) -> None:
    current = directory
    for segment in relative.parts[:-1]:
        current = current / segment
        _ensure_directory(current)


def file_digest(path: Path) -> tuple[str, int]:
    """分块读取文件，返回 sha256 十六进制摘要和字节数。"""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(_DIGEST_CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _new_record(
    run_id: str, relative: Path, kind: str, target: Path
) -> ArtifactRecord:
    sha256, size = file_digest(target)
    return ArtifactRecord(
        id="art_" + uuid.uuid4().hex,
        run_id=run_id,
        kind=kind,
        path=f"{RUNS_DIRNAME}/{run_id}/{relative.as_posix()}",
        sha256=sha256,
        size_bytes=size,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def _insert_artifact(conn: sqlite3.Connection, record: ArtifactRecord) -> None:
    conn.execute(
        """
        INSERT INTO artifact (id, run_id, kind, path, sha256, size_bytes, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record.id,
            record.run_id,
            record.kind,
            record.path,
            record.sha256,
            record.size_bytes,
            record.created_at,
        ),
    )


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _temporary_path(target: Path) -> Path:
    random = uuid.uuid4().hex
    name = f".{target.name}.{random}.tmp"
    if len(os.fsencode(name)) > os.pathconf(target.parent, "PC_NAME_MAX"):
        name = f".{random}.tmp"
    return target.parent / name


def write_artifact(
    conn: sqlite3.Connection,
    run_id: str,
    name: str,
    data: bytes | Iterable[bytes],
    kind: str,
    *,
    runtime_dir: Path | None = None,
) -> ArtifactRecord:
    """原子写入新产物，从最终文件计算摘要并在 SQLite 中登记。"""
    _validate_kind(kind)
    _validate_run_id(run_id)
    relative = _validate_name(name)
    _require_run(conn, run_id)

    directory = run_dir(run_id, runtime_dir=runtime_dir)
    target = _resolve_target(directory, relative)
    if os.path.lexists(target):
        raise AgentsCompareError("artifact_exists", f"产物已存在：{target}")
    _create_parent_directories(directory, relative)

    temporary = _temporary_path(target)
    fd = -1
    published = False
    record = None
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        os.fchmod(fd, FILE_MODE)
        stream = os.fdopen(fd, "wb")
        fd = -1
        with stream:
            chunks = (data,) if isinstance(data, bytes) else data
            for chunk in chunks:
                stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())

        try:
            # 先占用目标名，再重命名同一文件，避免同名并发写入覆盖证据。
            os.link(temporary, target)
        except FileExistsError as exc:
            raise AgentsCompareError("artifact_exists", f"产物已存在：{target}") from exc
        published = True
        os.replace(temporary, target)
        # 同一 inode 的重命名在 POSIX 上可以是空操作，仍需删除临时目录项。
        temporary.unlink(missing_ok=True)
        _fsync_directory(target.parent)
        record = _new_record(run_id, relative, kind, target)
        with transaction(conn):
            _insert_artifact(conn, record)
        return record
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not published:
            try:
                published = os.path.samefile(temporary, target)
            except OSError:
                pass
        _discard(temporary)
        registered = record is not None and conn.execute(
            "SELECT 1 FROM artifact WHERE id = ?", (record.id,)
        ).fetchone()
        if published and not registered:
            _discard(target)
        raise


def register_artifact(
    conn: sqlite3.Connection,
    run_id: str,
    name: str,
    kind: str,
    *,
    runtime_dir: Path | None = None,
) -> ArtifactRecord:
    """登记 Run 目录中已写完的普通文件，不改写其内容。"""
    _validate_kind(kind)
    _validate_run_id(run_id)
    relative = _validate_name(name)
    _require_run(conn, run_id)

    directory = run_dir(run_id, runtime_dir=runtime_dir)
    target = _resolve_target(directory, relative)
    if not target.exists() or not stat.S_ISREG(target.stat(follow_symlinks=False).st_mode):
        raise AgentsCompareError("artifact_not_found", f"产物文件不存在或不是普通文件：{target}")

    os.chmod(target, FILE_MODE)
    record = _new_record(run_id, relative, kind, target)
    with transaction(conn):
        _insert_artifact(conn, record)
    return record
