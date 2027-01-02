#!/usr/bin/env python3
"""Sync plan items from a control/plans/*.md file to GitHub Issues and a Project.

Each "### A-xx <title>" section in the plan becomes one Issue titled "[A-xx] <title>".
Re-running is idempotent: existing Issues are matched by the "[A-xx]" title prefix and
their bodies are regenerated, keeping acceptance checkboxes that are already ticked.

Requires the GitHub CLI (`gh`) authenticated with `repo` and `project` scopes.
Uses only the Python standard library.

Usage:
    python3 scripts/sync_plan_issues.py --dry-run
    python3 scripts/sync_plan_issues.py
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PLAN = ROOT / "control" / "plans" / "phase-a.md"
REPO = "aqiao/agentscompare"
PROJECT_OWNER = "aqiao"
PROJECT_NUMBER = 2
PLAN_ITEM_FIELD = "Plan-Item"
SPIKE_ITEMS = {"A-11"}
BODY_HEADER = (
    "> 由 `scripts/sync_plan_issues.py` 从 `{plan}` 生成。"
    "修改内容或验收检查请改计划文档后重新同步，不要直接编辑本正文。"
)

ITEM_RE = re.compile(r"^### (?P<id>[A-Z]-\d{2}) (?P<title>.+)$")
FIELD_RE = re.compile(r"^- \*\*(?P<key>[^*]+)\*\*：(?P<value>.*)$")
AC_RE = re.compile(r"^\s+- (?P<id>[A-Z]-\d{2}-AC\d+)：(?P<text>.+)$")
CHECKED_RE = re.compile(r"^- \[[xX]\] (?P<id>[A-Z]-\d{2}-AC\d+)", re.MULTILINE)


@dataclass
class PlanItem:
    id: str
    title: str
    fields: dict[str, str] = field(default_factory=dict)
    acceptance: list[tuple[str, str]] = field(default_factory=list)

    @property
    def issue_title(self) -> str:
        return f"[{self.id}] {self.title}"

    @property
    def size(self) -> str:
        return self.fields.get("规模", "").strip()

    @property
    def branch(self) -> str:
        return self.fields.get("分支", "").strip().strip("`")


def parse_plan(path: Path) -> list[PlanItem]:
    items: list[PlanItem] = []
    current: PlanItem | None = None
    in_acceptance = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            if current:
                items.append(current)
            current = None
            in_acceptance = False
            continue
        m = ITEM_RE.match(line)
        if m:
            if current:
                items.append(current)
            current = PlanItem(m["id"], m["title"].strip())
            in_acceptance = False
            continue
        if current is None:
            continue
        m = FIELD_RE.match(line)
        if m:
            key = m["key"].strip()
            current.fields[key] = m["value"].strip()
            in_acceptance = key == "验收"
            continue
        m = AC_RE.match(line)
        if m and in_acceptance:
            current.acceptance.append((m["id"], m["text"].strip()))
    if current:
        items.append(current)
    return items


def expand_dependencies(text: str, known: list[str]) -> tuple[list[str], list[str]]:
    """Return (plan item ids, other tokens) referenced by a 依赖 field."""
    item_ids: list[str] = []
    others: list[str] = []
    range_m = re.search(r"([A-Z]-\d{2}) 至 ([A-Z]-\d{2})", text)
    if range_m:
        start, end = range_m.groups()
        if start in known and end in known:
            item_ids.extend(known[known.index(start) : known.index(end) + 1])
        text = text.replace(range_m.group(0), "")
    for token in re.split(r"[、,，\s]+", text):
        token = token.strip()
        if not token or token == "全部":
            continue
        if token in known:
            item_ids.append(token)
        else:
            others.append(token)
    return item_ids, others


def render_body(item: PlanItem, plan_rel: str, deps: str, checked: set[str]) -> str:
    lines = [
        BODY_HEADER.format(plan=plan_rel),
        "",
        f"**Plan-Item**: {item.id}",
        f"**规模**: {item.size}",
        f"**分支**: `{item.branch}`",
        f"**依赖**: {deps}",
        f"**覆盖**: {item.fields.get('覆盖', '')}",
        "",
        "### 内容",
        "",
        item.fields.get("内容", ""),
        "",
        "### 验收检查",
        "",
    ]
    for ac_id, text in item.acceptance:
        mark = "x" if ac_id in checked else " "
        lines.append(f"- [{mark}] {ac_id}：{text}")
    lines += [
        "",
        "### 完成方式",
        "",
        f"在分支 `{item.branch}` 上实现，PR 正文包含 `Closes #<本 Issue>`、"
        f"`Plan-Item: {item.id}` 和验收检查 ID 列表，用 Create a merge commit 合并。",
        "",
    ]
    return "\n".join(lines)


class GitHub:
    def __init__(self, dry_run: bool) -> None:
        self.dry_run = dry_run

    TRANSIENT = ("unexpected EOF", "timeout", "connection reset", "502", "503", "504",
                 "TLS handshake", "i/o timeout", "EOF")

    def run(self, args: list[str], stdin: str | None = None, mutating: bool = True,
            attempts: int = 4) -> str:
        if self.dry_run and mutating:
            print("DRY-RUN gh " + " ".join(args[:6]) + (" ..." if len(args) > 6 else ""))
            return ""
        for attempt in range(1, attempts + 1):
            proc = subprocess.run(
                ["gh", *args], input=stdin, capture_output=True, text=True, check=False
            )
            if proc.returncode == 0:
                return proc.stdout
            err = proc.stderr.strip()
            if attempt < attempts and any(t.lower() in err.lower() for t in self.TRANSIENT):
                wait = 5 * attempt
                print(f"  retry {attempt}/{attempts - 1} in {wait}s: gh {' '.join(args[:3])}",
                      flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(f"gh {' '.join(args[:4])} failed: {err}")
        raise AssertionError("unreachable")

    def json(self, args: list[str]) -> object:
        return json.loads(self.run(args, mutating=False) or "null")


def ensure_milestone(gh: GitHub, title: str) -> None:
    existing = gh.json(["api", f"repos/{REPO}/milestones?state=all&per_page=100"])
    if any(m["title"] == title for m in existing or []):
        return
    gh.run(["api", f"repos/{REPO}/milestones", "-f", f"title={title}",
            "-f", "description=阶段 A：数据模型和单 Agent 闭环，见 control/plans/phase-a.md"])
    print(f"created milestone {title}")


def ensure_label(gh: GitHub, name: str) -> None:
    labels = gh.json(["label", "list", "-R", REPO, "--limit", "200", "--json", "name"])
    if any(label["name"] == name for label in labels or []):
        return
    gh.run(["label", "create", name, "-R", REPO, "--color", "C5DEF5",
            "--description", "探查类任务，产出结论而非功能"])
    print(f"created label {name}")


def project_meta(gh: GitHub) -> dict:
    proj = gh.json(["project", "view", str(PROJECT_NUMBER), "--owner", PROJECT_OWNER,
                    "--format", "json"])
    fields = gh.json(["project", "field-list", str(PROJECT_NUMBER), "--owner",
                      PROJECT_OWNER, "--format", "json", "--limit", "100"])
    by_name = {f["name"]: f for f in fields["fields"]}
    if PLAN_ITEM_FIELD not in by_name:
        gh.run(["project", "field-create", str(PROJECT_NUMBER), "--owner", PROJECT_OWNER,
                "--name", PLAN_ITEM_FIELD, "--data-type", "TEXT"])
        print(f"created project field {PLAN_ITEM_FIELD}")
        if not gh.dry_run:
            fields = gh.json(["project", "field-list", str(PROJECT_NUMBER), "--owner",
                              PROJECT_OWNER, "--format", "json", "--limit", "100"])
            by_name = {f["name"]: f for f in fields["fields"]}
    listed = gh.json(["project", "item-list", str(PROJECT_NUMBER), "--owner", PROJECT_OWNER,
                      "--format", "json", "--limit", "500"])
    items = {}
    for entry in (listed or {}).get("items", []):
        url = (entry.get("content") or {}).get("url")
        if url:
            items[url] = {"id": entry["id"], "status": entry.get("status")}
    return {"id": proj["id"], "fields": by_name, "items": items}


def existing_issues(gh: GitHub) -> dict[str, dict]:
    issues = gh.json(["issue", "list", "-R", REPO, "--state", "all", "--limit", "500",
                      "--json", "number,title,body,url,id"])
    found: dict[str, dict] = {}
    for issue in issues or []:
        m = re.match(r"^\[([A-Z]-\d{2})\] ", issue["title"])
        if m:
            found[m.group(1)] = issue
    return found


def option_id(field_meta: dict, name: str) -> str | None:
    for opt in field_meta.get("options", []):
        if opt["name"] == name:
            return opt["id"]
    return None


def set_project_fields(gh: GitHub, meta: dict, issue_url: str, item: PlanItem) -> None:
    existing = meta["items"].get(issue_url)
    if existing:
        item_id = existing["id"]
        has_status = bool(existing.get("status"))
    else:
        out = gh.run(["project", "item-add", str(PROJECT_NUMBER), "--owner", PROJECT_OWNER,
                      "--url", issue_url, "--format", "json"])
        if gh.dry_run:
            return
        item_id = json.loads(out)["id"]
        has_status = False
    fields = meta["fields"]

    def edit(field_name: str, **value: str) -> None:
        f = fields.get(field_name)
        if not f:
            print(f"  warn: project field {field_name} not found", file=sys.stderr)
            return
        args = ["project", "item-edit", "--id", item_id, "--project-id", meta["id"],
                "--field-id", f["id"]]
        for k, v in value.items():
            args += [f"--{k.replace('_', '-')}", v]
        gh.run(args)

    edit(PLAN_ITEM_FIELD, text=item.id)
    size_opt = option_id(fields.get("Size", {}), item.size)
    if size_opt:
        edit("Size", single_select_option_id=size_opt)
    if not has_status:
        todo = option_id(fields.get("Status", {}), "Todo")
        if todo:
            edit("Status", single_select_option_id=todo)


def add_native_dependencies(gh: GitHub, issue_number: int, blockers: list[dict]) -> None:
    for blocker in blockers:
        try:
            db_id = gh.json(["api", f"repos/{REPO}/issues/{blocker['number']}",
                             "--jq", "{id: .id}"])["id"]
            gh.run(["api", "-X", "POST",
                    f"repos/{REPO}/issues/{issue_number}/dependencies/blocked_by",
                    "-F", f"issue_id={db_id}"])
        except RuntimeError as exc:
            msg = str(exc)
            if "already" in msg.lower() or "422" in msg:
                continue
            print(f"  warn: native dependency #{issue_number} <- #{blocker['number']}"
                  f" not set: {msg}", file=sys.stderr)


def write_issue_numbers(plan_path: Path, numbers: dict[str, int]) -> None:
    lines = plan_path.read_text(encoding="utf-8").splitlines()
    row_re = re.compile(r"^\| (?P<id>[A-Z]-\d{2}) \|(?P<rest>.*)\|(?P<issue>[^|]*)\|$")
    changed = False
    for i, line in enumerate(lines):
        m = row_re.match(line)
        if m and m["id"] in numbers and "`plan/" in m["rest"]:
            new = f"| {m['id']} |{m['rest']}| #{numbers[m['id']]} |"
            if new != line:
                lines[i] = new
                changed = True
    if changed:
        plan_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"updated issue numbers in {plan_path.relative_to(ROOT)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN)
    parser.add_argument("--milestone", default="Phase A")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--strict-plan-lint", action="store_true")
    parser.add_argument("--no-plan-lint", action="store_true")
    args = parser.parse_args()

    plan_path = args.plan.resolve()
    plan_rel = str(plan_path.relative_to(ROOT))
    items = parse_plan(plan_path)
    if not items:
        print("no plan items found", file=sys.stderr)
        return 1
    for item in items:
        if not item.acceptance:
            print(f"{item.id} has no acceptance checks", file=sys.stderr)
            return 1
    if args.no_plan_lint:
        print("warning: plan lint skipped (--no-plan-lint)", file=sys.stderr)
    else:
        import plan_lint

        findings = plan_lint.lint_plan(plan_path, strict=args.strict_plan_lint)
        for finding in findings:
            if finding.severity == "warning":
                print(plan_lint.format_finding(finding), file=sys.stderr)
        errors = [finding for finding in findings if finding.severity == "error"]
        if errors:
            for finding in errors:
                print(plan_lint.format_finding(finding), file=sys.stderr)
            print(f"plan lint failed: {len(errors)} error(s)", file=sys.stderr)
            return 1
    known = [item.id for item in items]
    print(f"parsed {len(items)} items, "
          f"{sum(len(i.acceptance) for i in items)} acceptance checks")

    gh = GitHub(args.dry_run)
    ensure_milestone(gh, args.milestone)
    if SPIKE_ITEMS & set(known):
        ensure_label(gh, "spike")
    meta = project_meta(gh)
    issues = existing_issues(gh)

    # Pass 1: create missing issues so every item has a number.
    created: set[str] = set()
    for item in items:
        if item.id in issues:
            continue
        cmd = ["issue", "create", "-R", REPO, "--title", item.issue_title,
               "--milestone", args.milestone, "--body-file", "-"]
        if item.id in SPIKE_ITEMS:
            cmd += ["--label", "spike"]
        url = gh.run(cmd, stdin=render_body(item, plan_rel, "（待同步）", set())).strip()
        created.add(item.id)
        if not gh.dry_run:
            number = int(url.rsplit("/", 1)[-1])
            issues[item.id] = {"number": number, "url": url, "body": ""}
            print(f"created #{number} {item.issue_title}")
        else:
            issues[item.id] = {"number": 0, "url": "", "body": ""}

    # Pass 2: render final bodies with dependency links, project fields, dependencies.
    numbers: dict[str, int] = {}
    for item in items:
        issue = issues[item.id]
        numbers[item.id] = issue["number"]
        dep_ids, other = expand_dependencies(item.fields.get("依赖", ""), known)
        dep_parts = [f"#{issues[d]['number']} ({d})" for d in dep_ids] + other
        deps = "、".join(dep_parts) if dep_parts else "无"
        checked = set(CHECKED_RE.findall(issue.get("body") or ""))
        body = render_body(item, plan_rel, deps, checked)
        if (issue.get("body") or "").strip() != body.strip():
            gh.run(["issue", "edit", str(issue["number"]), "-R", REPO,
                    "--milestone", args.milestone, "--body-file", "-"], stdin=body)
            if not gh.dry_run:
                print(f"synced body #{issue['number']} {item.id}")
        set_project_fields(gh, meta, issue["url"], item)
        if not gh.dry_run:
            add_native_dependencies(gh, issue["number"], [issues[d] for d in dep_ids])
            print(f"project and dependencies synced for {item.id}", flush=True)

    if not gh.dry_run:
        write_issue_numbers(plan_path, numbers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
