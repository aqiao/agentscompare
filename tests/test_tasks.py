import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentscompare import store
from agentscompare.errors import AgentsCompareError
from agentscompare.tasks import (
    approve_task,
    create_requirement,
    ensure_runnable,
    get_task,
    list_task_versions,
    task_spec_hash,
    transition_task,
)

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_SPEC = ROOT / "tests/fixtures/sample-requirements/sample-duration.yaml"
BASE_COMMIT = "0" * 40


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "control").mkdir(parents=True)
    (root / "projects").mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    return root


@pytest.fixture
def cli_env(workspace, tmp_path):
    return {
        "AGENTSCOMPARE_WORKSPACE": str(workspace),
        "AGENTSCOMPARE_RUNTIME_DIR": str(tmp_path / "runtime"),
    }


@pytest.fixture
def db(cli_env, monkeypatch):
    for name, value in cli_env.items():
        monkeypatch.setenv(name, value)
    conn = store.connect(Path(cli_env["AGENTSCOMPARE_RUNTIME_DIR"]) / "state.db")
    store.migrate(conn)
    register_test_project(conn, "project-test")
    yield conn
    conn.close()


def register_test_project(conn, project_id="project-test"):
    conn.execute(
        "INSERT INTO project (id, name, repo_path, default_branch, base_commit, created_at) "
        "VALUES (?, ?, ?, 'main', ?, '2026-12-31T00:00:00+00:00')",
        (project_id, project_id, f"projects/{project_id}", BASE_COMMIT),
    )


def run_cli(*args: str, env_extra: dict[str, str]):
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENTSCOMPARE_")}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "agentscompare", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        check=False,
    )


def make_spec():
    return {
        "requirement": {
            "id": "REQ-test",
            "version": 1,
            "project_id": "project-test",
            "title": "Test requirement",
            "goal": "Persist requirements and tasks",
            "non_goals": [],
            "acceptance": ["Tasks are versioned and approved"],
            "constraints": ["Use SQLite"],
        },
        "tasks": [
            {
                "id": "A",
                "version": 1,
                "title": "Task A",
                "goal": "Implement A",
                "non_goals": [],
                "depends_on": [],
                "base_commit": BASE_COMMIT,
                "acceptance": ["A works"],
                "verification": {"command": "pytest tests/test_a.py", "timeout": 30},
                "budget": {"timeout_minutes": 10, "max_retries": 0},
                "task_class": "feature",
                "size_class": "S",
                "comparison_grade": False,
            },
            {
                "id": "B",
                "version": 1,
                "title": "Task B",
                "goal": "Implement B",
                "non_goals": ["Change A"],
                "depends_on": ["A"],
                "base_commit": BASE_COMMIT,
                "acceptance": ["B works"],
                "verification": {"command": "pytest tests/test_b.py"},
                "budget": {"timeout_minutes": 20, "max_retries": 1},
                "task_class": "feature",
                "size_class": "M",
                "comparison_grade": True,
                "interface_contract": {"function": "b() -> None"},
            },
        ],
    }


def write_spec(workspace, data, name="requirement.yaml"):
    path = workspace / "control" / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def complete_task(conn, task_id, version=1):
    for target in ("running", "verifying", "review", "done"):
        transition_task(conn, task_id, version, target)


def assert_business_tables_empty(db_path):
    if not db_path.exists():
        return
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM requirement").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.plan("A-05-AC1")
def test_validate_and_create_cli_report_paths_and_cycle_without_writes(workspace, cli_env):
    data = make_spec()
    del data["requirement"]["goal"]
    data["tasks"][0]["depends_on"] = ["B", "missing"]
    path = write_spec(workspace, data)
    db_path = Path(cli_env["AGENTSCOMPARE_RUNTIME_DIR"]) / "state.db"

    validated = run_cli("--json", "task", "validate", str(path), env_extra=cli_env)

    assert validated.returncode == 1, validated.stderr
    error = json.loads(validated.stdout)["error"]
    assert error["code"] == "spec_invalid"
    issues = error["details"]["issues"]
    assert {(issue["code"], issue["path"]) for issue in issues} == {
        ("missing_field", "requirement.goal"),
        ("dependency_cycle", "tasks[1].depends_on"),
        ("missing_dependency", "tasks[0].depends_on[1]"),
    }
    cycle = next(issue for issue in issues if issue["code"] == "dependency_cycle")
    assert cycle["cycle"] == ["A", "B", "A"]
    assert not db_path.exists()

    created = run_cli("--json", "requirement", "create", str(path), env_extra=cli_env)

    assert created.returncode == 1, created.stderr
    assert json.loads(created.stdout)["error"]["code"] == "spec_invalid"
    assert_business_tables_empty(db_path)


