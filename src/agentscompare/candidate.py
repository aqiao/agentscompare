"""从沙箱回收候选树、基线补丁和确定性候选提交。"""

from __future__ import annotations

import hashlib
import os
import stat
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
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
    )
    return env


def _run_git(
    env: dict[str, str],
    *args: str,
    input: bytes | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            input=input,
            capture_output=True,
            check=False,
            env=env,
            cwd=cwd,
        )
    except FileNotFoundError as exc:
        raise AgentsCompareError("git_not_found", "找不到 git，无法回收候选快照") from exc


def _checked_git(
    run_id: str,
    env: dict[str, str],
    message: str,
    *args: str,
    input: bytes | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    result = _run_git(env, *args, input=input, cwd=cwd)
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


def _require_real_directory(path: Path, run_id: str, description: str) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法检查{description}：{exc}",
            {"run_id": run_id, "stderr": str(exc)[-4000:]},
        ) from exc
    if not stat.S_ISDIR(mode):
        raise AgentsCompareError(
            "changed_files_failed",
            f"{description}必须是真实目录：{path}",
            {"run_id": run_id, "stderr": str(path)},
        )


def _validate_candidate_ref_path(source: Path, branch: str, run_id: str) -> None:
    refs = source / "refs"
    _require_real_directory(refs, run_id, "沙箱 Git refs")
    current = refs
    parts = ("heads", *branch.split("/"))
    for index, part in enumerate(parts):
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        except OSError as exc:
            raise AgentsCompareError(
                "changed_files_failed",
                f"无法检查候选分支路径：{exc}",
                {"run_id": run_id, "stderr": str(exc)[-4000:]},
            ) from exc
        if index < len(parts) - 1 and not stat.S_ISDIR(mode):
            raise AgentsCompareError(
                "changed_files_failed",
                f"候选分支的父路径必须是真实目录：{current}",
                {"run_id": run_id, "stderr": str(current)},
            )
        if index == len(parts) - 1 and not stat.S_ISREG(mode):
            raise AgentsCompareError(
                "changed_files_failed",
                f"候选分支引用必须是常规文件：{current}",
                {"run_id": run_id, "stderr": str(current)},
            )


def _prepare_git_metadata(
    sandbox: Sandbox, directory: Path, run_id: str, branch: str
) -> Path:
    source = sandbox.repo_dir / ".git"
    if not source.is_dir() or source.is_symlink():
        raise AgentsCompareError(
            "changed_files_failed",
            "沙箱仓库缺少独立 .git 目录",
            {"run_id": run_id, "stderr": str(source)},
        )
    _require_real_directory(source / "objects", run_id, "沙箱 Git objects")
    _validate_candidate_ref_path(source, branch, run_id)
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
        (metadata / "info").mkdir()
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


def _index_entries(
    metadata: Path, env: dict[str, str], run_id: str
) -> dict[str, tuple[str, str]]:
    result = _checked_git(
        run_id,
        env,
        "无法读取候选索引",
        f"--git-dir={metadata}",
        "ls-files",
        "--stage",
        "-z",
    )
    entries = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        fields = record.split(b"\t", 1)
        if len(fields) != 2:
            raise AgentsCompareError(
                "changed_files_failed",
                "git ls-files 返回了无法识别的记录",
                {"run_id": run_id, "stderr": ""},
            )
        object_fields = fields[0].split()
        if len(object_fields) != 3:
            raise AgentsCompareError(
                "changed_files_failed",
                "git ls-files 返回了无法识别的记录",
                {"run_id": run_id, "stderr": ""},
            )
        mode, object_id, _stage = object_fields
        entries[os.fsdecode(fields[1])] = (os.fsdecode(mode), os.fsdecode(object_id))
    return entries


def _tree_entries(
    metadata: Path, env: dict[str, str], run_id: str, tree: str
) -> dict[str, tuple[str, str]]:
    result = _checked_git(
        run_id,
        env,
        "无法读取候选基线树",
        f"--git-dir={metadata}",
        "ls-tree",
        "-r",
        "-z",
        tree,
    )
    entries = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        fields = record.split(b"\t", 1)
        object_fields = fields[0].split()
        if len(fields) != 2 or len(object_fields) != 3:
            raise AgentsCompareError(
                "changed_files_failed",
                "git ls-tree 返回了无法识别的记录",
                {"run_id": run_id, "stderr": ""},
            )
        entries[os.fsdecode(fields[1])] = (
            os.fsdecode(object_fields[0]),
            os.fsdecode(object_fields[2]),
        )
    return entries


