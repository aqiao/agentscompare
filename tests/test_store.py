import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agentscompare.errors import AgentsCompareError
from agentscompare.store import connect, current_version, migrate, transaction
from agentscompare.store.migrations import load_migrations, split_statements

# 架构文档 6.2 节中阶段 A 范围内的实体（见 0001_phase_a.sql 的说明）。
EXPECTED_COLUMNS: dict[str, set[str]] = {
    "project": {"id", "name", "repo_path", "default_branch", "base_commit", "created_at"},
    "requirement": {
        "id",
        "version",
        "project_id",
        "title",
        "spec_path",
        "spec_hash",
        "acceptance_spec",
        "status",
        "created_at",
    },
    "task": {
        "id",
        "version",
        "requirement_id",
        "requirement_version",
        "title",
        "goal",
        "non_goals",
        "base_commit",
        "depends_on",
        "acceptance_spec",
        "verification_spec",
        "interface_contract",
        "task_class",
        "size_class",
        "comparison_grade",
        "budget_spec",
        "status",
        "created_at",
    },
    "run": {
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
        "resolved_model",
        "mode",
        "prompt_template_hash",
        "policy_hash",
        "effective_config_hash",
        "price_book_version",
        "config_sha256",
        "agent_session_id",
        "lifecycle_stage",
        "comparison_group_id",
        "run_order",
        "isolation_level",
        "sandbox_path",
        "branch_name",
        "parent_run_id",
        "status",
        "exit_reason",
        "delivery",
        "native_status",
        "started_at",
        "ended_at",
        "created_at",
    },
    "run_lease": {
        "run_id",
        "owner_id",
        "owner_pid",
        "owner_host",
        "acquired_at",
        "heartbeat_at",
        "expires_at",
        "agent_pid",
        "agent_pgid",
        "control_dir",
        "deadline_at",
        "cancel_requested_at",
        "cancel_reason",
        "released_at",
    },
    "event": {"run_id", "sequence", "timestamp", "event_type", "payload", "raw_artifact_ref"},
    "raw_event_line": {
        "run_id",
        "line_no",
        "received_at",
        "byte_offset",
        "byte_length",
        "sha256",
    },
    "event_conversion": {
        "run_id",
        "converter",
        "converter_version",
        "redaction_version",
        "raw_sha256",
        "events_sha256",
        "event_count",
        "generated_at",
    },
    "artifact": {"id", "run_id", "kind", "path", "sha256", "size_bytes", "created_at"},
    "usage": {
        "id",
        "run_id",
        "sequence",
        "channel",
        "source",
        "unit",
        "quantity",
        "token_type",
        "model",
        "raw_ref",
        "parser_version",
        "recorded_at",
    },
    "cost_record": {
        "id",
        "run_id",
        "cost_object_type",
        "cost_object_id",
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
        "billing_period",
        "created_at",
    },
    "price_book": {"version", "effective_from", "items_ref", "fx_rates", "created_at"},
}


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "state.db")
    migrate(conn)
    yield conn
    conn.close()


