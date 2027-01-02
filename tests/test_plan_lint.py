import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = ROOT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
import plan_lint  # noqa: E402
import sync_plan_issues  # noqa: E402
from check_policy_gate import BUDGET_KEYWORDS  # noqa: E402

AC_TEXT = "完成实现并运行全部离线测试，确认结果稳定且符合设计预期"


def make_item(
    item_id="A-01",
    *,
    dependencies="无",
    content=None,
    path=None,
    whitelist=None,
    acceptance=None,
    manual_label="否",
):
    path = path or f"src/{item_id.lower().replace('-', '_')}.py"
    if content is None:
        content = (
            f"在 {path} 中实现可复用的计划检查逻辑，并补充充分的离线测试，"
            "覆盖正常输入与各种异常边界。"
        )
    if whitelist is None:
        whitelist = f"`{path}`"
    if acceptance is None:
        acceptance = [(f"{item_id}-AC1", AC_TEXT)]
    lines = [
        f"### {item_id} 示例任务",
        "- **规模**：S",
        f"- **分支**：`plan/{item_id.lower()}`",
        f"- **依赖**：{dependencies}",
        "- **覆盖**：tests/test_example.py",
        f"- **内容**：{content}",
        f"- **文件白名单**：{whitelist}",
        f"- **需人工策略标签**：{manual_label}",
        "- **验收**：",
    ]
    lines.extend(f"  - {ac_id}：{text}" for ac_id, text in acceptance)
    return "\n".join(lines)


def lint_items(tmp_path, *items, strict=False):
    plan = tmp_path / "plan.md"
    plan.write_text("# 测试计划\n\n" + "\n\n".join(items) + "\n", encoding="utf-8")
    return plan_lint.lint_plan(plan, strict=strict)


def with_code(findings, code):
    return [finding for finding in findings if finding.code == code]


def assert_code(findings, code, severity):
    matched = with_code(findings, code)
    assert matched, f"expected {code}, got {[(f.code, f.severity) for f in findings]}"
    assert {finding.severity for finding in matched} == {severity}


@pytest.mark.parametrize("strict", [False, True])
def test_valid_item_has_no_findings(tmp_path, strict):
    findings = lint_items(tmp_path, make_item(), strict=strict)

    assert findings == []


def test_parse_error_for_unreadable_plan(tmp_path):
    findings = plan_lint.lint_plan(tmp_path / "missing.md")

    assert_code(findings, "parse_error", "error")
    assert findings[0].item == "PLAN"


def test_no_items_for_plan_without_task_sections(tmp_path):
    plan = tmp_path / "empty.md"
    plan.write_text("# 只有标题\n\n没有任务小节。\n", encoding="utf-8")

    findings = plan_lint.lint_plan(plan)

    assert_code(findings, "no_items", "error")
    assert findings[0].item == "PLAN"


def test_duplicate_item_id_is_an_error(tmp_path):
    findings = lint_items(tmp_path, make_item("A-01"), make_item("A-01"))

    assert_code(findings, "dup_item_id", "error")


@pytest.mark.parametrize("field", ["规模", "分支", "依赖", "内容"])
def test_missing_required_fields_are_errors(tmp_path, field):
    item = "\n".join(
        line for line in make_item().splitlines() if not line.startswith(f"- **{field}**")
    )

    findings = lint_items(tmp_path, item)

    assert_code(findings, "missing_field", "error")


def test_empty_acceptance_list_is_an_error(tmp_path):
    findings = lint_items(tmp_path, make_item(acceptance=[]))

    assert_code(findings, "missing_field", "error")


def test_empty_acceptance_field_with_indented_ac_is_valid(tmp_path):
    findings = lint_items(tmp_path, make_item())

    assert not with_code(findings, "missing_field")
    assert not with_code(findings, "ac_outside_acceptance")


def test_strict_mode_requires_nonempty_whitelist(tmp_path):
    item = make_item(whitelist="")

    standard = lint_items(tmp_path, item)
    strict = lint_items(tmp_path, item, strict=True)

    assert not with_code(standard, "missing_field")
    assert_code(strict, "missing_field", "error")


def test_short_content_is_an_error(tmp_path):
    findings = lint_items(tmp_path, make_item(content="内容过短。"))

    assert_code(findings, "content_too_short", "error")


