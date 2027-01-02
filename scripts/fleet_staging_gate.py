"""合并到 main 不等于部署生产；本模块只签发生产批准指针，不切换 current 软链接。"""

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path


def staging_root_for(prod_root: Path) -> Path:
    return prod_root.parent / (prod_root.name + "-staging")


def validate_release_id(release_id: str) -> str:
    if (
        not isinstance(release_id, str)
        or not release_id
        or len(release_id) > 80
        or re.fullmatch(r"[A-Za-z0-9._-]+", release_id) is None
        or ".." in release_id
    ):
        raise ValueError(f"invalid release_id: {release_id!r}")
    return release_id


def build_staging_release(
    repo_dir: Path, release_id: str, prod_root: Path, files: list[str]
) -> Path:
    validate_release_id(release_id)
    staging_root = staging_root_for(prod_root)
    target = staging_root / release_id

    if target.exists():
        if target.parent.resolve() != staging_root.resolve():
            raise ValueError(f"unsafe staging target: {target}")
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)

    for rel_path in files:
        if not isinstance(rel_path, str) or not rel_path:
            raise ValueError(f"invalid relative path: {rel_path!r}")
        path = Path(rel_path)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"invalid relative path: {rel_path!r}")
        result = subprocess.run(
            ["git", "-C", str(repo_dir), "show", f"{release_id}:{rel_path}"],
            capture_output=True,
        )
        if result.returncode != 0:
            raise ValueError(f"git show failed for {rel_path!r}")
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(result.stdout)

    return target


def _output_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _default_runner(cmd: str, cwd: Path, timeout: int) -> dict:
    try:
        result = subprocess.run(
            ["bash", "-lc", cmd],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {"exit_code": result.returncode, "output": result.stdout + result.stderr}
    except subprocess.TimeoutExpired as exc:
        output = _output_text(exc.stdout) + _output_text(exc.stderr)
        output += f"\ncommand timed out after {timeout} seconds"
        return {"exit_code": -9, "output": output}


def run_staging_checks(
    staging_dir: Path, commands: list[str], runner=None, timeout: int = 300
) -> dict:
    checks = []
    failed_command = None
    selected_runner = _default_runner if runner is None else runner
    for cmd in commands:
        result = selected_runner(cmd, staging_dir, timeout)
        exit_code = result["exit_code"]
        output = result["output"]
        checks.append(
            {
                "command": cmd,
                "exit_code": exit_code,
                "output_tail": output[-1500:],
            }
        )
        if exit_code != 0:
            failed_command = cmd
            break

    return {
        "passed": failed_command is None,
        "staging_dir": str(staging_dir),
        "checks": checks,
        "failed_command": failed_command,
    }


def _atomic_write_json(path: Path, data: dict, suffix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp-{os.getpid()}-{suffix}.json"
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_prod_approval(
    approval_file: Path,
    release_id: str,
    gate_result: dict,
    staging_marker: str = "",
) -> dict:
    staging_dir = gate_result.get("staging_dir")
    if (
        gate_result.get("passed") is not True
        or not staging_dir
        or Path(staging_dir).name != release_id
    ):
        raise ValueError("production approval requires a matching verified staging release")

    payload = {
        "release_id": release_id,
        "staging_verified": True,
        "approved_at": datetime.now(UTC).isoformat(),
        "staging_dir": str(staging_dir),
        "marker": staging_marker,
    }
    _atomic_write_json(approval_file, payload, "approval")
    return payload


def read_prod_approval(approval_file: Path) -> dict | None:
    try:
        data = json.loads(approval_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _load_state(state_file: Path) -> dict:
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"releases": {}}
    if not isinstance(state, dict) or not isinstance(state.get("releases"), dict):
        return {"releases": {}}
    return state


def _cached_release_result(release_id: str, record: dict, approval_file: Path) -> dict:
    return {
        "release_id": release_id,
        "status": record["status"],
        "gate_result": record["gate_result"],
        "staging_dir": record["staging_dir"],
        "approval_file": str(approval_file),
        "cached": True,
    }


def run_release_gate(
    repo_dir: Path,
    release_id: str,
    prod_root: Path,
    approval_file: Path,
    state_file: Path,
    files: list[str],
    smoke_commands: list[str],
    runner=None,
    retry_failed: bool = False,
) -> dict:
    validate_release_id(release_id)
    state = _load_state(state_file)
    record = state["releases"].get(release_id)
    if isinstance(record, dict):
        status = record.get("status")
        cacheable = status == "verified" or (status == "failed" and not retry_failed)
        if (
            cacheable
            and isinstance(record.get("gate_result"), dict)
            and isinstance(record.get("staging_dir"), str)
        ):
            return _cached_release_result(release_id, record, approval_file)

    staging_dir = build_staging_release(repo_dir, release_id, prod_root, files)
    gate_result = run_staging_checks(staging_dir, smoke_commands, runner=runner)
    status = "verified" if gate_result["passed"] else "failed"

    state = _load_state(state_file)
    state["releases"][release_id] = {
        "status": status,
        "gate_result": gate_result,
        "staging_dir": str(staging_dir),
    }
    _atomic_write_json(state_file, state, "state")

    if gate_result["passed"]:
        write_prod_approval(approval_file, release_id, gate_result)

    return {
        "release_id": release_id,
        "status": status,
        "gate_result": gate_result,
        "staging_dir": str(staging_dir),
        "approval_file": str(approval_file),
        "cached": False,
    }
