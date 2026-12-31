from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from agentscompare.errors import AgentsCompareError

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TASK_HASH_KEYS = (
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
)


class _SpecLoader(yaml.SafeLoader):
    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise yaml.constructor.ConstructorError(
                None, None, "不支持 YAML 别名", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                ) from exc
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key: {key}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


@dataclass(frozen=True)
class SpecIssue:
    code: str
    path: str
    message: str
    cycle: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "code": self.code,
            "path": self.path,
            "message": self.message,
        }
        if self.cycle is not None:
            result["cycle"] = self.cycle
        return result


@dataclass(frozen=True)
class ValidatedSpec:
    path: Path
    requirement: dict[str, Any]
    tasks: list[dict[str, Any]]
    requirement_hash: str
    task_hashes: dict[str, str]
    order: list[str]


def _is_integer(_checker: Any, instance: Any) -> bool:
    return isinstance(instance, int) and not isinstance(instance, bool)


@lru_cache(maxsize=1)
def _validator() -> jsonschema.Draft202012Validator:
    schema_path = resources.files("agentscompare.specs").joinpath(
        "schema/requirement-spec.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    type_checker = jsonschema.Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", _is_integer
    )
    validator_class = jsonschema.validators.extend(
        jsonschema.Draft202012Validator, type_checker=type_checker
    )
    return validator_class(schema)


def _safe_text(value: Any) -> str:
    return str(value).encode("utf-8", errors="backslashreplace").decode("utf-8")


def _parse_error(path: Path, exc: BaseException) -> AgentsCompareError:
    message = _safe_text(" ".join(str(exc).split()))
    return AgentsCompareError(
        "spec_invalid",
        f"无法解析规格文件：{path}",
        {"issues": [{"code": "parse_error", "path": "$", "message": message}]},
    )


