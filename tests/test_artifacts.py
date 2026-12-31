import hashlib
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import agentscompare.artifacts as artifacts
from agentscompare.artifacts import register_artifact, run_dir, write_artifact
from agentscompare.errors import AgentsCompareError
from agentscompare.store import connect, migrate


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "state.db")
    migrate(conn)
    seed_run(conn)
    yield conn
    conn.close()


@pytest.fixture
def runtime_dir(tmp_path):
    return tmp_path / "runtime"


def insert(conn, table, **values):
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
    )


def seed_run(conn, run_id="run-1"):
    insert(
        conn,
        "project",
        id="p1",
        name="demo",
        repo_path="/x/p1",
        default_branch="main",
        created_at="2026-12-16T00:00:00Z",
    )
    insert(
        conn,
        "requirement",
        id="r1",
        version=1,
        project_id="p1",
        title="R",
        spec_path="r.yaml",
        spec_hash="h",
        acceptance_spec="[]",
        status="draft",
        created_at="2026-12-16T00:00:00Z",
    )
    insert(
        conn,
        "task",
        id="t1",
        version=1,
        requirement_id="r1",
        requirement_version=1,
        title="T",
        goal="g",
        non_goals="[]",
        base_commit="abc",
        depends_on="[]",
        acceptance_spec="[]",
        verification_spec="{}",
        task_class="feature",
        size_class="S",
        comparison_grade=0,
        budget_spec="{}",
        status="draft",
        created_at="2026-12-16T00:00:00Z",
    )
    insert(
        conn,
        "run",
        id=run_id,
        task_id="t1",
        task_version=1,
        project_id="p1",
        base_commit="abc",
        agent_type="kimi",
        lifecycle_stage="implementation",
        isolation_level="L1",
        status="created",
        created_at="2026-12-16T00:00:00Z",
    )


def assert_record_matches_file(conn, runtime_dir, record, content):
    target = runtime_dir / record.path
    assert target.read_bytes() == content
    assert record.sha256 == hashlib.sha256(content).hexdigest()
    assert record.size_bytes == len(content) == target.stat().st_size

    row = conn.execute("SELECT * FROM artifact WHERE id = ?", (record.id,)).fetchone()
    assert row is not None
    assert dict(row) == {
        "id": record.id,
        "run_id": record.run_id,
        "kind": record.kind,
        "path": record.path,
        "sha256": record.sha256,
        "size_bytes": record.size_bytes,
        "created_at": record.created_at,
    }


@pytest.mark.plan("A-02-AC1")
def test_interrupted_iterator_leaves_no_target_temp_or_record(db, runtime_dir):
    temporary_names = []

    def chunks():
        directory = runtime_dir / "runs" / "run-1"
        temporary_names.extend(path.name for path in directory.glob(".*.tmp"))
        yield b"first chunk"
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        write_artifact(db, "run-1", "output.log", chunks(), "raw_log", runtime_dir=runtime_dir)

    directory = runtime_dir / "runs" / "run-1"
    assert len(temporary_names) == 1
    assert temporary_names[0].startswith(".output.log.")
    assert temporary_names[0].endswith(".tmp")
    assert not (directory / "output.log").exists()
    assert list(directory.glob(".*.tmp")) == []
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0


