import subprocess
from pathlib import Path

import pytest
import yaml

from agentscompare import store
from agentscompare.errors import AgentsCompareError
from agentscompare.projects import register_project
from agentscompare.runs import (
    AGENT_SELECTED_MODEL_VALUES,
    RunConfig,
    _validate_config,
    create_run,
    retry_run,
    transition_run,
)
from agentscompare.tasks import approve_task, create_requirement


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
        "requested_model": "kimi-code/k3.2-flash",
        "mode": "controlled",
        "agent_version": "2.11.1",
        "adapter_version": "1",
        "effective_config_hash": "effective-hash",
        "comparison_group_id": "comparison-1",
        "run_order": 1,
    }
    values.update(changes)
    return RunConfig(**values)


@pytest.mark.plan("A-13-AC4")
@pytest.mark.parametrize(
    "requested_model",
    [
        None,
        "",
        "   ",
        "\t\n",
        "auto",
        "AUTO",
        " default ",
        "automatic",
        "kimi-code/auto",
        "Kimi-Code/ DEFAULT ",
    ],
)
def test_comparison_run_rejects_missing_or_agent_selected_model(
    db, ready_task, runtime_dir, requested_model
):
    with pytest.raises(AgentsCompareError) as error:
        create_run(
            db,
            ready_task,
            make_config(requested_model=requested_model),
            runtime_dir=runtime_dir,
        )

    assert error.value.code == "run_model_not_pinned"
    assert "横向比较必须固定模型" in error.value.message
    assert error.value.details == {
        "requested_model": requested_model,
        "comparison_group_id": "comparison-1",
    }
    assert db.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM artifact").fetchone()[0] == 0
    assert not (runtime_dir / "runs").exists()


@pytest.mark.plan("A-13-AC4")
def test_comparison_run_accepts_pinned_model(db, ready_task, runtime_dir):
    run = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)

    assert run.requested_model == "kimi-code/k3.2-flash"
    assert run.comparison_group_id == "comparison-1"
    assert (runtime_dir / "runs" / run.id / "config.json").is_file()


@pytest.mark.plan("A-13-AC4")
def test_non_comparison_run_allows_agent_selected_model(db, ready_task, runtime_dir):
    run = create_run(
        db,
        ready_task,
        make_config(comparison_group_id=None, requested_model="auto"),
        runtime_dir=runtime_dir,
    )

    assert run.requested_model == "auto"
    assert run.comparison_group_id is None


@pytest.mark.plan("A-13-AC4")
def test_retry_and_direct_validation_use_model_pinning_rule(db, ready_task, runtime_dir):
    original = create_run(db, ready_task, make_config(), runtime_dir=runtime_dir)
    transition_run(db, original.id, "failed", exit_reason="retry test")

    retried = retry_run(db, original.id, runtime_dir=runtime_dir)

    assert retried.parent_run_id == original.id
    assert retried.requested_model == "kimi-code/k3.2-flash"
    assert retried.comparison_group_id == "comparison-1"
    with pytest.raises(AgentsCompareError) as error:
        _validate_config(db, make_config(requested_model="auto"))
    assert error.value.code == "run_model_not_pinned"
    assert db.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 2


@pytest.mark.plan("A-13-AC4")
def test_agent_selected_model_values_are_public():
    assert AGENT_SELECTED_MODEL_VALUES == frozenset({"auto", "default", "automatic"})
