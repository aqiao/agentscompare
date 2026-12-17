"""解析工作区、运行时和沙箱目录。

三个目录都可以用环境变量覆盖：

- AGENTSCOMPARE_WORKSPACE：工作区根目录。默认从当前目录向上查找同时包含
  pyproject.toml 和 control/ 的目录。
- AGENTSCOMPARE_RUNTIME_DIR：运行时目录。默认 <工作区>/.runtime。
- AGENTSCOMPARE_SANDBOX_ROOT：沙箱根目录。默认 macOS 为
  ~/Library/Caches/agentscompare/sandboxes，其他系统为
  $XDG_CACHE_HOME/agentscompare/sandboxes（未设置时使用 ~/.cache）。

沙箱根目录不能与工作区目录树重叠，包括位于工作区内部、等于工作区，
以及包含工作区（参见 FR-RUN-009）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from agentscompare.errors import AgentsCompareError

ENV_WORKSPACE = "AGENTSCOMPARE_WORKSPACE"
ENV_RUNTIME = "AGENTSCOMPARE_RUNTIME_DIR"
ENV_SANDBOX = "AGENTSCOMPARE_SANDBOX_ROOT"


def _is_workspace(path: Path) -> bool:
    return (path / "pyproject.toml").is_file() and (path / "control").is_dir()


def _is_within(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


def workspace_root(start: Path | None = None) -> Path:
    override = os.environ.get(ENV_WORKSPACE)
    if override:
        candidate = Path(override).expanduser().resolve()
        if _is_workspace(candidate):
            return candidate
        raise AgentsCompareError(
            "workspace_not_found",
            f"{ENV_WORKSPACE} 指向的目录不是工作区（需要同时包含 pyproject.toml 和 control/）："
            f"{candidate}",
        )

    here = (start or Path.cwd()).resolve()
    for candidate in (here, *here.parents):
        if _is_workspace(candidate):
            return candidate
    raise AgentsCompareError(
        "workspace_not_found",
        f"无法找到工作区：请在工作区内运行，或设置 {ENV_WORKSPACE}",
    )


def runtime_root() -> Path:
    override = os.environ.get(ENV_RUNTIME)
    if override:
        return Path(override).expanduser().resolve()
    return workspace_root() / ".runtime"


def default_sandbox_root() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "agentscompare" / "sandboxes"
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "agentscompare" / "sandboxes"


def sandbox_root() -> Path:
    workspace = workspace_root()
    override = os.environ.get(ENV_SANDBOX)
    root = (Path(override) if override else default_sandbox_root()).expanduser().resolve()
    if _is_within(root, workspace) or _is_within(workspace, root):
        raise AgentsCompareError(
            "sandbox_in_workspace",
            f"沙箱根目录 {root} 与工作区 {workspace} 的目录树重叠，"
            f"请设置工作区之外的 {ENV_SANDBOX}",
        )
    return root
