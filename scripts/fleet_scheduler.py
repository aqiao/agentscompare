from __future__ import annotations

import argparse
import base64
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_alert_delivery  # noqa: E402
import fleet_credit_monitor  # noqa: E402
import fleet_recovery  # noqa: E402

ROLES = {"frontend", "backend"}
ROLE_NAMES = {"controller", "frontend", "backend", "reviewer"}
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REMOTE_SCRIPT_SUFFIX = ".local/lib/agentscompare/fleet_scheduler.py"
REMOTE_CONFIG_SUFFIX = ".config/agentscompare/fleet.json"
REMOTE_ROOT_SUFFIX = ".local/share/agentscompare-fleet"
REMOTE_PATH = f"{Path.home()}/.local/bin:{Path.home()}/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin"
SELF_SCRIPT_FILE = Path(__file__).resolve()
RELEASE_KEEP = 5
RELEASES_SUFFIX = ".local/share/agentscompare-fleet/releases"


class FleetError(RuntimeError):
    pass


def runtime_script_command() -> str:
    return str(SELF_SCRIPT_FILE)


def release_id_for(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode() + b"\0" + files[name] + b"\0")
    return digest.hexdigest()[:12]


def create_local_release(
    release_root: Path, files: dict[str, bytes], release_id: str, keep: int = 5
) -> Path:
    if not release_id or "/" in release_id or release_id.startswith(".") or release_id == "current":
        raise ValueError("release_id 必须是非空的普通目录名")
    if keep < 1:
        raise ValueError("keep 必须大于等于 1")
    if any(not name or "/" in name or name in {".", ".."} for name in files):
        raise ValueError("文件名必须是不含路径分隔符的普通文件名")

    release_root.mkdir(parents=True, exist_ok=True)
    current = release_root / "current"
    tmp_dir = release_root / f".tmp-{release_id}"
    final_dir = release_root / release_id
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)

    try:
        tmp_dir.mkdir()
        for name, content in files.items():
            if name.endswith(".py"):
                compile(content, name, "exec")
            target = tmp_dir / name
            target.write_bytes(content)
            target.chmod(0o755 if name.endswith(".py") else 0o644)
        if final_dir.exists():
            shutil.rmtree(final_dir)
        os.replace(tmp_dir, final_dir)

        tmp_link = release_root / f".current-{release_id}.tmp"
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(release_id, tmp_link)
        os.replace(tmp_link, current)
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        raise

    active_dir = current.resolve() if current.exists() or current.is_symlink() else None
    release_dirs = [
        entry
        for entry in release_root.iterdir()
        if not entry.name.startswith(".")
        and entry.name != "current"
        and entry.is_dir()
        and not entry.is_symlink()
    ]
    release_dirs.sort(key=lambda entry: entry.stat().st_mtime, reverse=True)
    kept_old = 0
    for release_dir in release_dirs:
        if active_dir is not None and release_dir.resolve() == active_dir:
            continue
        if kept_old < keep - 1:
            kept_old += 1
        else:
            shutil.rmtree(release_dir)
    return final_dir


def link_legacy_paths(legacy_dir: Path, release_dir: Path, names: list[str]) -> None:
    legacy_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        tmp_link = legacy_dir / f".{name}.link-tmp"
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(str(release_dir / name), tmp_link)
        os.replace(tmp_link, legacy_dir / name)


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
        for strict in (True, False):
            try:
                value = json.loads(candidate.strip(), strict=strict)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and required_key in value:
                return value

    # Fallback: scan for embedded JSON objects (models often append extra code blocks).
    decoder = json.JSONDecoder(strict=False)
    for index, match in enumerate(re.finditer(r"\{", text)):
        if index > 2000:
            break
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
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
    if isinstance(payload.get("usage"), dict):
        review["usage"] = payload["usage"]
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


def run_checked(
    arguments: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: int = 120,
    env: dict[str, str] | None = None,
    allow_failure: bool = False,
) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(
        arguments,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )
    if process.returncode != 0 and not allow_failure:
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
) -> None:
    with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
        process = subprocess.Popen(
            arguments,
            cwd=cwd,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
            env={**os.environ, "DO_NOT_TRACK": "1", "PATH": REMOTE_PATH},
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
        err_tail = stderr_path.read_text(errors="replace")[-2500:]
        out_tail = stdout_path.read_text(errors="replace")[-2500:]
        raise FleetError(f"Agent 退出码 {return_code}：{err_tail}\n{out_tail}")


USAGE_MARKER = "__AGENT_USAGE__"


def fallback_test_command(command: str) -> str:
    cmd = (command or "").strip()
    for prefix in ("python -m pytest", "python3 -m pytest"):
        if cmd.startswith(prefix):
            return "uv run pytest" + cmd[len(prefix) :]
    if cmd.startswith("pytest "):
        return "uv run " + cmd
    return "uv run pytest -q"


def print_usage_marker(usage: dict[str, Any]) -> None:
    print(USAGE_MARKER + json.dumps({"usage": usage}, ensure_ascii=False), flush=True)


def extract_usage_markers(stdout_text: str) -> list[dict[str, Any]]:
    found = []
    for line in (stdout_text or "").splitlines():
        if line.startswith(USAGE_MARKER):
            try:
                payload = json.loads(line[len(USAGE_MARKER) :])
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
                found.append(payload["usage"])
    return found


def run_gate_command(command: str, cwd: Path, log_path: Path, timeout: int) -> None:
    with log_path.open("w") as log:
        process = subprocess.Popen(
            ["bash", "-lc", command],
            cwd=cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, "PATH": REMOTE_PATH},
        )
        try:
            return_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
            raise FleetError(f"LOCAL_GATE_FAILED: 命令超时 `{command}`") from None
    tail = log_path.read_text(errors="replace")[-3500:]
    if return_code != 0:
        raise FleetError(f"LOCAL_GATE_FAILED: `{command}` 退出码 {return_code}\n{tail}")


