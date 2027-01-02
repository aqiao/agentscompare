#!/usr/bin/env python3
"""Deterministic offline checks for development plan documents."""

from __future__ import annotations

import argparse
import posixpath
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from check_policy_gate import BUDGET_KEYWORDS, is_protected_path
from sync_plan_issues import (
    AC_RE,
    FIELD_RE,
    ITEM_RE,
    expand_dependencies,
    parse_plan,
    render_body,
)

KNOWN_FIELDS = {
    "规模",
    "分支",
    "依赖",
    "覆盖",
    "内容",
    "验收",
    "文件白名单",
    "需人工策略标签",
    "Issue",
}
REQUIRED_FIELDS = ("规模", "分支", "依赖", "内容")
RANGE_RE = re.compile(r"([A-Z]-\d{2}) 至 ([A-Z]-\d{2})")
TASK_ID_PREFIX_RE = re.compile(r"^[A-Z]-\d")
AC_ID_RE = re.compile(r"^[A-Z]-\d{2}-AC\d+$")
EXTERNAL_REF_RE = re.compile(r"D\d+\.\d+")
EXTERNAL_REF_PHRASES = ("见前言", "见附录", "见全局", "参见前言", "参见附录", "参见全局")


@dataclass
class Finding:
    code: str
    severity: str
    item: str
    message: str


def format_finding(f: Finding) -> str:
    return f"{f.severity}: [{f.code}] {f.item}: {f.message}"


def _check_fields_and_acceptance(item, strict: bool) -> list[Finding]:
    findings: list[Finding] = []
    for key in REQUIRED_FIELDS:
        if not item.fields.get(key, "").strip():
            findings.append(
                Finding("missing_field", "error", item.id, f"missing or empty field: {key}")
            )
    if not item.acceptance:
        findings.append(
            Finding("missing_field", "error", item.id, "acceptance check list is empty")
        )
    if strict and not item.fields.get("文件白名单", "").strip():
        findings.append(
            Finding("missing_field", "error", item.id, "missing or empty field: 文件白名单")
        )

    content = item.fields.get("内容", "")
    if len(content) < 40:
        findings.append(
            Finding(
                "content_too_short",
                "error",
                item.id,
                f"content length is {len(content)}, expected at least 40",
            )
        )

    seen_ac_ids: set[str] = set()
    for ac_id, text in item.acceptance:
        if not AC_ID_RE.fullmatch(ac_id):
            findings.append(
                Finding("ac_id_invalid", "error", item.id, f"invalid acceptance ID: {ac_id}")
            )
        if not ac_id.startswith(f"{item.id}-AC"):
            findings.append(
                Finding(
                    "ac_id_invalid", "error", item.id, f"acceptance ID does not match task: {ac_id}"
                )
            )
        if ac_id in seen_ac_ids:
            findings.append(
                Finding("ac_id_invalid", "error", item.id, f"duplicate acceptance ID: {ac_id}")
            )
        seen_ac_ids.add(ac_id)
        if len(text) < 10:
            findings.append(
                Finding(
                    "ac_id_invalid",
                    "error",
                    item.id,
                    f"acceptance text for {ac_id} is shorter than 10 characters",
                )
            )
    return findings


def _check_dependencies(items, known: list[str], strict: bool):
    findings: list[Finding] = []
    expanded = []
    graph: dict[str, list[str]] = {}

    for item in items:
        text = item.fields.get("依赖", "")
        ranges = RANGE_RE.findall(text)
        if len(ranges) > 1:
            findings.append(
                Finding(
                    "dep_graph_error", "error", item.id, "dependency field contains multiple ranges"
                )
            )
        for start, end in ranges:
            if start not in known or end not in known:
                findings.append(
                    Finding(
                        "dep_graph_error",
                        "error",
                        item.id,
                        f"unknown range endpoint: {start} 至 {end}",
                    )
                )
            elif known.index(start) > known.index(end):
                findings.append(
                    Finding(
                        "dep_graph_error",
                        "error",
                        item.id,
                        f"reversed dependency range: {start} 至 {end}",
                    )
                )

        dep_ids, others = expand_dependencies(text, known)
        expanded.append((dep_ids, others))
        graph.setdefault(item.id, dep_ids)
        if item.id in dep_ids:
            findings.append(Finding("dep_graph_error", "error", item.id, "task depends on itself"))

        for token in others:
            if token in {"无", "全部"}:
                continue
            if token.startswith(("P-", "D-")):
                findings.append(
                    Finding(
                        "dep_external_token",
                        "warning",
                        item.id,
                        f"external dependency token: {token}",
                    )
                )
            elif "至" in token or TASK_ID_PREFIX_RE.match(token):
                findings.append(
                    Finding(
                        "dep_unknown_item",
                        "error" if strict else "warning",
                        item.id,
                        f"unknown task dependency: {token}",
                    )
                )
            else:
                findings.append(
                    Finding(
                        "dep_external_token",
                        "warning",
                        item.id,
                        f"external dependency token: {token}",
                    )
                )

    colors: dict[str, int] = {}

    def visit(node: str) -> None:
        colors[node] = 1
        for dependency in graph.get(node, []):
            if dependency == node:
                continue
            color = colors.get(dependency, 0)
            if color == 0:
                visit(dependency)
            elif color == 1:
                findings.append(
                    Finding(
                        "dep_graph_error", "error", node, f"dependency cycle includes {dependency}"
                    )
                )
        colors[node] = 2

    for item_id in dict.fromkeys(known):
        if colors.get(item_id, 0) == 0:
            visit(item_id)
    return findings, expanded, graph


