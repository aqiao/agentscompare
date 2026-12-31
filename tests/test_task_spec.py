import copy
import json
import re
import sys
from datetime import date

import pytest
import yaml

from agentscompare import cli
from agentscompare.errors import AgentsCompareError
from agentscompare.output import emit_error
from agentscompare.specs import (
    SpecIssue,
    check_spec,
    load_spec_file,
    requirement_hash,
    task_hash,
    validate_spec,
)

BASE_COMMIT = "0" * 40


def make_spec():
    return {
        "requirement": {
            "id": "REQ-test",
            "version": 1,
            "project_id": "project-test",
            "title": "Test requirement",
            "goal": "Validate specifications",
            "non_goals": [],
            "acceptance": ["Invalid specifications are rejected"],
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
                "base_commit": BASE_COMMIT,
                "acceptance": ["A works"],
                "verification": {"command": "pytest tests/test_a.py"},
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
                "non_goals": [],
                "depends_on": ["A"],
                "base_commit": BASE_COMMIT,
                "acceptance": ["B works"],
                "verification": {"command": "pytest tests/test_b.py"},
                "budget": {"timeout_minutes": 20, "max_retries": 1},
                "task_class": "feature",
                "size_class": "M",
                "comparison_grade": False,
            },
        ],
    }


def issue_codes_and_paths(data):
    return {(issue.code, issue.path) for issue in validate_spec(data)}


@pytest.mark.plan("A-05-AC1")
def test_missing_required_fields_point_to_the_fields():
    data = make_spec()
    del data["requirement"]["goal"]
    del data["tasks"][0]["size_class"]

    assert issue_codes_and_paths(data) == {
        ("missing_field", "requirement.goal"),
        ("missing_field", "tasks[0].size_class"),
    }


@pytest.mark.plan("A-05-AC1")
def test_invalid_and_unknown_fields_have_specific_paths():
    data = make_spec()
    data["requirement"]["title"] = ""
    data["tasks"][0]["size_class"] = "XL"
    data["tasks"][0]["unexpected"] = True

    assert issue_codes_and_paths(data) == {
        ("invalid_value", "requirement.title"),
        ("invalid_value", "tasks[0].size_class"),
        ("unknown_field", "tasks[0].unexpected"),
    }


@pytest.mark.plan("A-05-AC1")
def test_patterns_reject_trailing_newlines():
    data = make_spec()
    data["requirement"]["id"] += "\n"
    data["requirement"]["project_id"] += "\n"
    data["tasks"][0]["id"] += "\n"
    data["tasks"][0]["base_commit"] += "\n"
    data["tasks"][0]["task_class"] += "\n"
    data["tasks"][1]["depends_on"] = ["A\n"]

    assert issue_codes_and_paths(data) == {
        ("invalid_value", "requirement.id"),
        ("invalid_value", "requirement.project_id"),
        ("invalid_value", "tasks[0].id"),
        ("invalid_value", "tasks[0].base_commit"),
        ("invalid_value", "tasks[0].task_class"),
        ("invalid_value", "tasks[1].depends_on[0]"),
    }


@pytest.mark.plan("A-05-AC1")
def test_integer_fields_reject_integral_floats():
    data = make_spec()
    data["requirement"]["version"] = 1.0
    data["tasks"][0]["version"] = 1.0
    data["tasks"][0]["budget"]["timeout_minutes"] = 10.0
    data["tasks"][0]["budget"]["max_retries"] = 0.0

    assert issue_codes_and_paths(data) == {
        ("invalid_value", "requirement.version"),
        ("invalid_value", "tasks[0].version"),
        ("invalid_value", "tasks[0].budget.timeout_minutes"),
        ("invalid_value", "tasks[0].budget.max_retries"),
    }


@pytest.mark.plan("A-05-AC1")
def test_non_json_yaml_values_are_structured_validation_errors(tmp_path):
    data = make_spec()
    data["tasks"][0]["verification"]["since"] = date(2024, 1, 1)
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        check_spec(path)

    assert caught.value.code == "spec_invalid"
    assert [(issue["code"], issue["path"]) for issue in caught.value.details["issues"]] == [
        ("invalid_value", "tasks[0].verification.since")
    ]


@pytest.mark.plan("A-05-AC1")
def test_non_string_object_keys_are_rejected():
    data = make_spec()
    data["tasks"][0]["budget"][1] = "not-json"

    assert issue_codes_and_paths(data) == {
        ("invalid_value", "tasks[0].budget.1")
    }


