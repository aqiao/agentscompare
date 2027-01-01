import json
import os
import stat
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from agentscompare import paths, store
from agentscompare import sandbox as sandbox_module
from agentscompare.errors import AgentsCompareError
from agentscompare.projects import register_project
from agentscompare.runs import RunConfig, create_run, get_run, transition_run
from agentscompare.sandbox import (
    SANDBOX_ID_PATTERN,
    create_sandbox,
    find_orphan_sandboxes,
    load_sandbox,
    prepare_run_sandbox,
    remove_sandbox,
    sandbox_env,
)
from agentscompare.tasks import approve_task, create_requirement

GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


@dataclass
class RepoHistory:
    path: Path
    base: str
    later: str
    feature: str


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "control").mkdir(parents=True)
    (root / "projects").mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    return root


@pytest.fixture
def sandbox_root(tmp_path, workspace, monkeypatch):
    root = tmp_path / "sandboxes"
    monkeypatch.setenv("AGENTSCOMPARE_WORKSPACE", str(workspace))
    monkeypatch.setenv("AGENTSCOMPARE_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("AGENTSCOMPARE_SANDBOX_ROOT", str(root))
    return root


def git_result(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for name in GIT_ENV_VARS:
        env.pop(name, None)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def git(repo: Path, *args: str) -> str:
    result = git_result(repo, *args)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def repo_history(workspace):
    path = workspace / "projects" / "project-test"
    result = subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    git(path, "config", "user.name", "AgentsCompare Tests")
    git(path, "config", "user.email", "tests@example.invalid")

    (path / "tracked.txt").write_text("initial\n", encoding="utf-8")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-m", "initial")
    (path / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-m", "baseline")
    base = git(path, "rev-parse", "HEAD")
    git(path, "tag", "baseline-light", base)
    git(path, "tag", "-a", "baseline-annotated", "-m", "baseline tag", base)

    git(path, "checkout", "-b", "feature", base)
    (path / "feature.txt").write_text("newer branch\n", encoding="utf-8")
    git(path, "add", "feature.txt")
    git(path, "commit", "-m", "feature after baseline")
    feature = git(path, "rev-parse", "HEAD")

    git(path, "checkout", "main")
    (path / "later.txt").write_text("later main\n", encoding="utf-8")
    git(path, "add", "later.txt")
    git(path, "commit", "-m", "main after baseline")
    later = git(path, "rev-parse", "HEAD")
    git(path, "update-ref", "refs/remotes/origin/main", later)
    return RepoHistory(path, base, later, feature)


@pytest.fixture
def db(sandbox_root, tmp_path):
    conn = store.connect(tmp_path / "runtime" / "state.db")
    store.migrate(conn)
    yield conn
    conn.close()


@pytest.fixture
def project(db, repo_history):
    return register_project(db, repo_history.path)


@pytest.fixture
def ready_task(db, workspace, project, repo_history):
    spec = {
        "requirement": {
            "id": "REQ-test",
            "version": 1,
            "project_id": project.id,
            "title": "Test requirement",
            "goal": "Create sandboxes",
            "non_goals": [],
            "acceptance": ["Sandboxes are isolated"],
            "constraints": [],
        },
        "tasks": [
            {
                "id": "A",
                "version": 1,
                "title": "Task A",
                "goal": "Implement A",
                "non_goals": [],
                "depends_on": [],
                "base_commit": repo_history.base,
                "acceptance": ["A works"],
                "verification": {"command": "pytest"},
                "budget": {"timeout_minutes": 10, "max_retries": 1},
                "task_class": "feature",
                "size_class": "M",
                "comparison_grade": False,
            }
        ],
    }
    requirement = workspace / "control" / "requirement.yaml"
    requirement.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    create_requirement(db, requirement)
    approve_task(db, "A")
    return "A"


def new_run(db, task_id):
    return create_run(
        db,
        task_id,
        RunConfig(agent_type="kimi", requested_model=None, mode=None),
    )


@pytest.mark.plan("A-08-AC1")
def test_sandboxes_are_outside_workspace_and_unique(repo_history, workspace, sandbox_root):
    first = create_sandbox(repo_history.path, repo_history.base, run_id="run-1")
    second = create_sandbox(repo_history.path, repo_history.base, run_id="run-2")

    for sandbox in (first, second):
        assert sandbox.path.parent == sandbox_root.resolve()
        assert paths.workspace_root() not in sandbox.path.parents
        assert SANDBOX_ID_PATTERN.fullmatch(sandbox.path.name)
        assert sandbox.path.name == sandbox.id
        assert sandbox.repo_dir == sandbox.path / "repo"
        assert sandbox.tmp_dir == sandbox.path / "tmp"
        assert stat.S_IMODE(sandbox.path.stat().st_mode) == 0o700
        assert stat.S_IMODE(sandbox.tmp_dir.stat().st_mode) == 0o700
        metadata_path = sandbox.path / "sandbox.json"
        assert stat.S_IMODE(metadata_path.stat().st_mode) == 0o600
        assert load_sandbox(sandbox.path) == sandbox
        created_at = datetime.fromisoformat(sandbox.created_at)
        assert created_at.utcoffset().total_seconds() == 0
        assert created_at.microsecond == 0
    assert stat.S_IMODE(sandbox_root.stat().st_mode) == 0o700
    assert first.path != second.path


@pytest.mark.plan("A-08-AC2")
def test_clone_contains_only_baseline_history(repo_history, sandbox_root):
    expected = git(repo_history.path, "rev-list", repo_history.base).splitlines()

    sandbox = create_sandbox(repo_history.path, repo_history.base)

    assert (sandbox.repo_dir / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
    assert git(sandbox.repo_dir, "status", "--porcelain") == ""
    assert git(sandbox.repo_dir, "branch", "-a").splitlines() == ["* main"]
    assert git(sandbox.repo_dir, "tag") == ""
    assert git(sandbox.repo_dir, "log", "--all", "--format=%H").splitlines() == expected
    assert git(sandbox.repo_dir, "remote") == ""
    assert not (sandbox.repo_dir / ".git" / "objects" / "info" / "alternates").exists()
    assert not (sandbox.repo_dir / ".git" / "FETCH_HEAD").exists()
    assert git(sandbox.repo_dir, "rev-parse", "HEAD") == repo_history.base
    assert git_result(sandbox.repo_dir, "cat-file", "-e", repo_history.later).returncode != 0
    assert git_result(sandbox.repo_dir, "cat-file", "-e", repo_history.feature).returncode != 0


@pytest.mark.plan("A-08-AC3")
def test_remove_rejects_unsafe_targets_and_preserves_external_data(
    repo_history, workspace, sandbox_root, tmp_path
):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "keep.txt"
    outside_file.write_text("keep\n", encoding="utf-8")
    retained = create_sandbox(repo_history.path, repo_history.base)
    removable = create_sandbox(repo_history.path, repo_history.base)

    external_link = sandbox_root / ("a" * 32)
    external_link.symlink_to(outside, target_is_directory=True)
    sandbox_link = sandbox_root / ("b" * 32)
    sandbox_link.symlink_to(retained.path, target_is_directory=True)
    invalid_name = sandbox_root / "invalid-name"
    invalid_name.mkdir()
    (invalid_name / "keep.txt").write_text("keep\n", encoding="utf-8")
    missing_metadata = sandbox_root / ("c" * 32)
    missing_metadata.mkdir()
    (missing_metadata / "keep.txt").write_text("keep\n", encoding="utf-8")
    dotdot_escape = missing_metadata / ".." / ".." / "outside"

    rejected = [
        outside,
        sandbox_root,
        workspace,
        repo_history.path,
        external_link,
        sandbox_link,
        invalid_name,
        missing_metadata,
        dotdot_escape,
    ]
    for target in rejected:
        with pytest.raises(AgentsCompareError) as error:
            remove_sandbox(target)
        assert error.value.code in {"sandbox_path_outside_root", "sandbox_invalid"}
        assert target.exists() or target.is_symlink()

    assert outside_file.read_text(encoding="utf-8") == "keep\n"
    assert (invalid_name / "keep.txt").exists()
    assert (missing_metadata / "keep.txt").exists()
    assert (repo_history.path / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
    assert retained.path.exists()

    internal_link = removable.path / "external-link"
    internal_link.symlink_to(outside, target_is_directory=True)
    remove_sandbox(removable.path)
    assert not removable.path.exists()
    assert outside_file.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.plan("A-08-AC4")
def test_sandbox_changes_do_not_touch_source_worktree(repo_history, sandbox_root):
    def source_state():
        return (
            git(repo_history.path, "status", "--porcelain"),
            git(repo_history.path, "for-each-ref"),
            git(repo_history.path, "rev-parse", "HEAD"),
        )

    before = source_state()
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    assert (sandbox.repo_dir / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
    assert git(sandbox.repo_dir, "status", "--porcelain") == ""
    (sandbox.repo_dir / "tracked.txt").write_text("changed in sandbox\n", encoding="utf-8")
    (sandbox.repo_dir / "new.txt").write_text("new in sandbox\n", encoding="utf-8")
    git(sandbox.repo_dir, "add", "tracked.txt", "new.txt")
    git(sandbox.repo_dir, "config", "user.name", "Sandbox Tests")
    git(sandbox.repo_dir, "config", "user.email", "sandbox@example.invalid")
    git(sandbox.repo_dir, "commit", "-m", "sandbox commit")
    git(sandbox.repo_dir, "branch", "candidate")

    assert source_state() == before


def test_sandbox_env_replaces_temp_and_removes_git_variables(repo_history, sandbox_root):
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    base = {"PATH": "/bin", "TMPDIR": "/old", **{name: "wrong" for name in GIT_ENV_VARS}}
    original = base.copy()

    env = sandbox_env(sandbox, base)

    assert base == original
    assert env["PATH"] == "/bin"
    for name in ("TMPDIR", "TMP", "TEMP", "TEMPDIR"):
        assert env[name] == str(sandbox.tmp_dir)
    for name in GIT_ENV_VARS:
        assert name not in env


def test_missing_base_commit_leaves_no_sandbox(repo_history, sandbox_root):
    with pytest.raises(AgentsCompareError) as error:
        create_sandbox(repo_history.path, "0" * 40)

    assert error.value.code == "sandbox_base_commit_not_found"
    assert str(repo_history.path) in error.value.message
    assert not sandbox_root.exists()


def test_clone_failure_cleans_only_the_new_sandbox(
    repo_history, sandbox_root, monkeypatch
):
    existing = create_sandbox(repo_history.path, repo_history.base)
    original = sandbox_module._clone_git

    def fail_fetch(repo, operation, *args):
        if operation == "fetch":
            raise AgentsCompareError(
                "sandbox_clone_failed", "模拟 fetch 失败", {"stderr": "simulated"}
            )
        original(repo, operation, *args)

    monkeypatch.setattr(sandbox_module, "_clone_git", fail_fetch)
    with pytest.raises(AgentsCompareError) as error:
        create_sandbox(repo_history.path, repo_history.base)

    assert error.value.code == "sandbox_clone_failed"
    assert list(sandbox_root.iterdir()) == [existing.path]


def test_metadata_failure_cleans_incomplete_sandbox(
    repo_history, sandbox_root, monkeypatch
):
    def fail_write(path, sandbox):
        raise OSError("simulated metadata failure")

    monkeypatch.setattr(sandbox_module, "_write_metadata", fail_write)
    with pytest.raises(OSError, match="simulated metadata failure"):
        create_sandbox(repo_history.path, repo_history.base)

    assert list(sandbox_root.iterdir()) == []


def test_metadata_rewrite_is_atomic_and_initial_write_is_exclusive(
    repo_history, sandbox_root, monkeypatch
):
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    metadata_path = sandbox.path / "sandbox.json"
    original = metadata_path.read_bytes()
    updated = replace(sandbox, run_id="updated-run")
    original_replace = sandbox_module.os.replace

    def fail_replace(source, target):
        assert Path(source).parent == metadata_path.parent
        assert Path(target) == metadata_path
        raise OSError("模拟原子替换失败")

    monkeypatch.setattr(sandbox_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="模拟原子替换失败"):
        sandbox_module._write_metadata(metadata_path, updated, atomic_replace=True)

    assert metadata_path.read_bytes() == original
    assert list(metadata_path.parent.glob(f".{metadata_path.name}.*")) == []
    monkeypatch.setattr(sandbox_module.os, "replace", original_replace)
    sandbox_module._write_metadata(metadata_path, updated, atomic_replace=True)
    assert load_sandbox(sandbox.path).run_id == "updated-run"
    with pytest.raises(FileExistsError):
        sandbox_module._write_metadata(metadata_path, sandbox)
    assert load_sandbox(sandbox.path).run_id == "updated-run"


def test_prepare_run_sandbox_records_path_and_rejects_reassignment(
    db, ready_task, sandbox_root
):
    run = new_run(db, ready_task)

    sandbox = prepare_run_sandbox(db, run.id)

    recorded = get_run(db, run.id)
    assert recorded.sandbox_path == str(sandbox.path)
    assert recorded.status == run.status == "created"
    assert sandbox.run_id == run.id
    assert sandbox.project_id == run.project_id
    with pytest.raises(AgentsCompareError) as error:
        prepare_run_sandbox(db, run.id)
    assert error.value.code == "sandbox_already_assigned"


def test_prepare_run_sandbox_requires_existing_project(db, ready_task, monkeypatch):
    run = new_run(db, ready_task)
    monkeypatch.setattr(
        sandbox_module.runs,
        "get_run",
        lambda conn, run_id: replace(run, project_id="missing"),
    )

    with pytest.raises(AgentsCompareError) as error:
        prepare_run_sandbox(db, run.id)

    assert error.value.code == "run_project_not_found"


def test_find_orphan_sandboxes_classifies_each_reason(
    db, ready_task, repo_history, sandbox_root
):
    active_run = new_run(db, ready_task)
    active = prepare_run_sandbox(db, active_run.id)
    terminal_run = new_run(db, ready_task)
    terminal = prepare_run_sandbox(db, terminal_run.id)
    transition_run(db, terminal_run.id, "cancelled")
    unrecorded_run = new_run(db, ready_task)
    not_recorded = create_sandbox(
        repo_history.path, repo_history.base, run_id=unrecorded_run.id
    )
    missing_run = create_sandbox(repo_history.path, repo_history.base, run_id="run_missing")
    no_metadata = sandbox_root / ("d" * 32)
    no_metadata.mkdir()

    orphans = find_orphan_sandboxes(db)

    by_path = {orphan.path: orphan for orphan in orphans}
    assert active.path not in by_path
    assert by_path[no_metadata].reason == "no_metadata"
    assert by_path[no_metadata].run_id is None
    assert by_path[missing_run.path].reason == "run_not_found"
    assert by_path[missing_run.path].run_id == "run_missing"
    assert by_path[terminal.path].reason == "run_terminal"
    assert by_path[not_recorded.path].reason == "not_recorded"
    assert orphans == sorted(orphans, key=lambda orphan: orphan.path)
    assert find_orphan_sandboxes(db, root=sandbox_root / "missing") == []


def test_load_rejects_invalid_metadata_without_modifying_it(repo_history, sandbox_root):
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    metadata = sandbox.path / "sandbox.json"
    metadata.write_text("not json\n", encoding="utf-8")

    with pytest.raises(AgentsCompareError) as error:
        load_sandbox(sandbox.path)

    assert error.value.code == "sandbox_invalid"
    assert metadata.read_text(encoding="utf-8") == "not json\n"


def test_load_supports_legacy_metadata_without_git_config_digests(
    repo_history, sandbox_root
):
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    metadata_path = sandbox.path / "sandbox.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    del metadata["git_config_digests"]
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    loaded = load_sandbox(sandbox.path)

    assert loaded.git_config_digests is None


@pytest.mark.parametrize(
    "digests",
    [
        [],
        "config",
        {"config": "0" * 63},
        {"config": "A" * 64},
        {"config": 0},
    ],
)
def test_load_rejects_invalid_git_config_digests(repo_history, sandbox_root, digests):
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    metadata_path = sandbox.path / "sandbox.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["git_config_digests"] = digests
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    with pytest.raises(AgentsCompareError) as error:
        load_sandbox(sandbox.path)

    assert error.value.code == "sandbox_invalid"


@pytest.mark.parametrize("mode", [0o000, 0o200, 0o300, 0o500, 0o600])
def test_restricted_directories_are_removed(repo_history, sandbox_root, mode):
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    restricted = sandbox.path / "restricted"
    restricted.mkdir()
    (restricted / "file.txt").write_text("content\n", encoding="utf-8")
    restricted.chmod(mode)

    remove_sandbox(sandbox.path)

    assert not sandbox.path.exists()


def test_failed_removal_preserves_metadata_for_retry(
    repo_history, sandbox_root, monkeypatch
):
    sandbox = create_sandbox(repo_history.path, repo_history.base)
    metadata = sandbox.path / "sandbox.json"
    original_rmtree = sandbox_module.shutil.rmtree

    def fail_once(path):
        monkeypatch.setattr(sandbox_module.shutil, "rmtree", original_rmtree)
        raise OSError(f"模拟删除失败：{path}")

    monkeypatch.setattr(sandbox_module.shutil, "rmtree", fail_once)
    with pytest.raises(OSError, match="模拟删除失败"):
        remove_sandbox(sandbox.path)

    assert metadata.is_file()
    assert load_sandbox(sandbox.path) == sandbox
    remove_sandbox(sandbox.path)
    assert not sandbox.path.exists()


def test_global_hooks_are_disabled_during_clone(
    repo_history, sandbox_root, monkeypatch, tmp_path
):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    marker = tmp_path / "post-checkout-ran"
    hook = hooks / "post-checkout"
    hook.write_text(
        "#!/bin/sh\nprintf 'ran\\n' > \"$POST_CHECKOUT_MARKER\"\n", encoding="utf-8"
    )
    hook.chmod(0o755)
    monkeypatch.setenv("POST_CHECKOUT_MARKER", str(marker))
    git(repo_history.path, "config", "--global", "core.hooksPath", str(hooks))

    sandbox = create_sandbox(repo_history.path, repo_history.base)

    assert not marker.exists()
    assert (sandbox.repo_dir / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"


def test_git_environment_does_not_interfere_with_clone(
    repo_history, sandbox_root, monkeypatch, tmp_path
):
    for name in GIT_ENV_VARS:
        monkeypatch.setenv(name, str(tmp_path / "wrong" / name))

    sandbox = create_sandbox(repo_history.path, repo_history.base)

    assert git(sandbox.repo_dir, "rev-parse", "HEAD") == repo_history.base


def test_missing_git_has_stable_error(repo_history, sandbox_root, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))

    with pytest.raises(AgentsCompareError) as error:
        create_sandbox(repo_history.path, repo_history.base)

    assert error.value.code == "git_not_found"
    assert not sandbox_root.exists()


def test_metadata_records_frozen_fields(repo_history, sandbox_root):
    sandbox = create_sandbox(
        repo_history.path,
        repo_history.base,
        branch="release",
        run_id="run-test",
        project_id="project-test",
    )

    metadata = json.loads((sandbox.path / "sandbox.json").read_text(encoding="utf-8"))
    assert metadata == {
        "schema_version": 1,
        "sandbox_id": sandbox.id,
        "run_id": "run-test",
        "project_id": "project-test",
        "base_commit": repo_history.base,
        "branch": "release",
        "created_at": sandbox.created_at,
        "git_config_digests": dict(sandbox.git_config_digests),
    }
    assert "config" in sandbox.git_config_digests
    assert all(
        len(digest) == 64 and digest == digest.lower()
        for digest in sandbox.git_config_digests.values()
    )
    assert git(sandbox.repo_dir, "branch", "-a").splitlines() == ["* release"]
    assert os.environ["AGENTSCOMPARE_SANDBOX_ROOT"] == str(sandbox_root)

def test_global_smudge_filters_are_ignored_during_checkout(repo_history, sandbox_root):
    (repo_history.path / ".gitattributes").write_text("tracked.txt filter=host\n", encoding="utf-8")
    git(repo_history.path, "add", ".gitattributes")
    git(repo_history.path, "commit", "-m", "host filter attributes")
    base = git(repo_history.path, "rev-parse", "HEAD")
    git(repo_history.path, "config", "--global", "filter.host.smudge", "sed s/baseline/smudged/")
    git(repo_history.path, "config", "--global", "filter.host.clean", "cat")

    sandbox = create_sandbox(repo_history.path, base)

    assert (sandbox.repo_dir / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