def _check_whitelists(items) -> tuple[list[Finding], list[set[str]]]:
    findings: list[Finding] = []
    normalized_by_item: list[set[str]] = []

    for item in items:
        whitelist = item.fields.get("文件白名单", "")
        normalized: set[str] = set()
        normalized_by_item.append(normalized)
        if not whitelist.strip():
            continue

        raw_paths = re.findall(r"`([^`]*)`", whitelist)
        remainder = re.sub(r"`[^`]*`", "", whitelist)
        if not raw_paths or not re.fullmatch(r"[\s、,，]*", remainder):
            findings.append(
                Finding(
                    "invalid_whitelist",
                    "error",
                    item.id,
                    "whitelist must contain only backtick paths and separators",
                )
            )

        content = item.fields.get("内容", "")
        for raw_path in raw_paths:
            p = raw_path.strip()
            raw_invalid = (
                not p
                or p.startswith("/")
                or ".." in p.split("/")
                or "*" in p
                or "?" in p
                or p.endswith("/")
            )
            if raw_invalid:
                findings.append(
                    Finding(
                        "invalid_whitelist_path",
                        "error",
                        item.id,
                        f"invalid whitelist path: {raw_path}",
                    )
                )
                continue

            n = posixpath.normpath(p)
            while n.startswith("./"):
                n = n[2:]
            if n == "." or n.startswith(".."):
                findings.append(
                    Finding(
                        "invalid_whitelist_path",
                        "error",
                        item.id,
                        f"invalid normalized path: {raw_path}",
                    )
                )
                continue
            normalized.add(n)

            protected = is_protected_path(n) or is_protected_path(n + "/__probe__")
            if protected and item.fields.get("需人工策略标签", "").strip() != "是":
                findings.append(
                    Finding(
                        "protected_file_without_label",
                        "error",
                        item.id,
                        f"protected path requires the manual policy label: {n}",
                    )
                )
            if p not in content and n not in content:
                findings.append(
                    Finding(
                        "whitelist_not_in_content",
                        "warning",
                        item.id,
                        f"whitelist path is not mentioned in content: {n}",
                    )
                )
    return findings, normalized_by_item


def _check_gate_keywords(items) -> list[Finding]:
    findings: list[Finding] = []
    for item in items:
        if item.fields.get("需人工策略标签", "").strip() == "是":
            continue
        text = "\n".join([item.fields.get("内容", ""), *(text for _, text in item.acceptance)])
        lowered = text.lower()
        for index, keyword in enumerate(BUDGET_KEYWORDS):
            if keyword.lower() in lowered:
                findings.append(
                    Finding(
                        "gate_keyword_in_spec",
                        "error",
                        item.id,
                        f"unlabelled task contains BUDGET_KEYWORDS[{index}]",
                    )
                )
    return findings