@pytest.mark.plan("A-05-AC1")
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_are_rejected(value):
    data = make_spec()
    data["tasks"][0]["verification"]["score"] = value

    assert issue_codes_and_paths(data) == {
        ("invalid_value", "tasks[0].verification.score")
    }


@pytest.mark.plan("A-05-AC1")
def test_comparison_task_requires_an_interface_contract():
    data = make_spec()
    data["tasks"][0]["comparison_grade"] = True

    assert issue_codes_and_paths(data) == {
        ("missing_interface_contract", "tasks[0].interface_contract")
    }


@pytest.mark.plan("A-05-AC1")
@pytest.mark.parametrize("contract", ["", {}, None])
def test_comparison_task_rejects_an_empty_interface_contract(contract):
    data = make_spec()
    data["tasks"][0]["comparison_grade"] = True
    data["tasks"][0]["interface_contract"] = contract

    assert issue_codes_and_paths(data) == {("invalid_value", "tasks[0].interface_contract")}


@pytest.mark.plan("A-05-AC1")
def test_duplicate_task_id_points_to_the_second_id():
    data = make_spec()
    data["tasks"][1]["id"] = "A"

    assert issue_codes_and_paths(data) == {("duplicate_task_id", "tasks[1].id")}


@pytest.mark.plan("A-05-AC1")
def test_missing_dependency_points_to_the_dependency_element():
    data = make_spec()
    data["tasks"][1]["depends_on"] = ["does-not-exist"]

    assert issue_codes_and_paths(data) == {
        ("missing_dependency", "tasks[1].depends_on[0]")
    }


@pytest.mark.plan("A-05-AC1")
def test_invalid_depends_on_does_not_hide_a_task_from_its_dependents():
    data = make_spec()
    del data["tasks"][0]["depends_on"]

    assert issue_codes_and_paths(data) == {
        ("missing_field", "tasks[0].depends_on")
    }


@pytest.mark.plan("A-05-AC1")
def test_duplicate_dependencies_do_not_hide_a_dependency_cycle():
    data = make_spec()
    data["tasks"][0]["depends_on"] = ["B", "B"]

    assert issue_codes_and_paths(data) == {
        ("invalid_value", "tasks[0].depends_on"),
        ("dependency_cycle", "tasks[1].depends_on"),
    }


@pytest.mark.plan("A-05-AC1")
def test_invalid_dependency_does_not_hide_other_missing_dependencies_or_cycles():
    data = make_spec()
    data["tasks"][0]["depends_on"] = ["nope", "bad id", "A"]

    issues = validate_spec(data)

    assert {(issue.code, issue.path) for issue in issues} == {
        ("missing_dependency", "tasks[0].depends_on[0]"),
        ("invalid_value", "tasks[0].depends_on[1]"),
        ("dependency_cycle", "tasks[0].depends_on"),
    }
    assert next(issue for issue in issues if issue.code == "dependency_cycle").cycle == [
        "A",
        "A",
    ]


@pytest.mark.plan("A-05-AC1")
def test_duplicate_id_is_reported_even_when_depends_on_is_invalid():
    data = make_spec()
    data["tasks"][1]["id"] = "A"
    del data["tasks"][1]["depends_on"]

    assert issue_codes_and_paths(data) == {
        ("duplicate_task_id", "tasks[1].id"),
        ("missing_field", "tasks[1].depends_on"),
    }


@pytest.mark.plan("A-05-AC1")
def test_dependency_cycle_reports_the_complete_cycle():
    data = make_spec()
    data["tasks"][0]["depends_on"] = ["B"]

    issues = validate_spec(data)

    assert len(issues) == 1
    assert issues[0].code == "dependency_cycle"
    assert issues[0].cycle == ["A", "B", "A"]
    assert issues[0].to_dict()["cycle"] == ["A", "B", "A"]


@pytest.mark.plan("A-05-AC1")
def test_self_dependency_is_a_cycle():
    data = make_spec()
    data["tasks"][0]["depends_on"] = ["A"]

    issues = validate_spec(data)

    assert len(issues) == 1
    assert issues[0].code == "dependency_cycle"
    assert issues[0].cycle == ["A", "A"]


@pytest.mark.plan("A-05-AC1")
def test_all_issues_are_returned_in_path_order():
    data = make_spec()
    del data["requirement"]["goal"]
    data["tasks"][1]["depends_on"] = ["missing"]
    data["tasks"][0]["size_class"] = "invalid"

    issues = validate_spec(data)

    assert [issue.path for issue in issues] == [
        "requirement.goal",
        "tasks[0].size_class",
        "tasks[1].depends_on[0]",
    ]