@pytest.mark.plan("A-02-AC1")
@pytest.mark.skipif(os.name != "posix", reason="SIGKILL 测试仅支持 POSIX 平台")
def test_sigkill_during_write_never_leaves_partial_target(db, runtime_dir):
    child_code = """
import sys
import threading
from pathlib import Path
from agentscompare.artifacts import write_artifact
from agentscompare.store import connect

conn = connect(Path(sys.argv[1]))
def chunks():
    yield b"x" * (1024 * 1024)
    threading.Event().wait()
    yield b"end"

write_artifact(conn, "run-1", "killed.log", chunks(), "raw_log", runtime_dir=Path(sys.argv[2]))
"""
    env = os.environ.copy()
    source_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [source_dir, env.get("PYTHONPATH", "")])
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            child_code,
            str(Path(db.execute("PRAGMA database_list").fetchone()[2])),
            str(runtime_dir),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        directory = runtime_dir / "runs" / "run-1"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            temporary = list(directory.glob(".*.tmp"))
            if temporary and temporary[0].stat().st_size > 0:
                break
            if proc.poll() is not None:
                pytest.fail(f"子进程提前退出：{proc.stderr.read()}")
            time.sleep(0.01)
        else:
            pytest.fail("子进程未在超时前写出部分临时文件")

        os.kill(proc.pid, signal.SIGKILL)
        assert proc.wait(timeout=10) == -signal.SIGKILL

        target = directory / "killed.log"
        if target.exists():
            assert target.read_bytes() == b"x" * (1024 * 1024) + b"end"
        assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc.stderr.close()


@pytest.mark.plan("A-02-AC1")
def test_failed_artifact_insert_removes_renamed_target(db, runtime_dir, monkeypatch):
    def fail_insert(conn, record):
        raise sqlite3.IntegrityError("forced insert failure")

    monkeypatch.setattr(artifacts, "_insert_artifact", fail_insert)
    with pytest.raises(sqlite3.IntegrityError, match="forced"):
        write_artifact(db, "run-1", "output.log", b"content", "raw_log", runtime_dir=runtime_dir)

    directory = runtime_dir / "runs" / "run-1"
    assert not (directory / "output.log").exists()
    assert list(directory.glob(".*.tmp")) == []
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0


@pytest.mark.plan("A-02-AC1")
def test_failed_commit_removes_target_and_rolls_back(db, runtime_dir):
    def deny_commit(action, _arg1, _arg2, _database, _trigger):
        if action == sqlite3.SQLITE_COMMIT:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(deny_commit)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            write_artifact(
                db, "run-1", "output.log", b"content", "raw_log", runtime_dir=runtime_dir
            )
    finally:
        db.set_authorizer(None)

    directory = runtime_dir / "runs" / "run-1"
    assert not db.in_transaction
    assert not (directory / "output.log").exists()
    assert list(directory.glob(".*.tmp")) == []
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0


@pytest.mark.plan("A-02-AC1")
def test_interrupt_after_link_removes_unregistered_target(db, runtime_dir, monkeypatch):
    real_link = os.link

    def interrupt_after_link(source, destination):
        real_link(source, destination)
        raise KeyboardInterrupt

    monkeypatch.setattr(artifacts.os, "link", interrupt_after_link)
    with pytest.raises(KeyboardInterrupt):
        write_artifact(db, "run-1", "output.log", b"content", "raw_log", runtime_dir=runtime_dir)

    directory = runtime_dir / "runs" / "run-1"
    assert not (directory / "output.log").exists()
    assert list(directory.glob(".*.tmp")) == []
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0


@pytest.mark.plan("A-02-AC1")
def test_interrupt_after_replace_removes_unregistered_target(db, runtime_dir, monkeypatch):
    real_replace = os.replace

    def interrupt_after_replace(source, destination):
        real_replace(source, destination)
        raise KeyboardInterrupt

    monkeypatch.setattr(artifacts.os, "replace", interrupt_after_replace)
    with pytest.raises(KeyboardInterrupt):
        write_artifact(db, "run-1", "output.log", b"content", "raw_log", runtime_dir=runtime_dir)

    directory = runtime_dir / "runs" / "run-1"
    assert not (directory / "output.log").exists()
    assert list(directory.glob(".*.tmp")) == []
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0