def _check_lines(path: Path, strict: bool) -> list[Finding]:
    findings: list[Finding] = []
    current_id: str | None = None
    fields: set[str] = set()
    in_acceptance = False

    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.startswith("## "):
            current_id = None
            fields = set()
            in_acceptance = False
            continue
        item_match = ITEM_RE.match(line)
        if item_match:
            current_id = item_match["id"]
            fields = set()
            in_acceptance = False
            continue
        if current_id is None or not line.strip() or line.startswith("#"):
            continue

        if line.startswith("- **"):
            field_match = FIELD_RE.match(line)
            if not field_match:
                findings.append(
                    Finding(
                        "malformed_field_line",
                        "error",
                        current_id,
                        f"line {line_number} is not a recognized field",
                    )
                )
                continue
            key = field_match["key"].strip()
            if key in fields:
                findings.append(
                    Finding(
                        "dup_field", "error", current_id, f"line {line_number} repeats field: {key}"
                    )
                )
            fields.add(key)
            if key not in KNOWN_FIELDS:
                findings.append(
                    Finding(
                        "unknown_field",
                        "error" if strict else "warning",
                        current_id,
                        f"line {line_number} has unknown field: {key}",
                    )
                )
            in_acceptance = key == "验收"
            continue

        ac_match = AC_RE.match(line)
        if ac_match:
            if not in_acceptance:
                findings.append(
                    Finding(
                        "ac_outside_acceptance",
                        "error",
                        current_id,
                        f"line {line_number} has an acceptance check outside the acceptance field",
                    )
                )
            continue
        findings.append(
            Finding(
                "unconsumed_line",
                "error" if strict else "warning",
                current_id,
                f"line {line_number} is not consumed by the plan parser",
            )
        )
    return findings


def _check_external_references(items, path: Path, expanded, strict: bool) -> list[Finding]:
    findings: list[Finding] = []
    severity = "error" if strict else "warning"
    for index, item in enumerate(items):
        dep_ids, others = expanded[index]
        parts = [f"#0 ({dep_id})" for dep_id in dep_ids]
        parts.extend(token for token in others if token not in {"无", "全部"})
        deps_str = "、".join(parts) if parts else "无"
        body = render_body(item, str(path), deps_str, set())

        for code in sorted(set(EXTERNAL_REF_RE.findall(body))):
            if not any(definition in body for definition in (code + "：", code + ":", code + "（")):
                findings.append(
                    Finding(
                        "dangling_external_ref",
                        severity,
                        item.id,
                        f"undefined external reference: {code}",
                    )
                )
        for phrase in EXTERNAL_REF_PHRASES:
            if phrase in body:
                findings.append(
                    Finding(
                        "dangling_external_ref",
                        severity,
                        item.id,
                        f"unresolved external reference: {phrase}",
                    )
                )
    return findings


def _ancestors(graph: dict[str, list[str]], item_id: str) -> set[str]:
    ancestors: set[str] = set()
    pending = list(graph.get(item_id, []))
    while pending:
        dependency = pending.pop()
        if dependency in ancestors:
            continue
        ancestors.add(dependency)
        pending.extend(graph.get(dependency, []))
    return ancestors


def _check_file_overlaps(
    items, graph: dict[str, list[str]], paths: list[set[str]]
) -> list[Finding]:
    findings: list[Finding] = []
    ancestor_cache = {item_id: _ancestors(graph, item_id) for item_id in graph}
    for index, first in enumerate(items):
        for later_index in range(index + 1, len(items)):
            second = items[later_index]
            for path in sorted(paths[index] & paths[later_index]):
                related = first.id in ancestor_cache.get(
                    second.id, set()
                ) or second.id in ancestor_cache.get(first.id, set())
                findings.append(
                    Finding(
                        "file_overlap",
                        "warning" if related else "error",
                        second.id,
                        f"{first.id} and {second.id} share {path}; "
                        + ("tasks are ordered" if related else "tasks can run in parallel"),
                    )
                )
    return findings


def lint_plan(path: Path, strict: bool = False) -> list[Finding]:
    try:
        items = parse_plan(path)
    except Exception as exc:
        return [Finding("parse_error", "error", "PLAN", f"failed to parse plan: {exc}")]
    if not items:
        return [Finding("no_items", "error", "PLAN", "no plan items found")]

    findings: list[Finding] = []
    seen_ids: set[str] = set()
    for item in items:
        if item.id in seen_ids:
            findings.append(
                Finding("dup_item_id", "error", item.id, f"duplicate task ID: {item.id}")
            )
        seen_ids.add(item.id)
        findings.extend(_check_fields_and_acceptance(item, strict))

    known = [item.id for item in items]
    dependency_findings, expanded, graph = _check_dependencies(items, known, strict)
    findings.extend(dependency_findings)
    whitelist_findings, normalized_paths = _check_whitelists(items)
    findings.extend(whitelist_findings)
    findings.extend(_check_gate_keywords(items))
    findings.extend(_check_lines(path, strict))
    findings.extend(_check_external_references(items, path, expanded, strict))
    findings.extend(_check_file_overlaps(items, graph, normalized_paths))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("plan", type=Path)
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args(argv)

    findings = lint_plan(args.plan, strict=args.strict)
    errors = [finding for finding in findings if finding.severity == "error"]
    warnings = [finding for finding in findings if finding.severity == "warning"]
    for finding in [*errors, *warnings]:
        print(format_finding(finding), file=sys.stderr)
    print(f"plan_lint: {len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