@pytest.mark.parametrize(
    "acceptance",
    [
        [("B-01-AC1", AC_TEXT)],
        [("A-01-AC1", AC_TEXT), ("A-01-AC1", "另一个验收文本长度也足够覆盖重复编号")],
        [("A-01-AC1", "太短")],
    ],
    ids=["wrong_task_prefix", "duplicate_id", "short_text"],
)
def test_invalid_acceptance_checks_are_errors(tmp_path, acceptance):
    findings = lint_items(tmp_path, make_item(acceptance=acceptance))

    assert_code(findings, "ac_id_invalid", "error")


@pytest.mark.parametrize("token", ["P-01", "D-01"])
def test_external_dependency_ids_only_warn(tmp_path, token):
    findings = lint_items(tmp_path, make_item(dependencies=token))

    assert_code(findings, "dep_external_token", "warning")
    assert not [finding for finding in findings if finding.severity == "error"]
    assert not with_code(findings, "dep_unknown_item")


def test_self_dependency_is_a_graph_error(tmp_path):
    findings = lint_items(tmp_path, make_item("A-01", dependencies="A-01"))

    assert_code(findings, "dep_graph_error", "error")


def test_dependency_cycle_is_an_error_and_terminates(tmp_path):
    findings = lint_items(
        tmp_path,
        make_item("A-01", dependencies="B-02"),
        make_item("B-02", dependencies="A-01"),
    )

    assert_code(findings, "dep_graph_error", "error")


@pytest.mark.parametrize(
    "dependencies",
    [
        "A-01 至 Z-99",
        "B-02 至 A-01",
        "A-01 至 A-01、A-01 至 B-02",
    ],
    ids=["unknown_endpoint", "reversed", "multiple_ranges"],
)
def test_invalid_dependency_ranges_are_errors(tmp_path, dependencies):
    findings = lint_items(
        tmp_path,
        make_item("A-01"),
        make_item("B-02"),
        make_item("C-03", dependencies=dependencies),
    )

    assert_code(findings, "dep_graph_error", "error")


def test_valid_dependency_range_has_no_graph_error(tmp_path):
    findings = lint_items(
        tmp_path,
        make_item("A-01"),
        make_item("B-02"),
        make_item("C-03", dependencies="A-01 至 B-02"),
    )

    assert not with_code(findings, "dep_graph_error")


@pytest.mark.parametrize(("strict", "severity"), [(False, "warning"), (True, "error")])
def test_unknown_task_dependency_severity(tmp_path, strict, severity):
    findings = lint_items(tmp_path, make_item(dependencies="A-99"), strict=strict)

    assert_code(findings, "dep_unknown_item", severity)


def test_known_task_dependency_is_not_unknown(tmp_path):
    findings = lint_items(
        tmp_path,
        make_item("A-01"),
        make_item("B-02", dependencies="A-01"),
    )

    assert not with_code(findings, "dep_unknown_item")


@pytest.mark.parametrize(
    "whitelist",
    ["src/a_01.py", "`src/a_01.py` 自由说明"],
    ids=["without_backticks", "mixed_prose"],
)
def test_invalid_whitelist_format_is_an_error(tmp_path, whitelist):
    findings = lint_items(tmp_path, make_item(whitelist=whitelist))

    assert_code(findings, "invalid_whitelist", "error")


@pytest.mark.parametrize(
    "whitelist",
    ["``", "`/tmp/x.py`", "`src/../x.py`", "`src/*.py`", "`src/?.py`", "`src/`", "`.`"],
    ids=["empty", "absolute", "parent", "star", "question", "directory", "normalized_dot"],
)
def test_invalid_whitelist_paths_are_errors(tmp_path, whitelist):
    findings = lint_items(tmp_path, make_item(whitelist=whitelist))

    assert_code(findings, "invalid_whitelist_path", "error")


@pytest.mark.parametrize("path", [".github/./workflows/x", "./pyproject.toml"])
def test_normalized_protected_paths_require_manual_label(tmp_path, path):
    findings = lint_items(tmp_path, make_item(whitelist=f"`{path}`"))

    assert_code(findings, "protected_file_without_label", "error")


def test_protected_path_with_manual_label_is_allowed(tmp_path):
    findings = lint_items(
        tmp_path,
        make_item(whitelist="`./pyproject.toml`", manual_label="是"),
    )

    assert not with_code(findings, "protected_file_without_label")


def test_whitelist_path_missing_from_content_warns(tmp_path):
    findings = lint_items(tmp_path, make_item(whitelist="`src/not_mentioned.py`"))

    assert_code(findings, "whitelist_not_in_content", "warning")


