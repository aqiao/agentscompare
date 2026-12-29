from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROLES = {"frontend", "backend"}
ROLE_NAMES = {"controller", "frontend", "backend", "reviewer"}
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REMOTE_SCRIPT_SUFFIX = ".local/lib/agentscompare/fleet_scheduler.py"
REMOTE_CONFIG_SUFFIX = ".config/agentscompare/fleet.json"
REMOTE_ROOT_SUFFIX = ".local/share/agentscompare-fleet"
REMOTE_PATH = f"{Path.home()}/.local/bin:{Path.home()}/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin"


class FleetError(RuntimeError):
    pass


class IntegrationRequired(FleetError):
    pass


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def local_config_path() -> Path:
    project_path = Path(__file__).resolve().parents[1] / "control/fleet-agents.json"
    return project_path if project_path.is_file() else remote_config_path()


def remote_home(config: dict[str, Any], role: str) -> Path:
    return Path(config["roles"][role]["home"])


def remote_script(config: dict[str, Any], role: str) -> Path:
    return remote_home(config, role) / REMOTE_SCRIPT_SUFFIX


def remote_config_path(role: str = "controller", config: dict[str, Any] | None = None) -> Path:
    home = Path(config["roles"][role]["home"]) if config else Path.home()
    return home / REMOTE_CONFIG_SUFFIX


def remote_root() -> Path:
    return Path.home() / REMOTE_ROOT_SUFFIX


def load_config(path: str | None = None) -> dict[str, Any]:
    config_path = Path(path).expanduser() if path else local_config_path()
    config = json.loads(config_path.read_text())
    validate_config(config)
    return config


def validate_config(config: dict[str, Any]) -> None:
    if not REPO_NAME.fullmatch(config["repository"]):
        raise FleetError("repository 必须是 owner/repo")
    missing = ROLE_NAMES - set(config["roles"])
    if missing:
        raise FleetError(f"缺少角色配置：{sorted(missing)}")


def atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def extract_json(text: str, required_key: str) -> dict[str, Any]:
    candidates = re.findall(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    candidates.append(text.strip())
    for candidate in reversed(candidates):
        try:
            value = json.loads(candidate.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and required_key in value:
            return value
    raise FleetError(f"模型输出中没有包含 {required_key} 的 JSON 对象")


def validate_plan(payload: dict[str, Any]) -> dict[str, Any]:
    tasks = payload.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise FleetError("拆解结果必须包含非空 tasks 数组")
    normalized = []
    ids = set()
    for item in tasks:
        if not isinstance(item, dict):
            raise FleetError("每个 task 必须是对象")
        task_id = str(item.get("id", ""))
        if not TASK_ID.fullmatch(task_id) or task_id in ids:
            raise FleetError(f"Task ID 无效或重复：{task_id}")
        role = item.get("role")
        if role not in ROLES:
            raise FleetError(f"Task {task_id} 的角色必须是 frontend 或 backend")
        title = str(item.get("title", "")).strip()
        goal = str(item.get("goal", "")).strip()
        if not title or not goal:
            raise FleetError(f"Task {task_id} 必须包含 title 和 goal")
        dependencies = item.get("depends_on", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(dep, str) for dep in dependencies
        ):
            raise FleetError(f"Task {task_id} 的 depends_on 必须是字符串数组")
        test_command = item.get("test_command")
        if test_command is not None and not isinstance(test_command, str):
            raise FleetError(f"Task {task_id} 的 test_command 必须是字符串或 null")
        ids.add(task_id)
        normalized.append(
            {
                "id": task_id,
                "role": role,
                "title": title,
                "goal": goal,
                "depends_on": dependencies,
                "test_command": item.get("test_command"),
                "context": str(item.get("context", "")),
            }
        )
    for task in normalized:
        for dependency in task["depends_on"]:
            if dependency not in ids:
                raise FleetError(f"Task {task['id']} 依赖不存在的任务：{dependency}")
            if dependency == task["id"]:
                raise FleetError(f"Task {task['id']} 不能依赖自己")
    visiting: set[str] = set()
    visited: set[str] = set()
    by_id = {task["id"]: task for task in normalized}

    def visit(task_id: str) -> None:
        if task_id in visiting:
            raise FleetError(f"任务依赖存在环：{task_id}")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in by_id[task_id]["depends_on"]:
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in by_id:
        visit(task_id)
    return {
        "summary": str(payload.get("summary", "")),
        "shared_context": str(payload.get("shared_context", "")),
        "tasks": normalized,
    }


def parse_review(text: str, head_commit: str) -> dict[str, Any]:
    payload = extract_json(text, "verdict")
    verdict = payload.get("verdict")
    if verdict not in {"APPROVE", "REQUEST_CHANGES"}:
        raise FleetError("审查 verdict 必须是 APPROVE 或 REQUEST_CHANGES")
    findings = payload.get("findings", [])
    if not isinstance(findings, list) or not all(isinstance(item, dict) for item in findings):
        raise FleetError("审查 findings 必须是对象数组")
    if verdict == "REQUEST_CHANGES" and not findings:
        raise FleetError("REQUEST_CHANGES 必须包含至少一个 finding")
    review = {
        "verdict": verdict,
        "summary": str(payload.get("summary", "")),
        "findings": findings,
        "head_commit": head_commit,
        "created_at": payload.get("created_at", utc_now()),
        "raw_output": payload.get("raw_output", text),
    }
    if payload.get("github_user"):
        review["github_user"] = payload["github_user"]
    if payload.get("native_state"):
        review["native_state"] = payload["native_state"]
    return review


def format_review(review: dict[str, Any]) -> str:
    lines = [f"**Kiro Sonnet 审查：{review['verdict']}**", "", review["summary"]]
    for finding in review["findings"]:
        location = str(finding.get("file", ""))
        if finding.get("line") is not None:
            location += f":{finding['line']}"
        lines.extend(
            [
                "",
                f"- **{finding.get('severity', 'info')}** `{location}`："
                f"{finding.get('reason', '')}\n  建议：{finding.get('suggestion', '')}",
            ]
        )
    return "\n".join(lines)[:60000]


def select_checks(
    checks: list[dict[str, Any]], required_names: list[str]
) -> tuple[list[dict[str, Any]], set[str]]:
    required = set(required_names)
    selected = [check for check in checks if check.get("name") in required]
    missing = required - {check.get("name") for check in selected}
    return selected, missing


def checks_outcome(checks: list[dict[str, Any]]) -> str:
    if any(check.get("bucket") in {"fail", "cancel"} for check in checks):
        return "failed"
    if any(check.get("bucket") == "pending" for check in checks):
        return "pending"
    return "passed"


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FleetError(f"运行单元已被占用：{path.stem}") from None
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def untrusted_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_ENTERPRISE_TOKEN",
        }
    }
    environment.update(
        {
            "DO_NOT_TRACK": "1",
            "PATH": REMOTE_PATH,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            "SSH_ASKPASS": "/bin/false",
            "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": "credential.interactive",
            "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_KEY_1": "credential.helper",
            "GIT_CONFIG_VALUE_1": "",
            "GIT_CONFIG_KEY_2": "core.askPass",
            "GIT_CONFIG_VALUE_2": "/bin/false",
            "GH_PROMPT_DISABLED": "1",
        }
    )
    return environment


