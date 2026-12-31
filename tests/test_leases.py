import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from agentscompare.errors import AgentsCompareError
from agentscompare.leases import (
    acquire_lease,
    get_lease,
    heartbeat,
    is_lease_stale,
    new_owner_id,
    record_agent_process,
    release_lease,
    request_cancel,
)
from agentscompare.runs import transition_run
from agentscompare.store import connect, migrate


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "state.db"


@pytest.fixture
def db(db_path):
    conn = connect(db_path)
    migrate(conn)
    seed_run(conn)
    yield conn
    conn.close()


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


def assert_lease_lost(conn, owner_id):
    with pytest.raises(AgentsCompareError) as info:
        heartbeat(conn, "run-1", owner_id=owner_id)
    assert info.value.code == "run_lease_lost"


def test_owner_ids_are_unique_uuid4_hex():
    first = new_owner_id()
    second = new_owner_id()

    assert first != second
    assert len(first) == len(second) == 32
    assert int(first, 16) >= 0


def test_live_lease_rejects_competing_owner(db):
    acquired = acquire_lease(db, "run-1", owner_id="owner-a")
    renewed = heartbeat(db, "run-1", owner_id="owner-a", ttl_seconds=60)

    assert renewed.owner_id == "owner-a"
    assert renewed.heartbeat_at >= acquired.heartbeat_at
    assert datetime.fromisoformat(renewed.expires_at) > datetime.fromisoformat(
        acquired.expires_at
    )

    with pytest.raises(AgentsCompareError) as info:
        acquire_lease(db, "run-1", owner_id="owner-b")

    assert info.value.code == "run_lease_held"
    assert info.value.details == {
        "owner_id": "owner-a",
        "expires_at": renewed.expires_at,
    }
    assert get_lease(db, "run-1").owner_id == "owner-a"


def test_live_lease_rejects_same_owner_until_released(db):
    acquire_lease(db, "run-1", owner_id="owner-a")

    with pytest.raises(AgentsCompareError) as info:
        acquire_lease(db, "run-1", owner_id="owner-a")

    assert info.value.code == "run_lease_held"
    release_lease(db, "run-1", owner_id="owner-a")
    reacquired = acquire_lease(db, "run-1", owner_id="owner-a")
    assert reacquired.owner_id == "owner-a"
    assert reacquired.released_at is None


def test_competing_owners_on_separate_connections_have_one_winner(db, db_path):
    barrier = Barrier(2)

    def compete(owner_id):
        conn = connect(db_path)
        try:
            barrier.wait(timeout=10)
            try:
                acquire_lease(conn, "run-1", owner_id=owner_id)
            except AgentsCompareError as exc:
                return owner_id, exc.code
            return owner_id, "acquired"
        finally:
            conn.close()

    owners = ("owner-a", "owner-b")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete, owner_id) for owner_id in owners]
        outcomes = [future.result(timeout=10) for future in futures]

    assert sorted(status for _, status in outcomes) == ["acquired", "run_lease_held"]
    winner = next(owner_id for owner_id, status in outcomes if status == "acquired")
    assert get_lease(db, "run-1").owner_id == winner


def test_expired_lease_can_be_taken_over_and_old_owner_loses_heartbeat(db):
    acquire_lease(db, "run-1", owner_id="owner-a", ttl_seconds=-1)

    taken_over = acquire_lease(db, "run-1", owner_id="owner-b")

    assert taken_over.owner_id == "owner-b"
    assert_lease_lost(db, "owner-a")


def test_dead_local_owner_lease_can_be_taken_over_before_expiry(db):
    acquire_lease(db, "run-1", owner_id="owner-a", ttl_seconds=3600)
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    assert child.wait(timeout=10) == 0
    db.execute("UPDATE run_lease SET owner_pid = ? WHERE run_id = 'run-1'", (child.pid,))

    lease = get_lease(db, "run-1")
    assert is_lease_stale(lease, now=datetime.now(UTC))
    assert acquire_lease(db, "run-1", owner_id="owner-b").owner_id == "owner-b"
    assert_lease_lost(db, "owner-a")


def test_future_lease_with_live_owner_is_not_stale(db):
    lease = acquire_lease(db, "run-1", owner_id="owner-a", ttl_seconds=30)

    assert not is_lease_stale(lease, now=datetime.now(UTC) + timedelta(seconds=1))
    assert is_lease_stale(lease, now=datetime.now(UTC) + timedelta(minutes=1))


def test_record_agent_process_requires_current_owner(db):
    acquire_lease(db, "run-1", owner_id="owner-a")
    deadline = "2026-12-31T00:01:00.000+00:00"

    recorded = record_agent_process(
        db,
        "run-1",
        owner_id="owner-a",
        agent_pid=123,
        agent_pgid=123,
        control_dir="/tmp/run-1/control",
        deadline_at=deadline,
    )

    assert recorded.agent_pid == 123
    assert recorded.agent_pgid == 123
    assert recorded.control_dir == "/tmp/run-1/control"
    assert recorded.deadline_at == deadline

    with pytest.raises(AgentsCompareError) as info:
        record_agent_process(
            db,
            "run-1",
            owner_id="owner-b",
            agent_pid=456,
            agent_pgid=456,
            control_dir="/tmp/other",
            deadline_at=deadline,
        )
    assert info.value.code == "run_lease_lost"


def test_cancel_can_be_written_from_another_connection_and_rejects_terminal_run(db, db_path):
    acquire_lease(db, "run-1", owner_id="owner-a")
    other = connect(db_path)
    try:
        cancelled = request_cancel(other, "run-1", "user requested")
    finally:
        other.close()

    assert cancelled.cancel_requested_at is not None
    assert cancelled.cancel_reason == "user requested"
    assert get_lease(db, "run-1").cancel_reason == "user requested"

    transition_run(db, "run-1", "failed", exit_reason="start_failed")
    with pytest.raises(AgentsCompareError) as info:
        request_cancel(db, "run-1", "too late")
    assert info.value.code == "run_not_active"


def test_release_is_idempotent_and_allows_reacquisition(db):
    acquire_lease(db, "run-1", owner_id="owner-a")

    release_lease(db, "run-1", owner_id="owner-a")
    released = get_lease(db, "run-1")
    release_lease(db, "run-1", owner_id="owner-a")

    assert released.released_at is not None
    assert get_lease(db, "run-1") == released
    assert acquire_lease(db, "run-1", owner_id="owner-b").released_at is None
