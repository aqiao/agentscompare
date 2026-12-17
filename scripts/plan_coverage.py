#!/usr/bin/env python3
"""检查开发计划的验收检查是否被覆盖（control/plans/phase-a.md 第 4.3 节）。

检查项：
1. 每个验收检查至少有一个带 @pytest.mark.plan("<ID>") 的测试，
   或在 control/plans/evidence/ 的某个文件中出现其 ID。
2. （--run-tests）带标记的测试全部通过。
3. 已关闭的细化项 Issue 与 main 上带 Plan-Item trailer 的提交一一对应。
   需要 gh 已登录；--no-github 跳过。
4. 第 7 节需求覆盖矩阵中的每条需求，至少被一个细化项的“覆盖”字段引用。

用法：
    uv run python scripts/plan_coverage.py --list          # 列出全部验收检查 ID
    uv run python scripts/plan_coverage.py                 # 检查全部细化项
    uv run python scripts/plan_coverage.py --item A-00 --run-tests

有错误时退出码为 1。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "control" / "plans" / "phase-a.md"
EVIDENCE_DIR = ROOT / "control" / "plans" / "evidence"
TESTS_DIR = ROOT / "tests"
REPO = "aqiao/agentscompare"
MAIN_BRANCH = "main"

ITEM_HEADING = re.compile(r"^### (?P<id>[A-Z]-\d{2}) (?P<title>.+)$")
FIELD_LINE = re.compile(r"^- \*\*(?P<key>[^*]+)\*\*：(?P<value>.*)$")
AC_LINE = re.compile(r"^[ ]+- (?P<id>[A-Z]-\d{2}-AC\d+)：(?P<text>.*)$")
ITEM_TABLE_ROW = re.compile(r"^\| (?P<id>[A-Z]-\d{2}) \|.*\| (?P<issue>#\d+)? \|$")
MATRIX_HEADING = "## 7. 需求覆盖矩阵"
REQ_ID = re.compile(r"(?:FR|NFR)-[A-Z]+-\d+")
MARKER = re.compile(r"""@pytest\.mark\.plan\(\s*["']([A-Z]-\d{2}-AC\d+)["']\s*\)""")
PLAN_TRAILER = re.compile(r"^Plan-Item: (A-\d{2})\s*$", re.MULTILINE)


@dataclass
class Item:
    id: str
    title: str
    issue: int | None = None
    fields: dict[str, str] = field(default_factory=dict)
    acs: list[tuple[str, str]] = field(default_factory=list)

    @property
    def coverage_requirements(self) -> set[str]:
        return set(expand_requirements(self.fields.get("覆盖", "")))


@dataclass
class MatrixRow:
    requirements: list[str]
    item_refs: list[str]
    line: str


def expand_requirements(text: str) -> list[str]:
    """提取需求 ID。“FR-TASK-001 至 FR-TASK-005”展开为中间全部编号。"""
    ids = REQ_ID.findall(text)
    if "至" in text and len(ids) == 2:
        prefix_a, num_a = ids[0].rsplit("-", 1)
        prefix_b, num_b = ids[1].rsplit("-", 1)
        if prefix_a == prefix_b:
            return [f"{prefix_a}-{n:03d}" for n in range(int(num_a), int(num_b) + 1)]
    return ids


def parse_plan(text: str) -> tuple[list[Item], list[MatrixRow]]:
    items: list[Item] = []
    issues: dict[str, int] = {}
    matrix: list[MatrixRow] = []
    current: Item | None = None
    in_acceptance = False
    in_matrix = False

    for line in text.splitlines():
        if line.startswith("## "):
            current = None
            in_acceptance = False
            in_matrix = line.strip() == MATRIX_HEADING
            continue

        if in_matrix:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) == 3 and REQ_ID.search(cells[0]):
                matrix.append(
                    MatrixRow(
                        requirements=expand_requirements(cells[0]),
                        item_refs=re.findall(r"A-\d{2}", cells[1]),
                        line=line,
                    )
                )
            continue

        row = ITEM_TABLE_ROW.match(line)
        if row and row["issue"]:
            issues[row["id"]] = int(row["issue"][1:])
            continue

        heading = ITEM_HEADING.match(line)
        if heading:
            current = Item(heading["id"], heading["title"].strip())
            items.append(current)
            in_acceptance = False
            continue

        if current is None:
            continue

        fld = FIELD_LINE.match(line)
        if fld:
            key = fld["key"].strip()
            current.fields[key] = fld["value"].strip()
            in_acceptance = key == "验收"
            continue

        ac = AC_LINE.match(line)
        if ac and in_acceptance:
            current.acs.append((ac["id"], ac["text"].strip()))

    for item in items:
        item.issue = issues.get(item.id)
    return items, matrix


def scan_markers() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted(TESTS_DIR.rglob("*.py")):
        for ac_id in MARKER.findall(path.read_text(encoding="utf-8")):
            found.setdefault(ac_id, []).append(str(path.relative_to(ROOT)))
    return found


def evidence_text() -> str:
    if not EVIDENCE_DIR.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(EVIDENCE_DIR.glob("*.md")))


