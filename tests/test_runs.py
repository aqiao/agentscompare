import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml

from agentscompare import store
from agentscompare.artifacts import write_artifact
from agentscompare.errors import AgentsCompareError
from agentscompare.projects import register_project
from agentscompare.runs import (
    RunConfig,
    create_run,
    get_run,
    record_agent_outcome,
    retry_run,
    transition_run,
    update_run_runtime,
    verify_run_config,
)
from agentscompare.tasks import approve_task, create_requirement

SNAPSHOT_FIELDS = (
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
)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "control").mkdir(parents=True)
    (root / "projects").mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    return root


@pytest.fixture
def runtime_dir(tmp_path):
    return tmp_path / "runtime"


@pytest.fixture
def repo(workspace):
    path = workspace / "projects" / "project-test"
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("baseline\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-m", "baseline")
    return path


@pytest.fixture
def db(workspace, runtime_dir, monkeypatch):
    monkeypatch.setenv("AGENTSCOMPARE_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_DIR", str(runtime_dir))
    conn = store.connect(runtime_dir / "state.db")
    store.migrate(conn)
    yield conn
    conn.close()


@pytest.fixture
def project(db, repo):
    return register_project(db, repo)


def prepare_task(db, workspace, project, base_commit=None, *, approve=True):
    spec = {
        "requirement": {
            "id": "REQ-test",
            "version": 1,
            "project_id": project.id,
            "title": "Test requirement",
            "goal": "Create runs",
            "non_goals": [],
            "acceptance": ["Runs are reproducible"],
            "constraints": [],
        },
        "tasks": [
            {
                "id": "A",
                "version": 1,
                "title": "Task A",
                "goal": "Implement A",
                "non_goals": [],
                "depends_on": [],
                "base_commit": base_commit
                or git(workspace / project.repo_path, "rev-parse", "HEAD"),
                "acceptance": ["A works"],
                "verification": {"command": "pytest"},
                "budget": {"timeout_minutes": 10, "max_retries": 1},
                "task_class": "feature",
                "size_class": "M",
                "comparison_grade": False,
            }
        ],
    }
    path = workspace / "control" / "requirement.yaml"
    path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    create_requirement(db, path)
    if approve:
        approve_task(db, "A")
    return "A"


@pytest.fixture
def ready_task(db, workspace, project):
    return prepare_task(db, workspace, project)


def make_config(**changes):
    values = {
        "agent_type": "kimi",
        "requested_model": "kimi-for-coding",
        "mode": "controlled",
        "agent_version": "2.1.1",
        "adapter_version": "adapter-1",
        "prompt_template_hash": "prompt-hash",
        "policy_hash": "policy-hash",
        "effective_config_hash": "effective-hash",
        "comparison_group_id": "comparison-1",
        "run_order": 1,
    }
    values.update(changes)
    return RunConfig(**values)


def config_path(runtime_dir, run_id):
    return runtime_dir / "runs" / run_id / "config.json"


def add_price_book(db, version="prices-1"):
    db.execute(
        "INSERT INTO price_book (version, effective_from, items_ref, fx_rates, created_at) "
        "VALUES (?, '2026-12-31T00:00:00+00:00', 'prices.json', '{}', "
        "'2026-12-31T00:00:00+00:00')",
        (version,),
    )


@pytest.mark.plan("A-06-AC1")
def test_snapshot_and_config_are_complete_and_every_snapshot_column_is_immutable(
    db, ready_task, runtime_dir
):
    add_price_book(db)
    run = create_run(
        db, ready_task, make_config(price_book_version="prices-1"), runtime_dir=runtime_dir
    )
    row = db.execute("SELECT * FROM run WHERE id = ?", (run.id,)).fetchone()
    artifact = db.execute(
        "SELECT * FROM artifact WHERE run_id = ? AND kind = 'config'", (run.id,)
    ).fetchone()
    data = config_path(runtime_dir, run.id).read_bytes()
    config = json.loads(data)

    assert run.status == "created"
    assert run.task_spec_hash == row["task_spec_hash"]
    assert run.dependency_lock_hashes == {}
    assert run.price_book_version == "prices-1"
    assert run.config_sha256 == hashlib.sha256(data).hexdigest() == artifact["sha256"]
    assert config == {
        "schema_version": 1,
        "run_id": run.id,
        "parent_run_id": None,
        "created_at": run.created_at,
        "task": {"id": "A", "version": 1, "spec_hash": run.task_spec_hash},
        "project": {"id": "project-test", "base_commit": run.base_commit},
        "dependency_lock_hashes": {},
        "agent": {
            "type": "kimi",
            "version": "2.1.1",
            "adapter_version": "adapter-1",
        },
        "model": {"requested": "kimi-for-coding"},
        "mode": "controlled",
        "prompt_template_hash": "prompt-hash",
        "policy_hash": "policy-hash",
        "effective_config_hash": "effective-hash",
        "price_book_version": "prices-1",
        "lifecycle_stage": "implementation",
        "isolation_level": "L1",
        "comparison_group_id": "comparison-1",
        "run_order": 1,
    }
    assert data.endswith(b"\n")
    verify_run_config(db, run.id, runtime_dir=runtime_dir)

    before = dict(row)
    for field in SNAPSHOT_FIELDS:
        value = 2 if field in {"task_version", "run_order"} else "different"
        if field == "dependency_lock_hashes":
            value = '{"different":"hash"}'
        with pytest.raises(sqlite3.IntegrityError, match="run_config_immutable"):
            db.execute(f"UPDATE run SET {field} = ? WHERE id = ?", (value, run.id))
        current = db.execute("SELECT * FROM run WHERE id = ?", (run.id,)).fetchone()
        assert dict(current) == before