def test_check_spec_normalizes_tasks_and_computes_hashes(tmp_path):
    data = make_spec()
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    spec = check_spec(path)

    assert spec.path == path
    assert spec.requirement == data["requirement"]
    assert spec.tasks[0]["interface_contract"] is None
    assert spec.requirement_hash == requirement_hash(data["requirement"])
    assert spec.task_hashes == {
        "A": task_hash(spec.tasks[0]),
        "B": task_hash(spec.tasks[1]),
    }
    assert spec.order == ["A", "B"]
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in spec.task_hashes.values())


def test_check_spec_raises_all_structured_issues(tmp_path):
    data = make_spec()
    del data["requirement"]["goal"]
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        check_spec(path)

    assert caught.value.code == "spec_invalid"
    assert caught.value.details == {
        "issues": [
            {
                "code": "missing_field",
                "path": "requirement.goal",
                "message": "缺少必填字段：goal",
            }
        ]
    }


def test_load_spec_file_reports_a_missing_file(tmp_path):
    with pytest.raises(AgentsCompareError) as caught:
        load_spec_file(tmp_path / "missing.yaml")

    assert caught.value.code == "spec_not_found"


def test_load_spec_file_reports_a_directory_as_a_parse_error(tmp_path):
    with pytest.raises(AgentsCompareError) as caught:
        load_spec_file(tmp_path)

    assert caught.value.code == "spec_invalid"
    assert caught.value.details["issues"][0]["code"] == "parse_error"


@pytest.mark.parametrize("content", ["tasks: [", "- not-a-mapping"])
def test_load_spec_file_reports_parse_errors(tmp_path, content):
    path = tmp_path / "spec.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        load_spec_file(path)

    assert caught.value.code == "spec_invalid"
    assert caught.value.details["issues"][0]["code"] == "parse_error"


@pytest.mark.plan("A-05-AC1")
@pytest.mark.parametrize(
    "content",
    [
        "requirement:\n  title: 2024-13-01\n",
        "requirement:\n  title: " + "9" * 5000 + "\n",
        "requirement:\n  title: !!int abc\n",
        "requirement:\n  title: !!bool abc\n",
        "[" * 3000 + "]" * 3000,
    ],
    ids=["invalid-date", "oversized-integer", "invalid-int", "invalid-bool", "deep-nesting"],
)
def test_yaml_constructor_failures_are_single_line_parse_errors(tmp_path, content):
    path = tmp_path / "spec.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        check_spec(path)

    assert caught.value.code == "spec_invalid"
    assert len(caught.value.details["issues"]) == 1
    issue = caught.value.details["issues"][0]
    assert issue["code"] == "parse_error"
    assert issue["path"] == "$"
    assert "\n" not in issue["message"]


