import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

_TERMINATION_GRACE_SECONDS = 15.0
_PROCESS_GROUP_POLL_INTERVAL = 0.05


def _process_group_exists(process_group_id: int) -> bool:
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_command(command: str, cwd: Path, timeout: int) -> dict:
    log_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False) as log_file:
            log_path = Path(log_file.name)
            process = subprocess.Popen(
                ["bash", "-lc", command],
                cwd=cwd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            timed_out = False
            try:
                exit_code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                process_group_id = process.pid
                try:
                    os.killpg(process_group_id, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + _TERMINATION_GRACE_SECONDS
                while time.monotonic() < deadline:
                    process.poll()
                    if not _process_group_exists(process_group_id):
                        break
                    time.sleep(_PROCESS_GROUP_POLL_INTERVAL)
                if _process_group_exists(process_group_id):
                    try:
                        os.killpg(process_group_id, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.wait()
                exit_code = -9

        output_tail = log_path.read_bytes().decode("utf-8", errors="replace")[-3000:]
        return {
            "exit_code": exit_code,
            "timed_out": timed_out,
            "output_tail": output_tail,
        }
    finally:
        if log_path is not None:
            log_path.unlink(missing_ok=True)


def prepare_detached_worktree(repo_dir: Path, ref: str, dest_dir: Path) -> Path:
    repo_dir = Path(repo_dir).resolve()
    dest_dir = Path(dest_dir).resolve()
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "worktree",
            "add",
            "--detach",
            str(dest_dir),
            ref,
        ],
        check=True,
        capture_output=True,
    )
    return dest_dir


def remove_worktree(repo_dir: Path, worktree_dir: Path) -> None:
    repo_dir = Path(repo_dir).resolve()
    worktree_dir = Path(worktree_dir)
    if worktree_dir.is_symlink():
        worktree_dir.unlink(missing_ok=True)
    else:
        worktree_dir = worktree_dir.resolve()
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_dir),
                "worktree",
                "remove",
                "--force",
                str(worktree_dir),
            ],
            check=False,
            capture_output=True,
        )
        if worktree_dir.exists():
            shutil.rmtree(worktree_dir, ignore_errors=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "worktree", "prune"],
        check=False,
        capture_output=True,
    )


def select_test_files(changed_files: list[str]) -> list[str]:
    selected = {
        path
        for path in changed_files
        if (path.startswith("tests/") or "/tests/" in path)
        and Path(path).name.startswith("test_")
        and path.endswith(".py")
    }
    return sorted(selected)


def _empty_result(test_files: list[str]) -> dict:
    return {
        "passed": False,
        "reason": "NO_REGRESSION_TEST",
        "test_files": test_files,
        "base_exit_code": None,
        "head_exit_code": None,
        "full_suite_exit_code": None,
        "base_output_tail": None,
        "head_output_tail": None,
        "full_output_tail": None,
    }


def _prepare_clean_worktree(repo_dir: Path, ref: str, dest_dir: Path) -> Path:
    remove_worktree(repo_dir, dest_dir)
    return prepare_detached_worktree(repo_dir, ref, dest_dir)


def verify_red_green(
    repo_dir: Path,
    base_ref: str,
    head_ref: str,
    test_command: str,
    full_test_command: str,
    work_root: Path,
    changed_files: list[str],
    command_runner: Callable | None = None,
    timeout: int = 600,
) -> dict:
    repo_dir = Path(repo_dir).resolve()
    work_root = Path(work_root).resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    test_files = select_test_files(changed_files)
    if not test_files:
        return _empty_result(test_files)

    subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--verify", f"{head_ref}^{{commit}}"],
        check=True,
        capture_output=True,
    )
    existing_test_files = []
    for path in test_files:
        tree_entry = subprocess.run(
            ["git", "-C", str(repo_dir), "ls-tree", "-z", head_ref, "--", path],
            check=True,
            capture_output=True,
        ).stdout
        if not tree_entry:
            continue
        mode = tree_entry.split(b" ", 1)[0]
        if mode not in {b"100644", b"100755"}:
            return _empty_result([])
        existing_test_files.append(path)
    test_files = existing_test_files
    result = _empty_result(test_files)
    if not test_files:
        return result

    runner = command_runner or run_command
    base_ws = work_root / "base-ws"
    head_ws = work_root / "head-ws"
    created_worktrees: list[Path] = []

    try:
        created_worktrees.append(base_ws)
        _prepare_clean_worktree(repo_dir, base_ref, base_ws)
        base_root = base_ws.resolve()
        for test_file in test_files:
            file_content = subprocess.run(
                ["git", "-C", str(repo_dir), "show", f"{head_ref}:{test_file}"],
                check=True,
                capture_output=True,
            ).stdout
            destination = base_ws / test_file
            destination_parent = destination.parent.resolve()
            if not destination_parent.is_relative_to(base_root):
                raise RuntimeError(f"测试文件路径越出 base 工作区：{test_file}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.is_symlink():
                destination.unlink()
            destination.write_bytes(file_content)

        base_result = runner(test_command, base_ws, timeout)
        result["base_exit_code"] = base_result["exit_code"]
        result["base_output_tail"] = base_result["output_tail"]
        if base_result["exit_code"] == 0:
            result["reason"] = "RED_TEST_PASSED_ON_BASE"
            return result

        created_worktrees.append(head_ws)
        _prepare_clean_worktree(repo_dir, head_ref, head_ws)
        head_result = runner(test_command, head_ws, timeout)
        result["head_exit_code"] = head_result["exit_code"]
        result["head_output_tail"] = head_result["output_tail"]
        if head_result["exit_code"] != 0:
            result["reason"] = "GREEN_TEST_FAILED"
            return result

        full_result = runner(full_test_command, head_ws, timeout)
        result["full_suite_exit_code"] = full_result["exit_code"]
        result["full_output_tail"] = full_result["output_tail"]
        if full_result["exit_code"] != 0:
            result["reason"] = "FULL_SUITE_FAILED"
            return result

        result["passed"] = True
        result["reason"] = "OK"
        return result
    finally:
        for worktree_dir in reversed(created_worktrees):
            remove_worktree(repo_dir, worktree_dir)


def format_agent_feedback(result: dict, max_chars: int = 2000) -> str:
    if max_chars <= 0:
        return ""
    if result["passed"]:
        return "Red-Green 与全量测试均通过。"[:max_chars]

    reason = result["reason"]
    messages = {
        "NO_REGRESSION_TEST": "未新增回归测试",
        "RED_TEST_PASSED_ON_BASE": "Red 测试在基线上未失败",
        "GREEN_TEST_FAILED": "Green 阶段测试失败",
        "FULL_SUITE_FAILED": "全量测试失败",
    }
    stages = {
        "RED_TEST_PASSED_ON_BASE": ("base_exit_code", "base_output_tail"),
        "GREEN_TEST_FAILED": ("head_exit_code", "head_output_tail"),
        "FULL_SUITE_FAILED": ("full_suite_exit_code", "full_output_tail"),
    }
    lines = [f"验证未通过：{messages.get(reason, '未知原因')}。"]
    if reason not in stages:
        return "\n".join(lines)[:max_chars]

    code_key, output_key = stages[reason]
    lines.append(f"退出码：{result.get(code_key)}")
    prefix = "\n".join(lines)
    output_tail = result.get(output_key)
    if not output_tail:
        return prefix[:max_chars]

    prefix += "\n日志尾部：\n"
    budget = max_chars - len(prefix)
    if budget <= 0:
        return prefix[:max_chars]
    return prefix + output_tail[-budget:]