def check_issue_budget(store: Store, config: dict[str, Any], issue_number: int) -> None:
    totals = store.issue_budget_totals(issue_number)
    kiro_limit = float(config.get("max_issue_kiro_credits", 200.0))
    kimi_limit = int(config.get("max_issue_kimi_tokens", 15_000_000))
    global_kiro_limit = float(config.get("max_global_kiro_credits_per_hour", 600.0))
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    window = store.window_budget_totals(since)
    if totals["credits"] >= kiro_limit:
        raise fleet_recovery.BudgetExceededError(
            f"BUDGET_EXCEEDED: issue #{issue_number} Kiro credits "
            f"{totals['credits']:.2f} >= {kiro_limit}"
        )
    total_tokens = totals["input_tokens"] + totals["output_tokens"]
    if total_tokens >= kimi_limit:
        raise fleet_recovery.BudgetExceededError(
            f"BUDGET_EXCEEDED: issue #{issue_number} tokens {total_tokens} >= {kimi_limit}"
        )
    if window["credits"] >= global_kiro_limit:
        raise fleet_recovery.BudgetExceededError(
            f"BUDGET_EXCEEDED: 1 小时窗口全局 Kiro credits "
            f"{window['credits']:.2f} >= {global_kiro_limit}"
        )


def reviewer_login(config: dict[str, Any]) -> str:
    reviewer_config = config["roles"]["reviewer"]
    return reviewer_config.get("approval_github_user", reviewer_config["github_user"])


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
                CREATE TABLE IF NOT EXISTS budget_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_number INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    credits REAL NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_number INTEGER,
                    task_id TEXT,
                    category TEXT NOT NULL,
                    action TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    error TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            task_cols = {row[1] for row in db.execute("PRAGMA table_info(tasks)").fetchall()}
            if "last_progress_sig" not in task_cols:
                db.execute("ALTER TABLE tasks ADD COLUMN last_progress_sig TEXT")
            if "progress_stalls" not in task_cols:
                db.execute(
                    "ALTER TABLE tasks ADD COLUMN progress_stalls INTEGER NOT NULL DEFAULT 0"
                )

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
            "title",
            "body",
            "role",
            "last_progress_sig",
            "progress_stalls",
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

    def record_budget(self, issue_number: int, role: str, usage: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO budget_ledger(issue_number,role,credits,"
                "input_tokens,output_tokens,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (
                    issue_number,
                    role,
                    float(usage.get("credits") or 0.0),
                    int(usage.get("input_tokens") or 0),
                    int(usage.get("output_tokens") or 0),
                    utc_now(),
                ),
            )

    def issue_budget_totals(self, issue_number: int) -> dict[str, float]:
        with self.connect() as db:
            row = db.execute(
                "SELECT COALESCE(SUM(credits),0),COALESCE(SUM(input_tokens),0),"
                "COALESCE(SUM(output_tokens),0) FROM budget_ledger WHERE issue_number=?",
                (issue_number,),
            ).fetchone()
        return {"credits": row[0], "input_tokens": row[1], "output_tokens": row[2]}

    def window_budget_totals(self, since_iso: str) -> dict[str, float]:
        with self.connect() as db:
            row = db.execute(
                "SELECT COALESCE(SUM(credits),0),COALESCE(SUM(input_tokens),0),"
                "COALESCE(SUM(output_tokens),0) FROM budget_ledger WHERE created_at>=?",
                (since_iso,),
            ).fetchone()
        return {"credits": row[0], "input_tokens": row[1], "output_tokens": row[2]}

    def record_incident(
        self,
        issue_number: int,
        task_id: str | None,
        category: str,
        action: str,
        signature: str,
        error: str,
    ) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO incidents(issue_number,task_id,category,"
                "action,signature,error,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (issue_number, task_id, category, action, signature, error, utc_now()),
            )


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


DEFAULT_CREDIT_ALERT_THRESHOLDS = {
    "kiro_credits_per_session": 5.0,
    "kimi_tokens_per_session": 500000,
}


def _alert_gh_runner(args: list[str], input_json: str | None = None) -> tuple[int, str]:
    gh_bin = "/usr/local/bin/gh" if Path("/usr/local/bin/gh").exists() else "gh"
    completed = subprocess.run(
        [gh_bin, *args],
        input=input_json,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return completed.returncode, completed.stdout


def _alerts_db_path(config: dict[str, Any]) -> Path:
    override = config.get("alerts_db_path")
    return Path(override) if override else Path.home() / ".local/share/agentscompare-fleet/state.db"


def emit_credit_alerts(
    config: dict[str, Any],
    usage: dict[str, Any],
    role: str,
    stage: str,
    issue_number: int | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    try:
        cfg = config.get("credit_alerts") or {}
        if not isinstance(cfg, dict) or not cfg.get("enabled", True):
            return {"skipped": True, "processed": 0}
        thresholds: dict[str, Any] = dict(DEFAULT_CREDIT_ALERT_THRESHOLDS)
        for key in ("kiro_credits_per_session", "kimi_tokens_per_session"):
            if key in cfg:
                thresholds[key] = cfg[key]
        if "per_role_overrides" in cfg:
            thresholds["per_role_overrides"] = cfg["per_role_overrides"]

        candidates = fleet_credit_monitor.evaluate_session_thresholds(
            usage, role, stage, thresholds
        )
        if not candidates:
            return {"processed": 0, "alerts": 0}

        context_label = []
        if issue_number is not None:
            context_label.append(f"Issue #{issue_number}")
        if task_id:
            context_label.append(f"Task `{task_id}`")
        where = "（" + "，".join(context_label) + "）" if context_label else ""
        for alert in candidates:
            alert["issue_number"] = issue_number
            alert["task_id"] = task_id
            actual = alert.get("actual")
            threshold = alert.get("threshold")
            if alert.get("alert_type") == "session_credit_exceeded":
                summary = (
                    f"角色 `{role}` 阶段 `{stage}` 单次会话消耗 **{actual:.2f} credits**，"
                    f"超过阈值 {threshold:.2f} credits（{alert.get('ratio')}x）{where}。"
                )
            else:
                summary = (
                    f"角色 `{role}` 阶段 `{stage}` 单次会话消耗 **{int(actual):,} tokens**，"
                    f"超过阈值 {int(threshold):,} tokens（{alert.get('ratio')}x）{where}。"
                )
            elapsed = (alert.get("metrics") or {}).get("elapsed_seconds")
            if elapsed is not None:
                summary += f" 耗时 {elapsed} 秒。"
            alert["title"] = summary[:200]
            alert["body"] = summary

        db_path = _alerts_db_path(config)
        cooldown = float(cfg.get("cooldown_seconds", 1800.0))
        if cooldown > 0:
            candidates = fleet_alert_delivery.filter_alerts_by_db_cooldown(
                db_path, candidates, time.time(), cooldown
            )
        if not candidates:
            return {"processed": 0, "suppressed_by_cooldown": True}

        markdown_body = fleet_credit_monitor.format_session_alerts_markdown(
            candidates,
            {"issue_number": issue_number, "task_id": task_id},
        )
        repo = config.get("repository") if cfg.get("github_enabled", True) else None
        result = fleet_alert_delivery.process_alerts_batch(
            db_path,
            markdown_body,
            candidates,
            repo=repo,
            webhook_secret_ref=str(cfg.get("webhook_secret_ref") or ""),
            webhook_platform=str(cfg.get("webhook_platform") or "wecom"),
            gh_runner=_alert_gh_runner,
        )
        return result
    except Exception as error:
        return {"processed": 0, "error": str(error)[:300]}


def read_kimi_session_usage(workspace: Path, sessions_root: Path | None = None) -> dict[str, Any]:
    stdout_path = workspace / "implementation.jsonl"
    if not stdout_path.exists():
        return {"credits": 0.0, "input_tokens": 0, "output_tokens": 0}
    stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace")
    session_id = fleet_credit_monitor.extract_kimi_session_id(stdout_text)
    root = sessions_root if sessions_root is not None else Path.home() / ".kimi-code/sessions"
    wire_path = None
    if session_id and root.is_dir():
        patterns = (
            f"*/{session_id}/agents/main/wire.jsonl",
            f"*/{session_id}/wire.jsonl",
        )
        for pattern in patterns:
            matches = sorted(candidate for candidate in root.glob(pattern) if candidate.is_file())
            if matches:
                wire_path = matches[0]
                break

    if wire_path is not None:
        usage = fleet_credit_monitor.parse_kimi_wire_usage(
            wire_path.read_text(encoding="utf-8", errors="replace")
        )
    else:
        usage = fleet_recovery.parse_kimi_usage(stdout_text)
    if session_id:
        usage["session_id"] = session_id
    return usage


def parse_pat_expiration_header(headers_text: str) -> str | None:
    match = re.search(
        r"github-authentication-token-expiration:\s*"
        r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}:\d{2}))?",
        headers_text or "",
        re.IGNORECASE,
    )
    if not match:
        return None
    time_part = match.group(2) or "00:00:00"
    return f"{match.group(1)}T{time_part}+00:00"


