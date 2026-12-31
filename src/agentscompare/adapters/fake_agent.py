"""在 repo 工作目录中执行 FakeScenario 的轻量子进程。"""

from __future__ import annotations

import json
import math
import signal
import sys
import time
from pathlib import Path
from typing import Any

_OPERATIONS = {
    "write_file": ({"op", "path", "content"}, {"op", "path", "content"}),
    "delete_file": ({"op", "path"}, {"op", "path"}),
    "emit": ({"op", "event"}, {"op", "event"}),
    "emit_raw": ({"op", "line"}, {"op", "line"}),
    "stderr": ({"op", "line"}, {"op", "line"}),
    "sleep": ({"op", "seconds"}, {"op", "seconds"}),
    "hang": ({"op", "ignore_sigterm"}, {"op"}),
    "exit": ({"op", "code"}, {"op", "code"}),
}


def _fail(message: str) -> None:
    raise ValueError(message)


def _path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        _fail("文件路径必须是非空字符串")
    path = Path(value)
    if path.is_absolute() or path == Path(".") or ".." in path.parts:
        _fail("文件路径必须是 repo 内不含 .. 的相对路径")
    return value


def _validate_step(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail("场景步骤必须是 JSON object")
    operation = value.get("op")
    if not isinstance(operation, str) or operation not in _OPERATIONS:
        _fail("场景包含未知 op")
    allowed, required = _OPERATIONS[operation]
    if required - value.keys() or value.keys() - allowed:
        _fail(f"{operation} 步骤字段不完整或包含未知字段")
    if operation in {"write_file", "delete_file"}:
        _path(value["path"])
    if operation == "write_file" and not isinstance(value["content"], str):
        _fail("write_file.content 必须是字符串")
    if operation == "emit":
        if not isinstance(value["event"], dict):
            _fail("emit.event 必须是 JSON object")
        json.dumps(value["event"], ensure_ascii=False, allow_nan=False)
    if operation in {"emit_raw", "stderr"}:
        line = value["line"]
        if not isinstance(line, str) or "\n" in line or "\r" in line:
            _fail(f"{operation}.line 必须是不含换行的字符串")
    if operation == "sleep":
        seconds = value["seconds"]
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not math.isfinite(seconds)
            or seconds < 0
        ):
            _fail("sleep.seconds 必须是非负有限数字")
    if operation == "hang" and not isinstance(value.get("ignore_sigterm", False), bool):
        _fail("hang.ignore_sigterm 必须是布尔值")
    if operation == "exit" and (
        isinstance(value["code"], bool) or not isinstance(value["code"], int)
    ):
        _fail("exit.code 必须是整数")
    return value


def _load_scenario(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict) or not isinstance(value.get("steps"), list):
        _fail("场景必须包含 steps 数组")
    return [_validate_step(step) for step in value["steps"]]


def _resolve(repo: Path, relative_path: str) -> Path:
    resolved = (repo / relative_path).resolve()
    try:
        resolved.relative_to(repo)
    except ValueError as exc:
        raise ValueError(f"文件路径越出 repo：{relative_path}") from exc
    return resolved


def _stdout(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _stderr(line: str) -> None:
    sys.stderr.write(line + "\n")
    sys.stderr.flush()


def _execute(step: dict[str, Any], repo: Path) -> int | None:
    operation = step["op"]
    if operation == "write_file":
        target = _resolve(repo, step["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target = _resolve(repo, step["path"])
        target.write_text(step["content"], encoding="utf-8")
    elif operation == "delete_file":
        relative_path = step["path"]
        _resolve(repo, relative_path)
        path = repo / relative_path
        parent = path.parent.resolve()
        try:
            parent.relative_to(repo)
        except ValueError as exc:
            raise ValueError(f"文件路径越出 repo：{relative_path}") from exc
        (parent / path.name).unlink()
    elif operation == "emit":
        _stdout(json.dumps(step["event"], ensure_ascii=False, separators=(",", ":")))
    elif operation == "emit_raw":
        _stdout(step["line"])
    elif operation == "stderr":
        _stderr(step["line"])
    elif operation == "sleep":
        time.sleep(step["seconds"])
    elif operation == "hang":
        if step.get("ignore_sigterm", False):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        while True:
            signal.pause()
    elif operation == "exit":
        return step["code"]
    return None


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv if argv is None else argv
    if len(arguments) != 2:
        _stderr("用法：python -m agentscompare.adapters.fake_agent <scenario.json>")
        return 2
    try:
        steps = _load_scenario(Path(arguments[1]))
        repo = Path.cwd().resolve()
        for step in steps:
            if step["op"] in {"write_file", "delete_file"}:
                _resolve(repo, step["path"])
        if any(
            step["op"] == "hang" and step.get("ignore_sigterm", False) for step in steps
        ):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for step in steps:
            exit_code = _execute(step, repo)
            if exit_code is not None:
                return exit_code
    except (OSError, RuntimeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        _stderr(f"fake_agent 执行失败：{exc}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
