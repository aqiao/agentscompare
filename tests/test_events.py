import hashlib
import json
import sqlite3
import stat

import pytest

import agentscompare.events.store as event_store
from agentscompare.errors import AgentsCompareError
from agentscompare.events import (
    DEFAULT_CONVERTER,
    EventRecorder,
    RegenerateResult,
    parse_envelope_line,
    regenerate_events,
    serialize_envelope,
)
from agentscompare.redaction import REDACTION_VERSION
from agentscompare.store import connect, migrate

RECEIVED_AT = "2026-12-31T00:00:00+00:00"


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


def event_rows(conn):
    return [
        dict(row)
        for row in conn.execute("SELECT * FROM event WHERE run_id = 'run-1' ORDER BY sequence")
    ]


def event_file_rows(path):
    data = path.read_bytes()
    return [parse_envelope_line(line) for line in data.split(b"\n")[:-1]] if data else []


def make_envelope(sequence, value="event"):
    return {
        "run_id": "run-1",
        "sequence": sequence,
        "timestamp": RECEIVED_AT,
        "event_type": "agent.message",
        "payload": {"value": value},
        "raw_artifact_ref": None,
    }


@pytest.mark.plan("A-07-AC1")
def test_sequences_are_contiguous_and_repeated_appends_are_idempotent(db, runtime_dir):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        first = recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
        assert recorder.record_raw_line(b" \r", received_at=RECEIVED_AT) == []
        second = recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)
        batch = first + second

        assert [event["sequence"] for event in batch] == [1, 2]
        assert [row["sequence"] for row in event_rows(db)] == [1, 2]
        events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
        assert [event["sequence"] for event in event_file_rows(events_path)] == [1, 2]

        original_bytes = events_path.read_bytes()
        original_rows = event_rows(db)
        recorder.append_events(batch)
        recorder.append_events(batch)

        assert events_path.read_bytes() == original_bytes
        assert event_rows(db) == original_rows

        conflict = dict(first[0])
        conflict["payload"] = {"data": {"value": "changed"}}
        with pytest.raises(AgentsCompareError) as conflict_info:
            recorder.append_events([conflict])
        assert conflict_info.value.code == "event_conflict"

        with pytest.raises(AgentsCompareError) as gap_info:
            recorder.append_events([make_envelope(4)])
        assert gap_info.value.code == "event_sequence_gap"
        assert events_path.read_bytes() == original_bytes
        assert event_rows(db) == original_rows


@pytest.mark.plan("A-07-AC1")
def test_reopen_restores_sequence_and_repairs_missing_sqlite_index(db, runtime_dir):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
        recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)

    db.execute("DELETE FROM event WHERE run_id = 'run-1' AND sequence = 2")
    assert [row["sequence"] for row in event_rows(db)] == [1]

    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        assert [row["sequence"] for row in event_rows(db)] == [1, 2]
        third = recorder.record_raw_line(b'{"value":3}', received_at=RECEIVED_AT)
        assert [event["sequence"] for event in third] == [3]

    rows = event_rows(db)
    assert [row["sequence"] for row in rows] == [1, 2, 3]
    assert json.loads(rows[-1]["payload"]) == {"data": {"value": 3}}