def check_pat_expiration(config: dict[str, Any]) -> dict[str, Any]:
    try:
        cfg = config.get("credit_alerts") or {}
        if isinstance(cfg, dict) and not cfg.get("pat_expiry_enabled", True):
            return {"skipped": True}
        token_file = config.get("roles", {}).get("reviewer", {}).get("approval_token_file")
        if not token_file or not Path(token_file).exists():
            return {"skipped": True}
        token = Path(token_file).read_text().strip()
        gh_bin = "/usr/local/bin/gh-real" if Path("/usr/local/bin/gh-real").exists() else "gh"
        proc = subprocess.run(
            [gh_bin, "api", "-i", f"repos/{config['repository']}"],
            env={**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if getattr(proc, "returncode", 0) != 0:
            return {"error": proc.stderr.strip()[:200]}
        exp_iso = parse_pat_expiration_header(proc.stdout)
        alerts = fleet_alert_delivery.pat_expiry_alerts(exp_iso)
        if not alerts:
            return {"processed": 0, "expires_at": exp_iso}
        for alert in alerts:
            alert["issue_number"] = None
            alert["task_id"] = None
        body = "\n\n".join(alert["body"] for alert in alerts)
        return fleet_alert_delivery.process_alerts_batch(
            _alerts_db_path(config),
            body,
            alerts,
            repo=config.get("repository"),
            gh_runner=_alert_gh_runner,
        )
    except Exception as error:
        return {"error": str(error)[:300]}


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
- test_command 填写时必须用 uv run pytest 形式，不要写裸 python 命令。

最终只输出 json 代码块：
```json
{{
  "summary": "整体拆解说明",
  "shared_context": "所有开发者和审查者共享的契约与约束",
  "tasks": [
    {{
      "id": "简短且唯一的英文标识（不超过 32 个字符）",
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
    check_issue_budget(store, config, issue_number)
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
    decomp_session_stat = fleet_credit_monitor.parse_kiro_session_credits(
        (output_dir / "decompose-output.txt").read_text(errors="replace")
        + (output_dir / "decompose-stderr.log").read_text(errors="replace")
    )
    decomp_usage = {
        "credits": decomp_session_stat["credits"],
        "elapsed_seconds": decomp_session_stat["elapsed_seconds"],
    }
    store.record_budget(issue_number, "controller", decomp_usage)
    emit_credit_alerts(config, decomp_usage, "controller", "decompose", issue_number=issue_number)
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


def implement_prompt(request: dict[str, Any]) -> str:
    task = request["task"]
    context = request["context"]
    prompt = f"""你在 {request["role"]} 角色下开发仓库 {request["repository"]}。
任务分支：{request["branch"]}

原始需求：
{context["issue_body"]}

所有角色共享的契约与上下文：
{context["shared_context"]}

本任务标题：{task["title"]}
本任务目标与验收标准：
{task["goal"]}

本角色补充上下文：
{task["context"]}

项目约定位于 control/ 目录，请阅读适用文件。只修改本任务需要的文件，保持改动聚焦。
- 运行相关测试。
- 不要 push、创建 PR、审批或合并；控制器负责这些操作。
- 你可以本地提交，也可以留下未提交修改；在当前分支已有提交基础上追加新提交。
- 不要执行 git reset、git rebase 或 --amend 改写已有提交历史。
- 分支名、PR 标题、PR 正文由平台统一管理，不要修改它们；专注代码与测试。
- 平台以无人值守模式自动运行，用户已授权常规写文件、测试执行、验证性探查与少量模型额度消耗。
- 遇到“执行前需要确认”按已授权直接执行（嵌套探查 CLI 调用控制在 10 次以内）。
- 严禁以“等待确认”为由零提交结束任务。
- 即便遇到无法解除的外部凭证等硬阻塞，也必须把原因写入交付说明文件并提交，不得空手退出。
- 完成后说明实现和实际执行的测试。
"""
    if request.get("test_command"):
        prompt += f"\n任务测试命令：{request['test_command']}\n"
    if request.get("feedback"):
        prompt += f"\n上一轮审查或 CI 反馈（请逐项处理）：\n{request['feedback']}\n"
    return prompt


def run_implement(request: dict[str, Any]) -> dict[str, Any]:
    role = request["role"]
    if role not in ROLES:
        raise FleetError(f"实现角色无效：{role}")
    workspace = (
        remote_root()
        / "work"
        / f"i{request['issue_number']}-{request['task_id']}"
        / f"round-{request['round']}"
    )
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    repo_dir = workspace / "repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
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
    start_head = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    config = load_config(None)
    model = config["roles"][role]["model"]
    usage: dict[str, Any] = {}
    try:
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
        usage = read_kimi_session_usage(workspace)

        current_branch = run_checked(
            ["git", "branch", "--show-current"], cwd=repo_dir
        ).stdout.strip()
        if current_branch != branch:
            raise FleetError(f"开发 Agent 切换了分支：{current_branch}")
        changes = run_checked(["git", "status", "--porcelain"], cwd=repo_dir).stdout.strip()
        head = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        if changes:
            run_checked(["git", "add", "-A"], cwd=repo_dir)
            commit_message = (
                f"feat({request['task_id']}): {request['task']['title']}\n\n"
                f"Issue: #{request['issue_number']}"
            )
            if request.get("plan_item"):
                commit_message += f"\nPlan-Item: {request['plan_item']}"
            if request.get("acceptance"):
                commit_message += f"\nAcceptance: {', '.join(request['acceptance'])}"
            run_checked(["git", "commit", "-m", commit_message], cwd=repo_dir)
        head = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        tree_hash = run_checked(["git", "rev-parse", "HEAD^{tree}"], cwd=repo_dir).stdout.strip()
        if head == start_head and not (remote_exists and request.get("allow_existing_head")):
            raise FleetError(f"{role} Agent 没有产生新提交 [TREE_HASH:{tree_hash}]")
        gate_timeout = int(request["agent_timeout_seconds"])
        try:
            if (repo_dir / "pyproject.toml").exists():
                run_gate_command(
                    "uv run ruff check .", repo_dir, workspace / "ruff.log", gate_timeout
                )
            test_command = request.get("test_command")
            if test_command or (repo_dir / "pyproject.toml").exists():
                cmd = test_command or "uv run pytest -q"
                try:
                    run_gate_command(cmd, repo_dir, workspace / "tests.log", gate_timeout)
                except FleetError as test_err:
                    err_text = str(test_err)
                    if "command not found" in err_text or "退出码 127" in err_text:
                        run_gate_command(
                            fallback_test_command(cmd),
                            repo_dir,
                            workspace / "tests-fallback.log",
                            gate_timeout,
                        )
                    else:
                        raise
        except FleetError as gate_error:
            if "LOCAL_GATE_FAILED" in str(gate_error):
                raise FleetError(f"{gate_error}\n[TREE_HASH:{tree_hash}]") from gate_error
            raise
        push_cmd = ["git", "push", "--force-with-lease", "--set-upstream", "origin", branch]
        push = subprocess.run(
            push_cmd,
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            env={**os.environ, "PATH": REMOTE_PATH},
        )
        if push.returncode != 0:
            raise FleetError(f"{push.stderr.strip()}\n{push.stdout.strip()}")
    except Exception:
        # Always surface token usage to controller even when post-agent steps fail.
        print_usage_marker(usage)
        raise
    return {
        "branch": branch,
        "head_commit": head,
        "workspace": str(workspace),
        "role": role,
        "usage": usage,
        "tree_hash": tree_hash,
    }


def review_prompt(request: dict[str, Any]) -> str:
    task = request["task"]
    context = request["context"]
    test_text = request.get("test_command") or "根据项目约定选择相关测试；纯文档改动可以说明原因"
    return f"""你是独立代码审查者，审查 {request["role"]} 候选提交 {request["head_commit"]}。
PR：{request["pr_url"]}，基线分支：{request["base_branch"]}。

原始需求：
{context["issue_body"]}

共享契约：
{context["shared_context"]}

本任务目标与验收标准：
{task["goal"]}

审查 `git diff origin/{request["base_branch"]}...HEAD` 和必要的上下文代码，检查正确性、回归、
安全性、契约一致性和测试。验证要求：{test_text}。
只读代码和运行测试，不得修改候选代码、提交、push 或 merge。
审查前阅读 control/ 下适用约定（尤其 architecture.md 第 21 章强制标准），
核对是否违反预算保护、权限与自我修改边界约束。
审查范围仅限代码逻辑、正确性、安全性、接口契约实现和测试质量。
分支命名、PR 标题、PR 正文和已有 commit message 由平台统一管理，不得以此要求 REQUEST_CHANGES。
Plan Coverage、Amplify 等非必需检查由平台处理，不要以它们的失败作为打回理由。
请重点运行 pytest 与 ruff 验证代码本身。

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


def run_review(request: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    workspace = (
        remote_root()
        / "reviews"
        / f"i{request['issue_number']}-{request['task_id']}"
        / f"round-{request['round']}"
    )
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    repo_dir = workspace / "repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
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
    try:
        run_logged(
            [
                "kiro-cli",
                "chat",
                "--v3",
                "--no-interactive",
                "--workspace-trust=untrusted",
                "--trust-tools=fs_read,execute_bash",
                "--model",
                config["roles"]["reviewer"]["model"],
                review_prompt(request),
            ],
            cwd=repo_dir,
            stdout_path=workspace / "review-output.txt",
            stderr_path=workspace / "review-stderr.log",
            timeout=int(request["agent_timeout_seconds"]),
        )
        if run_checked(["git", "status", "--porcelain"], cwd=repo_dir).stdout.strip():
            raise FleetError("Reviewer 修改了候选工作区，审查结果无效")
    except Exception:
        err_stat = fleet_credit_monitor.parse_kiro_session_credits(
            (workspace / "review-output.txt").read_text(errors="replace")
            + (workspace / "review-stderr.log").read_text(errors="replace")
            if (workspace / "review-output.txt").exists()
            else (workspace / "review-stderr.log").read_text(errors="replace")
        )
        print_usage_marker({"credits": err_stat["credits"], "input_tokens": 0, "output_tokens": 0})
        raise
    review = parse_review((workspace / "review-output.txt").read_text(), request["head_commit"])
    rev_session_stat = fleet_credit_monitor.parse_kiro_session_credits(
        (workspace / "review-output.txt").read_text(errors="replace")
        + (workspace / "review-stderr.log").read_text(errors="replace")
    )
    review["usage"] = {
        "credits": rev_session_stat["credits"],
        "elapsed_seconds": rev_session_stat["elapsed_seconds"],
        "input_tokens": 0,
        "output_tokens": 0,
    }
    reviewer_config = config["roles"]["reviewer"]
    if reviewer_config.get("approval_token_file"):
        return review
    review["github_user"] = (
        reviewer_login(config)
        if reviewer_config.get("app_id")
        else run_checked(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
    )
    expected_user = reviewer_login(config)
    if review["github_user"] != expected_user:
        raise FleetError(f"Reviewer GitHub 身份错误：{review['github_user']}，期望 {expected_user}")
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
    review["native_state"] = "APPROVED" if review["verdict"] == "APPROVE" else "CHANGES_REQUESTED"
    return review


def submit_github_review(
    config: dict[str, Any], review: dict[str, Any], pr_url: str
) -> dict[str, Any]:
    if review.get("native_state"):
        return review
    reviewer_config = config["roles"]["reviewer"]
    token_path = Path(reviewer_config["approval_token_file"]).expanduser()
    token = token_path.read_text().strip()
    match = re.search(r"/pull/(\d+)", pr_url)
    if not match:
        raise FleetError(f"无效 PR URL：{pr_url}")
    event = "APPROVE" if review["verdict"] == "APPROVE" else "REQUEST_CHANGES"
    native_state = "APPROVED" if event == "APPROVE" else "CHANGES_REQUESTED"
    gh_bin = "/usr/local/bin/gh-real" if Path("/usr/local/bin/gh-real").exists() else "gh"
    run_checked(
        [
            gh_bin,
            "api",
            f"repos/{config['repository']}/pulls/{match.group(1)}/reviews",
            "-X",
            "POST",
            "-f",
            f"event={event}",
            "-f",
            f"body={format_review(review)}",
        ],
        env={**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token},
        timeout=60,
    )
    review["github_user"] = reviewer_login(config)
    review["native_state"] = native_state
    return review


def ci_feedback(config: dict[str, Any], pr_url: str, repo_dir: Path) -> dict[str, Any] | None:
    deadline = time.monotonic() + int(config["checks_timeout_seconds"])
    required = config["required_checks"]
    while True:
        process = subprocess.run(
            [
                "gh",
                "pr",
                "checks",
                pr_url,
                "--repo",
                config["repository"],
                "--json",
                "name,bucket,state,link,workflow",
            ],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if process.returncode != 0:
            if "no checks" not in (process.stderr + process.stdout).lower():
                raise FleetError(f"读取 CI 失败：{process.stderr.strip()}")
            checks = []
        else:
            checks = json.loads(process.stdout)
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
                    "suggestion": check.get("link", "查看 CI 日志"),
                }
                for check in selected
                if check.get("bucket") in {"fail", "cancel"}
            ]
            return {
                "verdict": "REQUEST_CHANGES",
                "summary": "必需 CI 失败",
                "findings": findings,
                "reviewer": "ci",
            }
        if time.monotonic() >= deadline:
            raise FleetError(f"等待必需 CI 超时，缺失：{sorted(missing)}")
        time.sleep(int(config["checks_poll_seconds"]))


def verify_review(config: dict[str, Any], review: dict[str, Any], pr_url: str) -> None:
    match = re.search(r"/pull/(\d+)", pr_url)
    if not match:
        raise FleetError(f"无效 PR URL：{pr_url}")
    reviewer_config = config["roles"]["reviewer"]
    kwargs: dict[str, Any] = {}
    gh_bin = "gh"
    if reviewer_config.get("approval_token_file"):
        token = Path(reviewer_config["approval_token_file"]).expanduser().read_text().strip()
        gh_bin = "/usr/local/bin/gh-real" if Path("/usr/local/bin/gh-real").exists() else "gh"
        kwargs["env"] = {**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token}
    reviews = json.loads(
        run_checked(
            [
                gh_bin,
                "api",
                f"repos/{config['repository']}/pulls/{match.group(1)}/reviews?per_page=100",
            ],
            **kwargs,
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


def plan_metadata(issue_body: str) -> tuple[str | None, list[str]]:
    match = re.search(r"\*\*Plan-Item\*\*[:：]\s*([A-Za-z0-9-]+)", issue_body or "")
    plan_item = match.group(1) if match else None
    acceptance = sorted(set(re.findall(r"\b[A-Z]+-\d+-AC\d+\b", issue_body or "")))
    return plan_item, acceptance


def create_pr(config: dict[str, Any], repo_dir: Path, request: dict[str, Any]) -> str:
    body = (
        f"{request['task']['goal']}\n\n"
        f"---\nIssue: #{request['issue_number']}\nTask: {request['task_id']}\n"
        f"Role: {request['role']}\nShared-Context-Base: {request['context']['base_commit']}"
    )
    if request.get("plan_item"):
        body += f"\nPlan-Item: {request['plan_item']}"
    if request.get("acceptance"):
        body += f"\nAcceptance: {', '.join(request['acceptance'])}"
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
    return result.stdout.strip()


def merge_pull_request(
    config: dict[str, Any], repo_dir: Path, pr_url: str, head_commit: str
) -> str:
    current = json.loads(
        run_checked(
            [
                "gh",
                "pr",
                "view",
                pr_url,
                "--repo",
                config["repository"],
                "--json",
                "state,headRefOid,mergeable,mergeCommit",
            ],
            cwd=repo_dir,
        ).stdout
    )
    if current["state"] == "MERGED" and current.get("mergeCommit"):
        return current["mergeCommit"]["oid"]
    if current["state"] != "OPEN" or current["headRefOid"] != head_commit:
        raise FleetError("PR 状态或头提交在合并前发生变化")
    run_checked(
        ["gh", "pr", "merge", pr_url, "--repo", config["repository"], "--merge"],
        cwd=repo_dir,
        timeout=180,
    )
    merged = json.loads(
        run_checked(
            [
                "gh",
                "pr",
                "view",
                pr_url,
                "--repo",
                config["repository"],
                "--json",
                "state,mergeCommit",
            ],
            cwd=repo_dir,
        ).stdout
    )
    if merged["state"] != "MERGED":
        raise FleetError("PR 未进入 MERGED 状态")
    return merged["mergeCommit"]["oid"]


class StageStepFailure(RuntimeError):
    def __init__(self, decision: fleet_recovery.RecoveryDecision, error: Exception, category: str):
        super().__init__(str(error))
        self.decision = decision
        self.category = category


def run_program_stage(stage_name: str, fn, on_incident=None) -> Any:
    chain = fleet_recovery.default_recovery_chain()
    attempt = 0
    while True:
        attempt += 1
        try:
            return fn()
        except fleet_recovery.BudgetExceededError:
            raise
        except Exception as error:
            text = str(error)
            category = fleet_recovery.classify_error(text)
            decision = chain.decide(text, category, attempt)
            if on_incident:
                on_incident(stage_name, category, decision, text)
            if decision.action == "retry_stage":
                time.sleep(min(float(decision.delay_seconds), 30.0))
                continue
            raise StageStepFailure(decision, error, category) from error


def pr_changed_files(config: dict[str, Any], pr_url: str) -> list[str]:
    match = re.search(r"/pull/(\d+)", pr_url)
    if not match:
        return []
    try:
        result = run_checked(
            [
                "gh",
                "api",
                f"repos/{config['repository']}/pulls/{match.group(1)}/files?per_page=100",
                "--jq",
                ".[].filename",
            ],
            timeout=30,
        )
    except Exception:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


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
    plan_item, acceptance = plan_metadata(context.get("issue_body", ""))
    max_rounds = min(int(config["review_rounds"]), 3)
    last_round = int(task_row["round"])

    def merge_and_report(pr_url: str, head_commit: str) -> None:
        merge_commit = merge_pull_request(config, repo_dir, pr_url, head_commit)
        store.update_task(issue_number, task_id, status="merged", error=None)
        store.event("task.merged", {"merge_commit": merge_commit}, issue_number, task_id)
        comment_issue(
            config,
            issue_number,
            f"✅ Task `{task_id}`（{role}）已合并：{pr_url}\nMerge commit: `{merge_commit}`",
        )

    initial_pr = task_row.get("pr_url")
    initial_head = task_row.get("head_commit")
    if initial_pr and initial_head:
        try:
            pr_state = json.loads(
                run_checked(
                    [
                        "gh",
                        "pr",
                        "view",
                        initial_pr,
                        "--repo",
                        config["repository"],
                        "--json",
                        "state,headRefOid",
                    ],
                    timeout=30,
                ).stdout
            )
            if pr_state.get("state") == "OPEN" and pr_state.get("headRefOid") == initial_head:
                verify_review(
                    config,
                    {"head_commit": initial_head, "native_state": "APPROVED"},
                    initial_pr,
                )
                if ci_feedback(config, initial_pr, repo_dir) is None:
                    merge_and_report(initial_pr, initial_head)
                    return
        except Exception as error:
            store.record_incident(
                issue_number,
                task_id,
                "resume_check_skipped",
                "continue_normal_flow",
                fleet_recovery.signature_of(str(error)),
                str(error)[:300],
            )

    def execute_round(round_number: int, current_feedback: str | None, pr_url: str | None):
        store.update_task(
            issue_number,
            task_id,
            status="running",
            round=round_number,
            error=None,
            feedback=current_feedback,
        )
        store.event("task.implementing", {"round": round_number}, issue_number, task_id)
        request = {
            "repository": config["repository"],
            "base_branch": config["base_branch"],
            "issue_number": issue_number,
            "task_id": task_id,
            "role": role,
            "task": task,
            "context": context,
            "branch": branch,
            "round": round_number,
            "feedback": current_feedback,
            "test_command": task.get("test_command"),
            "agent_timeout_seconds": config["agent_timeout_seconds"],
            "allow_existing_head": bool(pr_url),
            "plan_item": plan_item,
            "acceptance": acceptance,
        }
        memo: dict[str, Any] = {}

        def account_usage(usage_data: dict[str, Any]) -> None:
            store.record_budget(issue_number, role, usage_data)
            emit_credit_alerts(
                config,
                usage_data,
                role,
                "implement",
                issue_number=issue_number,
                task_id=task_id,
            )

        def implement_once():
            if "implemented" not in memo:
                check_issue_budget(store, config, issue_number)
                target_script = shlex.quote(runtime_script_command())
                proc = run_checked(
                    ssh_to_role(config, role) + [f"python3.12 {target_script} remote-implement"],
                    input_text=json.dumps(request),
                    timeout=int(config["agent_timeout_seconds"]) + 300,
                    allow_failure=True,
                )
                if getattr(proc, "returncode", 0) != 0:
                    for u_data in extract_usage_markers(proc.stdout):
                        account_usage(u_data)
                    raise FleetError(proc.stderr.strip() or proc.stdout.strip()[-1500:])
                raw = proc.stdout.strip()
                parsed = json.loads(raw.splitlines()[-1])
                account_usage(parsed.get("usage") or {})
                memo["implemented"] = parsed
            return memo["implemented"]

        def ensure_pr(head_commit: str) -> str:
            nonlocal pr_url
            if not pr_url:
                found = run_checked(
                    [
                        "gh",
                        "pr",
                        "list",
                        "--repo",
                        config["repository"],
                        "--head",
                        branch,
                        "--state",
                        "open",
                        "--limit",
                        "1",
                        "--json",
                        "url",
                        "--jq",
                        ".[0].url",
                    ],
                    timeout=30,
                ).stdout.strip()
                pr_url = found or create_pr(config, repo_dir, request)
            store.update_task(issue_number, task_id, pr_url=pr_url, head_commit=head_commit)
            return pr_url

        def review_once(head_commit: str):
            if "review" not in memo:
                check_issue_budget(store, config, issue_number)
                review_script = shlex.quote(runtime_script_command())
                review_req = {**request, "pr_url": pr_url, "head_commit": head_commit}
                proc = run_checked(
                    ssh_to_role(config, "reviewer") + [f"python3.12 {review_script} remote-review"],
                    input_text=json.dumps(review_req),
                    timeout=int(config["agent_timeout_seconds"]) + 300,
                    allow_failure=True,
                )
                if getattr(proc, "returncode", 0) != 0:
                    for u_data in extract_usage_markers(proc.stdout):
                        store.record_budget(issue_number, "reviewer", u_data)
                        emit_credit_alerts(
                            config,
                            u_data,
                            "reviewer",
                            "review",
                            issue_number=issue_number,
                            task_id=task_id,
                        )
                    raise FleetError(proc.stderr.strip() or proc.stdout.strip()[-1500:])
                raw = proc.stdout.strip()
                parsed = parse_review(raw, head_commit)
                parsed = review_filter(parsed, config, pr_url)
                store.record_budget(issue_number, "reviewer", parsed.get("usage") or {})
                emit_credit_alerts(
                    config,
                    parsed.get("usage") or {},
                    "reviewer",
                    "review",
                    issue_number=issue_number,
                    task_id=task_id,
                )
                memo["review"] = parsed
            return memo["review"]

        def on_incident(stage, category, decision, error):
            store.record_incident(
                issue_number,
                task_id,
                category,
                decision.action,
                fleet_recovery.signature_of(error),
                error[:800],
            )
            store.event(
                "task.stage_recovery",
                {
                    "stage": stage,
                    "category": category,
                    "action": decision.action,
                    "reason": decision.reason,
                    "error": error[:400],
                },
                issue_number,
                task_id,
            )

        done = run_program_stage("implement", implement_once, on_incident)
        head_commit = done["head_commit"]
        tree_hash = done.get("tree_hash") or head_commit
        current_pr = run_program_stage(
            "ensure_pr", lambda head=head_commit: ensure_pr(head), on_incident
        )
        current_review = run_program_stage(
            "review", lambda head=head_commit: review_once(head), on_incident
        )

        def publish_and_verify() -> None:
            submit_github_review(config, current_review, current_pr)
            verify_review(config, current_review, current_pr)

        run_program_stage("publish_review", publish_and_verify, on_incident)
        store.event("review.completed", current_review, issue_number, task_id)

        if current_review["verdict"] == "APPROVE":
            ci_failure = run_program_stage(
                "ci", lambda: ci_feedback(config, current_pr, repo_dir), on_incident
            )
            if ci_failure is None:
                run_program_stage(
                    "merge", lambda: merge_and_report(current_pr, head_commit), on_incident
                )
                return "merged", None, tree_hash
            next_feedback = (
                "必需 CI 失败，请修复导致失败的代码或测试：\n"
                + json.dumps(ci_failure, ensure_ascii=False)[:2500]
            )
            return "retry", next_feedback, tree_hash

        review_feedback = {
            key: value
            for key, value in current_review.items()
            if key not in ("raw_output", "usage")
        }
        next_feedback = (
            "审查提出代码修改意见（无需修改分支名、PR 标题正文或 commit 历史格式）：\n"
            + json.dumps(review_feedback, ensure_ascii=False, indent=2)[:3000]
        )
        return "retry", next_feedback, tree_hash

    def review_filter(parsed, current_config, current_pr):
        return fleet_recovery.filter_review(parsed, pr_changed_files(current_config, current_pr))

    feedback = task_row.get("feedback")
    pr_url = initial_pr
    progress_sig = task_row.get("last_progress_sig")
    progress_stalls = int(task_row.get("progress_stalls") or 0)

    def track_progress(tree_hash: str | None, outcome_text: str) -> bool:
        nonlocal progress_sig, progress_stalls
        new_sig = fleet_recovery.attempt_progress_signature(tree_hash, outcome_text)
        progress_stalls, should_stop = fleet_recovery.next_stall_state(
            progress_sig, progress_stalls, new_sig, max_stalls=1
        )
        progress_sig = new_sig
        store.update_task(
            issue_number,
            task_id,
            last_progress_sig=progress_sig,
            progress_stalls=progress_stalls,
        )
        if should_stop:
            store.record_incident(
                issue_number,
                task_id,
                "no_progress",
                "halt_no_progress",
                new_sig,
                f"tree_hash={tree_hash} stalls={progress_stalls}",
            )
            store.event(
                "task.no_progress",
                {"stalls": progress_stalls, "tree_hash": tree_hash},
                issue_number,
                task_id,
            )
        return should_stop

    for round_number in range(last_round + 1, max_rounds + 1):
        store.event("task.round_start", {"round": round_number}, issue_number, task_id)
        try:
            outcome, next_feedback, result_tree = execute_round(round_number, feedback, pr_url)
        except fleet_recovery.BudgetExceededError as error:
            error_message = f"BUDGET_EXCEEDED: {error}"[:1500]
            store.update_task(issue_number, task_id, status="failed", error=error_message)
            store.event("task.failed", {"error": error_message}, issue_number, task_id)
            raise fleet_recovery.BudgetExceededError(error_message) from error
        except StageStepFailure as failure:
            if failure.decision.action == "halt":
                error_message = f"BUDGET_EXCEEDED: {failure.decision.reason}"[:1500]
                store.update_task(issue_number, task_id, status="failed", error=error_message)
                raise fleet_recovery.BudgetExceededError(error_message) from failure
            if failure.decision.action == "agent_feedback":
                feedback = failure.decision.feedback[:3000]
                tree_match = re.search(r"\[TREE_HASH:([0-9a-f]{7,64})\]", str(failure))
                stall_tree = tree_match.group(1) if tree_match else None
                if track_progress(stall_tree, feedback):
                    np_msg = (
                        "NO_PROGRESS: 连续两次尝试代码树与失败反馈完全一致，触发无进展停机防止空转"
                    )
                    store.update_task(issue_number, task_id, status="failed", error=np_msg)
                    raise FleetError(np_msg) from failure
                store.update_task(issue_number, task_id, status="pending", feedback=feedback)
                continue
            error_message = str(failure)[:1500]
            store.update_task(issue_number, task_id, status="failed", error=error_message)
            store.event("task.failed", {"error": error_message}, issue_number, task_id)
            raise FleetError(f"任务 {task_id} 经程序恢复后仍失败：{error_message}") from failure
        if outcome == "merged":
            return
        if track_progress(result_tree, next_feedback or ""):
            np_msg = "NO_PROGRESS: 连续两次尝试代码树与后续反馈完全相同，触发无进展停机防止空转"
            store.update_task(issue_number, task_id, status="failed", error=np_msg)
            raise FleetError(np_msg)
        feedback = next_feedback
        store.update_task(issue_number, task_id, status="pending", feedback=feedback)

    error_message = f"达到最大执行/审查轮次（{max_rounds}）仍未通过"
    store.update_task(issue_number, task_id, status="failed", error=error_message)
    store.event("task.failed", {"error": error_message}, issue_number, task_id)


def ssh_to_role(config: dict[str, Any], role: str) -> list[str]:
    role_config = config["roles"][role]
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
        role_config.get("ssh_target", role_config["target"]),
    ]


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
            comment_issue(config, issue_number, f"❌ 远程流水线失败：\n\n```text\n{error}\n```")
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
    active_issue_recovery(store, config)
    last_pat_check_date: str | None = None
    while True:
        today_utc = datetime.now(UTC).date().isoformat()
        if today_utc != last_pat_check_date:
            last_pat_check_date = today_utc
            pat_result = check_pat_expiration(config)
            if pat_result.get("processed"):
                store.event("alert.pat_expiry_emitted", pat_result)
        try:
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
                store.update_issue(number, status="dispatching")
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
                            runtime_script_command(),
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
        rows = db.execute(
            "SELECT number FROM issues WHERE status IN ('dispatching','planning','running')"
        ).fetchall()
    for row in rows:
        number = row["number"]
        active = subprocess.run(
            ["systemctl", "--user", "is-active", f"agentscompare-fleet-issue-{number}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if active != "active":
            with store.connect() as db:
                db.execute(
                    "UPDATE tasks SET status='pending' WHERE issue_number=? AND status IN "
                    "('starting','running')",
                    (number,),
                )
            store.update_issue(number, status="queued", error="控制器重启后重新接管")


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
    script_path = Path(__file__).resolve()
    files = {
        "fleet_scheduler.py": script_path.read_bytes(),
        "fleet_recovery.py": script_path.with_name("fleet_recovery.py").read_bytes(),
        "fleet_credit_monitor.py": script_path.with_name("fleet_credit_monitor.py").read_bytes(),
        "fleet_alert_delivery.py": script_path.with_name("fleet_alert_delivery.py").read_bytes(),
    }
    rules_path = script_path.parent / "fleet-operating-rules.md"
    if rules_path.exists():
        files["fleet-operating-rules.md"] = rules_path.read_bytes()
    release_id = release_id_for(files)
    payload = json.dumps(
        {
            "release_id": release_id,
            "keep": RELEASE_KEEP,
            "files": {name: base64.b64encode(content).decode() for name, content in files.items()},
            "legacy_names": list(files),
        }
    ).encode()
    bootstrap = (
        "import base64\n"
        "import hashlib\n"
        "import json\n"
        "import os\n"
        "import shutil\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        f"RELEASES_SUFFIX = {RELEASES_SUFFIX!r}\n\n"
        f"{inspect.getsource(release_id_for)}\n"
        f"{inspect.getsource(create_local_release)}\n"
        f"{inspect.getsource(link_legacy_paths)}\n"
        "payload = json.load(sys.stdin)\n"
        "files = {\n"
        "    name: base64.b64decode(content)\n"
        "    for name, content in payload['files'].items()\n"
        "}\n"
        "final_dir = create_local_release(\n"
        "    Path.home() / RELEASES_SUFFIX,\n"
        "    files,\n"
        "    payload['release_id'],\n"
        "    payload['keep'],\n"
        ")\n"
        "link_legacy_paths(\n"
        "    Path.home() / '.local/lib/agentscompare',\n"
        "    final_dir,\n"
        "    payload['legacy_names'],\n"
        ")\n"
        "print(final_dir)\n"
    )
    encoded = base64.b64encode(bootstrap.encode()).decode()
    command = f"python3.12 -c \"import base64;exec(base64.b64decode('{encoded}'))\""
    resolved_config = Path(config_path).expanduser() if config_path else local_config_path()
    config_data = resolved_config.read_bytes()
    selected_roles = roles or sorted(ROLE_NAMES)

    for role in selected_roles:
        process = subprocess.run(
            local_ssh(config, role) + [command],
            input=payload,
            capture_output=True,
            check=False,
        )
        if process.returncode != 0:
            raise FleetError(process.stderr.decode(errors="replace"))

        config_target = remote_config_path(role, config)
        process = subprocess.run(
            local_ssh(config, role)
            + [f"install -D -m 0600 /dev/stdin {shlex.quote(str(config_target))}"],
            input=config_data,
            capture_output=True,
            check=False,
        )
        if process.returncode != 0:
            raise FleetError(process.stderr.decode(errors="replace"))
        print(f"deployed {role} {release_id}")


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
    command = "install -D -m 0644 /dev/stdin ~/.config/systemd/user/agentscompare-fleet.service"
    run_checked(controller_ssh(config) + [command], input_text=unit)
    run_checked(controller_ssh(config) + ["systemctl", "--user", "daemon-reload"])
    run_checked(
        controller_ssh(config)
        + ["systemctl", "--user", "enable", "--now", "agentscompare-fleet.service"]
    )
    print("service enabled: agentscompare-fleet.service")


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
            "entry = 'no-agent-forwarding,no-port-forwarding,"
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
        target = config["roles"][role].get("ssh_target", config["roles"][role]["target"])
        result = run_checked(
            controller_ssh(config)
            + [
                f"ssh -i {config['controller_ssh_key']} -o IdentitiesOnly=yes -o BatchMode=yes "
                f"-o StrictHostKeyChecking=accept-new {target} "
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
            f"{cli_path} --version && gh api repos/{config['repository']} --jq .full_name"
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
            "UPDATE tasks SET status='pending',round=0,error=NULL "
            "WHERE issue_number=? AND status='failed'",
            (issue_number,),
        )
    store.update_issue(issue_number, status="queued", error=None)


if __name__ == "__main__":
    main()
