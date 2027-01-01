#!/usr/bin/env python3
"""Execute the sample-duration Task with a real, controlled Kimi Run.

This command writes to the real local runtime and consumes a small amount of Kimi quota.
An explicit --yes is required. Paths honor the AGENTSCOMPARE_* environment overrides.

Usage:
    uv run python scripts/kimi_sample_run.py --yes
    uv run python scripts/kimi_sample_run.py --yes --model kimi-code/does-not-exist
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from agentscompare import artifacts, paths, store, tasks
from agentscompare.adapters import (
    AgentProfile,
    ExecutionPolicy,
    KimiAdapter,
    RunSpec,
    build_kimi_run_config,
    detect_kimi_version,
    load_kimi_profile,
    to_agent_profile,
)
from agentscompare.errors import AgentsCompareError
from agentscompare.projects import register_project
from agentscompare.run_control import execute_run
from agentscompare.runs import RunRecord, create_run, get_run

DEFAULT_MODEL = "kimi-code/k3.2-flash"
PROJECT_ID = "sample-duration"
SPEC_PATH = Path("tests/fixtures/sample-requirements/sample-duration.yaml")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Pinned Kimi model")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm a real Kimi call and its small quota consumption",
    )
    return parser.parse_args(argv)


def _generate_sample_project(workspace: Path) -> Path:
    project_path = workspace / "projects" / PROJECT_ID
    command = [
        sys.executable,
        str(workspace / "scripts" / "make_sample_project.py"),
        "--dest",
        str(project_path),
    ]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise AgentsCompareError(
            "sample_project_failed", f"无法执行样例项目生成器：{exc}"
        ) from exc
    if completed.returncode != 0:
        raise AgentsCompareError(
            "sample_project_failed",
            "样例项目生成或复用失败",
            {"stdout": completed.stdout[-4000:], "stderr": completed.stderr[-4000:]},
        )
    return project_path


def _prepare_task(conn: sqlite3.Connection, workspace: Path) -> tasks.TaskRecord:
    project_path = _generate_sample_project(workspace)
    if conn.execute("SELECT 1 FROM project WHERE id = ?", (PROJECT_ID,)).fetchone() is None:
        register_project(conn, project_path)

    created = tasks.create_requirement(conn, workspace / SPEC_PATH)
    first_task = created.tasks[0]
    task = tasks.get_task(conn, first_task.id, first_task.version)
    if task.status == "draft":
        task = tasks.approve_task(conn, task.id, task.version)
    return task


def _task_prompt(task: tasks.TaskRecord) -> str:
    sections = [
        f"在当前样例仓库中完成 Task {task.id}，只修改当前仓库内的文件，不要创建 Git 提交。",
        f"目标：{task.goal}",
    ]
    if task.interface_contract:
        sections.append(f"接口契约：\n{task.interface_contract}")
    if task.acceptance_spec:
        sections.append("验收条件：\n" + "\n".join(f"- {item}" for item in task.acceptance_spec))
    if task.non_goals:
        sections.append("非目标：\n" + "\n".join(f"- {item}" for item in task.non_goals))
    if command := task.verification_spec.get("command"):
        sections.append(f"完成后的验证命令（受控 Agent 无 shell 工具时只需修改代码）：{command}")
    return "\n\n".join(sections)


def _artifact_inventory(conn: sqlite3.Connection, run_id: str, runtime_dir: Path) -> list[dict]:
    registered = {
        row["path"]: row
        for row in conn.execute(
            "SELECT * FROM artifact WHERE run_id = ? ORDER BY path", (run_id,)
        )
    }
    inventory = []
    for path in sorted(artifacts.run_dir(run_id, runtime_dir=runtime_dir).rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(runtime_dir).as_posix()
        sha256, size_bytes = artifacts.file_digest(path)
        row = registered.get(relative)
        inventory.append(
            {
                "path": relative,
                "kind": row["kind"] if row is not None else None,
                "sha256": sha256,
                "size_bytes": size_bytes,
                "registered": row is not None,
                "registration_matches": bool(
                    row is not None
                    and row["sha256"] == sha256
                    and row["size_bytes"] == size_bytes
                ),
            }
        )
    return inventory


def _summary(
    conn: sqlite3.Connection,
    record: RunRecord,
    outcome: Any,
    runtime_dir: Path,
) -> dict[str, Any]:
    return {
        "ok": True,
        "run_id": record.id,
        "task_id": record.task_id,
        "requested_model": record.requested_model,
        "status": record.status,
        "exit_reason": record.exit_reason,
        "delivery": record.delivery,
        "native_status": record.native_status,
        "agent_version": record.agent_version,
        "agent_session_id": record.agent_session_id,
        "effective_config_hash": record.effective_config_hash,
        "exit_code": outcome.candidate.exit_code,
        "native_error": outcome.candidate.native_error,
        "artifacts": _artifact_inventory(conn, record.id, runtime_dir),
    }


def run_sample(model: str) -> dict[str, Any]:
    workspace = paths.workspace_root()
    runtime_dir = paths.runtime_root()
    sandbox_root = paths.sandbox_root()
    conn = store.connect(store.default_db_path())
    try:
        store.migrate(conn)
        task = _prepare_task(conn, workspace)
        kimi_version = detect_kimi_version()
        adapter = KimiAdapter(kimi_version=kimi_version, default_model=model)
        config = build_kimi_run_config(adapter, model=model)
        record = create_run(
            conn, task.id, config, task_version=task.version, runtime_dir=runtime_dir
        )
        run_spec = RunSpec(
            run_id=record.id,
            task_id=task.id,
            task_version=task.version,
            prompt=_task_prompt(task),
            requested_model=model,
            mode=config.mode,
            timeout_seconds=float(task.budget_spec["timeout_minutes"]) * 60,
        )
        profile = load_kimi_profile(adapter.profile_root)
        agent_profile: AgentProfile = to_agent_profile(profile, config.effective_config_hash)
        outcome = execute_run(
            conn,
            record.id,
            adapter,
            run_spec,
            policy=ExecutionPolicy(),
            profile=agent_profile,
            runtime_dir=runtime_dir,
            sandbox_root=sandbox_root,
        )
        return _summary(conn, get_run(conn, record.id), outcome, runtime_dir)
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print("警告：会消耗少量 Kimi 额度；只有显式传 --yes 才会真实调用 Kimi。", file=sys.stderr)
    if not args.yes:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": "confirmation_required",
                        "message": "真实执行需要显式传 --yes",
                    },
                },
                ensure_ascii=False,
            )
        )
        return 2
    try:
        result = run_sample(args.model)
    except AgentsCompareError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {"code": exc.code, "message": exc.message, "details": exc.details},
                },
                ensure_ascii=False,
            )
        )
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
