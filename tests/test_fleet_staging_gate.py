import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
import fleet_staging_gate as gate  # noqa: E402


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def release_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")

    script = repo / "scripts" / "a.py"
    script.parent.mkdir()
    script.write_bytes(b'print("v1")\n')
    binary = repo / "assets" / "data.bin"
    binary.parent.mkdir()
    binary.write_bytes(b"\x00\xff\n\x00")
    _git(repo, "add", "scripts/a.py", "assets/data.bin")
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@e",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "v1",
    )
    _git(repo, "tag", "v1")

    prod_root = tmp_path / "releases"
    old_release = prod_root / "v0"
    old_release.mkdir(parents=True)
    (prod_root / "current").symlink_to("v0", target_is_directory=True)
    return repo, prod_root


def _gate_paths(tmp_path):
    return tmp_path / "control" / "approval.json", tmp_path / "control" / "state.json"


def test_verified_gate_writes_approval_without_touching_production_current(
    release_repo, tmp_path
):
    repo, prod_root = release_repo
    current = prod_root / "current"
    original_link = os.readlink(current)
    original_prod_entries = sorted(prod_root.iterdir())
    approval_file, state_file = _gate_paths(tmp_path)
    calls = []

    def runner(cmd, cwd, timeout):
        calls.append((cmd, cwd, timeout))
        return {"exit_code": 0, "output": f"passed {cmd}"}

    result = gate.run_release_gate(
        repo,
        "v1",
        prod_root,
        approval_file,
        state_file,
        ["scripts/a.py"],
        ["compile", "smoke"],
        runner=runner,
    )

    staging_dir = tmp_path / "releases-staging" / "v1"
    assert result["status"] == "verified"
    assert result["cached"] is False
    assert result["release_id"] == "v1"
    assert Path(result["staging_dir"]) == staging_dir
    assert not staging_dir.is_relative_to(prod_root)
    assert (staging_dir / "scripts" / "a.py").read_bytes() == b'print("v1")\n'
    assert [call[0] for call in calls] == ["compile", "smoke"]
    assert all(call[1] == staging_dir for call in calls)
    assert all(call[2] == 300 for call in calls)

    approval = gate.read_prod_approval(approval_file)
    assert approval is not None
    assert approval["release_id"] == "v1"
    assert approval["staging_verified"] is True
    assert approval["staging_dir"] == str(staging_dir)
    assert approval["marker"] == ""
    assert approval_file.stat().st_mode & 0o777 == 0o644

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["releases"]["v1"]["status"] == "verified"
    assert state["releases"]["v1"]["gate_result"] == result["gate_result"]
    assert current.is_symlink()
    assert os.readlink(current) == original_link
    assert current.resolve() == prod_root / "v0"
    assert sorted(prod_root.iterdir()) == original_prod_entries


@pytest.mark.parametrize("has_old_approval", [True, False])
def test_failed_smoke_short_circuits_and_preserves_approval(
    release_repo, tmp_path, has_old_approval
):
    repo, prod_root = release_repo
    original_link = os.readlink(prod_root / "current")
    approval_file, state_file = _gate_paths(tmp_path)
    old_approval = b'{"release_id":"v0","staging_verified":true}\n'
    if has_old_approval:
        approval_file.parent.mkdir(parents=True)
        approval_file.write_bytes(old_approval)
    calls = []

    def runner(cmd, cwd, timeout):
        calls.append(cmd)
        exit_code = 1 if cmd == "second" else 0
        return {"exit_code": exit_code, "output": f"output for {cmd}"}

    result = gate.run_release_gate(
        repo,
        "v1",
        prod_root,
        approval_file,
        state_file,
        ["scripts/a.py"],
        ["first", "second", "third"],
        runner=runner,
    )

    assert result["status"] == "failed"
    assert result["cached"] is False
    assert calls == ["first", "second"]
    assert "third" not in calls
    assert len(result["gate_result"]["checks"]) == 2
    assert result["gate_result"]["failed_command"] == "second"
    if has_old_approval:
        assert approval_file.read_bytes() == old_approval
    else:
        assert not approval_file.exists()
    assert os.readlink(prod_root / "current") == original_link