@pytest.mark.plan("A-02-AC1")
def test_interrupt_after_commit_preserves_target_and_record(db, runtime_dir, monkeypatch):
    real_transaction = artifacts.transaction

    @contextmanager
    def interrupt_after_commit(conn):
        with real_transaction(conn):
            yield conn
        raise KeyboardInterrupt

    monkeypatch.setattr(artifacts, "transaction", interrupt_after_commit)
    with pytest.raises(KeyboardInterrupt):
        write_artifact(db, "run-1", "output.log", b"content", "raw_log", runtime_dir=runtime_dir)

    directory = runtime_dir / "runs" / "run-1"
    target = directory / "output.log"
    assert target.read_bytes() == b"content"
    assert list(directory.glob(".*.tmp")) == []
    row = db.execute(
        "SELECT * FROM artifact WHERE path = ?", ("runs/run-1/output.log",)
    ).fetchone()
    assert row is not None
    assert row["sha256"] == hashlib.sha256(b"content").hexdigest()
    assert row["size_bytes"] == len(b"content")


@pytest.mark.plan("A-02-AC2")
@pytest.mark.parametrize(
    ("name", "data", "content"),
    [
        ("bytes.bin", b"\x00bytes\xff", b"\x00bytes\xff"),
        (
            "chunks.bin",
            [b"a" * (64 * 1024), b"b" * 17, b"c" * (64 * 1024)],
            b"a" * (64 * 1024) + b"b" * 17 + b"c" * (64 * 1024),
        ),
        ("empty.bin", b"", b""),
        ("x" * 230, b"long name", b"long name"),
    ],
)
def test_artifact_digest_size_and_path_match_file(db, runtime_dir, name, data, content):
    record = write_artifact(db, "run-1", name, data, "raw_log", runtime_dir=runtime_dir)

    assert record.path == f"runs/run-1/{name}"
    assert_record_matches_file(db, runtime_dir, record, content)


@pytest.mark.plan("A-02-AC2")
def test_register_appended_file_records_matching_digest_and_size(db, runtime_dir):
    directory = run_dir("run-1", runtime_dir=runtime_dir)
    target = directory / "raw-events.jsonl"
    with target.open("ab") as stream:
        stream.write(b'{"sequence":1}\n')
    with target.open("ab") as stream:
        stream.write(b'{"sequence":2}\n')
    content = target.read_bytes()

    record = register_artifact(
        db, "run-1", "raw-events.jsonl", "events", runtime_dir=runtime_dir
    )

    assert record.path == "runs/run-1/raw-events.jsonl"
    assert_record_matches_file(db, runtime_dir, record, content)


@pytest.mark.plan("A-02-AC3")
@pytest.mark.parametrize("umask", [0o000, 0o077])
def test_write_sets_file_and_directory_modes_regardless_of_umask(db, runtime_dir, umask):
    previous = os.umask(umask)
    try:
        record = write_artifact(
            db,
            "run-1",
            "logs/nested/output.log",
            b"content",
            "raw_log",
            runtime_dir=runtime_dir,
        )
    finally:
        os.umask(previous)

    assert stat.S_IMODE((runtime_dir / record.path).stat().st_mode) == 0o600
    directories = [
        runtime_dir / "runs",
        runtime_dir / "runs" / "run-1",
        runtime_dir / "runs" / "run-1" / "logs",
        runtime_dir / "runs" / "run-1" / "logs" / "nested",
    ]
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in directories)


@pytest.mark.plan("A-02-AC3")
def test_register_changes_existing_file_mode_to_600(db, runtime_dir):
    target = run_dir("run-1", runtime_dir=runtime_dir) / "existing.log"
    target.write_bytes(b"existing")
    target.chmod(0o644)

    register_artifact(db, "run-1", "existing.log", "raw_log", runtime_dir=runtime_dir)

    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.parametrize("run_id", ["", "-run", "run..1", "run/1", "a" * 129])
def test_invalid_run_id_is_rejected_before_disk_access(db, runtime_dir, run_id):
    with pytest.raises(AgentsCompareError) as info:
        write_artifact(db, run_id, "x", b"data", "config", runtime_dir=runtime_dir)

    assert info.value.code == "invalid_run_id"
    assert not runtime_dir.exists()


