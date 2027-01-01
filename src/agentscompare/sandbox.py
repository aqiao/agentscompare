"""在工作区外创建、加载、清理沙箱，并识别没有活跃 Run 的沙箱。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from agentscompare import paths, run_state, runs
from agentscompare.errors import AgentsCompareError

SANDBOX_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")

_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
_BASE_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_GIT_CONFIG_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Sandbox:
    id: str
    path: Path
    repo_dir: Path
    tmp_dir: Path
    base_commit: str
    branch: str
    run_id: str | None
    project_id: str | None
    created_at: str
    git_config_digests: Mapping[str, str] | None = None


@dataclass(frozen=True)
class OrphanSandbox:
    path: Path
    run_id: str | None
    reason: str


def _root_path(root: Path | None) -> Path:
    if root is None:
        return paths.sandbox_root()
    return Path(root).expanduser().resolve()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for name in tuple(env):
        if name in _GIT_ENV_VARS or name == "GIT_CONFIG_PARAMETERS" or name.startswith(
            "GIT_CONFIG_"
        ):
            env.pop(name, None)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "0",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise AgentsCompareError(
            "git_not_found", f"找不到 git 可执行文件，无法操作沙箱仓库：{repo}"
        ) from exc


def _resolve_base_commit(source_repo: Path, base_commit: str) -> str:
    if re.fullmatch(r"[0-9a-fA-F]{40}", base_commit) is None:
        raise AgentsCompareError(
            "sandbox_base_commit_not_found",
            f"基线提交不是完整的 40 位 Git SHA：{base_commit}；源仓库：{source_repo}",
            {"base_commit": base_commit, "repo_path": str(source_repo)},
        )
    result = _git(source_repo, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
    resolved = result.stdout.strip().lower()
    if result.returncode != 0 or _BASE_COMMIT_PATTERN.fullmatch(resolved) is None:
        reason = result.stderr.strip() or "提交不存在或不是 commit"
        raise AgentsCompareError(
            "sandbox_base_commit_not_found",
            f"源仓库中不存在基线提交 {base_commit}：{source_repo}；原因：{reason}",
            {
                "base_commit": base_commit,
                "repo_path": str(source_repo),
                "stderr": result.stderr,
            },
        )
    return resolved


def _clone_git(repo: Path, operation: str, *args: str) -> None:
    result = _git(repo, "-c", "core.hooksPath=/dev/null", *args)
    if result.returncode != 0:
        reason = result.stderr.strip() or f"git {operation} 执行失败"
        raise AgentsCompareError(
            "sandbox_clone_failed",
            f"沙箱仓库执行 git {operation} 失败：{repo}；原因：{reason}",
            {"operation": operation, "repo_path": str(repo), "stderr": result.stderr},
        )


def _git_config_digests(repo_dir: Path) -> dict[str, str]:
    git_dir = repo_dir / ".git"
    paths = []

    def collect(path: Path) -> None:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISDIR(mode):
            with os.scandir(path) as entries:
                for entry in entries:
                    collect(Path(entry.path))
        else:
            paths.append(path)

    collect(git_dir / "config")
    collect(git_dir / "config.worktree")
    collect(git_dir / "hooks")
    collect(git_dir / "info")
    digests = {}
    for path in paths:
        if path.is_symlink():
            content = b"symlink\0" + os.fsencode(os.readlink(path))
        elif path.is_file():
            content = path.read_bytes()
        else:
            content = f"other\0{stat.S_IFMT(path.lstat().st_mode)}".encode("ascii")
        digests[path.relative_to(git_dir).as_posix()] = hashlib.sha256(content).hexdigest()
    return dict(sorted(digests.items()))


def _write_metadata(path: Path, sandbox: Sandbox, *, atomic_replace: bool = False) -> None:
    metadata = {
        "schema_version": 1,
        "sandbox_id": sandbox.id,
        "run_id": sandbox.run_id,
        "project_id": sandbox.project_id,
        "base_commit": sandbox.base_commit,
        "branch": sandbox.branch,
        "created_at": sandbox.created_at,
    }
    if sandbox.git_config_digests is not None:
        metadata["git_config_digests"] = dict(sandbox.git_config_digests)
    content = json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"
    if not atomic_replace:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        path.chmod(0o600)
        return

    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        temporary_path.chmod(0o600)
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def create_sandbox(
    source_repo: Path,
    base_commit: str,
    *,
    branch: str = "main",
    run_id: str | None = None,
    project_id: str | None = None,
    root: Path | None = None,
) -> Sandbox:
    source = Path(source_repo).expanduser().resolve()
    resolved_base = _resolve_base_commit(source, base_commit)
    sandbox_root = _root_path(root)
    root_existed = sandbox_root.exists()
    try:
        sandbox_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not root_existed:
            sandbox_root.chmod(0o700)
    except OSError as exc:
        raise AgentsCompareError(
            "sandbox_clone_failed",
            f"无法创建沙箱根目录 {sandbox_root}：{exc}",
            {"repo_path": str(source), "stderr": str(exc)},
        ) from exc

    sandbox_id = secrets.token_hex(16)
    sandbox_path = sandbox_root / sandbox_id
    try:
        sandbox_path.mkdir(mode=0o700, exist_ok=False)
    except OSError as exc:
        raise AgentsCompareError(
            "sandbox_clone_failed",
            f"无法创建独立沙箱目录 {sandbox_path}：{exc}",
            {"repo_path": str(source), "stderr": str(exc)},
        ) from exc

    sandbox = Sandbox(
        id=sandbox_id,
        path=sandbox_path.resolve(),
        repo_dir=sandbox_path / "repo",
        tmp_dir=sandbox_path / "tmp",
        base_commit=resolved_base,
        branch=branch,
        run_id=run_id,
        project_id=project_id,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    try:
        sandbox.path.chmod(0o700)
        sandbox.tmp_dir.mkdir(mode=0o700)
        sandbox.tmp_dir.chmod(0o700)
        _write_metadata(sandbox.path / "sandbox.json", sandbox)

        sandbox.repo_dir.mkdir(mode=0o700)
        _clone_git(sandbox.repo_dir, "init", "init", "--template=")
        _clone_git(
            sandbox.repo_dir,
            "fetch",
            "-c",
            "protocol.version=2",
            "fetch",
            "--no-tags",
            source.as_uri(),
            resolved_base,
        )
        _clone_git(
            sandbox.repo_dir,
            "update-ref",
            "update-ref",
            f"refs/heads/{branch}",
            resolved_base,
        )
        _clone_git(
            sandbox.repo_dir,
            "symbolic-ref",
            "symbolic-ref",
            "HEAD",
            f"refs/heads/{branch}",
        )
        _clone_git(
            sandbox.repo_dir,
            "checkout",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.eol=lf",
            "checkout",
            "-f",
        )
        (sandbox.repo_dir / ".git" / "FETCH_HEAD").unlink(missing_ok=True)

        head = _git(sandbox.repo_dir, "rev-parse", "HEAD")
        if head.returncode != 0 or head.stdout.strip() != resolved_base:
            raise AgentsCompareError(
                "sandbox_clone_failed",
                f"沙箱仓库 HEAD 校验失败：{sandbox.repo_dir}；"
                f"期望 {resolved_base}，实际 {head.stdout.strip() or '无法解析'}",
                {
                    "operation": "rev-parse",
                    "repo_path": str(sandbox.repo_dir),
                    "stderr": head.stderr,
                },
            )
        sandbox = replace(sandbox, git_config_digests=_git_config_digests(sandbox.repo_dir))
        _write_metadata(sandbox.path / "sandbox.json", sandbox, atomic_replace=True)
    except BaseException as exc:
        try:
            partial_path, _ = _validate_sandbox_path(
                sandbox.path, sandbox_root, require_metadata=False
            )
            _rmtree(partial_path)
        except (AgentsCompareError, OSError) as cleanup_error:
            exc.add_note(f"清理失败的沙箱目录时也发生错误：{cleanup_error}")
        raise
    return sandbox


def sandbox_env(
    sandbox: Sandbox, base_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    for name in _GIT_ENV_VARS:
        env.pop(name, None)
    for name in ("TMPDIR", "TMP", "TEMP", "TEMPDIR"):
        env[name] = str(sandbox.tmp_dir)
    return env


def _validate_sandbox_path(
    path: Path, root: Path | None, *, require_metadata: bool = True
) -> tuple[Path, Path]:
    original = Path(path).expanduser()
    sandbox_root = _root_path(root)
    try:
        mode = original.lstat().st_mode
    except FileNotFoundError as exc:
        raise AgentsCompareError(
            "sandbox_not_found", f"沙箱目录不存在：{original}"
        ) from exc
    except OSError as exc:
        raise AgentsCompareError(
            "sandbox_invalid", f"无法检查沙箱路径 {original}：{exc}"
        ) from exc
    if stat.S_ISLNK(mode):
        raise AgentsCompareError(
            "sandbox_path_outside_root", f"沙箱路径本身不能是符号链接：{original}"
        )

    resolved = original.resolve()
    if resolved.parent != sandbox_root:
        raise AgentsCompareError(
            "sandbox_path_outside_root",
            f"沙箱路径 {resolved} 必须是沙箱根目录 {sandbox_root} 的直接子目录",
        )
    if SANDBOX_ID_PATTERN.fullmatch(resolved.name) is None:
        raise AgentsCompareError(
            "sandbox_invalid", f"沙箱目录名不是 32 位小写十六进制 ID：{resolved}"
        )
    if not stat.S_ISDIR(mode):
        raise AgentsCompareError("sandbox_invalid", f"沙箱路径不是目录：{resolved}")
    metadata = resolved / "sandbox.json"
    if require_metadata:
        try:
            metadata_mode = metadata.lstat().st_mode
        except OSError as exc:
            raise AgentsCompareError(
                "sandbox_invalid", f"沙箱缺少常规元数据文件 {metadata}：{exc}"
            ) from exc
        if not stat.S_ISREG(metadata_mode):
            raise AgentsCompareError(
                "sandbox_invalid", f"沙箱元数据路径不是常规文件：{metadata}"
            )
    return resolved, metadata


def load_sandbox(path: Path, *, root: Path | None = None) -> Sandbox:
    sandbox_path, metadata_path = _validate_sandbox_path(path, root)
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict) or metadata.get("schema_version") != 1:
            raise ValueError("schema_version 必须为 1")
        sandbox_id = metadata["sandbox_id"]
        base_commit = metadata["base_commit"]
        branch = metadata["branch"]
        run_id = metadata["run_id"]
        project_id = metadata["project_id"]
        created_at = metadata["created_at"]
        git_config_digests = metadata.get("git_config_digests")
        if sandbox_id != sandbox_path.name:
            raise ValueError("sandbox_id 与目录名不一致")
        if not isinstance(base_commit, str) or _BASE_COMMIT_PATTERN.fullmatch(base_commit) is None:
            raise ValueError("base_commit 不是 40 位小写 SHA")
        if not isinstance(branch, str) or not branch:
            raise ValueError("branch 必须是非空字符串")
        if not isinstance(created_at, str):
            raise ValueError("created_at 必须是字符串")
        for name, value in (("run_id", run_id), ("project_id", project_id)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} 必须是字符串或 null")
        if git_config_digests is not None:
            if not isinstance(git_config_digests, dict):
                raise ValueError("git_config_digests 必须是字符串到 SHA-256 的映射")
            for path, digest in git_config_digests.items():
                if not isinstance(path, str):
                    raise ValueError("git_config_digests 的路径必须是字符串")
                if not isinstance(digest, str) or _GIT_CONFIG_DIGEST_PATTERN.fullmatch(
                    digest
                ) is None:
                    raise ValueError("git_config_digests 的摘要必须是 64 位小写十六进制字符串")
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise AgentsCompareError(
            "sandbox_invalid", f"无法解析沙箱元数据 {metadata_path}：{exc}"
        ) from exc
    return Sandbox(
        id=sandbox_id,
        path=sandbox_path,
        repo_dir=sandbox_path / "repo",
        tmp_dir=sandbox_path / "tmp",
        base_commit=base_commit,
        branch=branch,
        run_id=run_id,
        project_id=project_id,
        created_at=created_at,
        git_config_digests=git_config_digests,
    )


def remove_sandbox(path: Path, *, root: Path | None = None) -> None:
    sandbox_path, _ = _validate_sandbox_path(path, root)
    _rmtree(sandbox_path)


def _rmtree(sandbox_path: Path) -> None:
    _make_directories_removable(sandbox_path, sandbox_path)
    metadata = sandbox_path / "sandbox.json"
    for child in sandbox_path.iterdir():
        if child == metadata:
            continue
        if not child.is_symlink() and child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    metadata.unlink(missing_ok=True)
    sandbox_path.rmdir()


def _make_directories_removable(directory: Path, sandbox_path: Path) -> None:
    if directory.is_symlink() or not _is_within(directory, sandbox_path):
        raise OSError(f"拒绝调整沙箱外或符号链接目录的权限：{directory}")
    os.chmod(directory, stat.S_IRWXU, follow_symlinks=False)
    with os.scandir(directory) as entries:
        children = [
            Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)
        ]
    for child in children:
        _make_directories_removable(child, sandbox_path)


def _is_within(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


def prepare_run_sandbox(
    conn: sqlite3.Connection, run_id: str, *, root: Path | None = None
) -> Sandbox:
    run = runs.get_run(conn, run_id)
    if run.sandbox_path is not None:
        raise AgentsCompareError(
            "sandbox_already_assigned",
            f"Run {run_id} 已关联沙箱：{run.sandbox_path}",
        )
    project = conn.execute(
        "SELECT repo_path, default_branch FROM project WHERE id = ?", (run.project_id,)
    ).fetchone()
    if project is None:
        raise AgentsCompareError(
            "run_project_not_found", f"Run {run_id} 关联的被评测项目不存在：{run.project_id}"
        )
    source = paths.workspace_root() / project["repo_path"]
    sandbox = create_sandbox(
        source,
        run.base_commit,
        branch=project["default_branch"],
        run_id=run.id,
        project_id=run.project_id,
        root=root,
    )
    runs.update_run_runtime(conn, run_id, sandbox_path=str(sandbox.path))
    return sandbox


def find_orphan_sandboxes(
    conn: sqlite3.Connection, *, root: Path | None = None
) -> list[OrphanSandbox]:
    sandbox_root = _root_path(root)
    if not sandbox_root.exists():
        return []
    orphans = []
    for path in sandbox_root.iterdir():
        if SANDBOX_ID_PATTERN.fullmatch(path.name) is None or path.is_symlink():
            continue
        try:
            if not stat.S_ISDIR(path.lstat().st_mode):
                continue
        except OSError:
            continue
        try:
            sandbox = load_sandbox(path, root=sandbox_root)
        except AgentsCompareError:
            orphans.append(OrphanSandbox(path.resolve(), None, "no_metadata"))
            continue
        if sandbox.run_id is None:
            orphans.append(OrphanSandbox(sandbox.path, None, "run_not_found"))
            continue
        try:
            run = runs.get_run(conn, sandbox.run_id)
        except AgentsCompareError as exc:
            if exc.code != "run_not_found":
                raise
            orphans.append(OrphanSandbox(sandbox.path, sandbox.run_id, "run_not_found"))
            continue
        if run_state.is_terminal(run.status):
            reason = "run_terminal"
        elif run.sandbox_path != str(sandbox.path):
            reason = "not_recorded"
        else:
            continue
        orphans.append(OrphanSandbox(sandbox.path, sandbox.run_id, reason))
    return sorted(orphans, key=lambda orphan: orphan.path)
