import importlib.util
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).parents[1] / "scripts" / "fleet_red_green.py"
MODULE_SPEC = importlib.util.spec_from_file_location("fleet_red_green", MODULE_PATH)
assert MODULE_SPEC is not None and MODULE_SPEC.loader is not None
fleet_red_green = importlib.util.module_from_spec(MODULE_SPEC)
sys.modules[MODULE_SPEC.name] = fleet_red_green
MODULE_SPEC.loader.exec_module(fleet_red_green)

REGRESSION_TEST = """import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from calculator import double


def test_double():
    assert double(3) == 6
"""
PYTHON = shlex.quote(sys.executable)
TEST_COMMAND = f"{PYTHON} -m pytest tests/test_calculator.py -q -p no:cacheprovider"
FULL_TEST_COMMAND = f"{PYTHON} -m pytest -q -p no:cacheprovider"


@pytest.fixture(autouse=True)
def isolate_git_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)


def _git(repo_dir: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _make_repository(
    tmp_path: Path,
    test_content: str = REGRESSION_TEST,
    base_test_symlink: Path | None = None,
) -> tuple[Path, str, str]:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "tests@example.com")
    _git(repo_dir, "config", "user.name", "Test User")
    _git(repo_dir, "config", "commit.gpgsign", "false")

    (repo_dir / "src").mkdir()
    (repo_dir / "tests").mkdir()
    (repo_dir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo_dir / "src" / "calculator.py").write_text(
        "def double(value):\n    return value + 1\n",
        encoding="utf-8",
    )
    test_path = repo_dir / "tests" / "test_calculator.py"
    if base_test_symlink is not None:
        test_path.symlink_to(base_test_symlink)
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "base with bug")
    base_ref = _git(repo_dir, "rev-parse", "HEAD")

    (repo_dir / "src" / "calculator.py").write_text(
        "def double(value):\n    return value * 2\n",
        encoding="utf-8",
    )
    if test_path.is_symlink():
        test_path.unlink()
    test_path.write_text(test_content, encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "fix with regression test")
    head_ref = _git(repo_dir, "rev-parse", "HEAD")
    return repo_dir, base_ref, head_ref


def _make_work_root(tmp_path: Path) -> Path:
    work_root = tmp_path / "work"
    work_root.mkdir()
    (work_root / "keep.txt").write_text("keep me", encoding="utf-8")
    return work_root


def _assert_cleaned_up(repo_dir: Path, work_root: Path) -> None:
    assert not (work_root / "base-ws").exists()
    assert not (work_root / "head-ws").exists()
    assert (work_root / "keep.txt").read_text(encoding="utf-8") == "keep me"
    worktrees = _git(repo_dir, "worktree", "list").splitlines()
    assert len(worktrees) == 1
    assert worktrees[0].split(maxsplit=1)[0] == str(repo_dir)


def _repository_state(repo_dir: Path) -> tuple[str, str, str]:
    return (
        _git(repo_dir, "rev-parse", "HEAD"),
        _git(repo_dir, "symbolic-ref", "--short", "HEAD"),
        _git(repo_dir, "status", "--porcelain"),
    )


def test_verify_red_green_passes_without_touching_original_repository(tmp_path: Path) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path)
    work_root = _make_work_root(tmp_path)
    state_before = _repository_state(repo_dir)

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["src/calculator.py", "tests/test_calculator.py"],
    )

    assert result["passed"] is True
    assert result["reason"] == "OK"
    assert result["test_files"] == ["tests/test_calculator.py"]
    assert result["base_exit_code"] != 0
    assert result["head_exit_code"] == 0
    assert result["full_suite_exit_code"] == 0
    assert result["base_output_tail"]
    assert result["head_output_tail"] is not None
    assert result["full_output_tail"] is not None
    assert _repository_state(repo_dir) == state_before
    _assert_cleaned_up(repo_dir, work_root)
    assert "Red-Green 与全量测试均通过" in fleet_red_green.format_agent_feedback(result)


def test_verify_red_green_rejects_test_that_passes_on_base(tmp_path: Path) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path, "def test_true():\n    assert True\n")
    work_root = _make_work_root(tmp_path)

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["tests/test_calculator.py"],
    )

    assert result["passed"] is False
    assert result["reason"] == "RED_TEST_PASSED_ON_BASE"
    assert result["base_exit_code"] == 0
    assert result["head_exit_code"] is None
    assert result["full_suite_exit_code"] is None
    assert result["base_output_tail"] is not None
    assert result["head_output_tail"] is None
    assert result["full_output_tail"] is None
    _assert_cleaned_up(repo_dir, work_root)
    assert "Red 测试在基线上未失败" in fleet_red_green.format_agent_feedback(result)