def test_missing_run_is_rejected_before_disk_access(db, runtime_dir):
    with pytest.raises(AgentsCompareError) as info:
        write_artifact(db, "missing", "x", b"data", "config", runtime_dir=runtime_dir)

    assert info.value.code == "run_not_found"
    assert not runtime_dir.exists()


@pytest.mark.parametrize(
    "name",
    [
        "",
        "/tmp/output",
        "../output",
        "logs/../output",
        ".hidden",
        "logs/.hidden",
        "logs/./x",
        "bad\0name",
        "directory/",
    ],
)
def test_invalid_artifact_names_are_rejected(db, runtime_dir, name):
    with pytest.raises(AgentsCompareError) as info:
        write_artifact(db, "run-1", name, b"data", "raw_log", runtime_dir=runtime_dir)

    assert info.value.code == "invalid_artifact_name"
    assert not runtime_dir.exists()


def test_symlink_escape_is_rejected_without_touching_outside_file(db, runtime_dir, tmp_path):
    directory = run_dir("run-1", runtime_dir=runtime_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    (directory / "logs").symlink_to(outside, target_is_directory=True)

    with pytest.raises(AgentsCompareError) as info:
        write_artifact(
            db, "run-1", "logs/output.log", b"data", "raw_log", runtime_dir=runtime_dir
        )

    assert info.value.code == "invalid_artifact_name"
    assert not (outside / "output.log").exists()


def test_symlink_target_is_rejected_without_changing_its_contents(db, runtime_dir, tmp_path):
    directory = run_dir("run-1", runtime_dir=runtime_dir)
    outside = tmp_path / "outside.log"
    outside.write_bytes(b"original")
    (directory / "linked.log").symlink_to(outside)

    with pytest.raises(AgentsCompareError) as info:
        write_artifact(db, "run-1", "linked.log", b"new", "raw_log", runtime_dir=runtime_dir)

    assert info.value.code == "invalid_artifact_name"
    assert outside.read_bytes() == b"original"


def test_invalid_artifact_kind_is_rejected_before_disk_access(db, runtime_dir):
    with pytest.raises(AgentsCompareError) as info:
        write_artifact(db, "run-1", "x", b"data", "unknown", runtime_dir=runtime_dir)

    assert info.value.code == "invalid_artifact_kind"
    assert not runtime_dir.exists()


def test_existing_artifact_is_not_overwritten(db, runtime_dir):
    target = run_dir("run-1", runtime_dir=runtime_dir) / "output.log"
    target.write_bytes(b"original")

    with pytest.raises(AgentsCompareError) as info:
        write_artifact(db, "run-1", "output.log", b"new", "raw_log", runtime_dir=runtime_dir)

    assert info.value.code == "artifact_exists"
    assert target.read_bytes() == b"original"
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0


def test_competing_same_name_write_preserves_registered_artifact(db, runtime_dir):
    inner_records = []

    def chunks():
        yield b"outer"
        inner_records.append(
            write_artifact(db, "run-1", "output.log", b"inner", "raw_log", runtime_dir=runtime_dir)
        )
        yield b"-rest"

    with pytest.raises(AgentsCompareError) as info:
        write_artifact(db, "run-1", "output.log", chunks(), "raw_log", runtime_dir=runtime_dir)

    assert info.value.code == "artifact_exists"
    assert_record_matches_file(db, runtime_dir, inner_records[0], b"inner")
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 1
    directory = runtime_dir / "runs" / "run-1"
    assert list(directory.glob(".*.tmp")) == []


def test_register_requires_an_existing_regular_file(db, runtime_dir):
    with pytest.raises(AgentsCompareError) as info:
        register_artifact(db, "run-1", "missing.log", "raw_log", runtime_dir=runtime_dir)
    assert info.value.code == "artifact_not_found"

    directory = run_dir("run-1", runtime_dir=runtime_dir) / "directory"
    directory.mkdir()
    with pytest.raises(AgentsCompareError) as info:
        register_artifact(db, "run-1", "directory", "raw_log", runtime_dir=runtime_dir)
    assert info.value.code == "artifact_not_found"