def _baseline_gitlink_paths(
    metadata: Path, env: dict[str, str], run_id: str, base_commit: str
) -> set[str]:
    return {
        path
        for path, (mode, _object_id) in _tree_entries(
            metadata, env, run_id, base_commit
        ).items()
        if mode == "160000"
    }


def _nested_repository_git_dir(repo_dir: Path, root: str, run_id: str) -> Path:
    dot_git = repo_dir / root / ".git"
    try:
        mode = dot_git.lstat().st_mode
        if stat.S_ISDIR(mode):
            git_dir = dot_git
        elif stat.S_ISREG(mode):
            content = dot_git.read_text(encoding="utf-8").strip()
            if not content.startswith("gitdir:"):
                raise ValueError(".git 文件缺少 gitdir")
            git_dir = Path(content.removeprefix("gitdir:").strip())
            if not git_dir.is_absolute():
                git_dir = dot_git.parent / git_dir
        else:
            raise ValueError(".git 必须是常规文件或真实目录")
    except (OSError, UnicodeError, ValueError) as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法读取子模块 {root} 的 Git 目录：{exc}",
            {"run_id": run_id, "stderr": str(exc)[-4000:]},
        ) from exc
    _require_real_directory(git_dir, run_id, f"子模块 {root} 的 Git 目录")
    _require_real_directory(git_dir / "objects", run_id, f"子模块 {root} 的 Git objects")
    _require_real_directory(git_dir / "refs", run_id, f"子模块 {root} 的 Git refs")
    return git_dir


def _nested_repository_head(
    repo_dir: Path, root: str, env: dict[str, str], run_id: str
) -> str:
    source = _nested_repository_git_dir(repo_dir, root, run_id)
    with tempfile.TemporaryDirectory(prefix="agentscompare-submodule-") as temporary:
        metadata = Path(temporary) / "git-dir"
        try:
            metadata.mkdir(mode=0o700)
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
                f"无法隔离子模块 {root} 的 Git 元数据：{exc}",
                {"run_id": run_id, "stderr": str(exc)[-4000:]},
            ) from exc
        agent_head = _agent_head(metadata, env)
        if agent_head is not None:
            status_env = env.copy()
            status_env["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
            _checked_git(
                run_id,
                status_env,
                f"无法为子模块 {root} 建立隔离索引",
                f"--git-dir={metadata}",
                "read-tree",
                agent_head,
            )
            status = _checked_git(
                run_id,
                status_env,
                f"无法检查子模块 {root} 的工作树",
                f"--git-dir={metadata}",
                f"--work-tree={repo_dir / root}",
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=all",
            )
            if status.stdout:
                raise AgentsCompareError(
                    "changed_files_failed",
                    f"子模块 {root} 含有未提交修改，无法回收为 Git 子模块条目",
                    {"run_id": run_id, "stderr": status.stdout.decode(errors="replace")[-4000:]},
                )
    if agent_head is None:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法解析子模块 {root} 的 HEAD",
            {"run_id": run_id, "stderr": root},
        )
    return agent_head


def _path_within(path: str, root: str) -> bool:
    return path == root or path.startswith(f"{root}/")


def _nested_repository_paths(repo_dir: Path, run_id: str) -> set[str]:
    nested = set()

    def scan(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                relative = f"{prefix}/{entry.name}" if prefix else entry.name
                if entry.name == ".git":
                    if prefix:
                        nested.add(prefix)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    scan(Path(entry.path), relative)

    try:
        scan(repo_dir, "")
    except OSError as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法扫描沙箱中的嵌套仓库：{exc}",
            {"run_id": run_id, "stderr": str(exc)[-4000:]},
        ) from exc
    return nested


def _top_level_paths(paths: set[str]) -> set[str]:
    return {
        path
        for path in paths
        if not any(path.startswith(f"{parent}/") for parent in paths)
    }


def _nested_worktree_files(
    repo_dir: Path, roots: set[str], run_id: str
) -> list[str]:
    files = []

    def scan(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name == ".git":
                    continue
                relative = f"{prefix}/{entry.name}"
                if entry.is_dir(follow_symlinks=False):
                    scan(Path(entry.path), relative)
                elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                    files.append(relative)

    try:
        for root in sorted(roots):
            path = repo_dir / root
            if path.is_dir() and not path.is_symlink():
                scan(path, root)
            elif path.is_file() or path.is_symlink():
                files.append(root)
    except OSError as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法读取嵌套仓库中的候选文件：{exc}",
            {"run_id": run_id, "stderr": str(exc)[-4000:]},
        ) from exc
    return sorted(files)


