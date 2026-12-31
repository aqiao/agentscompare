from __future__ import annotations

import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agentscompare import paths, store
from agentscompare.errors import AgentsCompareError

_PROJECT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GIT_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


@dataclass(frozen=True)
class ProjectRecord:
    id: str
    name: str
    repo_path: str
    default_branch: str
    base_commit: str
    created_at: str


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for name in _GIT_ENV_VARS:
        env.pop(name, None)
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise AgentsCompareError(
            "git_not_found", f"找不到 git 可执行文件，无法检查项目仓库：{repo}"
        ) from exc


def _default_branch(repo: Path) -> str:
    origin_head = _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD")
    if origin_head.returncode == 0:
        branch = origin_head.stdout.strip().removeprefix("refs/remotes/origin/")
        if branch:
            return branch

    local_head = _git(repo, "symbolic-ref", "HEAD")
    if local_head.returncode == 0 and local_head.stdout.strip():
        return local_head.stdout.strip().removeprefix("refs/heads/")

    raise AgentsCompareError(
        "project_default_branch_unknown",
        f"无法确定默认分支：origin/HEAD 不存在且 HEAD 处于分离状态，项目路径：{repo}",
    )


def _validate_git_repo(repo: Path) -> None:
    result = _git(repo, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        reason = result.stderr.strip() or "git rev-parse --show-toplevel 执行失败"
        raise AgentsCompareError(
            "project_not_git_repo", f"路径不是独立 Git 仓库根目录：{repo}；原因：{reason}"
        )
    top_level = Path(result.stdout.strip()).resolve()
    if top_level != repo:
        raise AgentsCompareError(
            "project_not_git_repo",
            f"路径不是独立 Git 仓库根目录：{repo}；Git 根目录实际为：{top_level}",
        )


def register_project(conn: sqlite3.Connection, path: Path) -> ProjectRecord:
    repo = Path(path).resolve()
    if not repo.is_dir():
        raise AgentsCompareError(
            "project_path_not_found", f"项目路径不存在或不是目录：{repo}"
        )

    projects_dir = paths.workspace_root() / "projects"
    if repo.parent != projects_dir:
        raise AgentsCompareError(
            "project_outside_projects_dir",
            f"项目必须直接位于工作区 projects/ 下，不能是 projects/ 自身或更深层目录：{repo}",
        )

    project_id = repo.name
    if not _PROJECT_NAME.fullmatch(project_id):
        raise AgentsCompareError(
            "project_invalid_name",
            f"项目目录名 {project_id!r} 不符合 ID 规则 "
            f"^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$：{repo}",
        )

    _validate_git_repo(repo)

    head = _git(repo, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise AgentsCompareError(
            "project_no_commits", f"项目仓库没有提交，无法解析 HEAD：{repo}"
        )
    base_commit = head.stdout.strip()
    default_branch = _default_branch(repo)
    repo_path = f"projects/{project_id}"
    record = ProjectRecord(
        id=project_id,
        name=project_id,
        repo_path=repo_path,
        default_branch=default_branch,
        base_commit=base_commit,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )

    with store.transaction(conn):
        existing = conn.execute(
            "SELECT id, repo_path FROM project WHERE id = ? OR repo_path = ?",
            (project_id, repo_path),
        ).fetchone()
        if existing is not None:
            raise AgentsCompareError(
                "project_already_registered",
                f"项目 ID 或路径已登记，不能覆盖已有记录：{repo_path}（{repo}）",
            )
        try:
            conn.execute(
                """
                INSERT INTO project (
                    id, name, repo_path, default_branch, base_commit, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.name,
                    record.repo_path,
                    record.default_branch,
                    record.base_commit,
                    record.created_at,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise AgentsCompareError(
                "project_already_registered",
                f"项目 ID 或路径已登记，不能覆盖已有记录：{repo_path}（{repo}）",
            ) from exc

    return record