def test_verify_red_green_requires_a_regression_test(tmp_path: Path) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path)
    work_root = _make_work_root(tmp_path)

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["src/calculator.py"],
    )

    assert result == {
        "passed": False,
        "reason": "NO_REGRESSION_TEST",
        "test_files": [],
        "base_exit_code": None,
        "head_exit_code": None,
        "full_suite_exit_code": None,
        "base_output_tail": None,
        "head_output_tail": None,
        "full_output_tail": None,
    }
    _assert_cleaned_up(repo_dir, work_root)
    assert "未新增回归测试" in fleet_red_green.format_agent_feedback(result)


def test_verify_red_green_rejects_candidate_test_symlink(tmp_path: Path) -> None:
    repo_dir, base_ref, _ = _make_repository(tmp_path)
    test_path = repo_dir / "tests" / "test_calculator.py"
    test_path.unlink()
    (repo_dir / "tests" / "helper.py").write_text(
        "def test_true():\n    assert True\n",
        encoding="utf-8",
    )
    test_path.symlink_to("helper.py")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "replace regression test with symlink")
    head_ref = _git(repo_dir, "rev-parse", "HEAD")
    work_root = _make_work_root(tmp_path)

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        raise AssertionError("runner must not be called")

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["src/calculator.py", "tests/test_calculator.py"],
        command_runner=runner,
    )

    assert result["passed"] is False
    assert result["reason"] == "NO_REGRESSION_TEST"
    assert result["test_files"] == []
    assert result["base_exit_code"] is None
    assert result["head_exit_code"] is None
    assert result["full_suite_exit_code"] is None
    _assert_cleaned_up(repo_dir, work_root)


def test_verify_red_green_does_not_follow_base_worktree_symlink(tmp_path: Path) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path)
    work_root = _make_work_root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    precious = outside / "precious.txt"
    precious.write_text("keep me", encoding="utf-8")
    (work_root / "base-ws").symlink_to(outside, target_is_directory=True)
    responses = iter(
        [
            {"exit_code": 1, "output_tail": "red failure"},
            {"exit_code": 0, "output_tail": "green passed"},
            {"exit_code": 0, "output_tail": "full passed"},
        ]
    )

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        return next(responses)

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["tests/test_calculator.py"],
        command_runner=runner,
    )

    assert result["passed"] is True
    assert precious.read_text(encoding="utf-8") == "keep me"
    _assert_cleaned_up(repo_dir, work_root)


def test_verify_red_green_replaces_candidate_test_symlink(tmp_path: Path) -> None:
    outside_test = tmp_path / "outside_test.py"
    original_content = "do not overwrite\n"
    outside_test.write_text(original_content, encoding="utf-8")
    repo_dir, base_ref, head_ref = _make_repository(tmp_path, base_test_symlink=outside_test)
    work_root = _make_work_root(tmp_path)
    responses = iter(
        [
            {"exit_code": 1, "output_tail": "red failure"},
            {"exit_code": 0, "output_tail": "green passed"},
            {"exit_code": 0, "output_tail": "full passed"},
        ]
    )

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        if cwd.name == "base-ws":
            candidate_test = cwd / "tests" / "test_calculator.py"
            assert not candidate_test.is_symlink()
            assert candidate_test.read_text(encoding="utf-8") == REGRESSION_TEST
        return next(responses)

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["tests/test_calculator.py"],
        command_runner=runner,
    )

    assert result["passed"] is True
    assert outside_test.read_text(encoding="utf-8") == original_content
    _assert_cleaned_up(repo_dir, work_root)


def test_verify_red_green_cleans_up_when_worktree_hook_fails(tmp_path: Path) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path)
    work_root = _make_work_root(tmp_path)
    hook = repo_dir / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        raise AssertionError("runner must not be called")

    with pytest.raises(subprocess.CalledProcessError):
        fleet_red_green.verify_red_green(
            repo_dir,
            base_ref,
            head_ref,
            TEST_COMMAND,
            FULL_TEST_COMMAND,
            work_root,
            ["tests/test_calculator.py"],
            command_runner=runner,
        )

    _assert_cleaned_up(repo_dir, work_root)


