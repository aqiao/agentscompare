import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "control").mkdir(parents=True)
    (root / "projects").mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    return root


@pytest.fixture
def cli_env(workspace, tmp_path):
    return {
        "AGENTSCOMPARE_WORKSPACE": str(workspace),
        "AGENTSCOMPARE_RUNTIME_DIR": str(tmp_path / "runtime"),
    }


def run_cli(*args: str, cwd: Path = ROOT, env_extra: dict[str, str] | None = None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTSCOMPARE_")}
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "agentscompare", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        check=False,
    )


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def init_repo(path: Path, *, commit: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    git(path, "config", "user.name", "AgentsCompare Tests")
    git(path, "config", "user.email", "tests@example.invalid")
    if commit:
        (path / "tracked.txt").write_text("project content\n", encoding="utf-8")
        git(path, "add", "tracked.txt")
        git(path, "commit", "-m", "initial")
    return path


def project_count(cli_env: dict[str, str]) -> int:
    db_path = Path(cli_env["AGENTSCOMPARE_RUNTIME_DIR"]) / "state.db"
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM project").fetchone()[0]
    finally:
        conn.close()


def assert_error(proc, code: str, path: Path, cli_env: dict[str, str]) -> None:
    assert proc.returncode == 1, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    assert str(path.resolve()) in payload["error"]["message"]
    assert project_count(cli_env) == 0


@pytest.mark.plan("A-03-AC1")
@pytest.mark.parametrize("outer_git", [False, True])
def test_non_git_project_directory_is_rejected(workspace, cli_env, outer_git):
    if outer_git:
        init_repo(workspace, commit=False)
    project = workspace / "projects" / "plain"
    project.mkdir()

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert_error(proc, "project_not_git_repo", project, cli_env)


@pytest.mark.plan("A-03-AC1")
@pytest.mark.parametrize("location", ["outside", "workspace", "projects", "nested"])
def test_directories_outside_direct_projects_children_are_rejected(
    workspace, cli_env, tmp_path, location
):
    candidates = {
        "outside": tmp_path / "outside",
        "workspace": workspace / "elsewhere",
        "projects": workspace / "projects",
        "nested": workspace / "projects" / "parent" / "child",
    }
    project = candidates[location]
    project.mkdir(parents=True, exist_ok=True)

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert_error(proc, "project_outside_projects_dir", project, cli_env)


@pytest.mark.plan("A-03-AC2")
def test_registration_records_head_and_local_default_branch(workspace, cli_env):
    project = init_repo(workspace / "projects" / "demo")
    head = git(project, "rev-parse", "HEAD")

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    record = payload["data"]
    assert record["id"] == record["name"] == "demo"
    assert record["repo_path"] == "projects/demo"
    assert record["default_branch"] == "main"
    assert record["base_commit"] == head
    assert re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", record["base_commit"])
    created_at = datetime.fromisoformat(record["created_at"])
    assert created_at.utcoffset().total_seconds() == 0
    assert created_at.microsecond == 0

    conn = sqlite3.connect(Path(cli_env["AGENTSCOMPARE_RUNTIME_DIR"]) / "state.db")
    try:
        row = conn.execute(
            "SELECT id, name, repo_path, default_branch, base_commit, created_at "
            "FROM project WHERE id = 'demo'"
        ).fetchone()
    finally:
        conn.close()
    assert row == ("demo", "demo", "projects/demo", "main", head, record["created_at"])


@pytest.mark.plan("A-03-AC2")
def test_origin_head_takes_precedence_over_local_branch(workspace, cli_env):
    project = init_repo(workspace / "projects" / "demo")
    git(project, "update-ref", "refs/remotes/origin/release", "HEAD")
    git(project, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/release")

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["data"]["default_branch"] == "release"


@pytest.mark.plan("A-03-AC2")
def test_local_default_branch_with_same_named_tag(workspace, cli_env):
    project = init_repo(workspace / "projects" / "demo")
    git(project, "tag", "main")

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["data"]["default_branch"] == "main"


@pytest.mark.plan("A-03-AC2")
def test_origin_default_branch_with_ambiguous_local_branch(workspace, cli_env):
    project = init_repo(workspace / "projects" / "demo")
    git(project, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(project, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(project, "branch", "origin/main", "main")

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["data"]["default_branch"] == "main"


@pytest.mark.plan("A-03-AC3")
def test_registered_project_is_invisible_to_outer_git_status(workspace, cli_env):
    init_repo(workspace, commit=False)
    (workspace / ".gitignore").write_text((ROOT / ".gitignore").read_text(encoding="utf-8"))
    project = init_repo(workspace / "projects" / "isolated")

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert proc.returncode == 0, proc.stderr
    status = git(workspace, "status", "--porcelain", "--untracked-files=all")
    assert not any(line[3:].startswith("projects/isolated/") for line in status.splitlines())


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_missing_or_non_directory_path_is_rejected(workspace, cli_env, kind):
    project = workspace / "projects" / "candidate"
    if kind == "file":
        project.write_text("not a directory", encoding="utf-8")

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert_error(proc, "project_path_not_found", project, cli_env)


@pytest.mark.parametrize("name", [".hidden", "bad name", "a" * 65])
def test_invalid_project_name_is_rejected(workspace, cli_env, name):
    project = workspace / "projects" / name
    project.mkdir()

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert_error(proc, "project_invalid_name", project, cli_env)


def test_repository_without_commits_is_rejected(workspace, cli_env):
    project = init_repo(workspace / "projects" / "empty", commit=False)

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert_error(proc, "project_no_commits", project, cli_env)


def test_detached_head_without_origin_head_is_rejected(workspace, cli_env):
    project = init_repo(workspace / "projects" / "detached")
    git(project, "checkout", "--detach", "HEAD")

    proc = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert_error(proc, "project_default_branch_unknown", project, cli_env)


def test_duplicate_registration_does_not_overwrite_existing_record(workspace, cli_env):
    project = init_repo(workspace / "projects" / "demo")
    first = run_cli("--json", "project", "add", str(project), env_extra=cli_env)
    assert first.returncode == 0, first.stderr
    original = json.loads(first.stdout)["data"]

    second = run_cli("--json", "project", "add", str(project), env_extra=cli_env)

    assert second.returncode == 1
    assert json.loads(second.stdout)["error"]["code"] == "project_already_registered"
    conn = sqlite3.connect(Path(cli_env["AGENTSCOMPARE_RUNTIME_DIR"]) / "state.db")
    try:
        rows = conn.execute(
            "SELECT id, name, repo_path, default_branch, base_commit, created_at FROM project"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [
        (
            original["id"],
            original["name"],
            original["repo_path"],
            original["default_branch"],
            original["base_commit"],
            original["created_at"],
        )
    ]


def test_missing_git_executable_has_stable_error(workspace, cli_env, tmp_path):
    project = init_repo(workspace / "projects" / "demo")
    env = cli_env | {"PATH": str(tmp_path / "empty-bin")}

    proc = run_cli("--json", "project", "add", str(project), env_extra=env)

    assert_error(proc, "git_not_found", project, cli_env)


def test_caller_git_environment_does_not_interfere(workspace, cli_env, tmp_path):
    project = init_repo(workspace / "projects" / "demo")
    env = cli_env | {
        "GIT_DIR": str(tmp_path / "wrong-git-dir"),
        "GIT_WORK_TREE": str(tmp_path),
        "GIT_INDEX_FILE": str(tmp_path / "wrong-index"),
        "GIT_COMMON_DIR": str(tmp_path / "wrong-common-dir"),
    }

    proc = run_cli("--json", "project", "add", str(project), env_extra=env)

    assert proc.returncode == 0, proc.stderr


def test_text_output_prints_every_record_field(workspace, cli_env):
    project = init_repo(workspace / "projects" / "demo")

    proc = run_cli("project", "add", str(project), env_extra=cli_env)

    assert proc.returncode == 0, proc.stderr
    lines = dict(line.split(": ", 1) for line in proc.stdout.strip().splitlines())
    assert list(lines) == [
        "id",
        "name",
        "repo_path",
        "default_branch",
        "base_commit",
        "created_at",
    ]
    assert lines["repo_path"] == "projects/demo"
    assert lines["base_commit"] == git(project, "rev-parse", "HEAD")