@pytest.mark.plan("A-05-AC1")
def test_self_referential_yaml_alias_is_a_parse_error(tmp_path):
    path = tmp_path / "spec.yaml"
    path.write_text("loop: &a [*a]\n", encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        check_spec(path)

    assert caught.value.code == "spec_invalid"
    assert caught.value.details["issues"][0]["code"] == "parse_error"


@pytest.mark.plan("A-05-AC1")
def test_duplicate_yaml_mapping_keys_are_a_parse_error(tmp_path):
    path = tmp_path / "spec.yaml"
    path.write_text("requirement:\n  goal: first\n  goal: second\n", encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        check_spec(path)

    assert caught.value.code == "spec_invalid"
    issue = caught.value.details["issues"][0]
    assert issue["code"] == "parse_error"
    assert "duplicate key" in issue["message"]


@pytest.mark.plan("A-05-AC1")
def test_direct_cyclic_data_is_an_invalid_value():
    data = make_spec()
    loop = []
    loop.append(loop)
    data["tasks"][0]["verification"]["loop"] = loop

    assert issue_codes_and_paths(data) == {
        ("invalid_value", "tasks[0].verification.loop[0]")
    }


@pytest.mark.plan("A-05-AC1")
def test_surrogate_string_is_an_invalid_value_instead_of_a_hash_error(tmp_path):
    data = make_spec()
    data["requirement"]["title"] = "\ud800"
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        check_spec(path)

    assert caught.value.code == "spec_invalid"
    assert [(issue["code"], issue["path"]) for issue in caught.value.details["issues"]] == [
        ("invalid_value", "requirement.title")
    ]


@pytest.mark.plan("A-05-AC1")
def test_surrogate_object_key_has_an_encodable_issue_path(tmp_path):
    data = make_spec()
    data["tasks"][0]["verification"]["\ud800"] = "bad"
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        check_spec(path)

    assert caught.value.code == "spec_invalid"
    assert [(issue["code"], issue["path"]) for issue in caught.value.details["issues"]] == [
        ("invalid_value", "tasks[0].verification.\\ud800")
    ]
    json.dumps(caught.value.details, ensure_ascii=False).encode("utf-8")


def changed_value(value):
    if isinstance(value, bool):
        return not value
    if isinstance(value, str):
        return value + "-changed"
    if isinstance(value, list):
        return [*value, "changed"]
    if isinstance(value, dict):
        return {**value, "changed": True}
    if value is None:
        return "contract"
    raise AssertionError(f"Unsupported test value: {value!r}")


@pytest.mark.parametrize(
    "field", ["id", "project_id", "title", "goal", "non_goals", "acceptance", "constraints"]
)
def test_requirement_hash_changes_for_every_content_field(field):
    requirement = make_spec()["requirement"]
    changed = copy.deepcopy(requirement)
    changed[field] = changed_value(changed[field])

    assert requirement_hash(changed) != requirement_hash(requirement)


def test_requirement_hash_ignores_version():
    requirement = make_spec()["requirement"]
    changed = {**requirement, "version": 99}

    assert requirement_hash(changed) == requirement_hash(requirement)


@pytest.mark.parametrize(
    "field",
    [
        "id",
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
    ],
)
def test_task_hash_changes_for_every_content_field(field):
    task = {**make_spec()["tasks"][0], "interface_contract": None}
    changed = copy.deepcopy(task)
    changed[field] = changed_value(changed[field])

    assert task_hash(changed) != task_hash(task)


def test_task_hash_ignores_version_status_and_missing_null_contract():
    task = make_spec()["tasks"][0]
    changed = {**task, "version": 99, "status": "ready", "interface_contract": None}

    assert task_hash(changed) == task_hash(task)


def test_topological_order_uses_file_order_within_dependency_levels(tmp_path):
    data = make_spec()
    data["tasks"][1]["depends_on"] = []
    data["tasks"].reverse()
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    assert check_spec(path).order == ["B", "A"]


def test_deep_dependency_chain_does_not_hit_recursion_limit(tmp_path):
    data = make_spec()
    template = data["tasks"][0]
    data["tasks"] = []
    for index in range(1501):
        task = copy.deepcopy(template)
        task["id"] = f"T{index:04d}"
        task["depends_on"] = [] if index == 0 else [f"T{index - 1:04d}"]
        data["tasks"].append(task)
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    spec = check_spec(path)

    assert spec.order == [f"T{index:04d}" for index in range(1501)]


def test_spec_issue_omits_an_absent_cycle():
    assert SpecIssue("invalid_value", "tasks[0].id", "invalid").to_dict() == {
        "code": "invalid_value",
        "path": "tasks[0].id",
        "message": "invalid",
    }


@pytest.mark.parametrize("json_mode", [True, False])
def test_main_prints_error_details(monkeypatch, capsys, json_mode):
    details = {
        "issues": [
            {"code": "missing_field", "path": "requirement.goal", "message": "缺少目标"}
        ]
    }

    def fail_validation():
        raise AgentsCompareError("spec_invalid", "规格校验失败", details)

    monkeypatch.setattr(cli.paths, "workspace_root", fail_validation)
    argv = ["agentscompare", "--json", "paths"] if json_mode else ["agentscompare", "paths"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as caught:
        cli.main()

    captured = capsys.readouterr()
    assert caught.value.code == 1
    if json_mode:
        assert json.loads(captured.out) == {
            "ok": False,
            "error": {"code": "spec_invalid", "message": "规格校验失败", "details": details},
        }
        assert captured.err == ""
    else:
        assert captured.out == ""
        assert captured.err == (
            "错误 [spec_invalid]: 规格校验失败\n  - requirement.goal: 缺少目标\n"
        )


def test_error_without_details_keeps_the_existing_json_shape(capsys):
    emit_error("example_error", "example message")

    assert capsys.readouterr().out == (
        '{"ok": false, "error": {"code": "example_error", "message": "example message"}}\n'
    )
    assert AgentsCompareError("example_error", "example message").details is None