def _ignored_paths(
    metadata: Path,
    env: dict[str, str],
    repo_dir: Path,
    paths: list[str],
    run_id: str,
) -> set[str]:
    if not paths:
        return set()
    result = _run_git(
        env,
        f"--git-dir={metadata}",
        f"--work-tree={repo_dir}",
        "check-ignore",
        "--no-index",
        "-z",
        "--stdin",
        input=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
    )
    if result.returncode not in (0, 1):
        raise AgentsCompareError(
            "changed_files_failed",
            "无法判断嵌套仓库文件是否被忽略："
            f"{result.stderr.decode(errors='replace').strip()}",
            {"run_id": run_id, "stderr": result.stderr.decode(errors="replace")[-4000:]},
        )
    return {os.fsdecode(path) for path in result.stdout.split(b"\0") if path}


def _add_worktree_file(
    metadata: Path, env: dict[str, str], repo_dir: Path, relative: str, run_id: str
) -> None:
    path = repo_dir / relative
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            content = os.fsencode(os.readlink(path))
            git_mode = "120000"
        elif stat.S_ISREG(mode):
            content = path.read_bytes()
            git_mode = "100755" if mode & stat.S_IXUSR else "100644"
        else:
            return
    except OSError as exc:
        raise AgentsCompareError(
            "changed_files_failed",
            f"无法读取候选文件 {relative}：{exc}",
            {"run_id": run_id, "stderr": str(exc)[-4000:]},
        ) from exc
    object_id = _checked_git(
        run_id,
        env,
        f"无法写入候选文件 {relative}",
        f"--git-dir={metadata}",
        "hash-object",
        "-w",
        "--no-filters",
        "--stdin",
        input=content,
    ).stdout.decode("ascii").strip()
    _checked_git(
        run_id,
        env,
        f"无法把文件加入候选索引 {relative}",
        f"--git-dir={metadata}",
        "update-index",
        "--add",
        "--cacheinfo",
        git_mode,
        object_id,
        relative,
    )


def _add_worktree_files(
    metadata: Path,
    env: dict[str, str],
    repo_dir: Path,
    relative_paths: list[str],
    run_id: str,
) -> None:
    batch = []
    for relative in relative_paths:
        try:
            mode = (repo_dir / relative).lstat().st_mode
        except OSError as exc:
            raise AgentsCompareError(
                "changed_files_failed",
                f"无法读取候选文件 {relative}：{exc}",
                {"run_id": run_id, "stderr": str(exc)[-4000:]},
            ) from exc
        if stat.S_ISREG(mode) and not (
            relative.startswith('"') or "\n" in relative or relative.endswith("\r")
        ):
            git_mode = "100755" if mode & stat.S_IXUSR else "100644"
            batch.append((relative, git_mode))
        else:
            _add_worktree_file(metadata, env, repo_dir, relative, run_id)
    if not batch:
        return
    result = _checked_git(
        run_id,
        env,
        "无法批量写入候选文件",
        f"--git-dir={metadata}",
        "hash-object",
        "-w",
        "--no-filters",
        "--stdin-paths",
        input=b"\n".join(os.fsencode(relative) for relative, _mode in batch) + b"\n",
        cwd=repo_dir,
    )
    object_ids = result.stdout.decode("ascii").splitlines()
    if len(object_ids) != len(batch):
        raise AgentsCompareError(
            "changed_files_failed",
            "git hash-object 返回的对象数量与候选文件数量不一致",
            {"run_id": run_id, "stderr": result.stderr.decode(errors="replace")[-4000:]},
        )
    index_info = b"".join(
        f"{mode} {object_id}\t".encode("ascii") + os.fsencode(relative) + b"\0"
        for (relative, mode), object_id in zip(batch, object_ids, strict=True)
    )
    _checked_git(
        run_id,
        env,
        "无法批量更新候选索引",
        f"--git-dir={metadata}",
        "update-index",
        "--add",
        "-z",
        "--index-info",
        input=index_info,
    )


def _blob_id(content: bytes) -> str:
    header = f"blob {len(content)}\0".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