@pytest.mark.plan("A-05-AC1")
def test_create_rejects_unknown_project_and_cross_requirement_task_id(db, workspace):
    data = make_spec()
    data["requirement"]["project_id"] = "missing"
    with pytest.raises(AgentsCompareError) as missing_project:
        create_requirement(db, write_spec(workspace, data, "missing-project.yaml"))
    assert missing_project.value.code == "project_not_found"
    assert db.execute("SELECT COUNT(*) FROM requirement").fetchone()[0] == 0

    create_requirement(db, write_spec(workspace, make_spec()))
    other = make_spec()
    other["requirement"]["id"] = "REQ-other"
    with pytest.raises(AgentsCompareError) as conflict:
        create_requirement(db, write_spec(workspace, other, "conflict.yaml"))
    assert conflict.value.code == "task_id_conflict"
    assert db.execute("SELECT COUNT(*) FROM requirement").fetchone()[0] == 1


@pytest.mark.plan("A-05-AC2")
def test_ready_requires_approval_and_runnable_requires_ready(db, workspace):
    create_requirement(db, write_spec(workspace, make_spec()))

    assert get_task(db, "A").status == "draft"
    with pytest.raises(AgentsCompareError) as approval_required:
        transition_task(db, "A", 1, "ready")
    assert approval_required.value.code == "task_approval_required"
    assert get_task(db, "A").status == "draft"

    with pytest.raises(AgentsCompareError) as not_ready:
        ensure_runnable(db, "A")
    assert not_ready.value.code == "task_not_ready"

    approved = approve_task(db, "A")
    assert approved.status == "ready"
    assert ensure_runnable(db, "A") == approved

    with pytest.raises(AgentsCompareError) as invalid_transition:
        approve_task(db, "A")
    assert invalid_transition.value.code == "task_invalid_transition"
    assert get_task(db, "A").status == "ready"


@pytest.mark.plan("A-05-AC2")
def test_approve_cli_returns_previous_status_and_rejects_second_approval(db, workspace, cli_env):
    path = write_spec(workspace, make_spec())

    created = run_cli("--json", "requirement", "create", str(path), env_extra=cli_env)
    approved = run_cli("--json", "task", "approve", "A", env_extra=cli_env)
    repeated = run_cli("--json", "task", "approve", "A", env_extra=cli_env)

    assert created.returncode == 0, created.stderr
    assert approved.returncode == 0, approved.stderr
    assert json.loads(approved.stdout)["data"] == {
        "id": "A",
        "version": 1,
        "status": "ready",
        "previous_status": "draft",
    }
    assert repeated.returncode == 1
    assert json.loads(repeated.stdout)["error"]["code"] == "task_invalid_transition"


@pytest.mark.plan("A-05-AC3")
def test_changed_content_creates_draft_version_and_preserves_old_task(db, workspace, cli_env):
    data = make_spec()
    path = write_spec(workspace, data)
    first = create_requirement(db, path)
    approve_task(db, "B")

    changed = copy.deepcopy(data)
    changed["requirement"]["title"] = "Updated requirement"
    changed["tasks"][0]["title"] = "Updated task A"
    changed["requirement"]["version"] = 99
    changed["tasks"][0]["version"] = 99
    write_spec(workspace, changed)
    second = create_requirement(db, path)

    assert second.requirement.id == "REQ-test"
    assert second.requirement.version == 2
    assert second.requirement.changed is True
    assert [(task.id, task.version, task.status, task.changed) for task in second.tasks] == [
        ("A", 2, "draft", True),
        ("B", 1, "ready", False),
    ]
    assert get_task(db, "A", 1).title == "Task A"
    assert get_task(db, "A", 2).title == "Updated task A"
    assert get_task(db, "A", 2).requirement_version == 2
    assert list_task_versions(db, "A") == [1, 2]
    assert task_spec_hash(get_task(db, "A", 2)) == second.tasks[0].spec_hash
    assert first.requirement.spec_hash != second.requirement.spec_hash

    shown = run_cli("--json", "task", "show", "A", "--version", "1", env_extra=cli_env)
    assert shown.returncode == 0, shown.stderr
    old_data = json.loads(shown.stdout)["data"]
    assert old_data["title"] == "Task A"
    assert old_data["versions"] == [1, 2]
    assert old_data["non_goals"] == []
    assert old_data["verification_spec"] == {
        "command": "pytest tests/test_a.py",
        "timeout": 30,
    }
    assert old_data["comparison_grade"] is False
    assert old_data["interface_contract"] is None
    assert old_data["spec_hash"] == first.tasks[0].spec_hash

    third = create_requirement(db, path)
    assert third.requirement.changed is False
    assert third.requirement.version == 2
    assert all(task.changed is False for task in third.tasks)
    assert [(task.id, task.version, task.status) for task in third.tasks] == [
        ("A", 2, "draft"),
        ("B", 1, "ready"),
    ]