@pytest.mark.plan("A-06-AC1")
def test_snapshot_service_checks_artifact_overwrite_and_tamper_detection(
    db, ready_task, runtime_dir
):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)

    with pytest.raises(AgentsCompareError) as immutable:
        update_run_runtime(db, run.id, base_commit="0" * 40)
    assert immutable.value.code == "run_config_immutable"

    with pytest.raises(AgentsCompareError) as exists:
        write_artifact(db, run.id, "config.json", b"changed", "config", runtime_dir=runtime_dir)
    assert exists.value.code == "artifact_exists"

    path = config_path(runtime_dir, run.id)
    original = path.read_bytes()
    path.write_bytes(original + b"tampered\n")
    with pytest.raises(AgentsCompareError) as tampered:
        verify_run_config(db, run.id, runtime_dir=runtime_dir)
    assert tampered.value.code == "run_config_immutable"


@pytest.mark.plan("A-06-AC3")
@pytest.mark.parametrize("status", ["failed", "timed_out", "cancelled"])
def test_retry_copies_snapshot_and_preserves_original(db, ready_task, runtime_dir, status):
    original = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)
    update_run_runtime(db, original.id, resolved_model="resolved", agent_session_id="session")
    record_agent_outcome(db, original.id, delivery="confirmed", native_status="failed")
    for target in {
        "failed": ["failed"],
        "timed_out": ["preparing", "timed_out"],
        "cancelled": ["cancelled"],
    }[status]:
        transition_run(
            db, original.id, target, exit_reason="retry test" if target == status else None
        )

    before = dict(db.execute("SELECT * FROM run WHERE id = ?", (original.id,)).fetchone())
    original_config_bytes = config_path(runtime_dir, original.id).read_bytes()

    retried = retry_run(db, original.id, runtime_dir=runtime_dir)

    assert retried.id != original.id
    assert retried.parent_run_id == original.id
    assert retried.status == "created"
    assert dict(db.execute("SELECT * FROM run WHERE id = ?", (original.id,)).fetchone()) == before
    assert config_path(runtime_dir, original.id).read_bytes() == original_config_bytes
    for field in set(SNAPSHOT_FIELDS) - {"id", "parent_run_id", "config_sha256", "created_at"}:
        assert getattr(retried, field) == getattr(original, field)
    for field in (
        "resolved_model",
        "agent_session_id",
        "sandbox_path",
        "branch_name",
        "exit_reason",
        "delivery",
        "native_status",
        "started_at",
        "ended_at",
    ):
        assert getattr(retried, field) is None

    original_config = json.loads(original_config_bytes)
    retried_config_bytes = config_path(runtime_dir, retried.id).read_bytes()
    retried_config = json.loads(retried_config_bytes)
    for config in (original_config, retried_config):
        for field in ("run_id", "parent_run_id", "created_at"):
            config.pop(field)
    assert retried_config == original_config
    assert retried.config_sha256 == hashlib.sha256(retried_config_bytes).hexdigest()
    verify_run_config(db, original.id, runtime_dir=runtime_dir)
    verify_run_config(db, retried.id, runtime_dir=runtime_dir)


@pytest.mark.plan("A-06-AC3")
@pytest.mark.parametrize("status", ["succeeded", "created", "preparing", "running", "collecting"])
def test_retry_rejects_succeeded_and_nonterminal_runs(db, ready_task, runtime_dir, status):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)
    for target in {
        "succeeded": ["preparing", "running", "collecting", "succeeded"],
        "created": [],
        "preparing": ["preparing"],
        "running": ["preparing", "running"],
        "collecting": ["preparing", "running", "collecting"],
    }[status]:
        transition_run(db, run.id, target)

    with pytest.raises(AgentsCompareError) as error:
        retry_run(db, run.id, runtime_dir=runtime_dir)
    assert error.value.code == "run_not_retryable"
    assert db.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1


def test_missing_base_commit_leaves_no_run_or_artifact_directory(
    db, workspace, project, runtime_dir
):
    task_id = prepare_task(db, workspace, project, "0" * 40)

    with pytest.raises(AgentsCompareError) as error:
        create_run(db, task_id, make_config(), runtime_dir=runtime_dir)

    assert error.value.code == "run_base_commit_not_found"
    assert db.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
    assert not (runtime_dir / "runs").exists()


def test_short_base_commit_is_resolved_to_full_sha(db, ready_task, repo, runtime_dir):
    full_sha = git(repo, "rev-parse", "HEAD")
    db.execute("UPDATE task SET base_commit = ? WHERE id = 'A'", (full_sha[:8],))

    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)

    assert run.base_commit == full_sha
    assert len(run.base_commit) == 40