@pytest.mark.plan("A-07-AC2")
def test_regeneration_is_byte_stable_and_rebuilds_sqlite(db, runtime_dir):
    lines = [
        (b'{"value":1}', "2026-12-31T00:00:01+00:00"),
        (b"{broken", "2026-12-31T00:00:02+00:00"),
        (b'{"secret":"\xff"}\r', "2026-12-31T00:00:03+00:00"),
        (b" \r", "2026-12-31T00:00:04+00:00"),
        ('{"text":"你好"}'.encode(), "2026-12-31T00:00:05+00:00"),
    ]
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        for data, received_at in lines:
            recorder.record_raw_line(data, received_at=received_at)

    directory = runtime_dir / "runs" / "run-1"
    events_path = directory / "events.jsonl"
    original_bytes = events_path.read_bytes()
    original_rows = event_rows(db)
    events_path.unlink()

    result = regenerate_events(db, "run-1", runtime_dir=runtime_dir)

    assert result == RegenerateResult(
        converter=DEFAULT_CONVERTER,
        converter_version="1",
        redaction_version=REDACTION_VERSION,
        event_count=4,
        sha256=hashlib.sha256(original_bytes).hexdigest(),
    )
    assert events_path.read_bytes() == original_bytes
    assert event_rows(db) == original_rows
    conversion = db.execute(
        "SELECT * FROM event_conversion WHERE run_id = 'run-1'"
    ).fetchone()
    assert conversion["converter"] == DEFAULT_CONVERTER
    assert conversion["converter_version"] == "1"
    assert conversion["redaction_version"] == REDACTION_VERSION
    assert conversion["event_count"] == 4
    assert conversion["events_sha256"] == result.sha256

    with pytest.raises(AgentsCompareError) as exists_info:
        regenerate_events(db, "run-1", runtime_dir=runtime_dir)
    assert exists_info.value.code == "events_exist"

    replaced = regenerate_events(db, "run-1", runtime_dir=runtime_dir, replace=True)
    assert replaced == result
    assert events_path.read_bytes() == original_bytes
    assert event_rows(db) == original_rows

    db.execute("UPDATE run SET status = 'running' WHERE id = 'run-1'")
    with pytest.raises(AgentsCompareError) as active_info:
        regenerate_events(db, "run-1", runtime_dir=runtime_dir, replace=True)
    assert active_info.value.code == "run_active"


@pytest.mark.plan("A-07-AC2")
def test_regeneration_rejects_raw_content_that_does_not_match_index(db, runtime_dir):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)

    directory = runtime_dir / "runs" / "run-1"
    (directory / "events.jsonl").unlink()
    with (directory / "raw-events.jsonl").open("ab") as stream:
        stream.write(b'{"value":2}\n')

    with pytest.raises(AgentsCompareError) as info:
        regenerate_events(db, "run-1", runtime_dir=runtime_dir)
    assert info.value.code == "raw_index_mismatch"