def test_verify_red_green_reports_green_failure_with_mock_runner(tmp_path: Path) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path)
    work_root = _make_work_root(tmp_path)
    responses = [
        {"exit_code": 1, "output_tail": "red failure"},
        {"exit_code": 7, "output_tail": "green boom"},
    ]
    calls = []

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        calls.append((command, cwd, timeout))
        return responses[len(calls) - 1]

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["tests/test_calculator.py"],
        command_runner=runner,
        timeout=123,
    )

    assert result["passed"] is False
    assert result["reason"] == "GREEN_TEST_FAILED"
    assert result["base_exit_code"] == 1
    assert result["head_exit_code"] == 7
    assert result["full_suite_exit_code"] is None
    assert result["base_output_tail"] == "red failure"
    assert result["head_output_tail"] == "green boom"
    assert result["full_output_tail"] is None
    assert calls == [
        (TEST_COMMAND, work_root / "base-ws", 123),
        (TEST_COMMAND, work_root / "head-ws", 123),
    ]
    _assert_cleaned_up(repo_dir, work_root)
    feedback = fleet_red_green.format_agent_feedback(result, max_chars=200)
    assert "Green 阶段测试失败" in feedback
    assert "退出码：7" in feedback
    assert "green boom" in feedback
    assert len(feedback) <= 200


def test_verify_red_green_reports_full_suite_failure_with_mock_runner(tmp_path: Path) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path)
    work_root = _make_work_root(tmp_path)
    responses = [
        {"exit_code": 2, "output_tail": "red failure"},
        {"exit_code": 0, "output_tail": "green passed"},
        {"exit_code": 4, "output_tail": "full suite boom"},
    ]
    calls = []

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        calls.append((command, cwd, timeout))
        return responses[len(calls) - 1]

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["tests/test_calculator.py"],
        command_runner=runner,
    )

    assert result["passed"] is False
    assert result["reason"] == "FULL_SUITE_FAILED"
    assert result["base_exit_code"] == 2
    assert result["head_exit_code"] == 0
    assert result["full_suite_exit_code"] == 4
    assert result["base_output_tail"] == "red failure"
    assert result["head_output_tail"] == "green passed"
    assert result["full_output_tail"] == "full suite boom"
    assert calls == [
        (TEST_COMMAND, work_root / "base-ws", 600),
        (TEST_COMMAND, work_root / "head-ws", 600),
        (FULL_TEST_COMMAND, work_root / "head-ws", 600),
    ]
    _assert_cleaned_up(repo_dir, work_root)
    feedback = fleet_red_green.format_agent_feedback(result, max_chars=200)
    assert "全量测试失败" in feedback
    assert "退出码：4" in feedback
    assert "full suite boom" in feedback
    assert len(feedback) <= 200
    assert len(fleet_red_green.format_agent_feedback(result, max_chars=40)) <= 40


def test_select_test_files_filters_deduplicates_and_sorts() -> None:
    changed_files = [
        "tests/test_z.py",
        "package/tests/test_a.py",
        "tests/nested/test_b.py",
        "tests/test_z.py",
        "test_root.py",
        "tests/helper.py",
        "tests/test_notes.txt",
        "src/test_a.py",
        "tests/test_dir/other.py",
        "src/tests.py",
    ]

    assert fleet_red_green.select_test_files(changed_files) == [
        "package/tests/test_a.py",
        "tests/nested/test_b.py",
        "tests/test_z.py",
    ]


def test_run_command_returns_merged_output(tmp_path: Path) -> None:
    script = "import sys; print('stdout text'); print('stderr text', file=sys.stderr)"

    result = fleet_red_green.run_command(
        f"{PYTHON} -c {shlex.quote(script)}",
        tmp_path,
        timeout=10,
    )

    assert result["exit_code"] == 0
    assert result["timed_out"] is False
    assert "stdout text" in result["output_tail"]
    assert "stderr text" in result["output_tail"]


def test_run_command_truncates_output_tail(tmp_path: Path) -> None:
    script = "print('x' * 5000)"

    result = fleet_red_green.run_command(
        f"{PYTHON} -c {shlex.quote(script)}",
        tmp_path,
        timeout=10,
    )

    assert result["exit_code"] == 0
    assert result["output_tail"] == "x" * 2999 + "\n"


def test_run_command_kills_process_group_on_timeout(tmp_path: Path) -> None:
    result = fleet_red_green.run_command("sleep 5", tmp_path, timeout=1)

    assert result["timed_out"] is True
    assert result["exit_code"] < 0
    assert len(result["output_tail"]) <= 3000


def test_format_agent_feedback_preserves_end_of_long_log() -> None:
    result = {
        "passed": False,
        "reason": "FULL_SUITE_FAILED",
        "full_suite_exit_code": 4,
        "full_output_tail": "x" * 3000 + "FINAL_ERROR",
    }

    feedback = fleet_red_green.format_agent_feedback(result)

    assert len(feedback) <= 2000
    assert "全量测试失败" in feedback
    assert "退出码：4" in feedback
    assert feedback.endswith("FINAL_ERROR")
    assert fleet_red_green.format_agent_feedback(result, max_chars=0) == ""


