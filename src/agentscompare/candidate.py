"""从沙箱回收候选树、基线补丁和确定性候选提交。"""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentscompare.errors import AgentsCompareError
from agentscompare.sandbox import Sandbox, _git_config_digests

_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    old_mode: str | None
    new_mode: str | None
    binary: bool


@dataclass(frozen=True)
class GitConfigAudit:
    baseline_recorded: bool
    changed: bool | None
    changed_paths: tuple[str, ...]


@dataclass(frozen=True)
class CandidateSnapshot:
    base_commit: str
    agent_head: str | None
    agent_commits: tuple[str, ...]
    tree: str
    has_changes: bool
    commit: str | None
    branch: str | None
    files: tuple[ChangedFile, ...]
    patch: bytes
    git_config: GitConfigAudit

    def manifest(self, *, patch_sha256: str, patch_size: int) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "base_commit": self.base_commit,
            "agent_head": self.agent_head,
            "agent_commits": list(self.agent_commits),
            "candidate_tree": self.tree,
            "candidate_commit": self.commit,
            "candidate_branch": self.branch,
            "has_changes": self.has_changes,
            "patch": {
                "path": "patch.diff",
                "sha256": patch_sha256,
                "size_bytes": patch_size,
            },
            "files": [
                {
                    "path": file.path,
                    "status": file.status,
                    "old_mode": file.old_mode,
                    "new_mode": file.new_mode,
                    "binary": file.binary,
                }
                for file in self.files
            ],
            "git_config": {
                "baseline_recorded": self.git_config.baseline_recorded,
                "changed": self.git_config.changed,
                "changed_paths": list(self.git_config.changed_paths),
            },
        }


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in tuple(env):
        if name in _GIT_ENV_VARS or name == "GIT_CONFIG_PARAMETERS" or name.startswith(
            "GIT_CONFIG_"
        ):
            env.pop(name, None)
    env.update(
        {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "0",
            "GIT_ATTR_NOSYSTEM": "1",
        }
    )
    return env