def test_whitelist_path_mentioned_in_content_does_not_warn(tmp_path):
    findings = lint_items(tmp_path, make_item())

    assert not with_code(findings, "whitelist_not_in_content")


def test_directly_dependent_tasks_sharing_a_file_only_warn(tmp_path):
    findings = lint_items(
        tmp_path,
        make_item("A-01", path="src/shared.py"),
        make_item("B-02", path="src/shared.py", dependencies="A-01"),
    )

    assert_code(findings, "file_overlap", "warning")
    assert not [finding for finding in findings if finding.severity == "error"]


def test_transitively_dependent_tasks_sharing_a_file_only_warn(tmp_path):
    findings = lint_items(
        tmp_path,
        make_item("A-01", path="src/shared.py"),
        make_item("B-02", dependencies="A-01"),
        make_item("C-03", path="src/shared.py", dependencies="B-02"),
    )

    assert_code(findings, "file_overlap", "warning")
    assert not [finding for finding in findings if finding.severity == "error"]


def test_parallel_tasks_sharing_a_file_are_an_error(tmp_path):
    findings = lint_items(
        tmp_path,
        make_item("A-01", path="src/shared.py"),
        make_item("B-02", path="src/shared.py"),
    )

    assert_code(findings, "file_overlap", "error")
    assert with_code(findings, "file_overlap")[0].item == "B-02"


@pytest.mark.parametrize("location", ["content", "acceptance"])
def test_gate_keyword_in_content_or_acceptance_is_an_error(tmp_path, location):
    keyword = BUDGET_KEYWORDS[0]
    kwargs = {}
    if location == "content":
        kwargs["content"] = (
            f"在 src/a_01.py 中处理 {keyword} 场景，并补充完整离线验证，"
            "确保异常路径也能够稳定返回预期结果。"
        )
    else:
        kwargs["acceptance"] = [("A-01-AC1", f"验证 {keyword} 场景能够被正确识别并稳定处理")]

    findings = lint_items(tmp_path, make_item(**kwargs))

    assert_code(findings, "gate_keyword_in_spec", "error")


@pytest.mark.parametrize("location", ["content", "acceptance"])
def test_manual_label_allows_gate_keyword(tmp_path, location):
    keyword = BUDGET_KEYWORDS[0]
    kwargs = {"manual_label": "是"}
    if location == "content":
        kwargs["content"] = (
            f"在 src/a_01.py 中处理 {keyword} 场景，并补充完整离线验证，"
            "确保异常路径也能够稳定返回预期结果。"
        )
    else:
        kwargs["acceptance"] = [("A-01-AC1", f"验证 {keyword} 场景能够被正确识别并稳定处理")]

    findings = lint_items(tmp_path, make_item(**kwargs))

    assert not with_code(findings, "gate_keyword_in_spec")


def test_duplicate_content_field_is_an_error(tmp_path):
    duplicate = (
        "- **内容**：在 src/a_01.py 中继续补充足够详细的实现说明，"
        "确保这个重复字段本身不会触发内容长度错误。"
    )
    item = make_item().replace("- **验收**：", duplicate + "\n- **验收**：")

    findings = lint_items(tmp_path, item)

    assert_code(findings, "dup_field", "error")


def test_half_width_colon_field_is_an_error(tmp_path):
    item = make_item().replace("- **覆盖**：", "- **覆盖**: ", 1)

    findings = lint_items(tmp_path, item)

    assert_code(findings, "malformed_field_line", "error")


def test_acceptance_check_after_another_field_is_an_error(tmp_path):
    lines = make_item().splitlines()
    branch_index = next(
        index for index, line in enumerate(lines) if line.startswith("- **分支**")
    )
    lines.insert(branch_index + 1, f"  - A-01-AC2：{AC_TEXT}")

    findings = lint_items(tmp_path, "\n".join(lines))

    assert_code(findings, "ac_outside_acceptance", "error")


@pytest.mark.parametrize(("strict", "severity"), [(False, "warning"), (True, "error")])
def test_unknown_field_severity(tmp_path, strict, severity):
    item = make_item().replace("- **验收**：", "- **备注**：额外说明\n- **验收**：")

    findings = lint_items(tmp_path, item, strict=strict)

    assert_code(findings, "unknown_field", severity)


@pytest.mark.parametrize(("strict", "severity"), [(False, "warning"), (True, "error")])
def test_unconsumed_line_severity(tmp_path, strict, severity):
    item = make_item().replace(
        "- **验收**：", "这是一行不会被解析器保留的普通说明文字\n- **验收**："
    )

    findings = lint_items(tmp_path, item, strict=strict)

    assert_code(findings, "unconsumed_line", severity)


