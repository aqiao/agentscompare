from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
JOB_PATTERN = re.compile(r"^job-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
CONFIG_PATH = Path.home() / ".config/agentscompare/remote.json"
JOBS_PATH = Path.home() / ".local/share/agentscompare/jobs"
REVIEWS_PATH = Path.home() / ".local/share/agentscompare/reviews"
REMOTE_PATH = f"{Path.home()}/.local/bin:{Path.home()}/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin"


class FlowError(RuntimeError):
    pass


class FlowBlocked(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def local_config_path() -> Path:
    project_config = Path(__file__).resolve().parents[1] / "control/remote-agents.json"
    return project_config if project_config.is_file() else CONFIG_PATH


def load_config(path: str | None) -> dict[str, Any]:
    config_path = Path(path).expanduser() if path else local_config_path()
    return json.loads(config_path.read_text())


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def validate_repository(repository: str) -> None:
    if not REPO_PATTERN.fullmatch(repository):
        raise FlowError(f"无效仓库：{repository}，应为 owner/repo")


def validate_job_id(job_id: str) -> None:
    if not JOB_PATTERN.fullmatch(job_id):
        raise FlowError(f"无效任务 ID：{job_id}")


def parse_review(text: str, head_commit: str) -> dict[str, Any]:
    candidates = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates.append(text.strip())
    payload = None
    for candidate in reversed(candidates):
        try:
            decoded = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, dict) and decoded.get("verdict") in {
            "APPROVE",
            "REQUEST_CHANGES",
        }:
            payload = decoded
            break
    if payload is None:
        raise FlowError("Kiro 没有返回有效的结构化审查结论")
    findings = payload.get("findings", [])
    if not isinstance(findings, list) or not all(isinstance(finding, dict) for finding in findings):
        raise FlowError("Kiro 审查 findings 必须是对象数组")
    if payload["verdict"] == "REQUEST_CHANGES" and not findings:
        raise FlowError("REQUEST_CHANGES 必须至少包含一项 finding")
    review = {
        "verdict": payload["verdict"],
        "summary": str(payload.get("summary", "")),
        "findings": findings,
        "head_commit": head_commit,
        "reviewer": "kiro",
        "created_at": payload.get("created_at", utc_now()),
        "raw_output": payload.get("raw_output", text),
    }
    if payload.get("agent_version"):
        review["agent_version"] = payload["agent_version"]
    return review


def select_required_checks(
    checks: list[dict[str, Any]], required_names: list[str]
) -> tuple[list[dict[str, Any]], set[str]]:
    required = set(required_names)
    selected = [check for check in checks if check.get("name") in required]
    missing = required - {check.get("name") for check in selected}
    return selected, missing


def checks_outcome(checks: list[dict[str, Any]]) -> str:
    if any(check.get("bucket") in {"fail", "cancel"} for check in checks):
        return "failed"
    if any(check.get("bucket") == "pending" for check in checks):
        return "pending"
    return "passed"


def run_checked(
    arguments: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(
        arguments,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if process.returncode != 0:
        detail = process.stderr.strip() or process.stdout.strip()
        raise FlowError(f"命令失败（{process.returncode}）：{arguments[0]}\n{detail}")
    return process


def run_logged(
    arguments: list[str],
    *,
    cwd: Path,
    stdout_path: Path,
    stderr_path: Path,
    timeout: int,
    input_text: str | None = None,
) -> None:
    with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
        process = subprocess.Popen(
            arguments,
            cwd=cwd,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            text=True,
            start_new_session=True,
            env={**os.environ, "DO_NOT_TRACK": "1", "PATH": REMOTE_PATH},
        )
        try:
            if input_text is not None:
                assert process.stdin is not None
                process.stdin.write(input_text)
                process.stdin.close()
            return_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            raise FlowError(f"Agent 执行超时，日志：{stdout_path}") from None
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
            raise
    if return_code != 0:
        detail = stderr_path.read_text(errors="replace")[-4000:]
        raise FlowError(f"Agent 退出码 {return_code}：{detail}")


def update_state(job_dir: Path, **changes: Any) -> dict[str, Any]:
    state_path = job_dir / "state.json"
    state = json.loads(state_path.read_text())
    state.update(changes)
    state["updated_at"] = utc_now()
    atomic_json(state_path, state)
    return state


def review_comment(review: dict[str, Any], round_number: int) -> str:
    lines = [
        f"## Kiro 自动审查 · 第 {round_number} 轮",
        "",
        f"- 结论：**{review['verdict']}**",
        f"- 候选提交：`{review['head_commit']}`",
        "",
        review["summary"],
    ]
    for finding in review["findings"]:
        location = str(finding.get("file", ""))
        if finding.get("line") is not None:
            location += f":{finding['line']}"
        lines.extend(
            [
                "",
                f"### {finding.get('severity', 'info')} `{location}`",
                str(finding.get("reason", "")),
                str(finding.get("suggestion", "")),
            ]
        )
    return "\n".join(lines)


def implementation_prompt(spec: dict[str, Any], review: dict[str, Any] | None) -> str:
    prompt = f"""你负责实现 GitHub 仓库 {spec["repository"]} 中的开发任务。

任务标题：{spec["title"]}

任务说明：
{spec["task"]}

要求：
- 当前目录是独立克隆，只修改当前任务需要的文件。
- 阅读项目约定并运行与改动相关的测试。
- 不要 push、创建 PR、merge、修改主分支或修改全局配置。
- 可以提交，也可以留下未提交变更，控制器会统一回收。
- 完成后简述实现和实际执行的测试。
"""
    if spec.get("test_command"):
        prompt += f"\n任务指定的验证命令：{spec['test_command']}\n"
    if review:
        prompt += f"""

这是上一轮的审查或 CI 结果。请修复所有阻塞问题；修复后代码会重新经过完整审查：
{json.dumps(review, ensure_ascii=False, indent=2)}
"""
    return prompt


def review_prompt(spec: dict[str, Any]) -> str:
    test_instruction = spec.get("test_command") or "根据项目约定选择并运行相关验证"
    return f"""你是独立代码审查者。当前目录是仓库 {spec["repository"]} 的候选提交
{spec["head_commit"]}，基线分支是 {spec["base_branch"]}，PR 为 {spec["pr_url"]}。

原始开发任务：
{spec["task"]}

请审查 `git diff origin/{spec["base_branch"]}...HEAD`。
重点检查正确性、回归、安全、边界条件和测试覆盖。
验证要求：{test_instruction}。
你只能读取代码、运行只读命令和测试；不得修改候选代码、提交、push 或 merge。测试生成的缓存可以保留。

最终只输出一个 json 代码块，不要附加其他说明，格式：
```json
{{
  "verdict": "APPROVE 或 REQUEST_CHANGES",
  "summary": "总体结论",
  "findings": [
    {{
      "severity": "blocker 或 major 或 minor",
      "file": "相对路径",
      "line": 1,
      "reason": "问题及影响",
      "suggestion": "具体修复建议"
    }}
  ]
}}
```
没有阻塞或重要问题时使用 APPROVE，findings 可以为空数组；存在必须修复的问题时使用 REQUEST_CHANGES。
"""


def create_pull_request(spec: dict[str, Any], repo_dir: Path, branch: str) -> str:
    body = (
        f"{spec['task']}\n\n---\n"
        f"Remote-Run: {spec['job_id']}\n"
        "Workflow: Kimi implementation → Kiro review → Kimi merge"
    )
    result = run_checked(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            spec["repository"],
            "--base",
            spec["base_branch"],
            "--head",
            branch,
            "--title",
            spec["title"],
            "--body",
            body,
        ],
        cwd=repo_dir,
    )
    return result.stdout.strip()


def wait_for_checks(spec: dict[str, Any], pr_url: str, repo_dir: Path) -> dict[str, Any] | None:
    deadline = time.monotonic() + int(spec["checks_timeout_seconds"])
    required = spec.get("required_checks", [])
    while True:
        process = subprocess.run(
            [
                "gh",
                "pr",
                "checks",
                pr_url,
                "--repo",
                spec["repository"],
                "--json",
                "name,bucket,state,link,workflow",
            ],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if process.returncode != 0:
            if "no checks" not in (process.stderr + process.stdout).lower():
                raise FlowError(f"读取 CI 失败：{process.stderr.strip()}")
            checks = []
        else:
            checks = json.loads(process.stdout)
        checks, missing = select_required_checks(checks, required)
        outcome = "pending" if missing else checks_outcome(checks)
        if outcome == "passed":
            return None
        if outcome == "failed":
            findings = [
                {
                    "severity": "blocker",
                    "file": check.get("name", "CI"),
                    "reason": f"CI 失败：{check.get('state')}",
                    "suggestion": check.get("link", "查看 CI 日志并修复"),
                }
                for check in checks
                if check.get("bucket") in {"fail", "cancel"}
            ]
            return {
                "verdict": "REQUEST_CHANGES",
                "summary": "自动检查失败，需要修复后重新审查",
                "findings": findings,
                "reviewer": "ci",
            }
        if time.monotonic() >= deadline:
            detail = f"，缺少：{sorted(missing)}" if missing else ""
            raise FlowBlocked(f"等待必需 CI 完成超时{detail}，未执行合并")
        time.sleep(int(spec["checks_poll_seconds"]))


def merge_approved(
    spec: dict[str, Any],
    job_dir: Path,
    repo_dir: Path,
    pr_url: str,
    head_commit: str,
    review: dict[str, Any],
) -> None:
    current = json.loads(
        run_checked(
            [
                "gh",
                "pr",
                "view",
                pr_url,
                "--repo",
                spec["repository"],
                "--json",
                "state,headRefOid",
            ],
            cwd=repo_dir,
        ).stdout
    )
    if current["state"] != "OPEN" or current["headRefOid"] != head_commit:
        raise FlowError("PR 状态或候选提交已变化，需要重新审查")
    update_state(job_dir, stage="merging", review=review)
    merge_prompt = f"""请完成 PR {pr_url} 的合并。
Kiro 已在候选提交 {head_commit} 上给出 APPROVE，控制器也已确认必需 CI 检查通过。
在当前仓库执行：gh pr merge {pr_url} --merge
不要修改代码、rebase、强制推送或合并其他 PR。完成后确认 PR 状态为 MERGED。
"""
    run_logged(
        ["kimi", "--output-format", "stream-json", "-p", merge_prompt],
        cwd=repo_dir,
        stdout_path=job_dir / "merge.jsonl",
        stderr_path=job_dir / "merge.stderr.log",
        timeout=600,
    )
    merged = json.loads(
        run_checked(
            [
                "gh",
                "pr",
                "view",
                pr_url,
                "--repo",
                spec["repository"],
                "--json",
                "state,mergedAt,mergeCommit,url",
            ],
            cwd=repo_dir,
        ).stdout
    )
    if merged["state"] != "MERGED":
        raise FlowError("Kimi 合并阶段结束，但 PR 尚未合并")
    update_state(
        job_dir,
        status="done",
        stage="merged",
        merge_commit=merged["mergeCommit"]["oid"],
        merged_at=merged["mergedAt"],
    )


def run_job(job_id: str, config: dict[str, Any]) -> None:
    validate_job_id(job_id)
    job_dir = JOBS_PATH / job_id
    spec = json.loads((job_dir / "spec.json").read_text())
    spec.setdefault("required_checks", config["required_checks"])
    validate_repository(spec["repository"])
    repo_dir = job_dir / "repo"
    branch = f"agent/{job_id}"
    previous_state = json.loads((job_dir / "state.json").read_text())
    try:
        if previous_state["status"] == "done":
            return
        if repo_dir.is_dir() and previous_state.get("pr_url"):
            pr_url = previous_state["pr_url"]
            head_commit = previous_state["head_commit"]
            round_number = previous_state["round"]
            review_path = job_dir / f"review-{round_number}.json"
            review = parse_review(review_path.read_text(), head_commit)
            if review["verdict"] != "APPROVE":
                raise FlowError("当前恢复入口只支持已通过 Kiro 审查的候选")
            update_state(job_dir, status="running", stage="checking", error=None)
            ci_review = wait_for_checks(spec, pr_url, repo_dir)
            if ci_review is not None:
                raise FlowBlocked("恢复后必需 CI 未通过，需要新的修复轮次")
            merge_approved(spec, job_dir, repo_dir, pr_url, head_commit, review)
            return
        update_state(job_dir, status="running", stage="cloning")
        run_checked(
            [
                "git",
                "clone",
                "--branch",
                spec["base_branch"],
                "--single-branch",
                f"https://github.com/{spec['repository']}.git",
                str(repo_dir),
            ],
            timeout=300,
        )
        run_checked(["git", "checkout", "-b", branch], cwd=repo_dir)
        review = None
        pr_url = spec.get("pr_url")
        for round_number in range(1, int(spec["review_rounds"]) + 1):
            update_state(job_dir, stage="implementing", round=round_number, error=None)
            round_start_head = run_checked(
                ["git", "rev-parse", "HEAD"], cwd=repo_dir
            ).stdout.strip()
            run_logged(
                [
                    "kimi",
                    "--output-format",
                    "stream-json",
                    "-p",
                    implementation_prompt(spec, review),
                ],
                cwd=repo_dir,
                stdout_path=job_dir / f"implementation-{round_number}.jsonl",
                stderr_path=job_dir / f"implementation-{round_number}.stderr.log",
                timeout=int(spec["agent_timeout_seconds"]),
            )
            current_branch = run_checked(
                ["git", "branch", "--show-current"], cwd=repo_dir
            ).stdout.strip()
            if current_branch != branch:
                raise FlowError("实现 Agent 切换了任务分支")
            changed_files = run_checked(
                ["git", "status", "--porcelain"], cwd=repo_dir
            ).stdout.strip()
            head_changed = (
                run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
                != round_start_head
            )
            if not changed_files and not head_changed:
                raise FlowError(f"Kimi 在第 {round_number} 轮没有产生新变更")
            if changed_files:
                run_checked(["git", "add", "-A"], cwd=repo_dir)
                run_checked(
                    ["git", "commit", "-m", f"feat: {spec['title']}\n\nRemote-Run: {job_id}"],
                    cwd=repo_dir,
                )
            if spec.get("test_command"):
                run_logged(
                    ["bash", "-lc", spec["test_command"]],
                    cwd=repo_dir,
                    stdout_path=job_dir / f"tests-{round_number}.log",
                    stderr_path=job_dir / f"tests-{round_number}.stderr.log",
                    timeout=int(spec["agent_timeout_seconds"]),
                )
            run_checked(["git", "push", "--set-upstream", "origin", branch], cwd=repo_dir)
            head_commit = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
            if not pr_url:
                pr_url = create_pull_request(spec, repo_dir, branch)
            update_state(job_dir, stage="reviewing", pr_url=pr_url, head_commit=head_commit)
            handoff = {
                **spec,
                "branch": branch,
                "pr_url": pr_url,
                "head_commit": head_commit,
                "round": round_number,
            }
            review_process = run_checked(
                controller_ssh(config)
                + [f"python3.12 {shlex.quote(str(configured_script_path(config, 'kiro')))} review"],
                input_text=json.dumps(handoff),
                timeout=int(spec["agent_timeout_seconds"]) + 120,
            )
            (job_dir / f"review-{round_number}.json").write_text(review_process.stdout)
            review = parse_review(review_process.stdout, head_commit)
            run_checked(
                [
                    "gh",
                    "pr",
                    "comment",
                    pr_url,
                    "--repo",
                    spec["repository"],
                    "--body",
                    review_comment(review, round_number),
                ],
                cwd=repo_dir,
            )
            if review["verdict"] == "APPROVE":
                update_state(job_dir, stage="checking")
                ci_review = wait_for_checks(spec, pr_url, repo_dir)
                if ci_review is None:
                    break
                review = ci_review
            if round_number == int(spec["review_rounds"]):
                raise FlowBlocked("达到最大审查轮次，仍有未解决的问题，未执行合并")
        else:
            raise FlowBlocked("没有可合并的候选")
        merge_approved(spec, job_dir, repo_dir, pr_url, head_commit, review)
    except FlowBlocked as error:
        update_state(job_dir, status="blocked", stage="blocked", error=str(error))
    except Exception as error:
        update_state(job_dir, status="failed", stage="failed", error=str(error))


def review_candidate(config: dict[str, Any]) -> None:
    spec = json.load(sys.stdin)
    validate_job_id(spec["job_id"])
    validate_repository(spec["repository"])
    review_dir = REVIEWS_PATH / spec["job_id"] / f"round-{spec['round']}"
    review_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    repo_dir = review_dir / "repo"
    run_checked(
        [
            "git",
            "clone",
            "--branch",
            spec["branch"],
            "--single-branch",
            f"https://github.com/{spec['repository']}.git",
            str(repo_dir),
        ],
        timeout=300,
    )
    base_ref = f"{spec['base_branch']}:refs/remotes/origin/{spec['base_branch']}"
    run_checked(["git", "fetch", "origin", base_ref], cwd=repo_dir)
    reviewed_head = run_checked(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    if reviewed_head != spec["head_commit"]:
        raise FlowError("审查候选提交已变化")
    output_path = review_dir / "output.txt"
    run_logged(
        [
            "kiro-cli",
            "chat",
            "--v3",
            "--no-interactive",
            "--workspace-trust=untrusted",
            "--trust-tools=fs_read,execute_bash",
            "--output-format",
            "text",
            review_prompt(spec),
        ],
        cwd=repo_dir,
        stdout_path=output_path,
        stderr_path=review_dir / "stderr.log",
        timeout=int(spec["agent_timeout_seconds"]),
    )
    if run_checked(["git", "status", "--porcelain"], cwd=repo_dir).stdout.strip():
        raise FlowError("Kiro 修改了候选工作区，审查结果无效")
    review = parse_review(output_path.read_text(), spec["head_commit"])
    review["agent_version"] = run_checked(["kiro-cli", "--version"]).stdout.strip()
    print(json.dumps(review, ensure_ascii=False))


def configured_script_path(config: dict[str, Any], agent: str = "kimi") -> Path:
    return Path(config[agent]["home"]) / ".local/lib/agentscompare/remote_collab.py"


def controller_ssh(config: dict[str, Any]) -> list[str]:
    return [
        "ssh",
        "-i",
        config["controller_ssh_key"],
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        config["kiro"]["target"],
    ]


def local_ssh(config: dict[str, Any], agent: str = "kimi") -> list[str]:
    return [
        "ssh",
        "-i",
        str(Path(config["identity_file"]).expanduser()),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        config[agent]["target"],
    ]


def deploy(config: dict[str, Any], config_path: str | None) -> None:
    source = Path(__file__).read_bytes()
    resolved_config = Path(config_path).expanduser() if config_path else local_config_path()
    for agent in ("kimi", "kiro"):
        remote_home = Path(config[agent]["home"])
        script_path = configured_script_path(config, agent)
        config_path = remote_home / ".config/agentscompare/remote.json"
        for content, target, mode in (
            (source, script_path, "0755"),
            (resolved_config.read_bytes(), config_path, "0600"),
        ):
            command = f"install -D -m {mode} /dev/stdin {shlex.quote(str(target))}"
            process = subprocess.run(
                local_ssh(config, agent) + [command],
                input=content,
                capture_output=True,
                check=False,
            )
            if process.returncode != 0:
                raise FlowError(process.stderr.decode(errors="replace"))
        print(f"deployed {agent}: {config[agent]['target']}")


def remote_submit(config: dict[str, Any]) -> None:
    spec = json.load(sys.stdin)
    validate_repository(spec["repository"])
    job_id = datetime.now(UTC).strftime("job-%Y%m%dT%H%M%SZ-") + secrets.token_hex(4)
    spec["job_id"] = job_id
    spec.setdefault("review_rounds", config["review_rounds"])
    spec.setdefault("required_checks", config["required_checks"])
    spec.setdefault("agent_timeout_seconds", config["agent_timeout_seconds"])
    spec.setdefault("checks_timeout_seconds", config["checks_timeout_seconds"])
    spec.setdefault("checks_poll_seconds", config["checks_poll_seconds"])
    job_dir = JOBS_PATH / job_id
    job_dir.mkdir(parents=True, mode=0o700)
    spec["base_commit"] = run_checked(
        [
            "git",
            "ls-remote",
            f"https://github.com/{spec['repository']}.git",
            f"refs/heads/{spec['base_branch']}",
        ]
    ).stdout.split()[0]
    atomic_json(job_dir / "spec.json", spec)
    atomic_json(
        job_dir / "state.json",
        {
            "job_id": job_id,
            "status": "queued",
            "stage": "queued",
            "round": 0,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        },
    )
    run_checked(
        [
            "systemd-run",
            "--user",
            "--unit",
            f"agentscompare-{job_id}",
            "--description",
            f"AgentsCompare {job_id}",
            "--setenv",
            f"PATH={REMOTE_PATH}",
            "--property",
            "KillMode=control-group",
            "--collect",
            "/usr/bin/python3.12",
            str(configured_script_path(config)),
            "run",
            "--job-id",
            job_id,
        ]
    )
    print(json.dumps({"job_id": job_id, "status": "queued", "spec": spec}, ensure_ascii=False))


def remote_status(job_id: str | None) -> None:
    if job_id:
        validate_job_id(job_id)
        paths = [JOBS_PATH / job_id / "state.json"]
    else:
        paths = sorted(JOBS_PATH.glob("job-*/state.json"))
    states = []
    for path in paths:
        if not path.is_file():
            raise FlowError(f"任务不存在：{job_id}")
        state = json.loads(path.read_text())
        active = subprocess.run(
            ["systemctl", "--user", "is-active", f"agentscompare-{state['job_id']}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        state["service"] = active
        states.append(state)
    print(json.dumps(states[0] if job_id else states, ensure_ascii=False, indent=2))


def remote_cancel(job_id: str) -> None:
    validate_job_id(job_id)
    subprocess.run(["systemctl", "--user", "stop", f"agentscompare-{job_id}"], check=False)
    state_path = JOBS_PATH / job_id / "state.json"
    state = json.loads(state_path.read_text())
    if state["status"] not in {"done", "failed", "blocked"}:
        update_state(state_path.parent, status="cancelled", stage="cancelled")
    remote_status(job_id)


def doctor(config: dict[str, Any]) -> None:
    for agent, cli in (("kimi", "kimi"), ("kiro", "kiro-cli")):
        result = run_checked(
            local_ssh(config, agent)
            + [f"git --version && tmux -V && {cli} --version && gh auth status"]
        )
        print(f"{agent}: {config[agent]['target']}\n{result.stdout}{result.stderr}")
    result = run_checked(
        local_ssh(config)
        + controller_ssh(config)[0:-1]
        + [config["kiro"]["target"], "kiro-cli --version"]
    )
    print(f"controller → kiro: {result.stdout.strip()}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="远程 Kimi/Kiro 开发审查合并控制器")
    parser.add_argument("--config")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("deploy")
    commands.add_parser("doctor")
    submit = commands.add_parser("submit")
    submit.add_argument("--repo")
    submit.add_argument("--task", required=True)
    submit.add_argument("--base")
    submit.add_argument("--title")
    submit.add_argument("--test")
    submit.add_argument("--rounds", type=int)
    status = commands.add_parser("status")
    status.add_argument("job_id", nargs="?")
    cancel = commands.add_parser("cancel")
    cancel.add_argument("job_id")
    logs = commands.add_parser("logs")
    logs.add_argument("job_id")
    logs.add_argument("--lines", type=int, default=100)
    commands.add_parser("remote-submit")
    internal_status = commands.add_parser("remote-status")
    internal_status.add_argument("job_id", nargs="?")
    internal_cancel = commands.add_parser("remote-cancel")
    internal_cancel.add_argument("job_id")
    run = commands.add_parser("run")
    run.add_argument("--job-id", required=True)
    commands.add_parser("review")
    return parser


def main() -> None:
    arguments = build_parser().parse_args()
    config = load_config(arguments.config)
    try:
        if arguments.command == "deploy":
            deploy(config, arguments.config)
        elif arguments.command == "doctor":
            doctor(config)
        elif arguments.command == "submit":
            task_path = Path(arguments.task).read_text()
            default_title = f"Remote task {datetime.now(UTC):%Y-%m-%d %H:%M:%S} UTC"
            spec = {
                "repository": arguments.repo or config["repository"],
                "base_branch": arguments.base or config["base_branch"],
                "title": arguments.title or default_title,
                "task": task_path,
                "test_command": arguments.test,
            }
            if arguments.rounds:
                if not 1 <= arguments.rounds <= 10:
                    raise FlowError("审查轮次必须在 1 到 10 之间")
                spec["review_rounds"] = arguments.rounds
            remote_script = shlex.quote(str(configured_script_path(config)))
            result = run_checked(
                local_ssh(config) + [f"python3.12 {remote_script} remote-submit"],
                input_text=json.dumps(spec),
            )
            print(result.stdout)
        elif arguments.command == "status":
            command = "remote-status" + (f" {arguments.job_id}" if arguments.job_id else "")
            remote_script = configured_script_path(config)
            print(run_checked(local_ssh(config) + [f"python3.12 {remote_script} {command}"]).stdout)
        elif arguments.command == "cancel":
            remote_script = configured_script_path(config)
            print(
                run_checked(
                    local_ssh(config)
                    + [f"python3.12 {remote_script} remote-cancel {arguments.job_id}"]
                ).stdout
            )
        elif arguments.command == "logs":
            validate_job_id(arguments.job_id)
            result = run_checked(
                local_ssh(config)
                + [
                    f"journalctl --user -u agentscompare-{arguments.job_id} "
                    f"-n {arguments.lines} --no-pager"
                ]
            )
            print(result.stdout)
        elif arguments.command == "remote-submit":
            remote_submit(config)
        elif arguments.command == "remote-status":
            remote_status(arguments.job_id)
        elif arguments.command == "remote-cancel":
            remote_cancel(arguments.job_id)
        elif arguments.command == "run":
            run_job(arguments.job_id, config)
        elif arguments.command == "review":
            review_candidate(config)
    except (FlowError, FlowBlocked, KeyError, FileNotFoundError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