def _run_git(
    env: dict[str, str], *args: str, input: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            input=input,
            capture_output=True,
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise AgentsCompareError("git_not_found", "找不到 git，无法回收候选快照") from exc


def _checked_git(
    run_id: str,
    env: dict[str, str],
    message: str,
    *args: str,
    input: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    result = _run_git(env, *args, input=input)
    if result.returncode != 0:
        raise AgentsCompareError(
            "changed_files_failed",
            f"{message}：{result.stderr.decode(errors='replace').strip()}",
            {"run_id": run_id, "stderr": result.stderr.decode(errors="replace")[-4000:]},
        )
    return result


def candidate_branch_name(requirement_id: str, task_id: str, run_id: str) -> str:
    branch = f"agent/{requirement_id}/{task_id}/{run_id}"
    result = _run_git(_git_env(), "check-ref-format", f"refs/heads/{branch}")
    if result.returncode != 0:
        raise AgentsCompareError(
            "candidate_branch_invalid",
            f"候选分支名不合法：{branch}",
            {
                "branch": branch,
                "stderr": result.stderr.decode(errors="replace")[-4000:],
            },
        )
    return branch


def _prepare_git_metadata(sandbox: Sandbox, directory: Path, run_id: str) -> Path:
    source = sandbox.repo_dir / ".git"
    if not source.is_dir():
        raise AgentsCompareError(
            "changed_files_failed",
            "沙箱仓库缺少独立 .git 目录",
            {"run_id": run_id, "stderr": str(source)},
        )
    metadata = directory / "git-dir"
    metadata.mkdir(mode=0o700)
    try:
        head = source / "HEAD"
        (metadata / "HEAD").write_bytes(head.read_bytes() if head.is_file() else b"")
        if (source / "packed-refs").is_file():
            (metadata / "packed-refs").write_bytes((source / "packed-refs").read_bytes())
        (metadata / "objects").symlink_to(source / "objects", target_is_directory=True)
        (metadata / "refs").symlink_to(source / "refs", target_is_directory=True)
        (metadata / "config").write_text(
            "[core]\n"
            "\trepositoryformatversion = 0\n"
            "\tfilemode = true\n"
            "\tbare = false\n"
            "\tfsmonitor = false\n"
            "\thooksPath = /dev/null\n"
            "\texcludesFile = /dev/null\n"
            "\tattributesFile = /dev/null\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法建立隔离的 Git 元数据：{exc}",
            {"run_id": run_id, "stderr": str(exc)[-4000:]},
        ) from exc
    return metadata


def _audit_git_config(sandbox: Sandbox, run_id: str) -> GitConfigAudit:
    baseline = sandbox.git_config_digests
    if baseline is None:
        return GitConfigAudit(False, None, ())
    try:
        current = _git_config_digests(sandbox.repo_dir)
    except OSError as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法审计沙箱 Git 配置：{exc}",
            {"run_id": run_id, "stderr": str(exc)[-4000:]},
        ) from exc
    changed_paths = tuple(
        sorted(
            path
            for path in baseline.keys() | current.keys()
            if baseline.get(path) != current.get(path)
        )
    )
    return GitConfigAudit(True, bool(changed_paths), changed_paths)


def _agent_head(metadata: Path, env: dict[str, str]) -> str | None:
    result = _run_git(
        env,
        f"--git-dir={metadata}",
        "rev-parse",
        "--verify",
        "HEAD^{commit}",
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode("ascii").strip()


def _agent_commits(
    metadata: Path, env: dict[str, str], run_id: str, base_commit: str, agent_head: str | None
) -> tuple[str, ...]:
    if agent_head is None:
        return ()
    result = _checked_git(
        run_id,
        env,
        "无法读取 Agent 提交历史",
        f"--git-dir={metadata}",
        "rev-list",
        "--reverse",
        f"{base_commit}..{agent_head}",
    )
    return tuple(result.stdout.decode("ascii").splitlines())


def _changed_files(raw: bytes, numstat: bytes, run_id: str) -> tuple[ChangedFile, ...]:
    binary_by_path: dict[str, bool] = {}
    for record in numstat.split(b"\0"):
        if not record:
            continue
        fields = record.split(b"\t", 2)
        if len(fields) != 3:
            raise AgentsCompareError(
                "changed_files_failed",
                "git diff --numstat 返回了无法识别的记录",
                {"run_id": run_id, "stderr": ""},
            )
        binary_by_path[os.fsdecode(fields[2])] = fields[:2] == [b"-", b"-"]

    entries = raw.split(b"\0")
    files = []
    for index in range(0, len(entries) - 1, 2):
        fields = entries[index].split()
        if len(fields) != 5 or not fields[0].startswith(b":") or index + 1 >= len(entries):
            raise AgentsCompareError(
                "changed_files_failed",
                "git diff --raw 返回了无法识别的记录",
                {"run_id": run_id, "stderr": ""},
            )
        status = os.fsdecode(fields[4])
        if status not in {"A", "M", "D", "T"}:
            raise AgentsCompareError(
                "changed_files_failed",
                f"git diff --raw 返回了不支持的状态：{status}",
                {"run_id": run_id, "stderr": ""},
            )
        path = os.fsdecode(entries[index + 1])
        if path not in binary_by_path:
            raise AgentsCompareError(
                "changed_files_failed",
                "git diff 的文件清单与二进制标记不一致",
                {"run_id": run_id, "stderr": ""},
            )
        files.append(
            ChangedFile(
                path=path,
                status=status,
                old_mode=None if status == "A" else os.fsdecode(fields[0][1:]),
                new_mode=None if status == "D" else os.fsdecode(fields[1]),
                binary=binary_by_path[path],
            )
        )
    if len(files) != len(binary_by_path):
        raise AgentsCompareError(
            "changed_files_failed",
            "git diff 的文件清单与二进制标记不一致",
            {"run_id": run_id, "stderr": ""},
        )
    return tuple(sorted(files, key=lambda file: file.path))


def _create_commit(
    metadata: Path,
    env: dict[str, str],
    sandbox: Sandbox,
    tree: str,
    task_id: str,
    run_id: str,
) -> str:
    commit_env = env.copy()
    commit_env.update(
        {
            "GIT_AUTHOR_NAME": "AgentsCompare",
            "GIT_AUTHOR_EMAIL": "agentscompare@localhost",
            "GIT_AUTHOR_DATE": sandbox.created_at,
            "GIT_COMMITTER_NAME": "AgentsCompare",
            "GIT_COMMITTER_EMAIL": "agentscompare@localhost",
            "GIT_COMMITTER_DATE": sandbox.created_at,
        }
    )
    message = f"agentscompare candidate {run_id}\n\nTask-ID: {task_id}\nRun-ID: {run_id}\n"
    result = _checked_git(
        run_id,
        commit_env,
        "无法创建候选提交",
        f"--git-dir={metadata}",
        "commit-tree",
        tree,
        "-p",
        sandbox.base_commit,
        input=message.encode("utf-8"),
    )
    return result.stdout.decode("ascii").strip()


def _update_branch(
    metadata: Path, env: dict[str, str], run_id: str, branch: str, commit: str
) -> None:
    ref = f"refs/heads/{branch}"
    existing = _run_git(env, f"--git-dir={metadata}", "rev-parse", "--verify", ref)
    if existing.returncode == 0:
        if existing.stdout.strip() == commit.encode("ascii"):
            return
        raise AgentsCompareError(
            "candidate_conflict",
            f"候选分支已存在且指向其他提交：{branch}",
            {"run_id": run_id, "branch": branch, "commit": commit},
        )
    _checked_git(
        run_id,
        env,
        "无法更新候选分支",
        f"--git-dir={metadata}",
        "update-ref",
        ref,
        commit,
    )


def collect_candidate(
    sandbox: Sandbox, *, requirement_id: str, task_id: str, run_id: str
) -> CandidateSnapshot:
    branch = candidate_branch_name(requirement_id, task_id, run_id)
    git_config = _audit_git_config(sandbox, run_id)
    env = _git_env()
    with tempfile.TemporaryDirectory(prefix="agentscompare-candidate-") as temporary:
        metadata = _prepare_git_metadata(sandbox, Path(temporary), run_id)
        agent_head = _agent_head(metadata, env)
        (metadata / "HEAD").write_text(f"{sandbox.base_commit}\n", encoding="ascii")
        agent_commits = _agent_commits(
            metadata, env, run_id, sandbox.base_commit, agent_head
        )
        git_dir = f"--git-dir={metadata}"
        work_tree = f"--work-tree={sandbox.repo_dir}"
        _checked_git(
            run_id,
            env,
            "无法为候选快照建立独立索引",
            git_dir,
            "read-tree",
            agent_head or sandbox.base_commit,
        )
        _checked_git(
            run_id,
            env,
            "无法把沙箱工作树加入候选索引",
            git_dir,
            work_tree,
            "add",
            "-A",
        )
        tree = _checked_git(
            run_id, env, "无法写出候选树", git_dir, "write-tree"
        ).stdout.decode("ascii").strip()
        base_tree = _checked_git(
            run_id,
            env,
            "无法读取基线树",
            git_dir,
            "rev-parse",
            f"{sandbox.base_commit}^{{tree}}",
        ).stdout.decode("ascii").strip()
        has_changes = tree != base_tree
        diff_args = (
            git_dir,
            "diff",
            "--binary",
            "--full-index",
            "--no-renames",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            sandbox.base_commit,
            tree,
        )
        patch = (
            _checked_git(run_id, env, "无法生成候选补丁", *diff_args).stdout
            if has_changes
            else b""
        )
        raw = _checked_git(
            run_id,
            env,
            "无法生成候选文件清单",
            git_dir,
            "diff",
            "--raw",
            "-z",
            "--no-renames",
            sandbox.base_commit,
            tree,
        ).stdout
        numstat = _checked_git(
            run_id,
            env,
            "无法识别候选二进制文件",
            git_dir,
            "diff",
            "--numstat",
            "-z",
            "--no-renames",
            sandbox.base_commit,
            tree,
        ).stdout
        files = _changed_files(raw, numstat, run_id)
        commit = None
        if has_changes:
            commit = _create_commit(metadata, env, sandbox, tree, task_id, run_id)
            _update_branch(metadata, env, run_id, branch, commit)

    return CandidateSnapshot(
        base_commit=sandbox.base_commit,
        agent_head=agent_head,
        agent_commits=agent_commits,
        tree=tree,
        has_changes=has_changes,
        commit=commit,
        branch=branch if has_changes else None,
        files=files,
        patch=patch,
        git_config=git_config,
    )


__all__ = [
    "CandidateSnapshot",
    "ChangedFile",
    "GitConfigAudit",
    "candidate_branch_name",
    "collect_candidate",
]
