import hashlib
import json
import os
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentscompare import leases
from agentscompare.adapters.fake import FakeAdapter
from agentscompare.adapters.spi import AgentProfile, ExecutionPolicy, PreparedRun, RunSpec
from agentscompare.run_control import RunControlOptions, collect_run, execute_run, load_prepared
from agentscompare.runs import get_run
from agentscompare.store import connect, migrate

RUN_ID = "run-candidate-test"


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def run_git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def git(repo: Path, *args: str) -> str:
    return run_git("-C", str(repo), *args)


@pytest.fixture
def context(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / "control").mkdir(parents=True)
    (workspace / "projects").mkdir()
    (workspace / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("AGENTSCOMPARE_WORKSPACE", str(workspace))
    repo = workspace / "projects" / "source"
    run_git("init", "-b", "main", str(repo))
    git(repo, "config", "user.name", "Candidate Collection Tests")
    git(repo, "config", "user.email", "tests@example.invalid")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    (repo / "deleted.txt").write_text("delete me\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    base_commit = git(repo, "rev-parse", "HEAD")

    conn = connect(tmp_path / "state.db")
    migrate(conn)
    conn.execute(
        "INSERT INTO project (id, name, repo_path, default_branch, created_at) "
        "VALUES ('project-1', 'demo', 'projects/source', 'main', '2027-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO requirement "
        "(id, version, project_id, title, spec_path, spec_hash, acceptance_spec, status, "
        "created_at) VALUES ('requirement-1', 1, 'project-1', 'R', 'r.yaml', 'h', '[]', "
        "'draft', '2027-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO task "
        "(id, version, requirement_id, requirement_version, title, goal, non_goals, "
        "base_commit, depends_on, acceptance_spec, verification_spec, task_class, "
        "size_class, comparison_grade, budget_spec, status, created_at) "
        "VALUES ('task-1', 1, 'requirement-1', 1, 'T', 'g', '[]', ?, '[]', '[]', '{}', "
        "'feature', 'S', 0, '{}', 'draft', '2027-01-01T00:00:00Z')",
        (base_commit,),
    )
    conn.execute(
        "INSERT INTO run "
        "(id, task_id, task_version, project_id, base_commit, agent_type, lifecycle_stage, "
        "isolation_level, status, created_at) "
        "VALUES (?, 'task-1', 1, 'project-1', ?, 'fake', 'implementation', 'L1', 'created', "
        "'2027-01-01T00:00:00Z')",
        (RUN_ID, base_commit),
    )
    spec = RunSpec(
        run_id=RUN_ID,
        task_id="task-1",
        task_version=1,
        prompt="执行候选回收场景",
        requested_model=None,
        mode=None,
        timeout_seconds=5.0,
    )
    yield SimpleNamespace(
        conn=conn,
        repo=repo,
        spec=spec,
        runtime_dir=tmp_path / "runtime",
        sandbox_root=tmp_path / "sandboxes",
        tmp_path=tmp_path,
    )
    conn.close()


def options(**changes):
    values = {
        "grace_seconds": 0.05,
        "heartbeat_interval": 0.02,
        "lease_ttl": 2.0,
        "poll_interval": 0.01,
    }
    values.update(changes)
    return RunControlOptions(**values)


def execute(context, adapter, control_options=None):
    return execute_run(
        context.conn,
        RUN_ID,
        adapter,
        context.spec,
        policy=ExecutionPolicy(),
        profile=AgentProfile("clean"),
        options=control_options or options(),
        runtime_dir=context.runtime_dir,
        sandbox_root=context.sandbox_root,
    )


def worktree_state(repo: Path):
    state = {}
    for path in repo.rglob("*"):
        relative = path.relative_to(repo)
        if ".git" in relative.parts:
            continue
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if stat.S_ISLNK(mode):
            state[relative.as_posix()] = ("symlink", os.readlink(path))
        else:
            state[relative.as_posix()] = (bool(mode & 0o111), path.read_bytes())
    return state


def apply_patch(context, patch_path: Path) -> Path:
    clone = context.tmp_path / "baseline-clone"
    run_git("clone", "--no-hardlinks", str(context.repo), str(clone))
    git(clone, "apply", "--index", str(patch_path))
    return clone


def read_manifest(context):
    return json.loads(
        (context.runtime_dir / "runs" / RUN_ID / "changed-files.json").read_text(
            encoding="utf-8"
        )
    )


class BinaryFakeAdapter(FakeAdapter):
    def prepare(self, run_spec, sandbox, policy, profile):
        prepared = super().prepare(run_spec, sandbox, policy, profile)
        assert isinstance(prepared, PreparedRun)
        (sandbox.repo_dir / "binary.bin").write_bytes(b"\x00\xff\x10binary\x00")
        return prepared


@pytest.mark.plan("A-14-AC1")
def test_execute_run_patch_reproduces_sandbox_and_recollection_is_idempotent(context):
    adapter = BinaryFakeAdapter(
        {
            "steps": [
                {"op": "write_file", "path": "added.txt", "content": "added\n"},
                {"op": "write_file", "path": "tracked.txt", "content": "changed\n"},
                {"op": "delete_file", "path": "deleted.txt"},
                {"op": "exit", "code": 0},
            ]
        }
    )
    outcome = execute(context, adapter)

    assert outcome.status == "succeeded"
    run = get_run(context.conn, RUN_ID)
    sandbox_repo = Path(run.sandbox_path) / "repo"
    artifact_dir = context.runtime_dir / "runs" / RUN_ID
    patch_path = artifact_dir / "patch.diff"
    patch = patch_path.read_bytes()
    manifest_path = artifact_dir / "changed-files.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    assert outcome.candidate.patch_ref == f"runs/{RUN_ID}/patch.diff"
    assert b"GIT binary patch" in patch
    assert manifest["schema_version"] == 2
    assert manifest["base_commit"] == run.base_commit
    assert manifest["patch"] == {
        "path": "patch.diff",
        "sha256": hashlib.sha256(patch).hexdigest(),
        "size_bytes": len(patch),
    }
    assert {item["path"]: item["status"] for item in manifest["files"]} == {
        "added.txt": "A",
        "binary.bin": "A",
        "deleted.txt": "D",
        "tracked.txt": "M",
    }
    assert manifest["git_config"] == {
        "baseline_recorded": True,
        "changed": False,
        "changed_paths": [],
    }
    assert run.branch_name == manifest["candidate_branch"]
    assert run.branch_name == f"agent/requirement-1/task-1/{RUN_ID}"
    artifact_kinds = {
        row["path"]: row["kind"]
        for row in context.conn.execute(
            "SELECT path, kind FROM artifact WHERE run_id = ? AND path IN (?, ?)",
            (
                RUN_ID,
                f"runs/{RUN_ID}/patch.diff",
                f"runs/{RUN_ID}/changed-files.json",
            ),
        )
    }
    assert artifact_kinds == {
        f"runs/{RUN_ID}/patch.diff": "patch",
        f"runs/{RUN_ID}/changed-files.json": "candidate_commit",
    }

    clone = apply_patch(context, patch_path)

    assert worktree_state(clone) == worktree_state(sandbox_repo)
    assert git(clone, "write-tree") == manifest["candidate_tree"]
    assert (clone / "binary.bin").read_bytes() == b"\x00\xff\x10binary\x00"
    assert not (clone / "deleted.txt").exists()

    before = context.conn.execute(
        "SELECT id, path, sha256, size_bytes FROM artifact WHERE run_id = ? ORDER BY id", (RUN_ID,)
    ).fetchall()
    prepared = load_prepared(Path(run.sandbox_path))
    repeated = collect_run(context.conn, RUN_ID, adapter, prepared, runtime_dir=context.runtime_dir)
    after = context.conn.execute(
        "SELECT id, path, sha256, size_bytes FROM artifact WHERE run_id = ? ORDER BY id", (RUN_ID,)
    ).fetchall()
    assert repeated == outcome.candidate
    assert after == before
    assert patch_path.read_bytes() == patch
    assert manifest_path.read_bytes() == manifest_bytes


class CommittingFakeAdapter(FakeAdapter):
    def prepare(self, run_spec, sandbox, policy, profile):
        prepared = super().prepare(run_spec, sandbox, policy, profile)
        assert isinstance(prepared, PreparedRun)
        repo = sandbox.repo_dir
        git(repo, "config", "user.name", "Agent Test")
        git(repo, "config", "user.email", "agent@example.invalid")
        (repo / "committed.txt").write_text("committed\n", encoding="utf-8")
        (repo / "tracked.txt").write_text("changed by agent\n", encoding="utf-8")
        git(repo, "add", "committed.txt", "tracked.txt")
        git(repo, "commit", "-m", "agent commit")
        return prepared


@pytest.mark.plan("A-14-AC2")
def test_agent_commit_is_recovered_as_patch_from_original_base(context):
    outcome = execute(context, CommittingFakeAdapter("success"))

    assert outcome.status == "succeeded"
    run = get_run(context.conn, RUN_ID)
    sandbox_repo = Path(run.sandbox_path) / "repo"
    manifest = read_manifest(context)
    assert manifest["base_commit"] == run.base_commit
    assert manifest["agent_head"] == git(sandbox_repo, "rev-parse", "HEAD")
    assert manifest["agent_head"] != run.base_commit
    assert manifest["agent_commits"] == [manifest["agent_head"]]
    assert manifest["candidate_commit"] != manifest["agent_head"]
    assert git(sandbox_repo, "show", "-s", "--format=%P", manifest["candidate_commit"]) == (
        run.base_commit
    )
    assert {item["path"]: item["status"] for item in manifest["files"]} == {
        "committed.txt": "A",
        "hello.txt": "A",
        "tracked.txt": "M",
    }

    clone = apply_patch(context, context.runtime_dir / "runs" / RUN_ID / "patch.diff")

    assert worktree_state(clone) == worktree_state(sandbox_repo)
    assert git(clone, "write-tree") == manifest["candidate_tree"]


@pytest.mark.plan("A-14-AC3")
def test_candidate_branch_exists_only_in_sandbox(context):
    outcome = execute(context, FakeAdapter("success"))

    assert outcome.status == "succeeded"
    run = get_run(context.conn, RUN_ID)
    assert run.branch_name is not None
    assert git(context.repo, "for-each-ref", "refs/heads/agent") == ""
    assert run.branch_name not in git(context.repo, "branch", "-a")
    sandbox_repo = Path(run.sandbox_path) / "repo"
    manifest = read_manifest(context)
    assert git(sandbox_repo, "rev-parse", f"refs/heads/{run.branch_name}") == (
        manifest["candidate_commit"]
    )


@pytest.mark.plan("A-14-AC1")
def test_timeout_still_writes_candidate_patch(context):
    class TimeoutAdapter(FakeAdapter):
        def start(self, prepared_run):
            process = super().start(prepared_run)
            partial = prepared_run.sandbox.repo_dir / "partial.txt"
            deadline = time.monotonic() + 5
            while not partial.is_file() and time.monotonic() < deadline:
                assert process.poll() is None
                time.sleep(0.005)
            assert partial.is_file()
            return process

    outcome = execute(context, TimeoutAdapter("timeout"), options(timeout_seconds=0.2))

    assert outcome.status == "timed_out"
    assert outcome.candidate.patch_ref == f"runs/{RUN_ID}/patch.diff"
    patch = (context.runtime_dir / "runs" / RUN_ID / "patch.diff").read_bytes()
    assert b"partial.txt" in patch
    assert read_manifest(context)["files"][0]["path"] == "partial.txt"


@pytest.mark.plan("A-14-AC1")
def test_cancel_still_writes_candidate_patch(context):
    class CancelDuringPrepareAdapter(FakeAdapter):
        def prepare(self, run_spec, sandbox, policy, profile):
            prepared = super().prepare(run_spec, sandbox, policy, profile)
            assert isinstance(prepared, PreparedRun)
            (sandbox.repo_dir / "pending.txt").write_text("pending\n", encoding="utf-8")
            leases.request_cancel(context.conn, RUN_ID, "test cancel")
            return prepared

    outcome = execute(context, CancelDuringPrepareAdapter("success"))

    assert outcome.status == "cancelled"
    assert outcome.candidate.patch_ref == f"runs/{RUN_ID}/patch.diff"
    patch = (context.runtime_dir / "runs" / RUN_ID / "patch.diff").read_bytes()
    assert b"pending.txt" in patch
    assert read_manifest(context)["files"][0]["path"] == "pending.txt"