@pytest.mark.plan("A-05-AC3")
def test_author_versions_alone_do_not_create_database_versions(db, workspace):
    data = make_spec()
    path = write_spec(workspace, data)
    create_requirement(db, path)
    data["requirement"]["version"] = 50
    for task in data["tasks"]:
        task["version"] = 50
    write_spec(workspace, data)

    result = create_requirement(db, path)

    assert result.requirement.changed is False
    assert result.requirement.version == 1
    assert all(task.version == 1 and task.changed is False for task in result.tasks)


@pytest.mark.plan("A-05-AC3")
def test_removed_tasks_and_old_requirement_rows_are_preserved(db, workspace):
    data = make_spec()
    path = write_spec(workspace, data)
    create_requirement(db, path)
    changed = copy.deepcopy(data)
    changed["requirement"]["goal"] = "New goal"
    del changed["tasks"][1]
    write_spec(workspace, changed)

    create_requirement(db, path)

    assert get_task(db, "B").version == 1
    requirements = db.execute(
        "SELECT version, title FROM requirement WHERE id = 'REQ-test' ORDER BY version"
    ).fetchall()
    assert [(row["version"], row["title"]) for row in requirements] == [
        (1, "Test requirement"),
        (2, "Test requirement"),
    ]


@pytest.mark.plan("A-05-AC4")
def test_dependencies_must_be_done_before_scheduling(db, workspace):
    create_requirement(db, write_spec(workspace, make_spec()))
    approve_task(db, "A")
    approve_task(db, "B")

    with pytest.raises(AgentsCompareError) as incomplete:
        ensure_runnable(db, "B")
    assert incomplete.value.code == "task_dependencies_incomplete"
    assert incomplete.value.details == {
        "incomplete": [{"id": "A", "version": 1, "status": "ready"}]
    }

    complete_task(db, "A")
    assert ensure_runnable(db, "B").id == "B"


@pytest.mark.plan("A-05-AC4")
def test_dependency_check_uses_latest_dependency_version(db, workspace):
    data = make_spec()
    path = write_spec(workspace, data)
    create_requirement(db, path)
    approve_task(db, "A")
    approve_task(db, "B")
    complete_task(db, "A")
    data["tasks"][0]["goal"] = "Reopen A with a new specification"
    write_spec(workspace, data)
    create_requirement(db, path)

    with pytest.raises(AgentsCompareError) as incomplete:
        ensure_runnable(db, "B")

    assert incomplete.value.details == {
        "incomplete": [{"id": "A", "version": 2, "status": "draft"}]
    }


@pytest.mark.plan("A-05-AC2")
def test_superseded_task_cannot_be_approved_or_run(db, workspace):
    data = make_spec()
    path = write_spec(workspace, data)
    create_requirement(db, path)
    data["tasks"][0]["title"] = "New A"
    write_spec(workspace, data)
    create_requirement(db, path)

    with pytest.raises(AgentsCompareError) as superseded:
        approve_task(db, "A", 1)
    assert superseded.value.code == "task_version_superseded"
    with pytest.raises(AgentsCompareError) as not_found:
        get_task(db, "A", 99)
    assert not_found.value.code == "task_version_not_found"


@pytest.mark.plan("A-05-AC4")
def test_sample_duration_end_to_end_until_dependency_gate(db, workspace, cli_env):
    register_test_project(db, "sample-duration")
    path = workspace / "control" / "sample-duration.yaml"
    path.write_text(SAMPLE_SPEC.read_text(encoding="utf-8"), encoding="utf-8")

    created = run_cli("--json", "requirement", "create", str(path), env_extra=cli_env)
    first = run_cli("--json", "task", "approve", "T1-parse-duration", env_extra=cli_env)
    second = run_cli("--json", "task", "approve", "T2-error-handling", env_extra=cli_env)

    assert created.returncode == 0, created.stderr
    assert json.loads(created.stdout)["data"]["requirement"]["version"] == 1
    assert first.returncode == second.returncode == 0
    assert ensure_runnable(db, "T1-parse-duration").status == "ready"
    with pytest.raises(AgentsCompareError) as incomplete:
        ensure_runnable(db, "T2-error-handling")
    assert incomplete.value.code == "task_dependencies_incomplete"
    assert incomplete.value.details["incomplete"] == [
        {"id": "T1-parse-duration", "version": 1, "status": "ready"}
    ]


@pytest.mark.plan("A-05-AC3")
def test_create_cli_outputs_mapping_and_workspace_relative_spec_path(db, workspace, cli_env):
    path = write_spec(workspace, make_spec())

    proc = run_cli("--json", "requirement", "create", str(path), env_extra=cli_env)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)["data"]
    assert set(data) == {"requirement", "tasks"}
    assert data["requirement"]["changed"] is True
    assert [task["id"] for task in data["tasks"]] == ["A", "B"]
    stored_path = db.execute(
        "SELECT spec_path FROM requirement WHERE id = 'REQ-test'"
    ).fetchone()["spec_path"]
    assert stored_path == "control/requirement.yaml"