@pytest.mark.plan("A-07-AC3")
def test_unparseable_lines_are_preserved_and_produce_one_failure_each(db, runtime_dir):
    invalid_json = b'{"secret":?}\r'
    invalid_utf8 = b'{"secret":"\xff"}\r'
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        json_events = recorder.record_raw_line(invalid_json, received_at=RECEIVED_AT)
        utf8_events = recorder.record_raw_line(invalid_utf8, received_at=RECEIVED_AT)

    directory = runtime_dir / "runs" / "run-1"
    raw_path = directory / "raw-events.jsonl"
    events_path = directory / "events.jsonl"
    assert raw_path.read_bytes() == invalid_json + b"\n" + invalid_utf8 + b"\n"
    assert len(json_events) == len(utf8_events) == 1

    for line_no, (event, data) in enumerate(
        zip(json_events + utf8_events, [invalid_json, invalid_utf8], strict=True), start=1
    ):
        assert event["event_type"] == "event.parse_failed"
        assert event["raw_artifact_ref"] == f"runs/run-1/raw-events.jsonl#L{line_no}"
        assert event["payload"]["raw_line"] == line_no
        assert event["payload"]["raw_sha256"] == hashlib.sha256(data).hexdigest()
        assert event["payload"]["raw_length"] == len(data)
        assert "secret" not in str(event["payload"])
    assert [row["event_type"] for row in event_rows(db)] == [
        "event.parse_failed",
        "event.parse_failed",
    ]
    assert stat.S_IMODE(raw_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(events_path.stat().st_mode) == 0o600

    artifacts = db.execute(
        "SELECT kind, path FROM artifact WHERE run_id = 'run-1' ORDER BY kind"
    ).fetchall()
    assert [tuple(row) for row in artifacts] == [
        ("events", "runs/run-1/events.jsonl"),
        ("raw_log", "runs/run-1/raw-events.jsonl"),
    ]


@pytest.mark.plan("A-07-AC1")
def test_open_rejects_noncontiguous_event_file(db, runtime_dir):
    directory = runtime_dir / "runs" / "run-1"
    directory.mkdir(parents=True)
    (directory / "events.jsonl").write_bytes(serialize_envelope(make_envelope(2)))

    with pytest.raises(AgentsCompareError) as info:
        EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    assert info.value.code == "events_corrupt"


@pytest.mark.plan("A-07-AC2")
def test_deep_json_becomes_parse_failure_and_regenerates_identically(db, runtime_dir):
    deep_line = b'{"a":' * 2500 + b"null" + b"}" * 2500
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        events = recorder.record_raw_line(deep_line, received_at=RECEIVED_AT)

    assert len(events) == 1
    assert events[0]["event_type"] == "event.parse_failed"
    assert events[0]["payload"]["error"] == "converter_error"
    assert events[0]["payload"]["raw_sha256"] == hashlib.sha256(deep_line).hexdigest()
    events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
    original_bytes = events_path.read_bytes()
    original_rows = event_rows(db)
    events_path.unlink()

    regenerate_events(db, "run-1", runtime_dir=runtime_dir)

    assert events_path.read_bytes() == original_bytes
    assert event_rows(db) == original_rows


@pytest.mark.plan("A-07-AC3")
def test_raw_line_with_embedded_newline_is_rejected_before_writing(db, runtime_dir):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        with pytest.raises(ValueError, match="换行符"):
            recorder.record_raw_line(b'{"a":1}\n{"b":2}', received_at=RECEIVED_AT)

        directory = runtime_dir / "runs" / "run-1"
        assert (directory / "raw-events.jsonl").read_bytes() == b""
        assert (directory / "events.jsonl").read_bytes() == b""
        assert db.execute("SELECT COUNT(*) FROM raw_event_line").fetchone()[0] == 0
        assert event_rows(db) == []


@pytest.mark.plan("A-07-AC1")
def test_raw_line_database_failure_rolls_back_file_and_can_retry(
    db, runtime_dir, tmp_path
):
    recorder = EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    blocker = connect(tmp_path / "state.db")
    db.execute("PRAGMA busy_timeout = 1")
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    finally:
        blocker.rollback()
        blocker.close()

    directory = runtime_dir / "runs" / "run-1"
    assert (directory / "raw-events.jsonl").read_bytes() == b""
    assert (directory / "events.jsonl").read_bytes() == b""
    assert db.execute("SELECT COUNT(*) FROM raw_event_line").fetchone()[0] == 0
    assert event_rows(db) == []

    recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)
    recorder.close()
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir):
        pass
    assert [event["sequence"] for event in event_file_rows(directory / "events.jsonl")] == [1, 2]
    assert [row["line_no"] for row in db.execute("SELECT * FROM raw_event_line")] == [1, 2]


@pytest.mark.plan("A-07-AC1")
def test_append_database_failure_rolls_back_file_and_retry_is_idempotent(
    db, runtime_dir, tmp_path
):
    recorder = EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    second = make_envelope(2)
    events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
    original_bytes = events_path.read_bytes()
    blocker = connect(tmp_path / "state.db")
    db.execute("PRAGMA busy_timeout = 1")
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            recorder.append_events([second])
    finally:
        blocker.rollback()
        blocker.close()

    assert events_path.read_bytes() == original_bytes
    assert [row["sequence"] for row in event_rows(db)] == [1]

    recorder.append_events([second])
    recorder.append_events([second])
    recorder.close()
    assert [event["sequence"] for event in event_file_rows(events_path)] == [1, 2]
    assert [row["sequence"] for row in event_rows(db)] == [1, 2]
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir):
        pass