def test_verified_cache_skips_runner_and_approval_rewrite(release_repo, tmp_path, monkeypatch):
    repo, prod_root = release_repo
    approval_file, state_file = _gate_paths(tmp_path)
    calls = []

    def runner(cmd, cwd, timeout):
        calls.append(cmd)
        return {"exit_code": 0, "output": "ok"}

    args = (repo, "v1", prod_root, approval_file, state_file, ["scripts/a.py"], ["smoke"])
    first = gate.run_release_gate(*args, runner=runner)
    approval_before = approval_file.read_bytes()
    monkeypatch.setattr(
        gate,
        "write_prod_approval",
        lambda *args, **kwargs: pytest.fail("cached verification rewrote approval"),
    )

    second = gate.run_release_gate(*args, runner=runner)

    assert first["cached"] is False
    assert second["cached"] is True
    assert second["status"] == "verified"
    assert second["gate_result"] == first["gate_result"]
    assert calls == ["smoke"]
    assert approval_file.read_bytes() == approval_before


def test_failed_cache_requires_explicit_retry(release_repo, tmp_path):
    repo, prod_root = release_repo
    approval_file, state_file = _gate_paths(tmp_path)
    calls = []
    should_pass = False

    def runner(cmd, cwd, timeout):
        calls.append(cmd)
        return {"exit_code": 0 if should_pass else 1, "output": "checked"}

    args = (repo, "v1", prod_root, approval_file, state_file, ["scripts/a.py"], ["smoke"])
    failed = gate.run_release_gate(*args, runner=runner)
    cached = gate.run_release_gate(*args, runner=runner)

    assert failed["status"] == "failed"
    assert cached["status"] == "failed"
    assert cached["cached"] is True
    assert calls == ["smoke"]
    assert not approval_file.exists()

    should_pass = True
    retried = gate.run_release_gate(*args, runner=runner, retry_failed=True)

    assert retried["status"] == "verified"
    assert retried["cached"] is False
    assert calls == ["smoke", "smoke"]
    assert gate.read_prod_approval(approval_file)["release_id"] == "v1"


@pytest.mark.parametrize(
    "gate_result",
    [
        {"passed": False, "staging_dir": "staging/v1"},
        {"passed": 1, "staging_dir": "staging/v1"},
        {"passed": True, "staging_dir": "staging/v0"},
        {"passed": True, "staging_dir": ""},
    ],
)
def test_approval_rejection_preserves_existing_file(tmp_path, gate_result):
    approval_file = tmp_path / "approval.json"
    original = b'{"release_id":"old"}\n'
    approval_file.write_bytes(original)

    with pytest.raises(ValueError):
        gate.write_prod_approval(approval_file, "v1", gate_result)

    assert approval_file.read_bytes() == original
    assert list(tmp_path.glob(".tmp-*-approval.json")) == []


@pytest.mark.parametrize("release_id", ["", "..", "../evil", "v1..v2", "a/b", "a" * 81, 1])
def test_build_rejects_invalid_release_id_without_writing(tmp_path, release_id):
    prod_root = tmp_path / "releases"

    with pytest.raises(ValueError):
        gate.build_staging_release(tmp_path / "repo", release_id, prod_root, ["a.py"])

    assert not gate.staging_root_for(prod_root).exists()


@pytest.mark.parametrize("rel_path", ["../secret", "scripts/../../secret", "/absolute"])
def test_build_rejects_unsafe_relative_paths(release_repo, rel_path):
    repo, prod_root = release_repo

    with pytest.raises(ValueError):
        gate.build_staging_release(repo, "v1", prod_root, [rel_path])


