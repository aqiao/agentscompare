from pathlib import Path

import pytest

from agentscompare import paths
from agentscompare.errors import AgentsCompareError


@pytest.fixture
def fake_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    (workspace / "control").mkdir(parents=True)
    (workspace / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv(paths.ENV_WORKSPACE, str(workspace))
    monkeypatch.delenv(paths.ENV_SANDBOX, raising=False)
    monkeypatch.delenv(paths.ENV_RUNTIME, raising=False)
    return workspace


@pytest.mark.plan("A-00-AC2")
def test_default_sandbox_root_is_outside_workspace(fake_workspace):
    root = paths.sandbox_root()

    assert not paths._is_within(root, fake_workspace.resolve())
    assert not paths._is_within(fake_workspace.resolve(), root)


@pytest.mark.plan("A-00-AC2")
@pytest.mark.parametrize("relative", ["", "sandboxes", "a/b/sandboxes"])
def test_sandbox_root_inside_workspace_is_rejected(fake_workspace, monkeypatch, relative):
    target = fake_workspace / relative if relative else fake_workspace
    monkeypatch.setenv(paths.ENV_SANDBOX, str(target))

    with pytest.raises(AgentsCompareError) as info:
        paths.sandbox_root()

    assert info.value.code == "sandbox_in_workspace"


@pytest.mark.plan("A-00-AC2")
def test_sandbox_root_containing_workspace_is_rejected(fake_workspace, monkeypatch):
    monkeypatch.setenv(paths.ENV_SANDBOX, str(fake_workspace.parent))

    with pytest.raises(AgentsCompareError) as info:
        paths.sandbox_root()

    assert info.value.code == "sandbox_in_workspace"


@pytest.mark.plan("A-00-AC2")
def test_sandbox_root_outside_workspace_is_accepted_and_resolved(
    fake_workspace, monkeypatch, tmp_path
):
    external = tmp_path / "external" / "sandboxes"
    monkeypatch.setenv(paths.ENV_SANDBOX, str(external))

    assert paths.sandbox_root() == external.resolve()


def test_runtime_root_defaults_to_dot_runtime_in_workspace(fake_workspace):
    assert paths.runtime_root() == fake_workspace.resolve() / ".runtime"


def test_runtime_root_can_be_overridden(fake_workspace, monkeypatch, tmp_path):
    monkeypatch.setenv(paths.ENV_RUNTIME, str(tmp_path / "rt"))

    assert paths.runtime_root() == (tmp_path / "rt").resolve()


def test_invalid_workspace_override_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.ENV_WORKSPACE, str(tmp_path))

    with pytest.raises(AgentsCompareError) as info:
        paths.workspace_root()

    assert info.value.code == "workspace_not_found"


def test_workspace_found_by_walking_up_from_start(fake_workspace, monkeypatch):
    monkeypatch.delenv(paths.ENV_WORKSPACE)
    nested = fake_workspace / "control" / "plans"

    assert paths.workspace_root(start=nested) == fake_workspace.resolve()


def test_default_sandbox_path_is_macos_cache_on_darwin(fake_workspace, monkeypatch):
    monkeypatch.setattr(paths.sys, "platform", "darwin")

    expected = Path(fake_workspace.parent / "home" / "Library" / "Caches")
    assert paths.default_sandbox_root() == expected / "agentscompare" / "sandboxes"
