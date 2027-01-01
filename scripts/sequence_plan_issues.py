#!/usr/bin/env python3
"""Label Phase A plan issues one by one on the controller for the fleet."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TITLE_PATTERN = re.compile(r"^\[A-\d+\]")
DEP_LINE = re.compile(r"^\*\*依赖\*\*[:：]\s*(.+)$", re.MULTILINE)
GH_BIN = "/usr/local/bin/gh" if Path("/usr/local/bin/gh").exists() else "gh"
BACKOFF_SECONDS = [120, 300, 600]


class StopSequencer(RuntimeError):
    pass


def gh_json(arguments: list[str]) -> object:
    process = subprocess.run(
        [GH_BIN, *arguments],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(process.stdout)


def parse_dependencies(body: str) -> list[int]:
    match = DEP_LINE.search(body or "")
    if not match:
        return []
    return [int(value) for value in re.findall(r"#(\d+)", match.group(1))]


def topological_order(issues: list[dict]) -> list[dict]:
    by_number = {issue["number"]: issue for issue in issues}
    remaining = set(by_number)
    deps = {
        number: {
            dep for dep in parse_dependencies(by_number[number].get("body", "")) if dep in remaining
        }
        for number in remaining
    }
    result = []
    while remaining:
        ready = sorted(number for number in remaining if not (deps[number] & remaining))
        if not ready:
            raise ValueError(f"依赖关系存在环：{sorted(remaining)}")
        for number in ready:
            result.append(by_number[number])
            remaining.remove(number)
    return result


def db_issue_state(db_path: Path, number: int) -> tuple[str, str | None] | None:
    if not db_path.exists():
        return None
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10) as db:
            row = db.execute("SELECT status,error FROM issues WHERE number=?", (number,)).fetchone()
    except sqlite3.Error:
        return None
    return (str(row[0]), row[1]) if row else None


def labels_of(issue: dict) -> set[str]:
    return {
        label["name"] if isinstance(label, dict) else str(label)
        for label in issue.get("labels", [])
    }


def add_label(repo: str, number: int, label: str) -> None:
    gh_json(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repo}/issues/{number}/labels",
            "-f",
            f"labels[]={label}",
        ]
    )


def load_state(path: Path) -> dict:
    base = {"retries": {}, "failed_since": {}, "retry_history": [], "reported": {}}
    if path.exists():
        try:
            data = json.loads(path.read_text())
            for key in base:
                if isinstance(data.get(key), type(base[key])):
                    base[key] = data[key]
        except (ValueError, OSError):
            pass
    return base


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".sequencer-state.")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def report_once(repo: str, number: int, body: str, state: dict) -> None:
    key = str(number)
    if state["reported"].get(key):
        return
    gh_json(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repo}/issues/{number}/comments",
            "-f",
            f"body={body}",
        ]
    )
    state["reported"][key] = True


def retry_issue_in_db(number: int) -> None:
    script_dir = Path(__file__).resolve().parent
    code = (
        f"import sys; sys.path.insert(0, {str(script_dir)!r}); "
        "import fleet_scheduler; "
        "fleet_scheduler.handle_remote_retry(int(sys.argv[1]))"
    )
    subprocess.run(
        [sys.executable, "-c", code, str(number)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )


def handle_failed_issue(
    number: int,
    error: str | None,
    repo: str,
    state: dict,
    state_path: Path,
    max_issue_retries: int,
    max_global_retries: int,
    window_seconds: int,
    now: float | None = None,
) -> str:
    now = time.time() if now is None else now
    key = str(number)
    if str(error or "").startswith(("BUDGET_EXCEEDED", "FATAL_", "NO_PROGRESS")):
        report_once(
            repo,
            number,
            "⛔ 触发预算或致命配置错误停机保护，顺序派单已停止，不再自动重试。\n\n"
            f"错误详情：\n```text\n{(error or '')[:1000]}\n```",
            state,
        )
        save_state(state_path, state)
        raise StopSequencer(f"issue #{number} 触发预算/致命保护停机")

    state["retry_history"] = [ts for ts in state["retry_history"] if now - ts < window_seconds]
    count = int(state["retries"].get(key, 0))

    if count >= max_issue_retries:
        report_once(
            repo,
            number,
            "⛔ 自动修复预算已耗尽：本 Issue 自动重试 "
            f"{count} 次仍未成功，已停止后续顺序派单。\n\n最后错误：\n"
            f"```text\n{(error or '')[:1200]}\n```",
            state,
        )
        save_state(state_path, state)
        raise StopSequencer(
            f"issue #{number} 自动重试 {count} 次达上限，停止服务防止继续消耗 token"
        )

    if len(state["retry_history"]) >= max_global_retries:
        report_once(
            repo,
            number,
            "⛔ 触发全局重试熔断：窗口内跨 Issue 自动重试过于频繁，"
            "已停止自动派单与重试，请人工排查系统性问题。",
            state,
        )
        save_state(state_path, state)
        raise StopSequencer("全局自动重试频率触发熔断，停止服务")

    delay = BACKOFF_SECONDS[min(count, len(BACKOFF_SECONDS) - 1)]
    first_seen = state["failed_since"].get(key)
    if first_seen is None:
        state["failed_since"][key] = now
        save_state(state_path, state)
        return f"backoff:#{number} retry {count + 1}/{max_issue_retries} after {delay}s"
    if now - first_seen < delay:
        remaining = int(delay - (now - first_seen))
        return f"backoff:#{number} retry {count + 1}/{max_issue_retries} in {remaining}s"

    retry_issue_in_db(number)
    state["retries"][key] = count + 1
    state["retry_history"].append(now)
    state["failed_since"].pop(key, None)
    state["reported"].pop(key, None)
    save_state(state_path, state)
    return f"auto_retried:#{number} ({count + 1}/{max_issue_retries})"


def prune_state(state: dict, open_numbers: set[int]) -> None:
    for field in ("retries", "failed_since", "reported"):
        state[field] = {
            key: value
            for key, value in state[field].items()
            if key.isdigit() and int(key) in open_numbers
        }


def run_once(
    repo: str,
    label: str,
    db_path: Path,
    state: dict | None = None,
    state_path: Path | None = None,
    max_issue_retries: int = 2,
    max_global_retries: int = 6,
    window_seconds: int = 7200,
) -> str:
    open_issues = gh_json(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            "200",
            "--json",
            "number,title,body,labels",
        ]
    )
    candidates = [issue for issue in open_issues if TITLE_PATTERN.match(issue["title"])]
    if not candidates:
        return "all_closed"

    in_flight = [issue for issue in candidates if label in labels_of(issue)]
    if in_flight:
        failed = []
        for issue in in_flight:
            row_state = db_issue_state(db_path, issue["number"])
            if row_state and row_state[0] == "failed":
                failed.append((issue["number"], row_state[1]))
        if failed:
            failed.sort(key=lambda item: item[0])
            if state is None or state_path is None:
                return "failed_waiting:" + str(failed[0][0])
            number, error = failed[0]
            return handle_failed_issue(
                number,
                error,
                repo,
                state,
                state_path,
                max_issue_retries,
                max_global_retries,
                window_seconds,
            )
        numbers = ", ".join(f"#{issue['number']}" for issue in in_flight)
        return f"in_progress:{numbers}"

    closed_issues = gh_json(
        ["issue", "list", "--repo", repo, "--state", "closed", "--limit", "500", "--json", "number"]
    )
    closed_numbers = {issue["number"] for issue in closed_issues}
    ordered = topological_order(candidates)
    next_ready = next(
        (
            issue
            for issue in ordered
            if all(dep in closed_numbers for dep in parse_dependencies(issue.get("body", "")))
        ),
        None,
    )
    if next_ready is None:
        return "blocked_dependencies"
    add_label(repo, next_ready["number"], label)
    return f"labeled:#{next_ready['number']} {next_ready['title']}"


def dry_run(repo: str) -> None:
    open_issues = gh_json(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            "200",
            "--json",
            "number,title,body,labels",
        ]
    )
    closed_issues = gh_json(
        ["issue", "list", "--repo", repo, "--state", "closed", "--limit", "500", "--json", "number"]
    )
    closed_numbers = {issue["number"] for issue in closed_issues}
    candidates = [issue for issue in open_issues if TITLE_PATTERN.match(issue["title"])]
    for issue in topological_order(candidates):
        deps = parse_dependencies(issue.get("body", ""))
        ready = all(dep in closed_numbers for dep in deps)
        print(f"#{issue['number']} {issue['title']} deps={deps} ready={ready}")


def main() -> None:
    parser = argparse.ArgumentParser(description="按依赖顺序逐个给阶段 A Issue 打标签")
    parser.add_argument("--repo", default="aqiao/agentscompare")
    parser.add_argument("--label", default="agentscompare-task")
    parser.add_argument(
        "--state-db",
        type=Path,
        default=Path.home() / ".local/share/agentscompare-fleet/state.db",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path.home() / ".local/share/agentscompare-fleet/sequencer-state.json",
    )
    parser.add_argument("--max-issue-retries", type=int, default=2)
    parser.add_argument("--max-global-retries", type=int, default=6)
    parser.add_argument("--window-seconds", type=int, default=7200)
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args()

    if arguments.dry_run:
        dry_run(arguments.repo)
        return

    last_message = None
    while True:
        try:
            state = load_state(arguments.state_file)
            open_issues = gh_json(
                [
                    "issue",
                    "list",
                    "--repo",
                    arguments.repo,
                    "--state",
                    "open",
                    "--limit",
                    "200",
                    "--json",
                    "number",
                ]
            )
            prune_state(state, {item["number"] for item in open_issues})
            save_state(arguments.state_file, state)
            message = run_once(
                arguments.repo,
                arguments.label,
                arguments.state_db,
                state=state,
                state_path=arguments.state_file,
                max_issue_retries=arguments.max_issue_retries,
                max_global_retries=arguments.max_global_retries,
                window_seconds=arguments.window_seconds,
            )
        except StopSequencer as stop_error:
            print(f"STOPPED:{stop_error}", flush=True)
            raise SystemExit(1) from stop_error
        except Exception as error:
            message = f"poll_error:{error}"
        if message != last_message:
            print(message, flush=True)
            last_message = message
        if message == "all_closed":
            return
        time.sleep(arguments.poll_seconds)


if __name__ == "__main__":
    main()