@pytest.mark.plan("A-07-AC1")
@pytest.mark.parametrize("failure", ["record", "append", "begin"])
def test_stale_recorder_failure_preserves_committed_files(
    db, runtime_dir, tmp_path, failure
):
    current = EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    stale = EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    first_events = current.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    directory = runtime_dir / "runs" / "run-1"
    raw_path = directory / "raw-events.jsonl"
    events_path = directory / "events.jsonl"
    original_raw = raw_path.read_bytes()
    original_events = events_path.read_bytes()
    original_rows = event_rows(db)
    blocker = None
    if failure == "begin":
        blocker = connect(tmp_path / "state.db")
        db.execute("PRAGMA busy_timeout = 1")
        blocker.execute("BEGIN IMMEDIATE")

    try:
        if failure == "append":
            with pytest.raises(AgentsCompareError) as info:
                stale.append_events(first_events)
            assert info.value.code == "event_conflict"
        elif failure == "record":
            with pytest.raises(AgentsCompareError) as info:
                stale.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)
            assert info.value.code == "raw_index_mismatch"
        else:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                stale.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)
    finally:
        if blocker is not None:
            blocker.rollback()
            blocker.close()

    assert raw_path.read_bytes() == original_raw
    assert events_path.read_bytes() == original_events
    assert event_rows(db) == original_rows
    assert db.execute("SELECT COUNT(*) FROM raw_event_line").fetchone()[0] == 1
    stale.close()
    current.close()


@pytest.mark.plan("A-07-AC1")
def test_commit_failure_restores_files_before_sqlite_rollback(db, runtime_dir):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    directory = runtime_dir / "runs" / "run-1"
    raw_path = directory / "raw-events.jsonl"
    events_path = directory / "events.jsonl"
    original_raw = raw_path.read_bytes()
    original_events = events_path.read_bytes()
    original_rows = event_rows(db)

    class CommitFailsOnce:
        fail_commit = False

        def execute(self, sql, *args, **kwargs):
            if sql == "COMMIT" and self.fail_commit:
                self.fail_commit = False
                raise sqlite3.OperationalError("forced commit failure")
            if sql == "ROLLBACK":
                assert raw_path.read_bytes() == original_raw
                assert events_path.read_bytes() == original_events
            return db.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(db, name)

    recorder = EventRecorder(CommitFailsOnce(), "run-1", runtime_dir=runtime_dir)
    recorder.conn.fail_commit = True
    with pytest.raises(sqlite3.OperationalError, match="forced commit failure"):
        recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)

    assert raw_path.read_bytes() == original_raw
    assert events_path.read_bytes() == original_events
    assert event_rows(db) == original_rows
    assert db.execute("SELECT COUNT(*) FROM raw_event_line").fetchone()[0] == 1

    second = recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)
    assert [event["sequence"] for event in second] == [2]
    recorder.close()
    assert raw_path.read_bytes() == original_raw + b'{"value":2}\n'
    assert [row["sequence"] for row in event_rows(db)] == [1, 2]


@pytest.mark.plan("A-07-AC1")
def test_close_can_retry_and_keeps_one_artifact_per_path(db, runtime_dir, tmp_path):
    recorder = EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    blocker = connect(tmp_path / "state.db")
    db.execute("PRAGMA busy_timeout = 1")
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            recorder.close()
    finally:
        blocker.rollback()
        blocker.close()

    recorder.close()
    recorder.close()
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir):
        pass

    artifacts = db.execute(
        "SELECT kind, path FROM artifact WHERE run_id = 'run-1' ORDER BY kind"
    ).fetchall()
    assert [tuple(row) for row in artifacts] == [
        ("events", "runs/run-1/events.jsonl"),
        ("raw_log", "runs/run-1/raw-events.jsonl"),
    ]
    assert db.execute("SELECT COUNT(*) FROM event_conversion").fetchone()[0] == 1


@pytest.mark.plan("A-07-AC2")
def test_regeneration_database_failure_restores_file_and_sqlite(
    db, runtime_dir, monkeypatch
):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
    original_bytes = events_path.read_bytes()
    original_rows = event_rows(db)
    original_artifacts = [
        tuple(row)
        for row in db.execute("SELECT id, path, sha256 FROM artifact ORDER BY id")
    ]

    def fail_insert(_conn, _envelope, *, ignore=False):
        raise sqlite3.IntegrityError("forced event insert failure")

    with monkeypatch.context() as patch:
        patch.setattr(event_store, "_insert_event", fail_insert)
        with pytest.raises(sqlite3.IntegrityError, match="forced"):
            regenerate_events(db, "run-1", runtime_dir=runtime_dir, replace=True)

    assert events_path.read_bytes() == original_bytes
    assert event_rows(db) == original_rows
    assert [
        tuple(row) for row in db.execute("SELECT id, path, sha256 FROM artifact ORDER BY id")
    ] == original_artifacts

    regenerate_events(db, "run-1", runtime_dir=runtime_dir, replace=True)
    assert events_path.read_bytes() == original_bytes
    assert event_rows(db) == original_rows