def insert(conn, table, **values):
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    return conn.execute(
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


def table_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {row["name"] for row in rows}


@pytest.mark.plan("A-01-AC1")
def test_fresh_database_matches_architecture_entities(db):
    assert table_names(db) == set(EXPECTED_COLUMNS) | {"schema_version"}
    for table, expected in EXPECTED_COLUMNS.items():
        actual = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        assert actual == expected, (
            f"{table} 字段不一致：多出 {actual - expected}，缺少 {expected - actual}"
        )


@pytest.mark.plan("A-01-AC2")
def test_migrate_is_idempotent(tmp_path):
    conn = connect(tmp_path / "state.db")
    try:
        migrations = load_migrations()
        latest_version = migrations[-1].version
        assert migrate(conn) == [migration.version for migration in migrations]
        schema_before = conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        rows_before = conn.execute("SELECT version, name FROM schema_version").fetchall()

        assert migrate(conn) == []

        assert current_version(conn) == latest_version
        assert conn.execute("SELECT version, name FROM schema_version").fetchall() == rows_before
        assert (
            conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() == schema_before
        )
    finally:
        conn.close()


@pytest.mark.plan("A-01-AC3")
def test_other_process_reads_last_committed_state_during_open_write(tmp_path):
    db_path = tmp_path / "state.db"
    writer = connect(db_path)
    migrate(writer)

    reader_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agentscompare.store import connect\n"
        "conn = connect(Path(sys.argv[1]))\n"
        "print(conn.execute('SELECT COUNT(*) FROM project').fetchone()[0])\n"
    )

    def count_from_other_process() -> int:
        proc = subprocess.run(
            [sys.executable, "-c", reader_code, str(db_path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return int(proc.stdout.strip())

    try:
        with transaction(writer):
            insert(
                writer,
                "project",
                id="p1",
                name="demo",
                repo_path="/x/p1",
                default_branch="main",
                created_at="2026-12-16T00:00:00Z",
            )
            assert count_from_other_process() == 0, "未提交的写入不应对其他进程可见"

        assert count_from_other_process() == 1, "提交后其他进程应能读到新状态"
    finally:
        writer.close()


@pytest.mark.plan("A-01-AC4")
def test_duplicate_event_sequence_is_ignored_without_error(db):
    seed_run(db)
    event = dict(
        run_id="run-1",
        sequence=1,
        timestamp="2026-12-16T00:00:01Z",
        event_type="run.started",
        payload="{}",
    )

    first = db.execute(
        "INSERT OR IGNORE INTO event (run_id, sequence, timestamp, event_type, payload) "
        "VALUES (:run_id, :sequence, :timestamp, :event_type, :payload)",
        event,
    )
    second = db.execute(
        "INSERT OR IGNORE INTO event (run_id, sequence, timestamp, event_type, payload) "
        "VALUES (:run_id, :sequence, :timestamp, :event_type, :payload)",
        event,
    )

    assert first.rowcount == 1
    assert second.rowcount == 0
    assert db.execute("SELECT COUNT(*) FROM event").fetchone()[0] == 1


def test_plain_duplicate_event_sequence_is_rejected_by_constraint(db):
    seed_run(db)
    insert(db, "event", run_id="run-1", sequence=1, timestamp="t", event_type="e", payload="{}")

    with pytest.raises(sqlite3.IntegrityError):
        insert(db, "event", run_id="run-1", sequence=1, timestamp="t", event_type="e", payload="{}")


def test_foreign_keys_are_enforced(db):
    with pytest.raises(sqlite3.IntegrityError):
        insert(
            db,
            "run",
            id="orphan",
            task_id="missing",
            task_version=1,
            project_id="p",
            base_commit="abc",
            agent_type="kimi",
            lifecycle_stage="implementation",
            isolation_level="L1",
            status="created",
            created_at="t",
        )


def test_invalid_status_is_rejected(db):
    seed_run(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE run SET status = 'verifying' WHERE id = 'run-1'")


def test_transaction_rolls_back_on_error(db):
    with pytest.raises(RuntimeError):
        with transaction(db):
            insert(
                db,
                "project",
                id="p1",
                name="demo",
                repo_path="/x/p1",
                default_branch="main",
                created_at="t",
            )
            raise RuntimeError("boom")

    assert db.execute("SELECT COUNT(*) FROM project").fetchone()[0] == 0


def test_money_null_means_unavailable_not_zero(db):
    seed_run(db)
    insert(
        db,
        "cost_record",
        id="c1",
        run_id="run-1",
        cost_object_type="run",
        cost_object_id="run-1",
        lifecycle_stage="implementation",
        charge_type="usage",
        provider="kimi",
        resource="model",
        billed_cost=None,
        list_cost=None,
        created_at="t",
    )

    row = db.execute("SELECT billed_cost, list_cost FROM cost_record WHERE id = 'c1'").fetchone()
    assert row["billed_cost"] is None and row["list_cost"] is None


def test_split_statements_keeps_trigger_body_together():
    script = (
        "CREATE TABLE a (x INTEGER);\nCREATE TRIGGER t AFTER INSERT ON a BEGIN\n  SELECT 1;\nEND;\n"
    )
    statements = split_statements(script)
    assert len(statements) == 2
    assert statements[1].startswith("CREATE TRIGGER") and statements[1].endswith("END;")


def test_unknown_future_migration_is_refused(tmp_path):
    conn = connect(tmp_path / "state.db")
    try:
        migrate(conn)
        conn.execute("INSERT INTO schema_version VALUES (99, 'future', 't')")
        with pytest.raises(AgentsCompareError) as info:
            migrate(conn)
        assert info.value.code == "schema_too_new"
    finally:
        conn.close()


def test_database_file_is_created_in_given_directory(tmp_path):
    target = tmp_path / "nested" / "dir" / "state.db"
    conn = connect(target)
    try:
        assert Path(target).is_file()
    finally:
        conn.close()