def _checkout_filtered_files(
    metadata: Path,
    env: dict[str, str],
    base_tree: str,
    current_tree: str,
    paths: list[str],
    run_id: str,
) -> dict[tuple[str, str], bytes]:
    if not paths:
        return {}
    contents = {}
    with tempfile.TemporaryDirectory(prefix="agentscompare-filters-") as temporary:
        root = Path(temporary)
        for label, tree in (("base", base_tree), ("current", current_tree)):
            checkout = root / label
            checkout.mkdir()
            checkout_env = env.copy()
            checkout_env["GIT_INDEX_FILE"] = str(root / f"{label}-index")
            _checked_git(
                run_id,
                checkout_env,
                "无法建立属性还原索引",
                f"--git-dir={metadata}",
                "read-tree",
                tree,
            )
            _checked_git(
                run_id,
                checkout_env,
                "无法按仓库属性批量还原候选文件",
                f"--git-dir={metadata}",
                f"--work-tree={checkout}",
                "checkout-index",
                "-z",
                "--stdin",
                input=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
                cwd=checkout,
            )
            for relative in paths:
                try:
                    contents[(tree, relative)] = (checkout / relative).read_bytes()
                except OSError as exc:
                    raise AgentsCompareError(
                        "changed_files_failed",
                        f"无法读取属性还原后的候选文件 {relative}：{exc}",
                        {"run_id": run_id, "stderr": str(exc)[-4000:]},
                    ) from exc
    return contents


def _preserve_worktree_content(
    metadata: Path,
    env: dict[str, str],
    repo_dir: Path,
    base_entries: dict[str, tuple[str, str]],
    base_tree: str,
    current_tree: str,
    run_id: str,
) -> None:
    current_entries = _index_entries(metadata, env, run_id)
    regular_modes = {"100644", "100755"}
    worktree_contents = {}
    raw_paths = []
    for relative, (mode, _object_id) in current_entries.items():
        if mode not in regular_modes:
            continue
        baseline = base_entries.get(relative)
        if baseline is None or baseline[0] not in regular_modes:
            raw_paths.append(relative)
            continue
        try:
            content = (repo_dir / relative).read_bytes()
        except OSError as exc:
            raise AgentsCompareError(
                "changed_files_failed",
                f"无法读取候选文件 {relative}：{exc}",
                {"run_id": run_id, "stderr": str(exc)[-4000:]},
            ) from exc
        if _object_id == baseline[1] and _blob_id(content) == baseline[1]:
            continue
        worktree_contents[relative] = content

    filtered = _checkout_filtered_files(
        metadata,
        env,
        base_tree,
        current_tree,
        sorted(worktree_contents),
        run_id,
    )
    for relative, content in worktree_contents.items():
        mode, object_id = current_entries[relative]
        base_id = base_entries[relative][1]
        if content == filtered[(base_tree, relative)]:
            if object_id != base_id:
                _checked_git(
                    run_id,
                    env,
                    f"无法保留候选文件的原始内容 {relative}",
                    f"--git-dir={metadata}",
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    mode,
                    base_id,
                    relative,
                )
            continue
        if object_id == base_id or content != filtered[(current_tree, relative)]:
            raw_paths.append(relative)
    _add_worktree_files(metadata, env, repo_dir, raw_paths, run_id)


