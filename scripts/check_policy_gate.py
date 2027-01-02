#!/usr/bin/env python3
"""Static self-modification policy gate run inside required CI."""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

CORE_LABEL = "allow-core-policy"

PROTECTED_PREFIXES = (".github/workflows/", "scripts/rules/")
PROTECTED_FILES = {
    "pyproject.toml",
    "uv.lock",
    "control/fleet-agents.json",
    "scripts/fleet_scheduler.py",
    "scripts/sequence_plan_issues.py",
    "scripts/check_policy_gate.py",
    "tests/test_policy_gate.py",
}

BUDGET_KEYWORDS = (
    "BUDGET_EXCEEDED",
    "check_issue_budget",
    "max_issue_kiro_credits",
    "max_global_kiro_credits_per_hour",
    "max_issue_kimi_tokens",
)

RULE_FORBIDDEN_IMPORTS = {
    "os",
    "subprocess",
    "socket",
    "urllib",
    "http",
    "requests",
    "ctypes",
    "importlib",
    "multiprocessing",
    "pathlib",
}

RULE_FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "__import__",
    "compile",
    "open",
    "system",
    "popen",
    "write_text",
    "write_bytes",
    "unlink",
    "rmdir",
    "rmtree",
    "remove",
}


def is_protected_path(path: str) -> bool:
    if path in PROTECTED_FILES:
        return True
    return any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def is_rule_source_path(path: str) -> bool:
    return path == "scripts/fleet_recovery.py" or (
        path.startswith("scripts/rules/") and path.endswith(".py")
    )


def check_rule_ast(source: str, filename: str) -> list[str]:
    violations: list[str] = []
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as error:
        return [f"{filename}: Python 语法错误 {error.msg}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in RULE_FORBIDDEN_IMPORTS:
                    violations.append(f"{filename}:{node.lineno} 规则模块禁止 import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in RULE_FORBIDDEN_IMPORTS:
                violations.append(
                    f"{filename}:{node.lineno} 规则模块禁止 from {node.module} import"
                )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in RULE_FORBIDDEN_CALLS:
                violations.append(f"{filename}:{node.lineno} 规则模块禁止调用 {node.func.id}()")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in RULE_FORBIDDEN_CALLS:
                violations.append(f"{filename}:{node.lineno} 规则模块禁止调用 .{node.func.attr}()")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            violations.append(f"{filename}:{node.lineno} 规则模块禁止访问 dunder 属性 {node.attr}")
    return violations


def check_budget_diff(diff_text: str, labels: set[str]) -> list[str]:
    if CORE_LABEL in labels:
        return []
    violations: list[str] = []
    current_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            if current_file.startswith("tests/") or current_file.endswith((".md", ".rst", ".txt")):
                continue
            for keyword in BUDGET_KEYWORDS:
                if keyword in line:
                    violations.append(
                        f"预算保护相关代码行被修改（{keyword}，文件 {current_file}），"
                        f"需要 `{CORE_LABEL}` 标签"
                    )
                    break
    return violations


def evaluate_policy(
    changed_files: list[str],
    labels: set[str],
    diff_text: str = "",
    rule_sources: dict[str, str] | None = None,
) -> list[str]:
    violations: list[str] = []
    core_allowed = CORE_LABEL in labels
    if not core_allowed:
        for path in changed_files:
            if is_protected_path(path):
                violations.append(f"核心路径 {path} 受策略保护，修改需要 `{CORE_LABEL}` 标签")
    violations.extend(check_budget_diff(diff_text, labels))
    for path, source in (rule_sources or {}).items():
        violations.extend(check_rule_ast(source, path))
    return violations


def load_labels_from_event() -> set[str]:
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path or not Path(event_path).exists():
        return set()
    try:
        payload = json.loads(Path(event_path).read_text())
    except ValueError:
        return set()
    labels = (payload.get("pull_request") or {}).get("labels") or []
    return {item["name"] for item in labels if isinstance(item, dict) and "name" in item}


def git_output(args: list[str]) -> str:
    process = subprocess.run(
        ["git", *args], capture_output=True, text=True, check=False, timeout=60
    )
    if process.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{process.stderr.strip()}")
    return process.stdout


def main() -> None:
    parser = argparse.ArgumentParser(description="CI 自修改代码静态策略门禁")
    parser.add_argument("--base", default=None)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--labels", default=None)
    args = parser.parse_args()

    base_ref = os.environ.get("GITHUB_BASE_REF", "")
    base = args.base or (f"origin/{base_ref}" if base_ref else "HEAD~1")
    spec = f"{base}...{args.head}"
    changed_files = [
        line.strip()
        for line in git_output(["diff", "--name-only", spec]).splitlines()
        if line.strip()
    ]
    diff_text = git_output(["diff", spec])
    labels = set(load_labels_from_event())
    if args.labels is not None:
        labels |= {part.strip() for part in args.labels.split(",") if part.strip()}

    rule_sources: dict[str, str] = {}
    for path in changed_files:
        if is_rule_source_path(path) and Path(path).exists():
            rule_sources[path] = Path(path).read_text()

    violations = evaluate_policy(changed_files, labels, diff_text, rule_sources)
    if violations:
        print("策略门禁未通过（POLICY_VIOLATION）：", file=sys.stderr)
        for item in violations:
            print(f"  - {item}", file=sys.stderr)
        raise SystemExit(1)
    label_note = "含 allow-core-policy" if CORE_LABEL in labels else "未加核心放行标签"
    print(f"策略门禁通过：检查 {len(changed_files)} 个改动文件（{label_note}）。")


if __name__ == "__main__":
    main()