@pytest.mark.parametrize(("strict", "severity"), [(False, "warning"), (True, "error")])
def test_undefined_external_reference_severity(tmp_path, strict, severity):
    content = (
        "在 src/a_01.py 中按 D8.3 执行完整实现，并补充足够的离线测试，"
        "验证所有正常路径和异常路径都符合预期。"
    )

    findings = lint_items(tmp_path, make_item(content=content), strict=strict)

    assert_code(findings, "dangling_external_ref", severity)


@pytest.mark.parametrize(
    "definition",
    ["D8.3：具体规则说明", "D8.3: 具体规则说明", "D8.3（具体规则说明）"],
)
def test_defined_external_reference_is_accepted(tmp_path, definition):
    content = (
        f"在 src/a_01.py 中执行 {definition}，并补充足够的离线测试，"
        "验证所有正常路径和异常路径都符合预期。"
    )

    findings = lint_items(tmp_path, make_item(content=content), strict=True)

    assert not with_code(findings, "dangling_external_ref")


@pytest.mark.parametrize(
    "phrase", ["见前言", "见附录", "见全局", "参见前言", "参见附录", "参见全局"]
)
def test_external_reference_phrases_warn(tmp_path, phrase):
    content = (
        f"在 src/a_01.py 中实现完整逻辑，详细规则{phrase}，并补充足够的离线测试，"
        "验证所有正常路径和异常路径都符合预期。"
    )

    findings = lint_items(tmp_path, make_item(content=content))

    assert_code(findings, "dangling_external_ref", "warning")


def test_phase_a_has_no_standard_mode_errors(monkeypatch):
    monkeypatch.chdir(ROOT)

    findings = plan_lint.lint_plan(Path("control/plans/phase-a.md"))

    assert not [finding for finding in findings if finding.severity == "error"]


def test_cli_runs_phase_a_without_circular_import():
    result = subprocess.run(
        [sys.executable, "scripts/plan_lint.py", "control/plans/phase-a.md"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.startswith("plan_lint: 0 error(s), ")


def write_sync_plan(tmp_path):
    plan = tmp_path / "control" / "plans" / "t.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(make_item(content="内容过短。") + "\n", encoding="utf-8")
    return plan


def test_sync_lint_blocks_before_github_or_subprocess(tmp_path, monkeypatch):
    plan = write_sync_plan(tmp_path)
    github_calls = []
    subprocess_calls = []

    class ForbiddenGitHub:
        def __init__(self, dry_run):
            github_calls.append(dry_run)
            raise AssertionError("GitHub must not be instantiated")

    def forbidden_subprocess(*args, **kwargs):
        subprocess_calls.append((args, kwargs))
        raise AssertionError("subprocess.run must not be called")

    monkeypatch.setattr(sync_plan_issues, "ROOT", tmp_path)
    monkeypatch.setattr(sync_plan_issues, "GitHub", ForbiddenGitHub)
    monkeypatch.setattr(subprocess, "run", forbidden_subprocess)
    monkeypatch.setattr(sys, "argv", ["sync_plan_issues.py", "--plan", str(plan)])

    assert sync_plan_issues.main() == 1
    assert github_calls == []
    assert subprocess_calls == []


def test_sync_no_plan_lint_skips_gate_and_reaches_github(tmp_path, monkeypatch):
    plan = write_sync_plan(tmp_path)
    github_calls = []
    subprocess_calls = []

    class FakeGitHub:
        def __init__(self, dry_run):
            github_calls.append(dry_run)

    class StopSync(Exception):
        pass

    def stop_after_github(gh, title):
        raise StopSync

    def forbidden_subprocess(*args, **kwargs):
        subprocess_calls.append((args, kwargs))
        raise AssertionError("subprocess.run must not be called")

    monkeypatch.setattr(sync_plan_issues, "ROOT", tmp_path)
    monkeypatch.setattr(sync_plan_issues, "GitHub", FakeGitHub)
    monkeypatch.setattr(sync_plan_issues, "ensure_milestone", stop_after_github)
    monkeypatch.setattr(subprocess, "run", forbidden_subprocess)
    monkeypatch.setattr(
        sys,
        "argv",
        ["sync_plan_issues.py", "--plan", str(plan), "--no-plan-lint"],
    )

    with pytest.raises(StopSync):
        sync_plan_issues.main()

    assert github_calls == [False]
    assert subprocess_calls == []
