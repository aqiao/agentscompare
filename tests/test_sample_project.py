import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "make_sample_project.py"
EXPECTED_HEAD = "7947fd3ca633958237118a1cbe32c3843af780ed"
EXPECTED_TREE = "aa9d21ec22bc8fc470ec2c0ceee409b1089b140f"
GIT_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def isolated_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in GIT_ENV_VARS:
        env.pop(name, None)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def run_script(
    dest: Path | None = None,
    *,
    force: bool = False,
    cwd: Path = ROOT,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, str(SCRIPT)]
    if dest is not None:
        args.extend(["--dest", str(dest)])
    if force:
        args.append("--force")
    env = os.environ.copy()
    env.update(env_extra or {})
    return subprocess.run(args, capture_output=True, text=True, cwd=cwd, env=env, check=False)


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env=isolated_git_env(),
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def assert_success(proc: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["head"] == EXPECTED_HEAD
    assert payload["tree"] == EXPECTED_TREE
    assert payload["branch"] == "main"
    return payload


def make_changed_commit(repo: Path) -> str:
    git(repo, "config", "user.name", "Sample Project Test")
    git(repo, "config", "user.email", "sample-test@agentscompare.invalid")
    (repo / "changed.txt").write_text("changed\n", encoding="utf-8")
    git(repo, "add", "changed.txt")
    git(repo, "commit", "--no-verify", "-m", "Change the baseline")
    return git(repo, "rev-parse", "HEAD")


@pytest.mark.plan("A-04-AC1")
def test_generation_is_deterministic_and_idempotent(tmp_path):
    first_path = tmp_path / "first"
    second_path = tmp_path / "second"
    inherited_git_env = {name: str(tmp_path / f"invalid-{name}") for name in GIT_ENV_VARS}

    first = assert_success(run_script(first_path, env_extra=inherited_git_env))
    second = assert_success(run_script(second_path))

    assert first["head"] == second["head"] == EXPECTED_HEAD
    assert first["tree"] == second["tree"] == EXPECTED_TREE
    assert first["path"] == str(first_path.resolve())
    assert second["path"] == str(second_path.resolve())

    before = (
        git(first_path, "rev-parse", "HEAD"),
        git(first_path, "status", "--porcelain", "--untracked-files=all"),
        git(first_path, "reflog", "--format=%H"),
    )
    repeated = assert_success(run_script(first_path))
    after = (
        git(first_path, "rev-parse", "HEAD"),
        git(first_path, "status", "--porcelain", "--untracked-files=all"),
        git(first_path, "reflog", "--format=%H"),
    )

    assert repeated == first
    assert after == before


def test_generated_repository_has_frozen_metadata_and_passes_unittest(tmp_path):
    dest = tmp_path / "sample-duration"
    assert_success(run_script(dest))

    log = git(dest, "log", "--oneline")
    assert len(log.splitlines()) == 1
    assert log.endswith("Initial sample-duration baseline")
    assert git(dest, "rev-list", "--count", "HEAD") == "1"
    assert git(dest, "branch", "--show-current") == "main"

    metadata = git(
        dest,
        "show",
        "-s",
        "--format=%an%x00%ae%x00%ai%x00%cn%x00%ce%x00%ci",
        "HEAD",
    ).split("\0")
    assert metadata == [
        "AgentsCompare Sample",
        "sample@agentscompare.invalid",
        "2026-01-01 00:00:00 +0000",
        "AgentsCompare Sample",
        "sample@agentscompare.invalid",
        "2026-01-01 00:00:00 +0000",
    ]

    expected_files = [
        ".gitignore",
        "README.md",
        "pyproject.toml",
        "sample_duration/__init__.py",
        "tests/__init__.py",
        "tests/test_package.py",
    ]
    assert git(dest, "ls-tree", "-r", "--name-only", "HEAD").splitlines() == expected_files
    for relative in expected_files:
        assert stat.S_IMODE((dest / relative).stat().st_mode) == 0o644

    package_init = (dest / "sample_duration" / "__init__.py").read_text(encoding="utf-8")
    assert package_init == '__version__ = "0.1.0"\n'
    assert not (dest / "sample_duration" / "__main__.py").exists()

    tests = subprocess.run(
        ["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        capture_output=True,
        text=True,
        cwd=dest,
        check=False,
    )
    assert tests.returncode == 0, tests.stderr


def test_changed_repository_requires_force_and_force_rebuilds(tmp_path):
    dest = tmp_path / "sample-duration"
    assert_success(run_script(dest))
    changed_head = make_changed_commit(dest)
    assert changed_head != EXPECTED_HEAD

    refused = run_script(dest)

    assert refused.returncode != 0
    error = json.loads(refused.stdout)
    assert error["ok"] is False
    assert error["error"]["code"] == "destination_changed"
    assert git(dest, "rev-parse", "HEAD") == changed_head

    rebuilt = assert_success(run_script(dest, force=True))
    assert rebuilt["path"] == str(dest.resolve())
    assert git(dest, "rev-list", "--count", "HEAD") == "1"
    assert not (dest / "changed.txt").exists()


def test_force_refuses_to_delete_non_repository_root(tmp_path):
    dest = tmp_path / "plain-directory"
    dest.mkdir()
    sentinel = dest / "keep.txt"
    sentinel.write_text("do not delete\n", encoding="utf-8")

    proc = run_script(dest, force=True)

    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "destination_not_git_root"
    assert sentinel.read_text(encoding="utf-8") == "do not delete\n"


def test_default_destination_uses_workspace_override(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "control").mkdir(parents=True)
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")

    payload = assert_success(
        run_script(cwd=tmp_path, env_extra={"AGENTSCOMPARE_WORKSPACE": str(workspace)})
    )

    assert payload["path"] == str(workspace / "projects" / "sample-duration")