def test_build_reports_missing_git_path_and_preserves_binary_content(release_repo):
    repo, prod_root = release_repo

    with pytest.raises(ValueError, match="missing.py"):
        gate.build_staging_release(repo, "v1", prod_root, ["missing.py"])

    target = gate.staging_root_for(prod_root) / "v1"
    target.mkdir(parents=True, exist_ok=True)
    (target / "stale.txt").write_text("stale", encoding="utf-8")
    result = gate.build_staging_release(repo, "v1", prod_root, ["assets/data.bin"])

    assert result == target
    assert not (target / "stale.txt").exists()
    assert (target / "assets" / "data.bin").read_bytes() == b"\x00\xff\n\x00"


def test_staging_root_is_sibling_and_does_not_create_directories(tmp_path):
    prod_root = tmp_path / "releases"

    staging_root = gate.staging_root_for(prod_root)

    assert staging_root == tmp_path / "releases-staging"
    assert not staging_root.exists()


def test_checks_truncate_output_and_allow_empty_command_list(tmp_path):
    staging_dir = tmp_path / "v1"
    output = "x" * 1600 + "tail"

    result = gate.run_staging_checks(
        staging_dir,
        ["smoke"],
        runner=lambda cmd, cwd, timeout: {"exit_code": 0, "output": output},
    )
    empty = gate.run_staging_checks(staging_dir, [], runner=lambda *args: pytest.fail())

    assert result["passed"] is True
    assert result["failed_command"] is None
    assert result["checks"][0]["output_tail"] == output[-1500:]
    assert len(result["checks"][0]["output_tail"]) == 1500
    assert empty == {
        "passed": True,
        "staging_dir": str(staging_dir),
        "checks": [],
        "failed_command": None,
    }


def test_default_runner_timeout_preserves_output_and_stops(tmp_path, monkeypatch):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        raise subprocess.TimeoutExpired(
            args[0], kwargs["timeout"], output=b"partial stdout", stderr=b"partial stderr"
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)

    result = gate.run_staging_checks(tmp_path, ["first", "second"], timeout=7)

    assert len(calls) == 1
    assert result["passed"] is False
    assert result["failed_command"] == "first"
    assert result["checks"][0]["exit_code"] == -9
    assert "partial stdout" in result["checks"][0]["output_tail"]
    assert "partial stderr" in result["checks"][0]["output_tail"]
    assert "timed out" in result["checks"][0]["output_tail"]


def test_read_approval_returns_none_for_missing_or_damaged_files(tmp_path):
    approval_file = tmp_path / "approval.json"
    assert gate.read_prod_approval(approval_file) is None

    approval_file.write_text("not json", encoding="utf-8")
    assert gate.read_prod_approval(approval_file) is None

    approval_file.write_text("[]", encoding="utf-8")
    assert gate.read_prod_approval(approval_file) is None


def test_state_update_preserves_other_releases(release_repo, tmp_path):
    repo, prod_root = release_repo
    approval_file, state_file = _gate_paths(tmp_path)
    old_record = {
        "status": "failed",
        "gate_result": {"passed": False},
        "staging_dir": "old-staging/v0",
    }
    state_file.parent.mkdir(parents=True)
    state_file.write_text(
        json.dumps({"releases": {"v0": old_record}, "other": "preserved"}),
        encoding="utf-8",
    )

    result = gate.run_release_gate(
        repo,
        "v1",
        prod_root,
        approval_file,
        state_file,
        ["scripts/a.py"],
        [],
        runner=lambda *args: pytest.fail("empty commands must not invoke runner"),
    )

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert result["status"] == "verified"
    assert state["releases"]["v0"] == old_record
    assert state["other"] == "preserved"


def test_git_show_failure_does_not_write_state_or_approval(release_repo, tmp_path):
    repo, prod_root = release_repo
    approval_file, state_file = _gate_paths(tmp_path)

    with pytest.raises(ValueError, match="missing.py"):
        gate.run_release_gate(
            repo,
            "v1",
            prod_root,
            approval_file,
            state_file,
            ["missing.py"],
            ["smoke"],
            runner=lambda *args: pytest.fail("runner must not execute after build failure"),
        )

    assert not state_file.exists()
    assert not approval_file.exists()