@pytest.mark.plan("A-07-AC1")
@pytest.mark.parametrize("failure_stage", ["raw_write", "event_write", "event_insert"])
def test_partial_file_failure_rolls_back_both_files_and_can_retry(
    db, runtime_dir, monkeypatch, failure_stage
):
    recorder = EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    directory = runtime_dir / "runs" / "run-1"
    raw_path = directory / "raw-events.jsonl"
    events_path = directory / "events.jsonl"
    original_raw = raw_path.read_bytes()
    original_events = events_path.read_bytes()
    original_rows = event_rows(db)
    original_write = event_store.os.write
    original_insert = event_store._insert_event
    failed = False

    def fail_write(fd, data):
        nonlocal failed
        target = (
            recorder._raw_stream if failure_stage == "raw_write" else recorder._events_stream
        )
        if not failed and fd == target.fileno():
            failed = True
            original_write(fd, data[:5])
            raise OSError(28, "No space left on device")
        return original_write(fd, data)

    def fail_insert(conn, envelope, *, ignore=False):
        if envelope["sequence"] == 2 and not ignore:
            raise sqlite3.IntegrityError("forced event insert failure")
        return original_insert(conn, envelope, ignore=ignore)

    with monkeypatch.context() as patch:
        if failure_stage == "event_insert":
            patch.setattr(event_store, "_insert_event", fail_insert)
        else:
            patch.setattr(event_store.os, "write", fail_write)
        with pytest.raises((OSError, sqlite3.IntegrityError)):
            recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)

    assert raw_path.read_bytes() == original_raw
    assert events_path.read_bytes() == original_events
    assert event_rows(db) == original_rows
    assert db.execute("SELECT COUNT(*) FROM raw_event_line").fetchone()[0] == 1

    second = recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)
    assert [event["sequence"] for event in second] == [2]
    recorder.close()
    assert raw_path.read_bytes() == original_raw + b'{"value":2}\n'
    assert [event["sequence"] for event in event_file_rows(events_path)] == [1, 2]
    assert [row["sequence"] for row in event_rows(db)] == [1, 2]
    assert [row["line_no"] for row in db.execute("SELECT * FROM raw_event_line")] == [1, 2]
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir):
        pass


@pytest.mark.plan("A-07-AC1")
def test_rollback_failure_invalidates_recorder_and_still_truncates_other_file(
    db, runtime_dir, monkeypatch
):
    recorder = EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    directory = runtime_dir / "runs" / "run-1"
    raw_path = directory / "raw-events.jsonl"
    events_path = directory / "events.jsonl"
    original_raw = raw_path.read_bytes()
    original_events = events_path.read_bytes()
    original_rows = event_rows(db)
    original_write = event_store.os.write
    original_ftruncate = event_store.os.ftruncate
    failed = False

    def fail_event_write(fd, data):
        nonlocal failed
        if not failed and fd == recorder._events_stream.fileno():
            failed = True
            original_write(fd, data[:5])
            raise OSError(28, "No space left on device")
        return original_write(fd, data)

    def fail_raw_truncate(fd, size):
        if fd == recorder._raw_stream.fileno():
            raise OSError(5, "forced raw rollback failure")
        return original_ftruncate(fd, size)

    with monkeypatch.context() as patch:
        patch.setattr(event_store.os, "write", fail_event_write)
        patch.setattr(event_store.os, "ftruncate", fail_raw_truncate)
        with pytest.raises(OSError, match="No space"):
            recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)

    assert raw_path.read_bytes() == original_raw + b'{"value":2}\n'
    assert events_path.read_bytes() == original_events
    assert event_rows(db) == original_rows
    with pytest.raises(RuntimeError, match="已失效"):
        recorder.record_raw_line(b'{"value":3}', received_at=RECEIVED_AT)
    with pytest.raises(RuntimeError, match="产物未登记"):
        recorder.close()