def load_spec_file(path: Path) -> Any:
    spec_path = Path(path)
    try:
        text = spec_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise AgentsCompareError("spec_not_found", f"规格文件不存在：{spec_path}") from exc
    except (UnicodeDecodeError, OSError) as exc:
        raise _parse_error(spec_path, exc) from exc

    try:
        data = yaml.load(text, Loader=_SpecLoader)
    except (
        yaml.YAMLError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise _parse_error(spec_path, exc) from exc
    if not isinstance(data, Mapping):
        issue = SpecIssue("parse_error", "$", "规格文件顶层必须是对象")
        raise AgentsCompareError(
            "spec_invalid",
            f"无法解析规格文件：{spec_path}",
            {"issues": [issue.to_dict()]},
        )
    return data


def validate_spec(data: Any) -> list[SpecIssue]:
    if not isinstance(data, Mapping):
        return [SpecIssue("parse_error", "$", "规格文件顶层必须是对象")]

    issues = [
        issue
        for error in _validator().iter_errors(data)
        for issue in _issues_from_schema_error(error)
    ]
    issues.extend(_json_compatibility_issues(data))
    issues.extend(_dependency_issues(data))
    unique_issues = {
        (issue.code, issue.path, tuple(issue.cycle or [])): issue for issue in issues
    }
    return sorted(unique_issues.values(), key=lambda issue: issue.path)


def check_spec(path: Path) -> ValidatedSpec:
    spec_path = Path(path)
    data = load_spec_file(spec_path)
    issues = validate_spec(data)
    if issues:
        raise AgentsCompareError(
            "spec_invalid",
            f"规格校验失败，共 {len(issues)} 个问题",
            {"issues": [issue.to_dict() for issue in issues]},
        )

    requirement = dict(data["requirement"])
    tasks = []
    for task in data["tasks"]:
        normalized = dict(task)
        normalized.setdefault("interface_contract", None)
        tasks.append(normalized)
    return ValidatedSpec(
        path=spec_path,
        requirement=requirement,
        tasks=tasks,
        requirement_hash=requirement_hash(requirement),
        task_hashes={task["id"]: task_hash(task) for task in tasks},
        order=_topological_order(tasks),
    )


def requirement_hash(req: Mapping) -> str:
    content = {key: value for key, value in req.items() if key != "version"}
    return _content_hash(content)


def task_hash(task: Mapping) -> str:
    content = {key: task.get(key) for key in _TASK_HASH_KEYS}
    return _content_hash(content)


def _content_hash(content: Mapping) -> str:
    serialized = json.dumps(
        content, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _format_path(parts: Iterator[Any]) -> str:
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        elif path:
            path += f".{part}"
        else:
            path = str(part)
    return path or "$"


def _child_path(parent: str, field: Any) -> str:
    field_text = _safe_text(field)
    return f"{parent}.{field_text}" if parent != "$" else field_text


def _json_compatibility_issues(data: Mapping) -> list[SpecIssue]:
    issues: list[SpecIssue] = []
    pending = [(data, "$", False)]
    active_containers: set[int] = set()
    while pending:
        value, path, leaving = pending.pop()
        if leaving:
            active_containers.remove(id(value))
            continue
        if isinstance(value, (dict, list)):
            identity = id(value)
            if identity in active_containers:
                issues.append(SpecIssue("invalid_value", path, "结构不能包含循环引用"))
                continue
            active_containers.add(identity)
            pending.append((value, path, True))
            if isinstance(value, dict):
                for key, child in value.items():
                    child_path = _child_path(path, key)
                    if not isinstance(key, str):
                        issues.append(
                            SpecIssue("invalid_value", child_path, "对象的键必须是字符串")
                        )
                    else:
                        try:
                            key.encode("utf-8")
                        except UnicodeEncodeError:
                            issues.append(
                                SpecIssue(
                                    "invalid_value", child_path, "字符串必须能编码为 UTF-8"
                                )
                            )
                    pending.append((child, child_path, False))
            else:
                pending.extend(
                    (child, f"{path}[{index}]", False)
                    for index, child in enumerate(value)
                )
        elif isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                issues.append(SpecIssue("invalid_value", path, "字符串必须能编码为 UTF-8"))
        elif isinstance(value, float) and not math.isfinite(value):
            issues.append(SpecIssue("invalid_value", path, "数值必须是有限数"))
        elif value is not None and not isinstance(value, (int, float, bool)):
            issues.append(
                SpecIssue(
                    "invalid_value",
                    path,
                    f"值必须是 JSON 兼容类型，实际为 {type(value).__name__}",
                )
            )
    return issues


def _issues_from_schema_error(error: jsonschema.ValidationError) -> list[SpecIssue]:
    path = _format_path(iter(error.absolute_path))
    if error.validator == "required":
        issues = []
        missing_fields = [field for field in error.validator_value if field not in error.instance]
        for field in missing_fields:
            field_path = _child_path(path, field)
            code = "missing_field"
            if field == "interface_contract" and error.instance.get("comparison_grade") is True:
                code = "missing_interface_contract"
            issues.append(SpecIssue(code, field_path, f"缺少必填字段：{field}"))
        return issues

    if error.validator == "additionalProperties":
        known_fields = set(error.schema.get("properties", {}))
        unknown_fields = [field for field in error.instance if field not in known_fields]
        return [
            SpecIssue(
                "unknown_field", _child_path(path, field), f"未知字段：{_safe_text(field)}"
            )
            for field in unknown_fields
        ]

    return [SpecIssue("invalid_value", path, error.message)]


def _valid_task_id(task: Any) -> bool:
    if not isinstance(task, Mapping):
        return False
    task_id = task.get("id")
    return isinstance(task_id, str) and _ID_PATTERN.fullmatch(task_id) is not None


def _valid_dependency_entries(task: Mapping) -> list[tuple[int, str]]:
    dependencies = task.get("depends_on")
    if not isinstance(dependencies, list):
        return []
    return [
        (index, dependency)
        for index, dependency in enumerate(dependencies)
        if isinstance(dependency, str) and _ID_PATTERN.fullmatch(dependency) is not None
    ]


def _dependency_issues(data: Mapping) -> list[SpecIssue]:
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list):
        return []

    indexed_tasks = [
        (index, task) for index, task in enumerate(raw_tasks) if _valid_task_id(task)
    ]
    tasks_by_id: dict[str, tuple[int, Mapping]] = {}
    issues: list[SpecIssue] = []
    for index, task in indexed_tasks:
        task_id = task["id"]
        if task_id in tasks_by_id:
            issues.append(
                SpecIssue("duplicate_task_id", f"tasks[{index}].id", f"Task id 重复：{task_id}")
            )
        else:
            tasks_by_id[task_id] = (index, task)

    for index, task in indexed_tasks:
        for dependency_index, dependency in _valid_dependency_entries(task):
            if dependency not in tasks_by_id:
                issues.append(
                    SpecIssue(
                        "missing_dependency",
                        f"tasks[{index}].depends_on[{dependency_index}]",
                        f"依赖的 Task 不存在：{dependency}",
                    )
                )

    graph = {
        task_id: [
            dependency
            for _, dependency in _valid_dependency_entries(task)
            if dependency in tasks_by_id
        ]
        for task_id, (_, task) in tasks_by_id.items()
    }
    issues.extend(_cycle_issues(graph, tasks_by_id))
    return issues


def _cycle_key(cycle: list[str]) -> tuple[str, ...]:
    nodes = cycle[:-1]
    rotations = [tuple(nodes[index:] + nodes[:index]) for index in range(len(nodes))]
    return min(rotations)


def _cycle_issues(
    graph: dict[str, list[str]], tasks_by_id: dict[str, tuple[int, Mapping]]
) -> list[SpecIssue]:
    state: dict[str, int] = {}
    stack: list[str] = []
    positions: dict[str, int] = {}
    reported: set[tuple[str, ...]] = set()
    issues: list[SpecIssue] = []

    for root in graph:
        if state.get(root, 0) != 0:
            continue
        state[root] = 1
        positions[root] = len(stack)
        stack.append(root)
        frames = [(root, 0)]
        while frames:
            task_id, dependency_index = frames[-1]
            dependencies = graph[task_id]
            if dependency_index == len(dependencies):
                frames.pop()
                stack.pop()
                del positions[task_id]
                state[task_id] = 2
                continue

            frames[-1] = (task_id, dependency_index + 1)
            dependency = dependencies[dependency_index]
            if state.get(dependency, 0) == 0:
                state[dependency] = 1
                positions[dependency] = len(stack)
                stack.append(dependency)
                frames.append((dependency, 0))
            elif state[dependency] == 1:
                cycle = stack[positions[dependency] :] + [dependency]
                key = _cycle_key(cycle)
                if key not in reported:
                    reported.add(key)
                    task_index = tasks_by_id[task_id][0]
                    issues.append(
                        SpecIssue(
                            "dependency_cycle",
                            f"tasks[{task_index}].depends_on",
                            "Task 依赖存在环：" + " -> ".join(cycle),
                            cycle,
                        )
                    )
    return issues


def _topological_order(tasks: list[dict[str, Any]]) -> list[str]:
    file_order = {task["id"]: index for index, task in enumerate(tasks)}
    remaining = {
        task["id"]: set(task["depends_on"])
        for task in tasks
    }
    order: list[str] = []
    while remaining:
        ready = [task_id for task_id, dependencies in remaining.items() if not dependencies]
        ready.sort(key=file_order.__getitem__)
        if not ready:
            raise ValueError("validated dependency graph unexpectedly contains a cycle")
        for task_id in ready:
            order.append(task_id)
            del remaining[task_id]
        for dependencies in remaining.values():
            dependencies.difference_update(ready)
    return order
