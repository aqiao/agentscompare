"""加载受控 Kimi profile，并构造可复现的非交互启动配置。

Kimi 官方 Data locations 文档确认配置位于 ``<KIMI_CODE_HOME>/config.toml``，
登录凭据位于 ``<KIMI_CODE_HOME>/credentials/<name>.json``：
https://www.kimi.com/code/docs/en/kimi-code-cli/configuration/data-locations.html

``build_kimi_invocation`` 的可选 ``credentials_source`` 是登录凭据的数据根目录。
缺省时优先使用 ``base_env["KIMI_CODE_HOME"]``，否则使用 ``~/.kimi-code``；
只读取并复制该目录下 ``credentials/`` 的直接子级 ``*.json`` 文件。
受控 ``config.toml`` 提供非敏感的 managed provider、固定模型和 OAuth 引用；
OAuth 密钥只存在于复制后的凭据文件中，不参与有效配置哈希。

Kimi 2.11.1 实测会在权限匹配前把文件工具的相对路径解析为绝对路径，
因此不能用 ``/**`` 等无根规则同时允许仓库内文件并拒绝仓库外文件。
受控配置只禁用 shell 和网络工具，工作区边界由平台沙箱与路径审计负责。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any

import yaml

from agentscompare.adapters.spi import AgentProfile
from agentscompare.errors import AgentsCompareError
from agentscompare.paths import workspace_root

KIMI_PROFILE_HASH_SCHEMA = "kimi-effective-config/1"

_ARGV_TEMPLATE = (
    "kimi",
    "-m",
    "{model}",
    "-p",
    "{prompt}",
    "--output-format",
    "stream-json",
    "--agent-file",
    "{agent_file}",
    "--skills-dir",
    "{skills_dir}",
)


@dataclass(frozen=True)
class KimiProfile:
    name: str
    root: Path
    agent_file: Path
    skills_dir: Path
    config_file: Path
    env: Mapping[str, str]
    tool_allowlist: tuple[str, ...]
    runtime_tools: tuple[str, ...]
    _file_digests: tuple[tuple[str, str], ...] = field(repr=False)


@dataclass(frozen=True)
class KimiInvocation:
    argv: tuple[str, ...]
    env: Mapping[str, str]
    kimi_home: Path
    effective_config_hash: str


def _not_found(path: Path) -> AgentsCompareError:
    return AgentsCompareError(
        "kimi_profile_not_found",
        f"Kimi profile 目录或文件不存在：{path}",
        {"path": str(path)},
    )


def _invalid(message: str, **details: Any) -> AgentsCompareError:
    return AgentsCompareError("kimi_profile_invalid", message, details)


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise _invalid(f"无法解析 Kimi profile YAML：{path.name}", path=path.name) from exc


def _profile_files(root: Path) -> list[Path]:
    if root.is_symlink():
        raise _invalid("Kimi profile 不允许包含符号链接", path=root.name)
    files = []
    directories = [root]
    while directories:
        directory = directories.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                if entry.is_symlink():
                    raise _invalid("Kimi profile 不允许包含符号链接", path=relative)
                if entry.is_dir(follow_symlinks=False):
                    directories.append(path)
                elif entry.is_file(follow_symlinks=False):
                    files.append(path)
                else:
                    raise _invalid("Kimi profile 只支持普通文件和目录", path=relative)
    return files


def _hash_profile_files(root: Path) -> tuple[tuple[str, str], ...]:
    digests = []
    for path in _profile_files(root):
        try:
            content = path.read_bytes()
        except OSError as exc:
            relative = path.relative_to(root).as_posix()
            raise _invalid("无法读取 Kimi profile 文件", path=relative) from exc
        digests.append((path.relative_to(root).as_posix(), hashlib.sha256(content).hexdigest()))
    return tuple(sorted(digests))


def _verified_file_digests(profile: KimiProfile) -> tuple[tuple[str, str], ...]:
    if _hash_profile_files(profile.root) != profile._file_digests:
        raise _invalid("Kimi profile 在加载后发生变化，必须重新加载", path=str(profile.root))
    return profile._file_digests


def _profile_path(root: Path, value: Any, field: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"Kimi profile 字段 {field} 必须是非空字符串", field=field)
    relative = PurePath(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise _invalid(f"Kimi profile 字段 {field} 必须是 profile 内的相对路径", field=field)
    return root / relative


def _string_list(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise _invalid(f"Kimi profile 字段 {field} 必须是非空字符串列表", field=field)
    return tuple(value)


def _parse_agent_file(path: Path) -> tuple[dict[str, Any], tuple[str, ...]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeError) as exc:
        raise _invalid(f"无法读取 Kimi agent 文件：{path.name}", path=path.name) from exc
    if not lines or lines[0].strip() != "---":
        raise _invalid("Kimi agent 文件缺少 YAML front matter", path=path.name)
    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration as exc:
        raise _invalid("Kimi agent 文件的 YAML front matter 未闭合", path=path.name) from exc
    try:
        metadata = yaml.safe_load("".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise _invalid("Kimi agent front matter 不是有效 YAML", path=path.name) from exc
    if not isinstance(metadata, dict):
        raise _invalid("Kimi agent front matter 必须是映射", path=path.name)
    if not isinstance(metadata.get("name"), str) or not metadata["name"].strip():
        raise _invalid("Kimi agent 缺少有效 name", path=path.name)
    if not isinstance(metadata.get("description"), str) or not metadata["description"].strip():
        raise _invalid("Kimi agent 缺少有效 description", path=path.name)
    tools = _string_list(metadata.get("tools"), "tools")
    if metadata.get("subagents") != []:
        raise _invalid("Kimi agent 必须显式设置 subagents: []", path=path.name)
    if not "".join(lines[end + 1 :]).strip():
        raise _invalid("Kimi agent 系统提示不能为空", path=path.name)
    return metadata, tools


def load_kimi_profile(root: Path | None = None) -> KimiProfile:
    profile_root = (
        root.expanduser().resolve()
        if root is not None
        else workspace_root() / "control" / "agent-profiles" / "kimi"
    )
    if not profile_root.is_dir():
        raise _not_found(profile_root)
    file_digests = _hash_profile_files(profile_root)

    manifest_file = profile_root / "profile.yaml"
    if not manifest_file.is_file():
        raise _not_found(manifest_file)
    manifest = _read_yaml(manifest_file)
    if not isinstance(manifest, dict):
        raise _invalid("Kimi profile 清单必须是映射", path=manifest_file.name)
    if manifest.get("schema_version") != 1 or isinstance(manifest.get("schema_version"), bool):
        raise _invalid("Kimi profile schema_version 必须为 1", field="schema_version")
    name = manifest.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _invalid("Kimi profile 缺少有效 name", field="name")

    agent_file = _profile_path(profile_root, manifest.get("agent_file"), "agent_file")
    skills_dir = _profile_path(profile_root, manifest.get("skills_dir"), "skills_dir")
    config_file = _profile_path(profile_root, manifest.get("config_file"), "config_file")
    for path in (agent_file, config_file):
        if not path.is_file():
            raise _not_found(path)
    if not skills_dir.is_dir():
        raise _not_found(skills_dir)

    env = manifest.get("env")
    if not isinstance(env, dict) or any(
        not isinstance(key, str) or not key or not isinstance(value, str)
        for key, value in env.items()
    ):
        raise _invalid("Kimi profile env 必须是字符串到字符串的映射", field="env")
    runtime_tools = _string_list(manifest.get("runtime_tools"), "runtime_tools")
    agent_metadata, tool_allowlist = _parse_agent_file(agent_file)
    if agent_metadata["name"] != name:
        raise _invalid(
            "Kimi profile 与 agent.md 的 name 不一致",
            profile_name=name,
            agent_name=agent_metadata["name"],
        )

    return KimiProfile(
        name=name,
        root=profile_root,
        agent_file=agent_file,
        skills_dir=skills_dir,
        config_file=config_file,
        env=dict(env),
        tool_allowlist=tool_allowlist,
        runtime_tools=runtime_tools,
        _file_digests=file_digests,
    )


def _require_model(model: str) -> None:
    if not model.strip():
        raise AgentsCompareError("kimi_model_required", "Kimi model 不能为空", {"field": "model"})


def effective_config_hash(
    profile: KimiProfile, *, model: str, kimi_version: str | None
) -> str:
    _require_model(model)
    files = [
        {"path": path, "sha256": digest}
        for path, digest in _verified_file_digests(profile)
    ]
    effective_config = {
        "schema": KIMI_PROFILE_HASH_SCHEMA,
        "profile_name": profile.name,
        "files": files,
        "argv_template": list(_ARGV_TEMPLATE),
        "env": dict(profile.env),
        "model": model,
        "kimi_version": kimi_version,
    }
    canonical = json.dumps(
        effective_config, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _copy_login_credentials(credentials_source: Path, kimi_home: Path) -> None:
    source_dir = credentials_source / "credentials"
    if not source_dir.is_dir():
        return
    target_dir = kimi_home / "credentials"
    target_dir.mkdir(mode=0o700, exist_ok=True)
    target_dir.chmod(0o700)
    for source in source_dir.iterdir():
        if source.is_symlink() or not source.is_file() or source.suffix != ".json":
            continue
        target = target_dir / source.name
        shutil.copyfile(source, target)
        target.chmod(0o600)


def build_kimi_invocation(
    profile: KimiProfile,
    *,
    model: str,
    prompt: str,
    kimi_home: Path,
    kimi_version: str | None,
    base_env: Mapping[str, str] | None = None,
    credentials_source: Path | None = None,
) -> KimiInvocation:
    config_hash = effective_config_hash(profile, model=model, kimi_version=kimi_version)
    requested_home = kimi_home.expanduser()
    if requested_home.is_symlink():
        raise _invalid("Kimi Run 数据目录不能是符号链接", field="kimi_home")
    kimi_home = requested_home.resolve()
    user_data_root = (Path.home() / ".kimi-code").resolve()
    configured_source = base_env.get("KIMI_CODE_HOME") if base_env is not None else None
    default_source = Path(configured_source) if configured_source else user_data_root
    source = credentials_source if credentials_source is not None else default_source
    source = source.expanduser().resolve()
    if kimi_home in {source, user_data_root}:
        raise _invalid(
            "Kimi Run 数据目录不能与用户凭据数据根相同",
            field="kimi_home",
        )
    if kimi_home.exists() and (not kimi_home.is_dir() or any(kimi_home.iterdir())):
        raise _invalid(
            "Kimi Run 数据目录必须不存在或为空目录",
            field="kimi_home",
        )

    argv = tuple(
        argument.format(
            model=model,
            prompt=prompt,
            agent_file=str(profile.agent_file),
            skills_dir=str(profile.skills_dir),
        )
        for argument in _ARGV_TEMPLATE
    )
    env = dict(base_env or {})
    env.update(profile.env)
    env["KIMI_CODE_HOME"] = str(kimi_home)

    kimi_home.mkdir(parents=True, mode=0o700, exist_ok=True)
    kimi_home.chmod(0o700)
    config_target = kimi_home / "config.toml"
    shutil.copyfile(profile.config_file, config_target)
    config_target.chmod(0o600)
    _copy_login_credentials(source, kimi_home)
    _verified_file_digests(profile)

    return KimiInvocation(
        argv=argv,
        env=env,
        kimi_home=kimi_home,
        effective_config_hash=config_hash,
    )


def to_agent_profile(profile: KimiProfile, effective_config_hash: str) -> AgentProfile:
    return AgentProfile(
        name=profile.name,
        path=profile.root,
        effective_config_hash=effective_config_hash,
    )


__all__ = [
    "KIMI_PROFILE_HASH_SCHEMA",
    "KimiInvocation",
    "KimiProfile",
    "build_kimi_invocation",
    "effective_config_hash",
    "load_kimi_profile",
    "to_agent_profile",
]