def run_checked(
    arguments: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(
        arguments,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if process.returncode != 0:
        detail = process.stderr.strip() or process.stdout.strip()
        raise FleetError(f"命令失败（{process.returncode}）：{arguments[0]}\n{detail}")
    return process


def run_logged(
    arguments: list[str],
    *,
    cwd: Path,
    stdout_path: Path,
    stderr_path: Path,
    timeout: int,
    untrusted: bool = False,
) -> None:
    environment = untrusted_environment() if untrusted else {
        **os.environ,
        "DO_NOT_TRACK": "1",
        "PATH": REMOTE_PATH,
    }
    with tempfile.TemporaryDirectory(prefix="fleet-untrusted-gh-") as gh_config:
        if untrusted:
            environment["GH_CONFIG_DIR"] = gh_config
        with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
            process = subprocess.Popen(
                arguments,
                cwd=cwd,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
                env=environment,
            )
            try:
                return_code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise FleetError(f"Agent 超时，日志：{stdout_path}") from None
    if return_code != 0:
        detail = stderr_path.read_text(errors="replace")[-4000:]
        raise FleetError(f"Agent 退出码 {return_code}：{detail}")


def reviewer_login(config: dict[str, Any]) -> str:
    return config["roles"]["reviewer"]["github_user"]


class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (remote_root() / "state.db")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS issues (
                    number INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    status TEXT NOT NULL,
                    plan_json TEXT,
                    context_json TEXT,
                    error TEXT,
                    recovery_count INTEGER NOT NULL DEFAULT 0,
                    dispatched_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    issue_number INTEGER NOT NULL,
                    task_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    title TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    depends_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    round INTEGER NOT NULL DEFAULT 0,
                    phase TEXT NOT NULL DEFAULT 'pending',
                    attempt_id TEXT,
                    pr_url TEXT,
                    head_commit TEXT,
                    feedback TEXT,
                    error TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(issue_number, task_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_number INTEGER,
                    task_id TEXT,
                    event TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            for table, column, definition in (
                ("issues", "recovery_count", "INTEGER NOT NULL DEFAULT 0"),
                ("issues", "dispatched_at", "TEXT"),
                ("tasks", "phase", "TEXT NOT NULL DEFAULT 'pending'"),
                ("tasks", "attempt_id", "TEXT"),
            ):
                columns = {
                    row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if column not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def event(
        self, event: str, payload: dict[str, Any], issue: int | None = None, task: str | None = None
    ) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO events(issue_number,task_id,event,payload,created_at) "
                "VALUES(?,?,?,?,?)",
                (issue, task, event, json.dumps(payload, ensure_ascii=False), utc_now()),
            )

    def upsert_issue(self, number: int, title: str, body: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO issues(number,title,body,status,updated_at) "
                "VALUES(?,?,?,?,?)",
                (number, title, body, "queued", utc_now()),
            )

    def update_issue(self, number: int, **changes: Any) -> None:
        self._update("issues", "number", number, changes)

    def update_task(self, issue: int, task_id: str, **changes: Any) -> None:
        self._update(
            "tasks",
            None,
            None,
            changes,
            where="issue_number=? AND task_id=?",
            where_values=(issue, task_id),
        )

    def _update(
        self,
        table: str,
        key: str | None,
        value: Any,
        changes: dict[str, Any],
        where: str | None = None,
        where_values: tuple[Any, ...] = (),
    ) -> None:
        allowed = {
            "status",
            "plan_json",
            "context_json",
            "error",
            "pr_url",
            "head_commit",
            "feedback",
            "round",
            "phase",
            "attempt_id",
            "recovery_count",
            "dispatched_at",
            "title",
            "body",
            "role",
            "spec_json",
            "depends_json",
        }
        if not changes or not set(changes) <= allowed:
            raise FleetError(f"不允许的状态字段：{sorted(changes)}")
        changes["updated_at"] = utc_now()
        assignments = ",".join(f"{name}=?" for name in changes)
        if where is None:
            condition = f"{key}=?"
            values = [value]
        else:
            condition = where
            values = list(where_values)
        with self.connect() as db:
            db.execute(
                f"UPDATE {table} SET {assignments} WHERE {condition}",
                [*changes.values(), *values],
            )

    def issue(self, number: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM issues WHERE number=?", (number,)).fetchone()
            return dict(row) if row else None

    def tasks(self, number: int) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE issue_number=? ORDER BY rowid", (number,)
            ).fetchall()
            return [dict(row) for row in rows]

    def active_count(self) -> int:
        with self.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS count FROM issues "
                "WHERE status IN ('dispatching','planning','running','starting')"
            ).fetchone()
            return int(row["count"])


def save_plan(
    store: Store, issue_number: int, plan: dict[str, Any], context: dict[str, Any]
) -> None:
    with store.connect() as db:
        for task in plan["tasks"]:
            db.execute(
                """INSERT INTO tasks(issue_number,task_id,role,title,spec_json,depends_json,
                   status,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    issue_number,
                    task["id"],
                    task["role"],
                    task["title"],
                    json.dumps(task, ensure_ascii=False),
                    json.dumps(task["depends_on"]),
                    "pending",
                    utc_now(),
                ),
            )
        db.execute(
            "UPDATE issues SET plan_json=?,context_json=?,status='queued',"
            "updated_at=? WHERE number=?",
            (
                json.dumps(plan, ensure_ascii=False),
                json.dumps(context, ensure_ascii=False),
                utc_now(),
                issue_number,
            ),
        )


def context_repo_path(config: dict[str, Any], issue_number: int) -> Path:
    return remote_root() / "issues" / str(issue_number) / "context-repo"


def prepare_context_repo(config: dict[str, Any], issue_number: int) -> Path:
    repo_dir = context_repo_path(config, issue_number)
    repo_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not repo_dir.exists():
        run_checked(
            [
                "git",
                "clone",
                "--branch",
                config["base_branch"],
                "--single-branch",
                f"https://github.com/{config['repository']}.git",
                str(repo_dir),
            ],
            timeout=300,
        )
    else:
        run_checked(["git", "fetch", "origin", config["base_branch"]], cwd=repo_dir)
    run_checked(["git", "checkout", "--detach", f"origin/{config['base_branch']}"], cwd=repo_dir)
    return repo_dir


def decompose(config: dict[str, Any], store: Store, issue: dict[str, Any]) -> dict[str, Any]:
    issue_number = issue["number"]
    store.update_issue(issue_number, status="planning", error=None)
    repo_dir = prepare_context_repo(config, issue_number)
    head_commit = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    output_dir = remote_root() / "issues" / str(issue_number)
    prompt = f"""你是控制器 Agent。仓库 {config["repository"]} 的当前基线是 {head_commit}。
请阅读原始需求、control/ 下的项目约定以及必要的源码，把需求拆成可独立验收的前后端任务。

原始 Issue 标题：{issue["title"]}

原始需求：
{issue["body"]}

约束：
- 每个任务 role 只能是 frontend 或 backend；无 UI 的项目任务使用 backend。
- 同一任务只归属一个角色，但任务之间可并行；依赖通过 depends_on 明确表达。
- 先冻结双方共享的 API、数据结构和错误契约，写入 shared_context。
- 每个任务的 context 只写该角色需要的补充说明；避免要求两个开发者修改同一文件。
- test_command 仅在仓库已有对应测试方式时填写，否则填 null。

最终只输出 json 代码块：
```json
{{
  "summary": "整体拆解说明",
  "shared_context": "所有开发者和审查者共享的契约与约束",
  "tasks": [
    {{
      "id": "简短且唯一的英文标识",
      "role": "frontend 或 backend",
      "title": "任务标题",
      "goal": "目标与验收标准",
      "depends_on": [],
      "test_command": null,
      "context": "该角色补充上下文"
    }}
  ]
}}
```
"""
    run_logged(
        [
            "kiro-cli",
            "chat",
            "--v3",
            "--no-interactive",
            "--workspace-trust=untrusted",
            "--trust-tools=fs_read",
            "--model",
            config["roles"]["controller"]["model"],
            prompt,
        ],
        cwd=repo_dir,
        stdout_path=output_dir / "decompose-output.txt",
        stderr_path=output_dir / "decompose-stderr.log",
        timeout=int(config["agent_timeout_seconds"]),
    )
    plan = validate_plan(extract_json((output_dir / "decompose-output.txt").read_text(), "tasks"))
    context = {
        "version": 1,
        "base_commit": head_commit,
        "issue_number": issue_number,
        "issue_title": issue["title"],
        "issue_body": issue["body"],
        "shared_context": plan["shared_context"],
        "plan_summary": plan["summary"],
    }
    save_plan(store, issue_number, plan, context)
    store.event("plan.created", plan, issue_number)
    comment_issue(config, issue_number, decomposition_comment(plan))
    return plan


def decomposition_comment(plan: dict[str, Any]) -> str:
    lines = ["## 任务拆解（控制器）", "", plan["summary"], ""]
    for task in plan["tasks"]:
        dependencies = ", ".join(task["depends_on"]) or "无"
        lines.append(
            f"- `{task['id']}` · **{task['role']}** · {task['title']} · 依赖：{dependencies}"
        )
    return "\n".join(lines)


def comment_issue(config: dict[str, Any], issue_number: int, body: str) -> None:
    run_checked(
        [
            "gh",
            "issue",
            "comment",
            str(issue_number),
            "--repo",
            config["repository"],
            "--body",
            body,
        ],
        timeout=60,
    )


def branch_name(issue_number: int, task_id: str) -> str:
    return f"agent/i{issue_number}-{task_id}"


def render_shared_context(request: dict[str, Any]) -> str:
    task = request["task"]
    context = request["context"]
    return f"""共享 Context 快照：
base_commit: {context["base_commit"]}

原始需求：
{context["issue_body"]}

shared_context：
{context["shared_context"]}

task.goal：
{task["goal"]}

task.context：
{task.get("context", "")}

test_command：
{request.get("test_command") or "未提供"}
"""


def implement_prompt(request: dict[str, Any]) -> str:
    prompt = f"""你在 {request["role"]} 角色下开发仓库 {request["repository"]}。
任务分支：{request["branch"]}
本任务标题：{request["task"]["title"]}

{render_shared_context(request)}
项目约定位于 control/ 目录，请阅读适用文件。只修改本任务需要的文件，保持改动聚焦。
- 运行相关测试。
- 不要 push、创建 PR、审批或合并；控制器负责这些操作。
- 你可以本地提交，也可以留下未提交修改。
- 完成后说明实现和实际执行的测试。
"""
    if request.get("feedback"):
        prompt += f"\n上一轮审查或 CI 反馈（请逐项处理）：\n{request['feedback']}\n"
    return prompt


def attempt_workspace(request: dict[str, Any], category: str = "work") -> Path:
    attempt_id = request.get("attempt_id") or uuid.uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", attempt_id):
        raise FleetError("attempt_id 格式无效")
    request["attempt_id"] = attempt_id
    return (
        remote_root()
        / category
        / f"i{request['issue_number']}-{request['task_id']}"
        / f"attempt-{attempt_id}"
    )


def run_implement(request: dict[str, Any]) -> dict[str, Any]:
    role = request["role"]
    if role not in ROLES:
        raise FleetError(f"实现角色无效：{role}")
    lock_path = (
        remote_root() / "locks" / f"implement-i{request['issue_number']}-{request['task_id']}.lock"
    )
    with exclusive_file_lock(lock_path):
        workspace = attempt_workspace(request)
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        repo_dir = workspace / "repo"
        branch = request["branch"]
        remote_ref = f"refs/heads/{branch}"
        remote_exists = bool(
            run_checked(
                [
                    "git",
                    "ls-remote",
                    "--heads",
                    f"https://github.com/{request['repository']}.git",
                    remote_ref,
                ]
            ).stdout.strip()
        )
        if remote_exists:
            run_checked(
                [
                    "git",
                    "clone",
                    "--branch",
                    branch,
                    "--single-branch",
                    f"https://github.com/{request['repository']}.git",
                    str(repo_dir),
                ],
                timeout=300,
            )
        else:
            run_checked(
                [
                    "git",
                    "clone",
                    "--branch",
                    request["base_branch"],
                    "--single-branch",
                    f"https://github.com/{request['repository']}.git",
                    str(repo_dir),
                ],
                timeout=300,
            )
            run_checked(["git", "checkout", "-b", branch], cwd=repo_dir)
        run_checked(["git", "checkout", branch], cwd=repo_dir)
        base_ref = f"{request['base_branch']}:refs/remotes/origin/{request['base_branch']}"
        run_checked(["git", "fetch", "origin", base_ref], cwd=repo_dir)
        start_head = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        base_head = run_checked(
            ["git", "rev-parse", f"origin/{request['base_branch']}"], cwd=repo_dir
        ).stdout.strip()
        result = {
            "branch": branch,
            "head_commit": start_head,
            "workspace": str(workspace),
            "role": role,
        }
        if (
            request.get("resume")
            and start_head != base_head
            and start_head != request.get("previous_head_commit")
        ):
            return result
        config = load_config(None)
        model = config["roles"][role]["model"]
        run_logged(
            [
                "kimi",
                "--output-format",
                "stream-json",
                "-m",
                model,
                "-p",
                implement_prompt(request),
            ],
            cwd=repo_dir,
            stdout_path=workspace / "implementation.jsonl",
            stderr_path=workspace / "implementation.stderr.log",
            timeout=int(request["agent_timeout_seconds"]),
        )
        current_branch = run_checked(
            ["git", "branch", "--show-current"], cwd=repo_dir
        ).stdout.strip()
        if current_branch != branch:
            raise FleetError(f"开发 Agent 切换了分支：{current_branch}")
        changes = run_checked(["git", "status", "--porcelain"], cwd=repo_dir).stdout.strip()
        if changes:
            run_checked(["git", "add", "-A"], cwd=repo_dir)
            run_checked(
                [
                    "git",
                    "commit",
                    "-m",
                    f"feat({request['task_id']}): {request['task']['title']}\n\n"
                    f"Issue: #{request['issue_number']}",
                ],
                cwd=repo_dir,
            )
        head = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        if head == start_head:
            raise FleetError(f"{role} Agent 没有产生新提交")
        if request.get("test_command"):
            run_logged(
                ["bash", "-lc", request["test_command"]],
                cwd=repo_dir,
                stdout_path=workspace / "tests.log",
                stderr_path=workspace / "tests.stderr.log",
                timeout=int(request["agent_timeout_seconds"]),
                untrusted=True,
            )
        run_checked(["git", "push", "--set-upstream", "origin", branch], cwd=repo_dir, timeout=180)
        result["head_commit"] = head
        return result


def review_prompt(request: dict[str, Any]) -> str:
    return f"""你是独立代码审查者，审查 {request["role"]} 候选提交 {request["head_commit"]}。
PR：{request["pr_url"]}，基线分支：{request["base_branch"]}。
本任务标题：{request["task"]["title"]}

{render_shared_context(request)}
外层脚本已生成 candidate.diff，并执行测试后生成 test-result.json、tests.log 和
 tests.stderr.log。只读取这些给定 diff、必要的文件上下文和测试结果进行审查。
不得运行测试或 Shell 命令，不得修改候选代码、提交、push、审批或 merge。
检查正确性、回归、安全性、契约一致性和测试证据。

最终只输出 json 代码块：
```json
{{
  "verdict": "APPROVE 或 REQUEST_CHANGES",
  "summary": "审查总结",
  "findings": [
    {{"severity":"blocker 或 major 或 minor","file":"路径","line":1,
      "reason":"问题与影响","suggestion":"修复建议"}}
  ]
}}
```
有必须修复的问题使用 REQUEST_CHANGES，并给出具体 findings；否则使用 APPROVE。
"""


def pull_number(pr_url: str) -> str:
    match = re.search(r"/pull/(\d+)", pr_url)
    if not match:
        raise FleetError(f"无效 PR URL：{pr_url}")
    return match.group(1)


def find_native_review(
    config: dict[str, Any], pr_url: str, head_commit: str
) -> dict[str, Any] | None:
    reviews = json.loads(
        run_checked(
            [
                "gh",
                "api",
                f"repos/{config['repository']}/pulls/{pull_number(pr_url)}/reviews?per_page=100",
            ]
        ).stdout
    )
    matching = [
        item
        for item in reviews
        if item.get("user", {}).get("login") == reviewer_login(config)
        and item.get("commit_id") == head_commit
        and item.get("state") in {"APPROVED", "CHANGES_REQUESTED"}
    ]
    if not matching:
        return None
    native = matching[-1]
    approved = native["state"] == "APPROVED"
    return {
        "verdict": "APPROVE" if approved else "REQUEST_CHANGES",
        "summary": native.get("body") or "复用已提交的 GitHub 原生审查",
        "findings": []
        if approved
        else [
            {
                "severity": "major",
                "file": "pull-request",
                "reason": "GitHub 原生审查要求修改",
                "suggestion": native.get("body") or "查看原生审查意见",
            }
        ],
        "head_commit": head_commit,
        "created_at": native.get("submitted_at") or utc_now(),
        "raw_output": native.get("body") or "",
        "github_user": reviewer_login(config),
        "native_state": native["state"],
    }


def assert_candidate_unchanged(request: dict[str, Any], repo_dir: Path) -> None:
    if run_checked(["git", "status", "--porcelain"], cwd=repo_dir).stdout.strip():
        raise FleetError("审查或测试修改了候选工作区，审查结果无效")
    current = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    if current != request["head_commit"]:
        raise FleetError("审查或测试改变了本地 HEAD，审查结果无效")
    remote = run_checked(
        [
            "git",
            "ls-remote",
            "--heads",
            f"https://github.com/{request['repository']}.git",
            f"refs/heads/{request['branch']}",
        ],
        cwd=repo_dir,
    ).stdout.strip()
    remote_head = remote.split()[0] if remote else ""
    if remote_head != request["head_commit"]:
        raise FleetError("审查期间远端候选提交已变化")


def run_review_tests(request: dict[str, Any], workspace: Path, repo_dir: Path) -> dict[str, str]:
    result = {"status": "skipped", "command": request.get("test_command") or ""}
    if request.get("test_command"):
        try:
            run_logged(
                ["bash", "-lc", request["test_command"]],
                cwd=repo_dir,
                stdout_path=workspace / "tests.log",
                stderr_path=workspace / "tests.stderr.log",
                timeout=int(request["agent_timeout_seconds"]),
                untrusted=True,
            )
            result["status"] = "passed"
        except FleetError:
            result["status"] = "failed"
    else:
        (workspace / "tests.log").write_text("未提供测试命令，外层未执行测试。\n")
        (workspace / "tests.stderr.log").write_text("")
    (workspace / "test-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def run_review(request: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    lock_path = (
        remote_root() / "locks" / f"review-i{request['issue_number']}-{request['task_id']}.lock"
    )
    with exclusive_file_lock(lock_path):
        existing = find_native_review(config, request["pr_url"], request["head_commit"])
        if existing:
            return existing
        workspace = attempt_workspace(request, "reviews")
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        repo_dir = workspace / "repo"
        run_checked(
            [
                "git",
                "clone",
                "--branch",
                request["branch"],
                "--single-branch",
                f"https://github.com/{request['repository']}.git",
                str(repo_dir),
            ],
            timeout=300,
        )
        base_ref = f"{request['base_branch']}:refs/remotes/origin/{request['base_branch']}"
        run_checked(["git", "fetch", "origin", base_ref], cwd=repo_dir)
        current = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        if current != request["head_commit"]:
            raise FleetError("审查前远端候选提交已变化")
        diff = run_checked(
            ["git", "diff", f"origin/{request['base_branch']}...HEAD"], cwd=repo_dir
        ).stdout
        (workspace / "candidate.diff").write_text(diff)
        test_result = run_review_tests(request, workspace, repo_dir)
        assert_candidate_unchanged(request, repo_dir)
        run_logged(
            [
                "kiro-cli",
                "chat",
                "--v3",
                "--no-interactive",
                "--workspace-trust=untrusted",
                "--trust-tools=",
                "--model",
                config["roles"]["reviewer"]["model"],
                review_prompt(request),
            ],
            cwd=repo_dir,
            stdout_path=workspace / "review-output.txt",
            stderr_path=workspace / "review-stderr.log",
            timeout=int(request["agent_timeout_seconds"]),
            untrusted=True,
        )
        assert_candidate_unchanged(request, repo_dir)
        review = parse_review(
            (workspace / "review-output.txt").read_text(), request["head_commit"]
        )
        if test_result["status"] == "failed" and review["verdict"] == "APPROVE":
            review["verdict"] = "REQUEST_CHANGES"
            review["native_state"] = "CHANGES_REQUESTED"
            review["findings"] = [
                {
                    "severity": "blocker",
                    "file": "test-result.json",
                    "reason": "外层独立测试失败",
                    "suggestion": "根据 tests.log 和 tests.stderr.log 修复后重新审查",
                }
            ]
        review["github_user"] = run_checked(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
        expected_user = reviewer_login(config)
        if review["github_user"] != expected_user:
            raise FleetError(
                f"Reviewer GitHub 身份错误：{review['github_user']}，期望 {expected_user}"
            )
        review_arguments = [
            "gh",
            "pr",
            "review",
            request["pr_url"],
            "--repo",
            request["repository"],
            "--approve" if review["verdict"] == "APPROVE" else "--request-changes",
            "--body",
            format_review(review),
        ]
        run_checked(review_arguments, timeout=60)
        review["native_state"] = (
            "APPROVED" if review["verdict"] == "APPROVE" else "CHANGES_REQUESTED"
        )
        return review


def ci_feedback(
    config: dict[str, Any], pr_url: str, repo_dir: Path, head_commit: str
) -> dict[str, Any] | None:
    deadline = time.monotonic() + int(config["checks_timeout_seconds"])
    required = config["required_checks"]
    while True:
        payload = json.loads(
            run_checked(
                [
                    "gh",
                    "api",
                    f"repos/{config['repository']}/commits/{head_commit}/check-runs",
                ],
                cwd=repo_dir,
            ).stdout
        )
        checks = [
            {
                "name": item.get("name"),
                "bucket": check_run_bucket(item),
                "state": item.get("conclusion") or item.get("status"),
                "link": item.get("html_url"),
            }
            for item in payload.get("check_runs", [])
        ]
        selected, missing = select_checks(checks, required)
        outcome = "pending" if missing else checks_outcome(selected)
        if outcome == "passed":
            return None
        if outcome == "failed":
            findings = [
                {
                    "severity": "blocker",
                    "file": check.get("name", "CI"),
                    "reason": f"CI 失败：{check.get('state')}",
                    "suggestion": check.get("link") or "查看 CI 日志",
                }
                for check in selected
                if check.get("bucket") in {"fail", "cancel"}
            ]
            return {
                "verdict": "REQUEST_CHANGES",
                "summary": f"候选 {head_commit} 的必需 CI 失败",
                "findings": findings,
                "reviewer": "ci",
            }
        if time.monotonic() >= deadline:
            raise FleetError(f"等待候选 {head_commit} 的必需 CI 超时，缺失：{sorted(missing)}")
        time.sleep(int(config["checks_poll_seconds"]))


def verify_review(config: dict[str, Any], review: dict[str, Any], pr_url: str) -> None:
    reviews = json.loads(
        run_checked(
            [
                "gh",
                "api",
                f"repos/{config['repository']}/pulls/{pull_number(pr_url)}/reviews?per_page=100",
            ]
        ).stdout
    )
    matching = [
        item
        for item in reviews
        if item.get("user", {}).get("login") == reviewer_login(config)
        and item.get("commit_id") == review["head_commit"]
    ]
    if not matching or matching[-1].get("state") != review["native_state"]:
        raise FleetError("未找到与候选 SHA 和结论一致的 GitHub 原生审查记录")


def create_pr(config: dict[str, Any], repo_dir: Path, request: dict[str, Any]) -> str:
    body = (
        f"{request['task']['goal']}\n\n"
        f"---\nIssue: #{request['issue_number']}\nTask: {request['task_id']}\n"
        f"Role: {request['role']}\nShared-Context-Base: {request['context']['base_commit']}"
    )
    result = run_checked(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            config["repository"],
            "--base",
            config["base_branch"],
            "--head",
            request["branch"],
            "--title",
            f"[{request['task_id']}] {request['task']['title']}",
            "--body",
            body,
        ],
        cwd=repo_dir,
    )
    return result.stdout.strip().splitlines()[-1]


def get_pull_request(config: dict[str, Any], repo_dir: Path, pr_url: str) -> dict[str, Any]:
    return json.loads(
        run_checked(
            [
                "gh",
                "pr",
                "view",
                pr_url,
                "--repo",
                config["repository"],
                "--json",
                "url,state,headRefOid,mergeable,mergeStateStatus,mergeCommit",
            ],
            cwd=repo_dir,
        ).stdout
    )


def find_pull_request(
    config: dict[str, Any], repo_dir: Path, branch: str
) -> dict[str, Any] | None:
    pulls = json.loads(
        run_checked(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                config["repository"],
                "--head",
                branch,
                "--state",
                "all",
                "--limit",
                "100",
                "--json",
                "url,state,headRefOid,mergeable,mergeStateStatus,mergeCommit",
            ],
            cwd=repo_dir,
        ).stdout
    )
    return next(
        (pull for pull in pulls if pull["state"] == "OPEN"),
        next((pull for pull in pulls if pull["state"] == "MERGED"), None),
    )


def ensure_pr(config: dict[str, Any], repo_dir: Path, request: dict[str, Any]) -> dict[str, Any]:
    existing = find_pull_request(config, repo_dir, request["branch"])
    if existing:
        return existing
    try:
        pr_url = create_pr(config, repo_dir, request)
    except FleetError:
        existing = find_pull_request(config, repo_dir, request["branch"])
        if existing:
            return existing
        raise
    return get_pull_request(config, repo_dir, pr_url)


def merge_pull_request(
    config: dict[str, Any], repo_dir: Path, pr_url: str, head_commit: str
) -> str:
    with exclusive_file_lock(remote_root() / "locks" / "merge.lock"):
        current = get_pull_request(config, repo_dir, pr_url)
        if current["state"] == "MERGED":
            return current["mergeCommit"]["oid"]
        if current["state"] != "OPEN" or current["headRefOid"] != head_commit:
            raise FleetError("PR 状态或头提交在合并前发生变化")
        comparison = json.loads(
            run_checked(
                [
                    "gh",
                    "api",
                    f"repos/{config['repository']}/compare/"
                    f"{config['base_branch']}...{head_commit}",
                ],
                cwd=repo_dir,
            ).stdout
        )
        if int(comparison.get("behind_by", 0)) > 0 or current.get("mergeStateStatus") == "BEHIND":
            raise IntegrationRequired("主线已更新；请同步最新基线、解决回归并重新测试和审查")
        if current.get("mergeable") == "CONFLICTING" or current.get("mergeStateStatus") == "DIRTY":
            raise IntegrationRequired("候选与最新主线存在冲突；请解决冲突并重新测试和审查")
        run_checked(
            [
                "gh",
                "pr",
                "merge",
                pr_url,
                "--repo",
                config["repository"],
                "--merge",
                "--match-head-commit",
                head_commit,
            ],
            cwd=repo_dir,
            timeout=180,
        )
        merged = get_pull_request(config, repo_dir, pr_url)
        if merged["state"] != "MERGED":
            raise FleetError("PR 未进入 MERGED 状态")
        return merged["mergeCommit"]["oid"]


def run_task(
    config: dict[str, Any],
    store: Store,
    issue_number: int,
    task_row: dict[str, Any],
    repo_dir: Path,
) -> None:
    task_id = task_row["task_id"]
    task = json.loads(task_row["spec_json"])
    context = json.loads(store.issue(issue_number)["context_json"])
    role = task_row["role"]
    branch = branch_name(issue_number, task_id)
    feedback = task_row.get("feedback")
    pr_url = task_row.get("pr_url")
    head_commit = task_row.get("head_commit")
    phase = task_row.get("phase") or "pending"
    round_number = int(task_row["round"])
    resume_implementation = phase == "implementing"
    max_rounds = int(config["review_rounds"])

    def request_for_task() -> dict[str, Any]:
        return {
            "repository": config["repository"],
            "base_branch": config["base_branch"],
            "issue_number": issue_number,
            "task_id": task_id,
            "role": role,
            "task": task,
            "context": context,
            "branch": branch,
            "round": round_number,
            "feedback": feedback,
            "test_command": task.get("test_command"),
            "agent_timeout_seconds": config["agent_timeout_seconds"],
        }

    def finish_merge(merge_commit: str) -> None:
        store.update_task(issue_number, task_id, status="merged", phase="merged", error=None)
        store.event("task.merged", {"merge_commit": merge_commit}, issue_number, task_id)
        message = (
            f"✅ Task `{task_id}`（{role}）已合并：{pr_url}\n"
            f"Merge commit: `{merge_commit}`"
        )
        comment_issue(config, issue_number, message)

    try:
        while True:
            if phase == "pending":
                if round_number >= max_rounds:
                    store.update_task(
                        issue_number, task_id, status="failed", error="达到最大审查轮次仍未通过"
                    )
                    return
                round_number += 1
                phase = "implementing"
                resume_implementation = False
                store.update_task(
                    issue_number,
                    task_id,
                    status="running",
                    round=round_number,
                    phase=phase,
                    error=None,
                    feedback=feedback,
                )
                store.event(
                    "task.implementing", {"round": round_number}, issue_number, task_id
                )
            request = request_for_task()
            store.update_task(issue_number, task_id, status="running", phase=phase)
            if phase == "implementing":
                request.update(
                    {
                        "attempt_id": uuid.uuid4().hex,
                        "resume": resume_implementation,
                        "previous_head_commit": head_commit,
                    }
                )
                store.update_task(
                    issue_number, task_id, attempt_id=request["attempt_id"], phase="implementing"
                )
                target_script = shlex.quote(str(remote_script(config, role)))
                implemented = json.loads(
                    run_checked(
                        ssh_to_role(config, role)
                        + [f"python3.12 {target_script} remote-implement"],
                        input_text=json.dumps(request),
                        timeout=int(config["agent_timeout_seconds"]) + 300,
                    )
                    .stdout.strip()
                    .splitlines()[-1]
                )
                head_commit = implemented["head_commit"]
                phase = "pushed"
                resume_implementation = False
                store.update_task(
                    issue_number, task_id, head_commit=head_commit, phase=phase, error=None
                )
            if phase == "pushed":
                pull = ensure_pr(config, repo_dir, request)
                pr_url = pull["url"]
                if pull["state"] == "MERGED":
                    finish_merge(pull["mergeCommit"]["oid"])
                    return
                if pull["state"] != "OPEN":
                    raise FleetError("任务 PR 已关闭且未合并")
                phase = "reviewing"
                store.update_task(issue_number, task_id, pr_url=pr_url, phase=phase)
            elif pr_url:
                pull = get_pull_request(config, repo_dir, pr_url)
                if pull["state"] == "MERGED":
                    finish_merge(pull["mergeCommit"]["oid"])
                    return
            if phase == "reviewing":
                review_request = {
                    **request,
                    "attempt_id": uuid.uuid4().hex,
                    "pr_url": pr_url,
                    "head_commit": head_commit,
                }
                review_script = shlex.quote(str(remote_script(config, "reviewer")))
                review_output = run_checked(
                    ssh_to_role(config, "reviewer")
                    + [f"python3.12 {review_script} remote-review"],
                    input_text=json.dumps(review_request),
                    timeout=int(config["agent_timeout_seconds"]) + 300,
                ).stdout.strip()
                review = parse_review(review_output, head_commit)
                verify_review(config, review, pr_url)
                store.event("review.completed", review, issue_number, task_id)
                if review["verdict"] != "APPROVE":
                    feedback = json.dumps(
                        {k: v for k, v in review.items() if k != "raw_output"},
                        ensure_ascii=False,
                        indent=2,
                    )
                    phase = "pending"
                    store.update_task(
                        issue_number, task_id, status="pending", phase=phase, feedback=feedback
                    )
                    continue
                phase = "checks"
                store.update_task(issue_number, task_id, phase=phase)
            if phase == "checks":
                ci_review = ci_feedback(config, pr_url, repo_dir, head_commit)
                if ci_review is not None:
                    feedback = json.dumps(ci_review, ensure_ascii=False, indent=2)
                    phase = "pending"
                    store.update_task(
                        issue_number, task_id, status="pending", phase=phase, feedback=feedback
                    )
                    continue
                phase = "merging"
                store.update_task(issue_number, task_id, phase=phase)
            if phase == "merging":
                try:
                    merge_commit = merge_pull_request(config, repo_dir, pr_url, head_commit)
                except IntegrationRequired as error:
                    feedback = json.dumps(
                        {
                            "verdict": "REQUEST_CHANGES",
                            "summary": "合并前主线检查未通过",
                            "findings": [
                                {
                                    "severity": "blocker",
                                    "file": "integration",
                                    "reason": str(error),
                                    "suggestion": "同步最新主线后重新实现、测试和审查",
                                }
                            ],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    phase = "pending"
                    store.update_task(
                        issue_number, task_id, status="pending", phase=phase, feedback=feedback
                    )
                    continue
                finish_merge(merge_commit)
                return
    except Exception as error:
        store.update_task(issue_number, task_id, status="failed", error=str(error))
        store.event("task.failed", {"error": str(error)}, issue_number, task_id)


def ssh_to_role(config: dict[str, Any], role: str) -> list[str]:
    return [
        "ssh",
        "-i",
        config["controller_ssh_key"],
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        config["roles"][role]["target"],
    ]


def issue_failure_comment(issue_number: int, error: Exception) -> str:
    category = type(error).__name__
    unit = f"agentscompare-fleet-issue-{issue_number}"
    return (
        f"❌ 远程流水线失败（{category}）。请检查该任务的本地持久化状态和 systemd 日志：\n"
        f"`journalctl --user -u {unit}`\n"
        "详细异常仅保留在控制器日志中，避免在 Issue 中泄露内部路径或敏感信息。"
    )


def execute_issue(config: dict[str, Any], issue_number: int) -> None:
    store = Store()
    issue = store.issue(issue_number)
    if not issue:
        raise FleetError(f"Issue {issue_number} 尚未登记")
    try:
        plan = json.loads(issue["plan_json"]) if issue["plan_json"] else None
        if plan is None:
            plan = decompose(config, store, issue)
        else:
            prepare_context_repo(config, issue_number)
        store.update_issue(issue_number, status="running", error=None)
        repo_dir = context_repo_path(config, issue_number)
        with ThreadPoolExecutor(max_workers=int(config["max_parallel_tasks"])) as pool:
            futures = {}
            while True:
                rows = store.tasks(issue_number)
                by_id = {row["task_id"]: row for row in rows}
                for row in rows:
                    if row["status"] == "failed":
                        raise FleetError(f"任务 {row['task_id']} 失败：{row['error']}")
                running_ids = {task_id for task_id in futures.values()}
                for row in rows:
                    dependencies_ready = all(
                        by_id[dep]["status"] == "merged" for dep in json.loads(row["depends_json"])
                    )
                    if row["status"] == "pending" and dependencies_ready:
                        if row["task_id"] not in running_ids:
                            store.update_task(issue_number, row["task_id"], status="starting")
                            future = pool.submit(
                                run_task, config, store, issue_number, row, repo_dir
                            )
                            futures[future] = row["task_id"]
                            running_ids.add(row["task_id"])
                if all(row["status"] == "merged" for row in store.tasks(issue_number)):
                    break
                if not futures:
                    raise FleetError("存在不可调度的任务，请检查依赖状态")
                done, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for future in done:
                    futures.pop(future)
                    future.result()
        verify_main_checks(config, repo_dir)
        store.update_issue(issue_number, status="done", error=None)
        comment_issue(config, issue_number, "✅ 全部任务已合并，远端主干必需 CI 已通过。")
        run_checked(
            ["gh", "issue", "close", str(issue_number), "--repo", config["repository"]],
            timeout=60,
        )
        run_checked(
            [
                "gh",
                "issue",
                "edit",
                str(issue_number),
                "--repo",
                config["repository"],
                "--add-label",
                config["done_label"],
            ],
            timeout=60,
        )
    except Exception as error:
        store.update_issue(issue_number, status="failed", error=str(error))
        store.event("issue.failed", {"error": str(error)}, issue_number)
        try:
            comment_issue(config, issue_number, issue_failure_comment(issue_number, error))
        except Exception:
            pass


def verify_main_checks(config: dict[str, Any], repo_dir: Path) -> None:
    deadline = time.monotonic() + int(config["checks_timeout_seconds"])
    required = set(config["required_checks"])
    while True:
        sha = run_checked(
            [
                "git",
                "ls-remote",
                f"https://github.com/{config['repository']}.git",
                f"refs/heads/{config['base_branch']}",
            ]
        ).stdout.split()[0]
        payload = json.loads(
            run_checked(
                ["gh", "api", f"repos/{config['repository']}/commits/{sha}/check-runs"]
            ).stdout
        )
        checks = [
            {"name": item["name"], "bucket": check_run_bucket(item)}
            for item in payload.get("check_runs", [])
        ]
        selected, missing = select_checks(checks, sorted(required))
        outcome = "pending" if missing else checks_outcome(selected)
        if outcome == "passed":
            return
        if outcome == "failed":
            raise FleetError("合并后主干必需 CI 失败")
        if time.monotonic() >= deadline:
            raise FleetError("合并后主干 CI 等待超时")
        time.sleep(int(config["checks_poll_seconds"]))


def check_run_bucket(item: dict[str, Any]) -> str:
    if item.get("status") != "completed":
        return "pending"
    conclusion = item.get("conclusion")
    if conclusion in {"success", "skipped", "neutral"}:
        return "pass"
    return "fail"


def ensure_labels(config: dict[str, Any]) -> None:
    for label, color, description in (
        (config["issue_label"], "1D76DB", "Queue for four-role remote fleet"),
        (config["done_label"], "0E8A16", "Completed by four-role remote fleet"),
    ):
        run_checked(
            [
                "gh",
                "label",
                "create",
                label,
                "--repo",
                config["repository"],
                "--color",
                color,
                "--description",
                description,
                "--force",
            ]
        )


def run_daemon(config: dict[str, Any]) -> None:
    store = Store()
    ensure_labels(config)
    while True:
        try:
            active_issue_recovery(store, config)
            issues = json.loads(
                run_checked(
                    [
                        "gh",
                        "issue",
                        "list",
                        "--repo",
                        config["repository"],
                        "--state",
                        "open",
                        "--label",
                        config["issue_label"],
                        "--limit",
                        "50",
                        "--json",
                        "number,title,body",
                    ]
                ).stdout
            )
            for issue in issues:
                store.upsert_issue(issue["number"], issue["title"], issue["body"])
            with store.connect() as db:
                rows = [
                    dict(row)
                    for row in db.execute(
                        "SELECT number,status FROM issues WHERE status='queued' ORDER BY number"
                    ).fetchall()
                ]
            for row in rows:
                if store.active_count() >= int(config["max_parallel_issues"]):
                    break
                number = row["number"]
                store.update_issue(number, status="dispatching", dispatched_at=utc_now())
                try:
                    run_checked(
                        [
                            "systemd-run",
                            "--user",
                            "--unit",
                            f"agentscompare-fleet-issue-{number}",
                            "--description",
                            f"Fleet issue #{number}",
                            "--setenv",
                            f"PATH={REMOTE_PATH}",
                            "--property",
                            "KillMode=control-group",
                            "--collect",
                            "/usr/bin/python3.12",
                            str(remote_script(config)),
                            "run-issue",
                            str(number),
                        ]
                    )
                except Exception as error:
                    store.update_issue(number, status="failed", error=str(error))
        except Exception as error:
            print(f"daemon error: {error}", file=sys.stderr, flush=True)
        time.sleep(int(config["poll_seconds"]))


def active_issue_recovery(store: Store, config: dict[str, Any]) -> None:
    with store.connect() as db:
        rows = [
            dict(row)
            for row in db.execute(
                "SELECT number,status,recovery_count,dispatched_at FROM issues "
                "WHERE status IN ('dispatching','planning','running')"
            ).fetchall()
        ]
    grace_seconds = int(
        config.get("issue_start_grace_seconds", max(60, int(config["poll_seconds"]) * 3))
    )
    max_recoveries = int(config.get("max_issue_recoveries", 3))
    for row in rows:
        number = row["number"]
        active = subprocess.run(
            ["systemctl", "--user", "is-active", f"agentscompare-fleet-issue-{number}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if active in {"active", "activating"}:
            continue
        dispatched_at = row.get("dispatched_at")
        if dispatched_at:
            elapsed = (datetime.now(UTC) - datetime.fromisoformat(dispatched_at)).total_seconds()
            if elapsed < grace_seconds:
                continue
        recovery_count = int(row["recovery_count"])
        if recovery_count >= max_recoveries:
            message = f"Issue 执行单元连续恢复 {recovery_count} 次后仍退出，已停止自动恢复"
            store.update_issue(number, status="failed", error=message)
            store.event("issue.recovery_exhausted", {"recoveries": recovery_count}, number)
            continue
        with store.connect() as db:
            db.execute(
                "UPDATE tasks SET status='pending' WHERE issue_number=? AND status IN "
                "('starting','running')",
                (number,),
            )
        store.update_issue(
            number,
            status="queued",
            error="执行单元非活跃，保留任务阶段并重新接管",
            recovery_count=recovery_count + 1,
        )
        store.event("issue.recovered", {"recovery": recovery_count + 1}, number)


def controller_ssh(config: dict[str, Any]) -> list[str]:
    identity = str(Path(config["identity_file"]).expanduser())
    return [
        "ssh",
        "-i",
        identity,
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        config["roles"]["controller"]["target"],
    ]


def local_ssh(config: dict[str, Any], role: str) -> list[str]:
    identity = str(Path(config["identity_file"]).expanduser())
    return [
        "ssh",
        "-i",
        identity,
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        config["roles"][role]["target"],
    ]


def deploy(config: dict[str, Any], config_path: str | None, roles: list[str] | None = None) -> None:
    script_data = Path(__file__).read_bytes()
    resolved_config = Path(config_path).expanduser() if config_path else local_config_path()
    config_data = resolved_config.read_bytes()
    for role in roles or sorted(ROLE_NAMES):
        script_target = remote_script(config, role)
        config_target = remote_config_path(role, config)
        for content, target, mode in (
            (script_data, script_target, "0755"),
            (config_data, config_target, "0600"),
        ):
            process = subprocess.run(
                local_ssh(config, role)
                + [f"install -D -m {mode} /dev/stdin {shlex.quote(str(target))}"],
                input=content,
                capture_output=True,
                check=False,
            )
            if process.returncode != 0:
                raise FleetError(process.stderr.decode(errors="replace"))
        print(f"deployed {role}")


def install_service(config: dict[str, Any]) -> None:
    controller_home = Path(config["roles"]["controller"]["home"])
    path_env = (
        f"{controller_home}/.local/bin:{controller_home}/.kimi-code/bin:"
        "/usr/local/bin:/usr/bin:/bin"
    )
    unit = f"""[Unit]
Description=AgentsCompare four-role fleet scheduler
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3.12 {remote_script(config, "controller")} daemon
Restart=always
RestartSec=10
Environment=PATH={path_env}
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""
    encoded_unit = base64.b64encode(unit.encode()).decode()
    remote_script_body = f"""set -euo pipefail
user="$(id -un)"
unit_path="$HOME/.config/systemd/user/agentscompare-fleet.service"
backup="$(mktemp)"
temporary="$(mktemp)"
had_unit=0
was_enabled="$(systemctl --user is-enabled agentscompare-fleet.service 2>/dev/null || true)"
was_active="$(systemctl --user is-active agentscompare-fleet.service 2>/dev/null || true)"
if [ -f "$unit_path" ]; then
    cp "$unit_path" "$backup"
    had_unit=1
fi
rollback() {{
    status=$?
    if [ "$status" -ne 0 ]; then
        if [ "$had_unit" -eq 1 ]; then
            cp "$backup" "$unit_path"
        else
            rm -f "$unit_path"
        fi
        systemctl --user daemon-reload || true
        if [ "$was_enabled" = "enabled" ]; then
            systemctl --user enable agentscompare-fleet.service || true
        else
            systemctl --user disable agentscompare-fleet.service || true
        fi
        if [ "$was_active" = "active" ]; then
            systemctl --user start agentscompare-fleet.service || true
        else
            systemctl --user stop agentscompare-fleet.service || true
        fi
    fi
    rm -f "$backup" "$temporary"
    exit "$status"
}}
trap rollback EXIT
loginctl enable-linger "$user"
linger="$(loginctl show-user "$user" -p Linger --value)"
if [ "$linger" != "yes" ]; then
    printf 'loginctl enable-linger 未生效，当前 Linger=%s\n' "$linger" >&2
    exit 1
fi
printf '%s' '{encoded_unit}' | base64 --decode > "$temporary"
install -D -m 0644 "$temporary" "$unit_path"
systemctl --user daemon-reload
systemctl --user enable --now agentscompare-fleet.service
trap - EXIT
rm -f "$backup" "$temporary"
"""
    run_checked(controller_ssh(config) + ["bash", "-s"], input_text=remote_script_body)
    print("service enabled with linger: agentscompare-fleet.service")


def setup_role_ssh(config: dict[str, Any], roles: list[str] | None = None) -> None:
    public_key = run_checked(
        controller_ssh(config)
        + [
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            "if [ ! -f ~/.ssh/agentscompare_fleet ]; then ssh-keygen -q -t ed25519 -N '' "
            "-C agentscompare-fleet-controller -f ~/.ssh/agentscompare_fleet; fi && "
            "cat ~/.ssh/agentscompare_fleet.pub"
        ]
    ).stdout.strip()
    selected_roles = roles or ["frontend", "backend", "reviewer"]
    for role in selected_roles:
        script = (
            "import os, pathlib, sys\n"
            "key = sys.stdin.read().strip()\n"
            "p = pathlib.Path.home() / '.ssh' / 'authorized_keys'\n"
            "p.parent.mkdir(mode=0o700, exist_ok=True)\n"
            'entry = \'from="54.196.189.82",no-agent-forwarding,no-port-forwarding,'
            "no-X11-forwarding,no-pty ' + key\n"
            "lines = p.read_text().splitlines() if p.exists() else []\n"
            "lines.append(entry) if key not in '\\n'.join(lines) else None\n"
            "p.write_text('\\n'.join(lines) + '\\n')\n"
            "os.chmod(p.parent, 0o700)\n"
            "os.chmod(p, 0o600)\n"
        )
        encoded = base64.b64encode(script.encode()).decode()
        run_checked(
            local_ssh(config, role)
            + [f"python3 -c \"import base64;exec(base64.b64decode('{encoded}'))\""],
            input_text=public_key,
        )
        result = run_checked(
            controller_ssh(config)
            + [
                f"ssh -i {config['controller_ssh_key']} -o IdentitiesOnly=yes -o BatchMode=yes "
                f"-o StrictHostKeyChecking=accept-new {config['roles'][role]['target']} "
                f"'printf {role}_ssh_ok'"
            ]
        )
        print(result.stdout.strip())


def status(config: dict[str, Any]) -> None:
    remote_code = """import json
import sqlite3
import subprocess
from pathlib import Path

path = Path.home() / '.local/share/agentscompare-fleet/state.db'
service = subprocess.run(
    ['systemctl', '--user', 'is-active', 'agentscompare-fleet.service'],
    capture_output=True,
    text=True,
).stdout.strip()
out = {'db_exists': path.exists(), 'service': service, 'issues': [], 'tasks': []}
if path.exists():
    db = sqlite3.connect(path)
    out['issues'] = [list(row) for row in db.execute(
        'select number,status,error from issues order by number desc limit 20'
    )]
    out['tasks'] = [list(row) for row in db.execute(
        'select issue_number,task_id,role,status,error from tasks '
        'order by issue_number desc,rowid'
    )]
print(json.dumps(out, ensure_ascii=False))
"""
    encoded = base64.b64encode(remote_code.encode()).decode()
    print(
        run_checked(
            controller_ssh(config)
            + [f"python3.12 -c \"import base64;exec(base64.b64decode('{encoded}'))\""]
        ).stdout
    )


def doctor(config: dict[str, Any]) -> None:
    for role in sorted(ROLE_NAMES):
        role_config = config["roles"][role]
        cli = role_config["cli"]
        home = role_config["home"]
        cli_path = f"{home}/.kimi-code/bin/kimi" if cli == "kimi" else f"{home}/.local/bin/kiro-cli"
        command = (
            f"git --version && tmux -V && python3.12 --version && "
            f"{cli_path} --version && gh api user --jq .login"
        )
        if role == "controller":
            command += (
                " && test \"$(loginctl show-user \"$(id -un)\" -p Linger --value)\" = yes"
                " || { printf 'controller linger 未启用\\n' >&2; exit 1; }"
            )
        try:
            result = run_checked(local_ssh(config, role) + [command], timeout=30)
            print(f"{role} ({role_config['target']}): OK\n{result.stdout}")
        except Exception as error:
            print(f"{role} ({role_config['target']}): ERROR\n{error}")


def main() -> None:
    parser = argparse.ArgumentParser(description="四角色远程 Coding Agent 调度器")
    parser.add_argument("--config")
    sub = parser.add_subparsers(dest="command", required=True)
    deploy_parser = sub.add_parser("deploy")
    deploy_parser.add_argument("--roles", nargs="+", choices=sorted(ROLE_NAMES))
    setup_parser = sub.add_parser("setup-ssh")
    setup_parser.add_argument("--roles", nargs="+", choices=["frontend", "backend", "reviewer"])
    sub.add_parser("install-service")
    sub.add_parser("doctor")
    sub.add_parser("status")
    submit = sub.add_parser("submit")
    submit.add_argument("--title", required=True)
    submit.add_argument("--body-file", required=True)
    retry = sub.add_parser("retry")
    retry.add_argument("issue_number", type=int)
    sub.add_parser("daemon")
    run_issue = sub.add_parser("run-issue")
    run_issue.add_argument("issue_number", type=int)
    sub.add_parser("remote-implement")
    sub.add_parser("remote-review")
    sub.add_parser("remote-submit")
    remote_retry = sub.add_parser("remote-retry")
    remote_retry.add_argument("issue_number", type=int)
    arguments = parser.parse_args()
    config = load_config(arguments.config)
    try:
        if arguments.command == "deploy":
            deploy(config, arguments.config, arguments.roles)
        elif arguments.command == "setup-ssh":
            setup_role_ssh(config, arguments.roles)
        elif arguments.command == "install-service":
            install_service(config)
        elif arguments.command == "doctor":
            doctor(config)
        elif arguments.command == "status":
            status(config)
        elif arguments.command == "submit":
            body = Path(arguments.body_file).read_text()
            target_script = shlex.quote(str(remote_script(config, "controller")))
            result = run_checked(
                controller_ssh(config) + [f"python3.12 {target_script} remote-submit"],
                input_text=json.dumps({"title": arguments.title, "body": body}),
            )
            print(result.stdout)
        elif arguments.command == "retry":
            run_checked(
                controller_ssh(config)
                + [
                    f"python3.12 {shlex.quote(str(remote_script(config, 'controller')))} "
                    f"remote-retry {arguments.issue_number}"
                ]
            )
        elif arguments.command == "daemon":
            run_daemon(config)
        elif arguments.command == "run-issue":
            lock_path = remote_root() / "locks" / f"issue-{arguments.issue_number}.lock"
            with exclusive_file_lock(lock_path):
                execute_issue(config, arguments.issue_number)
        elif arguments.command == "remote-implement":
            result = run_implement(json.load(sys.stdin))
            print(json.dumps(result, ensure_ascii=False))
        elif arguments.command == "remote-review":
            result = run_review(json.load(sys.stdin), config)
            print(json.dumps(result, ensure_ascii=False))
        elif arguments.command == "remote-submit":
            handle_remote_submit(config, json.load(sys.stdin))
        elif arguments.command == "remote-retry":
            handle_remote_retry(arguments.issue_number)
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from error


def handle_remote_submit(config: dict[str, Any], payload: dict[str, Any]) -> None:
    ensure_labels(config)
    result = run_checked(
        [
            "gh",
            "issue",
            "create",
            "--repo",
            config["repository"],
            "--title",
            payload["title"],
            "--body",
            payload["body"],
            "--label",
            config["issue_label"],
        ]
    )
    print(result.stdout.strip())


def handle_remote_retry(issue_number: int) -> None:
    store = Store()
    with store.connect() as db:
        db.execute(
            "UPDATE tasks SET status='pending',round=0,phase='pending',attempt_id=NULL,"
            "error=NULL WHERE issue_number=? AND status='failed'",
            (issue_number,),
        )
    store.update_issue(issue_number, status="queued", error=None, recovery_count=0)


if __name__ == "__main__":
    main()