def test_verify_red_green_ignores_deleted_test_files(tmp_path: Path) -> None:
    repo_dir, _, _ = _make_repository(tmp_path)
    old_test = repo_dir / "tests" / "test_old.py"
    old_test.write_text("def test_old():\n    assert True\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "add old test")
    base_ref = _git(repo_dir, "rev-parse", "HEAD")

    old_test.unlink()
    new_test = repo_dir / "tests" / "test_new.py"
    new_test.write_text("def test_new():\n    assert True\n", encoding="utf-8")
    _git(repo_dir, "add", "--all")
    _git(repo_dir, "commit", "-m", "replace old test")
    head_ref = _git(repo_dir, "rev-parse", "HEAD")
    work_root = _make_work_root(tmp_path)
    responses = iter(
        [
            {"exit_code": 1, "output_tail": "red failure"},
            {"exit_code": 0, "output_tail": "green passed"},
            {"exit_code": 0, "output_tail": "full passed"},
        ]
    )

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        assert (cwd / "src" / "calculator.py").exists()
        assert (cwd / "tests" / "test_new.py").exists()
        if cwd.name == "base-ws":
            assert (cwd / "tests" / "test_old.py").exists()
        else:
            assert not (cwd / "tests" / "test_old.py").exists()
        return next(responses)

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["tests/test_old.py", "tests/test_new.py"],
        command_runner=runner,
    )

    assert result["passed"] is True
    assert result["test_files"] == ["tests/test_new.py"]
    assert result["base_exit_code"] == 1
    assert result["head_exit_code"] == 0
    assert result["full_suite_exit_code"] == 0
    _assert_cleaned_up(repo_dir, work_root)


def test_verify_red_green_rejects_only_deleted_test_files(tmp_path: Path) -> None:
    repo_dir, _, base_ref = _make_repository(tmp_path)
    (repo_dir / "tests" / "test_calculator.py").unlink()
    _git(repo_dir, "add", "--all")
    _git(repo_dir, "commit", "-m", "delete regression test")
    head_ref = _git(repo_dir, "rev-parse", "HEAD")
    work_root = _make_work_root(tmp_path)

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        raise AssertionError("runner must not be called")

    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        work_root,
        ["tests/test_calculator.py"],
        command_runner=runner,
    )

    assert result["passed"] is False
    assert result["reason"] == "NO_REGRESSION_TEST"
    assert result["test_files"] == []
    assert result["base_exit_code"] is None
    assert result["head_exit_code"] is None
    assert result["full_suite_exit_code"] is None
    _assert_cleaned_up(repo_dir, work_root)


def test_verify_red_green_resolves_relative_work_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir, base_ref, head_ref = _make_repository(tmp_path)
    work_root = _make_work_root(tmp_path)
    state_before = _repository_state(repo_dir)
    responses = iter(
        [
            {"exit_code": 1, "output_tail": "red failure"},
            {"exit_code": 0, "output_tail": "green passed"},
            {"exit_code": 0, "output_tail": "full passed"},
        ]
    )
    calls = []

    def runner(command: str, cwd: Path, timeout: int) -> dict:
        assert cwd.is_absolute()
        assert (cwd / "src" / "calculator.py").exists()
        calls.append(cwd)
        return next(responses)

    monkeypatch.chdir(tmp_path)
    result = fleet_red_green.verify_red_green(
        repo_dir,
        base_ref,
        head_ref,
        TEST_COMMAND,
        FULL_TEST_COMMAND,
        Path("work"),
        ["tests/test_calculator.py"],
        command_runner=runner,
    )

    assert result["passed"] is True
    assert calls == [work_root / "base-ws", work_root / "head-ws", work_root / "head-ws"]
    assert not (repo_dir / "work").exists()
    assert _repository_state(repo_dir) == state_before
    _assert_cleaned_up(repo_dir, work_root)


def test_run_command_kills_children_that_ignore_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fleet_red_green, "_TERMINATION_GRACE_SECONDS", 0.1)
    pid_file = tmp_path / "child.pid"
    command = (
        "(trap '' TERM; exec sleep 37) & child=$!; "
        f"printf '%s' \"$child\" > {shlex.quote(str(pid_file))}; wait"
    )

    result = fleet_red_green.run_command(command, tmp_path, timeout=1)

    assert result["timed_out"] is True
    assert result["exit_code"] < 0
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        deadline = time.monotonic() + 2
        while True:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= deadline:
                pytest.fail(f"child process {child_pid} survived process-group cleanup")
            time.sleep(0.02)
    finally:
        try:
            os.kill(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