def check_acceptance_coverage(items: list[Item], errors: list[str]) -> tuple[int, int]:
    markers = scan_markers()
    evidence = evidence_text()
    total = covered = 0
    for item in items:
        for ac_id, _ in item.acs:
            total += 1
            in_evidence = re.search(rf"\b{re.escape(ac_id)}\b", evidence) is not None
            if ac_id in markers or in_evidence:
                covered += 1
            else:
                errors.append(f"{ac_id} 没有带标记的测试，也没有证据记录")
    return total, covered


def check_requirement_matrix(items: list[Item], matrix: list[MatrixRow],
                             errors: list[str]) -> None:
    item_ids = {item.id for item in items}
    covered: set[str] = set()
    for item in items:
        covered |= item.coverage_requirements
    for row in matrix:
        for ref in row.item_refs:
            if ref not in item_ids:
                errors.append(f"需求矩阵引用了不存在的细化项 {ref}：{row.line.strip()}")
        for req in row.requirements:
            if req not in covered:
                errors.append(f"需求 {req} 没有任何细化项的“覆盖”字段引用")


def git_main_plan_items() -> set[str]:
    proc = subprocess.run(
        ["git", "log", MAIN_BRANCH, "--format=%B"],
        capture_output=True, text=True, cwd=ROOT, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"无法读取分支 {MAIN_BRANCH}")
    return set(PLAN_TRAILER.findall(proc.stdout))


def issue_state(number: int) -> str | None:
    proc = subprocess.run(
        ["gh", "issue", "view", str(number), "-R", REPO, "--json", "state", "--jq", ".state"],
        capture_output=True, text=True, cwd=ROOT, check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def check_issues_against_main(items: list[Item], errors: list[str], notes: list[str]) -> None:
    try:
        merged = git_main_plan_items()
    except RuntimeError as exc:
        errors.append(f"第 3 项检查失败：{exc}")
        return
    for item in items:
        if item.issue is None:
            notes.append(f"{item.id} 尚未创建 Issue，跳过第 3 项检查")
            continue
        state = issue_state(item.issue)
        if state is None:
            notes.append("无法通过 gh 访问 GitHub，已跳过第 3 项检查")
            return
        if state == "CLOSED" and item.id not in merged:
            errors.append(
                f"{item.id} 的 Issue #{item.issue} 已关闭，但 {MAIN_BRANCH} 上没有 "
                f"Plan-Item: {item.id} 的提交"
            )
        if state == "OPEN" and item.id in merged:
            errors.append(
                f"{item.id} 已有 Plan-Item 提交合并到 {MAIN_BRANCH}，但 Issue #{item.issue} 仍打开"
            )


def run_marked_tests(errors: list[str]) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-m", "plan"],
        cwd=ROOT, check=False,
    )
    if proc.returncode == 5:
        errors.append("没有收集到带 plan 标记的测试")
    elif proc.returncode != 0:
        errors.append("带 plan 标记的测试未全部通过")


def list_checks(items: list[Item]) -> int:
    for item in items:
        issue = f" (#{item.issue})" if item.issue else ""
        print(f"{item.id} {item.title}{issue}")
        for ac_id, text in item.acs:
            print(f"  {ac_id} {text}")
    print(f"共 {sum(len(i.acs) for i in items)} 项验收检查")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查开发计划的验收检查覆盖情况。")
    parser.add_argument("--list", action="store_true", help="只列出验收检查 ID，不做检查")
    parser.add_argument("--item", help="只检查指定细化项，例如 A-00")
    parser.add_argument("--run-tests", action="store_true", help="运行带 plan 标记的测试")
    parser.add_argument("--no-github", action="store_true", help="跳过基于 gh 的第 3 项检查")
    args = parser.parse_args(argv)

    items, matrix = parse_plan(PLAN.read_text(encoding="utf-8"))
    if not items:
        print(f"错误：{PLAN} 中没有找到细化项", file=sys.stderr)
        return 1

    if args.item:
        selected = [i for i in items if i.id == args.item]
        if not selected:
            print(f"错误：未知细化项 {args.item}", file=sys.stderr)
            return 1
    else:
        selected = items

    if args.list:
        return list_checks(selected)

    errors: list[str] = []
    notes: list[str] = []
    total, covered = check_acceptance_coverage(selected, errors)
    if not args.item:
        check_requirement_matrix(items, matrix, errors)
    if args.run_tests:
        run_marked_tests(errors)
    if not args.no_github:
        check_issues_against_main(selected, errors, notes)

    for note in notes:
        print(f"提示：{note}")
    for error in errors:
        print(f"错误：{error}")
    print(f"验收检查：{covered}/{total} 已覆盖；错误 {len(errors)} 个")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