def _add_worktree_to_index(
    metadata: Path, env: dict[str, str], sandbox: Sandbox, run_id: str
) -> None:
    git_dir = f"--git-dir={metadata}"
    index_entries = _index_entries(metadata, env, run_id)
    current_gitlinks = {
        path for path, (mode, _object_id) in index_entries.items() if mode == "160000"
    }
    baseline_gitlinks = current_gitlinks & _baseline_gitlink_paths(
        metadata, env, run_id, sandbox.base_commit
    )
    preserved_gitlinks = {
        path
        for path in baseline_gitlinks
        if (sandbox.repo_dir / path).is_dir() and not (sandbox.repo_dir / path).is_symlink()
    }
    nested_roots = _nested_repository_paths(sandbox.repo_dir, run_id)
    nested_roots.update(current_gitlinks - baseline_gitlinks)
    nested_roots = {
        path
        for path in nested_roots
        if not any(_path_within(path, root) for root in baseline_gitlinks)
    }
    ignored_roots = _ignored_paths(
        metadata, env, sandbox.repo_dir, sorted(nested_roots), run_id
    )
    nested_roots = {
        root
        for root in nested_roots
        if root not in ignored_roots
        or any(_path_within(path, root) for path in index_entries)
    }
    nested_roots = _top_level_paths(nested_roots)
    nested_files = _nested_worktree_files(sandbox.repo_dir, nested_roots, run_id)
    ignored = _ignored_paths(metadata, env, sandbox.repo_dir, nested_files, run_id)

    for root in sorted(preserved_gitlinks):
        if os.path.lexists(sandbox.repo_dir / root / ".git"):
            head = _nested_repository_head(sandbox.repo_dir, root, env, run_id)
            _checked_git(
                run_id,
                env,
                f"无法更新基线子模块 {root} 的候选条目",
                git_dir,
                "update-index",
                "--add",
                "--cacheinfo",
                "160000",
                head,
                root,
            )
            continue
        try:
            with os.scandir(sandbox.repo_dir / root) as entries:
                nonempty = next(entries, None) is not None
        except OSError as exc:
            raise AgentsCompareError(
                "changed_files_failed",
                f"无法检查未初始化的子模块 {root}：{exc}",
                {"run_id": run_id, "submodule": root, "stderr": str(exc)[-4000:]},
            ) from exc
        if nonempty:
            raise AgentsCompareError(
                "changed_files_failed",
                f"未初始化的子模块 {root} 含有文件，无法回收为 Git 子模块条目",
                {"run_id": run_id, "submodule": root, "stderr": root},
            )
    for path in index_entries:
        if any(_path_within(path, root) for root in nested_roots):
            _checked_git(
                run_id,
                env,
                "无法从候选索引移除嵌套仓库条目",
                git_dir,
                "update-index",
                "--force-remove",
                "--",
                path,
            )
    pathspecs = [
        f":(exclude,top,literal){root}"
        for root in sorted((nested_roots - ignored_roots) | preserved_gitlinks)
    ]
    _checked_git(
        run_id,
        env,
        "无法把沙箱工作树加入候选索引",
        git_dir,
        f"--work-tree={sandbox.repo_dir}",
        "add",
        "-A",
        "--",
        *pathspecs,
        cwd=sandbox.repo_dir,
    )
    nested_paths = [
        path
        for path in nested_files
        if path in index_entries or path not in ignored
    ]
    _add_worktree_files(metadata, env, sandbox.repo_dir, nested_paths, run_id)
    current_tree = _checked_git(
        run_id, env, "无法写出属性还原候选树", git_dir, "write-tree"
    ).stdout.decode("ascii").strip()
    _preserve_worktree_content(
        metadata,
        env,
        sandbox.repo_dir,
        _tree_entries(metadata, env, run_id, sandbox.base_commit),
        sandbox.base_commit,
        current_tree,
        run_id,
    )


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
    metadata: Path,
    env: dict[str, str],
    source: Path,
    run_id: str,
    branch: str,
    commit: str,
) -> None:
    _validate_candidate_ref_path(source, branch, run_id)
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
        metadata = _prepare_git_metadata(sandbox, Path(temporary), run_id, branch)
        agent_head = _agent_head(metadata, env)
        (metadata / "HEAD").write_text(f"{sandbox.base_commit}\n", encoding="ascii")
        agent_commits = _agent_commits(
            metadata, env, run_id, sandbox.base_commit, agent_head
        )
        git_dir = f"--git-dir={metadata}"
        _checked_git(
            run_id,
            env,
            "无法为候选快照建立独立索引",
            git_dir,
            "read-tree",
            agent_head or sandbox.base_commit,
        )
        _add_worktree_to_index(metadata, env, sandbox, run_id)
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
        diff_work_tree = Path(temporary) / "diff-work-tree"
        diff_work_tree.mkdir()
        diff_work_tree_arg = f"--work-tree={diff_work_tree}"
        diff_args = (
            git_dir,
            diff_work_tree_arg,
            "diff",
            "--binary",
            "--full-index",
            "--no-renames",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
            sandbox.base_commit,
            tree,
        )
        patch = (
            _checked_git(
                run_id, env, "无法生成候选补丁", *diff_args, cwd=diff_work_tree
            ).stdout
            if has_changes
            else b""
        )
        raw = _checked_git(
            run_id,
            env,
            "无法生成候选文件清单",
            git_dir,
            diff_work_tree_arg,
            "diff",
            "--raw",
            "-z",
            "--no-renames",
            "--ignore-submodules=none",
            sandbox.base_commit,
            tree,
            cwd=diff_work_tree,
        ).stdout
        numstat = _checked_git(
            run_id,
            env,
            "无法识别候选二进制文件",
            git_dir,
            diff_work_tree_arg,
            "diff",
            "--numstat",
            "-z",
            "--no-renames",
            "--ignore-submodules=none",
            sandbox.base_commit,
            tree,
            cwd=diff_work_tree,
        ).stdout
        files = _changed_files(raw, numstat, run_id)
        commit = None
        if has_changes:
            commit = _create_commit(metadata, env, sandbox, tree, task_id, run_id)
            _update_branch(
                metadata, env, sandbox.repo_dir / ".git", run_id, branch, commit
            )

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