@pytest.mark.plan("A-07-AC1")
def test_open_rejects_sqlite_sequence_ahead_of_event_file(db, runtime_dir):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    directory = runtime_dir / "runs" / "run-1"
    events_path = directory / "events.jsonl"
    original_bytes = events_path.read_bytes()
    events_path.unlink()

    with pytest.raises(AgentsCompareError) as info:
        EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    assert info.value.code == "events_corrupt"
    assert db.execute("SELECT event_count FROM event_conversion").fetchone()[0] == 1

    regenerate_events(db, "run-1", runtime_dir=runtime_dir)
    assert events_path.read_bytes() == original_bytes
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        events = recorder.record_raw_line(b'{"value":2}', received_at=RECEIVED_AT)
        assert [event["sequence"] for event in events] == [2]


@pytest.mark.plan("A-07-AC1")
def test_open_rejects_symlink_without_touching_target(db, runtime_dir, tmp_path):
    directory = runtime_dir / "runs" / "run-1"
    directory.mkdir(parents=True)
    target = tmp_path / "outside.jsonl"
    target.write_bytes(b"")
    target.chmod(0o644)
    (directory / "raw-events.jsonl").symlink_to(target)

    with pytest.raises(AgentsCompareError) as info:
        EventRecorder(db, "run-1", runtime_dir=runtime_dir)
    assert info.value.code == "invalid_artifact_name"
    assert target.read_bytes() == b""
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


@pytest.mark.plan("A-07-AC2")
def test_regeneration_restores_file_before_locked_artifact_cleanup(
    db, runtime_dir, tmp_path, monkeypatch
):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
    original_bytes = events_path.read_bytes()
    original_rows = event_rows(db)
    blocker = connect(tmp_path / "state.db")
    db.execute("PRAGMA busy_timeout = 1")
    original_register = event_store.register_artifact

    def register_and_lock(*args, **kwargs):
        record = original_register(*args, **kwargs)
        blocker.execute("BEGIN IMMEDIATE")
        return record

    try:
        with monkeypatch.context() as patch:
            patch.setattr(event_store, "register_artifact", register_and_lock)
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                regenerate_events(db, "run-1", runtime_dir=runtime_dir, replace=True)
    finally:
        blocker.rollback()
        blocker.close()

    assert events_path.read_bytes() == original_bytes
    assert event_rows(db) == original_rows

    regenerate_events(db, "run-1", runtime_dir=runtime_dir, replace=True)
    assert events_path.read_bytes() == original_bytes
    assert event_rows(db) == original_rows
    assert db.execute(
        "SELECT COUNT(*) FROM artifact WHERE run_id = 'run-1' "
        "AND path = 'runs/run-1/events.jsonl'"
    ).fetchone()[0] == 1


@pytest.mark.plan("A-07-AC2")
def test_regeneration_does_not_delete_file_created_by_concurrent_writer(
    db, runtime_dir, monkeypatch
):
    with EventRecorder(db, "run-1", runtime_dir=runtime_dir) as recorder:
        recorder.record_raw_line(b'{"value":1}', received_at=RECEIVED_AT)
    events_path = runtime_dir / "runs" / "run-1" / "events.jsonl"
    events_path.unlink()
    original_artifacts = [
        tuple(row) for row in db.execute("SELECT id, path, sha256 FROM artifact ORDER BY id")
    ]
    concurrent_data = b"created by concurrent writer\n"

    def fail_concurrent_write(*_args, **_kwargs):
        events_path.write_bytes(concurrent_data)
        raise AgentsCompareError("artifact_exists", "concurrent writer created events.jsonl")

    with monkeypatch.context() as patch:
        patch.setattr(event_store, "write_artifact", fail_concurrent_write)
        with pytest.raises(AgentsCompareError) as info:
            regenerate_events(db, "run-1", runtime_dir=runtime_dir)
    assert info.value.code == "artifact_exists"
    assert events_path.read_bytes() == concurrent_data
    assert [
        tuple(row) for row in db.execute("SELECT id, path, sha256 FROM artifact ORDER BY id")
    ] == original_artifacts