def test_lock_hashes_come_from_baseline_tree(db, workspace, project, repo, runtime_dir):
    lock_content = b"version = 1\n\xff\n"
    requirements_content = b"pytest==8.0.0\n"
    (repo / "uv.lock").write_bytes(lock_content)
    (repo / "nested").mkdir()
    (repo / "nested" / "requirements-dev.txt").write_bytes(requirements_content)
    (repo / "nested" / "other.txt").write_text("ignored\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "add locks")
    task_id = prepare_task(db, workspace, project)

    (repo / "uv.lock").write_bytes(b"changed after baseline\n")
    (repo / "nested" / "requirements-dev.txt").write_bytes(b"changed==1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "change locks after baseline")

    run = create_run(db, task_id, make_config(), runtime_dir=runtime_dir)

    assert run.dependency_lock_hashes == {
        "nested/requirements-dev.txt": hashlib.sha256(requirements_content).hexdigest(),
        "uv.lock": hashlib.sha256(lock_content).hexdigest(),
    }


def test_no_lock_files_is_empty_object(db, ready_task, runtime_dir):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)
    assert run.dependency_lock_hashes == {}
    assert json.loads(config_path(runtime_dir, run.id).read_bytes())["dependency_lock_hashes"] == {}


def test_unapproved_task_cannot_create_run(db, workspace, project, runtime_dir):
    task_id = prepare_task(db, workspace, project, approve=False)

    with pytest.raises(AgentsCompareError) as error:
        create_run(db, task_id, make_config(), runtime_dir=runtime_dir)

    assert error.value.code == "task_not_ready"
    assert db.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0


def test_transitions_set_timestamps_and_reject_invalid_transition(db, ready_task, runtime_dir):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)

    with pytest.raises(AgentsCompareError) as early_reason:
        transition_run(db, run.id, "preparing", exit_reason="too early")
    assert early_reason.value.code == "run_invalid_transition"

    preparing = transition_run(db, run.id, "preparing")
    assert preparing.started_at is None and preparing.ended_at is None
    running = transition_run(db, run.id, "running")
    assert running.started_at is not None and running.ended_at is None
    collecting = transition_run(db, run.id, "collecting")
    assert collecting.ended_at is None
    succeeded = transition_run(db, run.id, "succeeded", exit_reason="done")
    assert succeeded.ended_at is not None and succeeded.exit_reason == "done"

    with pytest.raises(AgentsCompareError) as invalid:
        transition_run(db, run.id, "running")
    assert invalid.value.code == "run_invalid_transition"
    assert get_run(db, run.id).status == "succeeded"


@pytest.mark.parametrize(
    ("field", "value"),
    [("delivery", "sent"), ("native_status", "succeeded")],
)
def test_invalid_agent_outcome_is_rejected(db, ready_task, runtime_dir, field, value):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)

    with pytest.raises(AgentsCompareError) as error:
        record_agent_outcome(db, run.id, **{field: value})

    assert error.value.code == "run_invalid_outcome"


def test_agent_outcome_is_recorded_and_terminal_run_rejects_writes(db, ready_task, runtime_dir):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)
    updated = record_agent_outcome(
        db, run.id, delivery="confirmed", native_status="interrupted"
    )
    assert updated.delivery == "confirmed"
    assert updated.native_status == "interrupted"
    transition_run(db, run.id, "cancelled")

    with pytest.raises(AgentsCompareError) as error:
        record_agent_outcome(db, run.id, delivery="unknown")
    assert error.value.code == "run_already_finished"


@pytest.mark.parametrize(
    "changes",
    [
        {"price_book_version": "missing"},
        {"lifecycle_stage": "unknown"},
        {"isolation_level": "L4"},
    ],
)
def test_invalid_config_is_rejected(db, ready_task, runtime_dir, changes):
    with pytest.raises(AgentsCompareError) as error:
        create_run(db, ready_task, make_config(**changes), runtime_dir=runtime_dir)

    assert error.value.code == "run_invalid_config"
    assert db.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0


def test_runtime_update_and_run_not_found(db, ready_task, runtime_dir):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)

    updated = update_run_runtime(
        db, run.id, resolved_model="resolved", sandbox_path="/tmp/sandbox", branch_name="branch"
    )
    assert updated.resolved_model == "resolved"
    assert updated.sandbox_path == "/tmp/sandbox"
    assert updated.branch_name == "branch"

    with pytest.raises(AgentsCompareError) as invalid:
        update_run_runtime(db, run.id, status="running")
    assert invalid.value.code == "run_invalid_config"
    with pytest.raises(AgentsCompareError) as missing:
        get_run(db, "run_missing")
    assert missing.value.code == "run_not_found"


def test_artifact_write_failure_removes_new_run(db, ready_task, runtime_dir, monkeypatch):
    def fail_write(*args, **kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr("agentscompare.runs.artifacts.write_artifact", fail_write)

    with pytest.raises(RuntimeError, match="write failed"):
        create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)

    assert db.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0
    assert not (runtime_dir / "runs").exists()
