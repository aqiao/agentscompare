"""Kimi Adapter 自动化测试使用的本地录制样本回放进程。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "kimi" / "2.11.1"
SESSION_ID = "00000000-0000-4000-8000-000000000001"
REQUIRED_OPTIONS = ("-m", "-p", "--agent-file", "--skills-dir")


def _validate_invocation(argv: list[str]) -> str | None:
    if not os.environ.get("KIMI_CODE_HOME"):
        return "KIMI_CODE_HOME is required"
    for option in REQUIRED_OPTIONS:
        if option not in argv:
            return f"missing option: {option}"
    try:
        output_format = argv[argv.index("--output-format") + 1]
    except (ValueError, IndexError):
        return "missing option: --output-format stream-json"
    if output_format != "stream-json":
        return "--output-format must be stream-json"
    if {"--yolo", "--auto", "--plan"} & set(argv):
        return "unsafe or unsupported Kimi option"
    return None


def _emit(value: dict) -> None:
    sys.stdout.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _run_scenario(scenario: str) -> int:
    if scenario == "success":
        Path("A11_PROBE.txt").write_text("A-11\nwrite-file-ok\n", encoding="utf-8")
        with (FIXTURES / "stream-json-write-file.jsonl").open("rb") as source:
            shutil.copyfileobj(source, sys.stdout.buffer)
        sys.stdout.flush()
        wire = (
            Path(os.environ["KIMI_CODE_HOME"])
            / "sessions"
            / "wd_replay"
            / SESSION_ID
            / "agents"
            / "main"
            / "wire.jsonl"
        )
        wire.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(FIXTURES / "session-write-file.jsonl", wire)
        return 0
    if scenario == "agent_error":
        _emit({"role": "meta", "type": "system.version", "version": "2.11.1"})
        _emit({"role": "assistant", "content": "replay failed after starting"})
        print("replay agent error", file=sys.stderr)
        return 1
    if scenario == "hang":
        _emit({"role": "meta", "type": "system.version", "version": "2.11.1"})
        Path("partial.txt").write_text("partial\n", encoding="utf-8")
        time.sleep(3600)
        return 0
    if scenario == "model_not_found":
        print("Error: model 'missing-model' does not exist", file=sys.stderr)
        return 1
    print(f"unknown replay scenario: {scenario}", file=sys.stderr)
    return 2


def main() -> int:
    separator = sys.argv.index("--") if "--" in sys.argv else len(sys.argv)
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", required=True)
    options = parser.parse_args(sys.argv[1:separator])
    kimi_argv = sys.argv[separator + 1 :] if separator < len(sys.argv) else []
    error = _validate_invocation(kimi_argv)
    if error is not None:
        print(error, file=sys.stderr)
        return 2
    return _run_scenario(options.scenario)


if __name__ == "__main__":
    raise SystemExit(main())
