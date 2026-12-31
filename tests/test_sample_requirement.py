import json
import subprocess
from pathlib import Path

import pytest

from agentscompare.specs import check_spec

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "tests" / "fixtures" / "sample-requirements" / "sample-duration.yaml"
SCRIPT = ROOT / "scripts" / "make_sample_project.py"
TEST_COMMAND = "python3 -m unittest discover -s tests -t ."
REQUIRED_TASK_FIELDS = {
    "id",
    "version",
    "title",
    "goal",
    "non_goals",
    "depends_on",
    "base_commit",
    "acceptance",
    "verification",
    "budget",
    "task_class",
    "size_class",
    "comparison_grade",
    "interface_contract",
}
EXPECTED_DEPENDENCIES = {
    "T1-parse-duration": [],
    "T2-error-handling": ["T1-parse-duration"],
    "T3-cli": ["T2-error-handling"],
}


def assert_acyclic(tasks_by_id: dict[str, dict]) -> None:
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(task_id: str) -> None:
        assert task_id not in visiting, f"Task dependency cycle includes {task_id}"
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in tasks_by_id[task_id]["depends_on"]:
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in tasks_by_id:
        visit(task_id)


@pytest.mark.plan("A-04-AC2")
def test_sample_requirement_structure_dependencies_and_base_commits(tmp_path):
    spec = check_spec(SPEC_PATH)

    requirement = spec.requirement
    assert {"goal", "non_goals", "acceptance", "constraints"} <= requirement.keys()
    assert requirement["id"] == "REQ-sample-duration"
    assert requirement["version"] == 1
    assert requirement["project_id"] == "sample-duration"

    tasks = spec.tasks
    assert len(tasks) == 3
    assert spec.order == list(EXPECTED_DEPENDENCIES)
    assert len(spec.requirement_hash) == 64
    assert set(spec.task_hashes) == set(EXPECTED_DEPENDENCIES)
    for task in tasks:
        assert REQUIRED_TASK_FIELDS <= task.keys(), task["id"]
        assert task["verification"]["command"] == TEST_COMMAND
        assert task["comparison_grade"] is False
        assert task["interface_contract"]

    task_ids = [task["id"] for task in tasks]
    assert len(task_ids) == len(set(task_ids))
    assert set(task_ids) == set(EXPECTED_DEPENDENCIES)
    tasks_by_id = {task["id"]: task for task in tasks}
    for task_id, dependencies in EXPECTED_DEPENDENCIES.items():
        assert tasks_by_id[task_id]["depends_on"] == dependencies
        for dependency in dependencies:
            assert dependency in tasks_by_id
    assert_acyclic(tasks_by_id)

    destination = tmp_path / "sample-duration"
    generated = subprocess.run(
        ["python3", str(SCRIPT), "--dest", str(destination)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert generated.returncode == 0, generated.stderr or generated.stdout
    payload = json.loads(generated.stdout)
    assert payload["ok"] is True
    for task in tasks:
        assert task["base_commit"] == payload["head"]
